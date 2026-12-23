import asyncio
import json
from datetime import timedelta
from time import monotonic
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import (
    CreatorProfile,
    DailySet,
    DraftReview,
    EngineEvent,
    IdeaState,
    IntelligenceBrief,
)
from app.models.entities import now
from app.schemas.engine import DraftAssessment, DraftInput, IterateInput, SlotGenerateInput
from app.services.engine_policy import fingerprint
from app.services.generation import GenerationService, ensure_fresh_content
from app.services.identity import effective_profile
from app.services.planner import PlannerService
from app.services.versions import VersionService


def _daily3_complete(cards):
    lanes = {card.get("lane") for card in cards if isinstance(card, dict)}
    return len(cards) >= 3 and lanes >= {"own", "leader", "trend"}


async def _restore_daily_rows(db, prior_id, brief_id):
    """Reload Daily 3 rows after a lane-save rollback.

    Async sessions cannot lazy-load expired ORM objects, so a failed
    save must re-fetch today's set and brief before the pack is written.
    """
    await db.rollback()
    prior = await db.get(DailySet, prior_id) if prior_id else None
    brief = await db.get(IntelligenceBrief, brief_id) if brief_id else None
    return prior, brief


def _plain_json(value):
    """Return a mutable JSON copy of data read from a frozen brief.

    ``IntelligenceBrief.data`` is recursively wrapped in read-only dict/list
    objects after it is loaded.  Daily 3 passes evidence through candidate and
    generation helpers which normalise/redact/annotate nested values.  Those
    helpers must receive a detached copy; the persisted brief itself must stay
    immutable.  A JSON round-trip also avoids ``deepcopy`` preserving the
    FrozenBriefDict/FrozenBriefList subclasses.
    """
    if value is None:
        return None
    return json.loads(json.dumps(value, default=str))


class EngineOrchestrator:
    def __init__(self, db, redis, run, on_progress=None):
        self.db, self.redis, self.run = db, redis, run
        self.context = run.context
        self.user_id = run.user_id
        # Optional async callable (progress, stage) used by daily() to
        # report real sub-steps to the job poller. Other actions ignore
        # it. Set by Pipeline.engine(); None keeps old behaviour.
        self.on_progress = on_progress

    async def _report(self, progress, stage):
        if self.on_progress is not None:
            await self.on_progress(progress, stage)

    async def execute(self):
        action = self.context["action"]
        follow_up = None
        if action == "instagram_sync":
            from app.services.ingestion import IngestionService

            body = self.context.get("input", {})
            result = await IngestionService(
                self.db, self.user_id, self.redis, self.run.id
            ).synchronize(body.get("mode", "discover"), body.get("force", False))
        elif action == "identity_refresh":
            from app.services.identity import refresh

            result = await refresh(self.db, self.user_id, self.run.id)
        elif action in {"content_understanding", "content_contrasting"}:
            from app.schemas.understanding import UnderstandingInput
            from app.services.understanding import UnderstandingService

            content_service = UnderstandingService(self.db, self.user_id, self.run.id, self.redis)
            result = (
                await content_service.deep_batch(self.context["input"].get("count", 8))
                if action == "content_contrasting"
                else await content_service.analyze(
                    UnderstandingInput.model_validate(self.context["input"])
                )
            )
            if action == "content_understanding" and self.context["input"].get("post_id"):
                post = await content_service.current_post(self.context["input"]["post_id"])
                post.data = {
                    **post.data,
                    "understanding_state": result["data"]["status"],
                    "understanding_review_id": result["id"],
                }
        elif action == "ingest_content":
            from app.services.ingestion import IngestionService

            result = await IngestionService(
                self.db, self.user_id, self.redis, self.run.id
            ).analyze_post(self.context["ingested_post_id"])
        elif action == "ingest_batch":
            # One Apify call for all shortcodes + parallel per-post
            # analysis; see IngestionService.analyze_posts.
            from app.services.ingestion import IngestionService

            result = await IngestionService(
                self.db, self.user_id, self.redis, self.run.id
            ).analyze_posts(self.context["ingested_post_ids"])
        elif action == "caption_extract":
            from app.services.ingestion import IngestionService

            result = await IngestionService(
                self.db, self.user_id, self.redis, self.run.id
            ).extract_caption(
                self.context["ingested_post_id"], self.context.get("caption_fingerprint")
            )
        elif action == "transcribe_upload":
            from app.services.uploads import transcribe

            text, source = await transcribe(
                self.db, self.user_id, self.context["upload_id"], self.run.id
            )
            result = {
                "upload_id": self.context["upload_id"],
                "transcript": text,
                "source": source,
                "requires_creator_review": True,
            }
        elif action == "iterate":
            result = await VersionService(self.db, self.user_id).iterate(
                self.context["idea_id"],
                IterateInput.model_validate(self.context["input"]),
                GenerationService(self.db, self.user_id, self.run.id).llm,
            )
        elif action == "planner_generate":
            result = await PlannerService(self.db, self.user_id, self.run.id).generate_plan(
                self.context["plan_id"]
            )
        elif action == "planner_slot":
            result = await PlannerService(self.db, self.user_id, self.run.id).generate_slot(
                self.context["slot_id"],
                SlotGenerateInput.model_validate(self.context["input"]),
                self.context["request_key"],
            )
        elif action == "pre_post":
            result = await self.pre_post()
        elif action == "pre_post_upload":
            from app.schemas.engine import DraftUploadInput
            from app.services.uploads import transcribe

            body = DraftUploadInput.model_validate(self.context["input"])
            transcript, provenance = await transcribe(
                self.db, self.user_id, body.upload_id, self.run.id
            )
            self.context = {
                **self.context,
                "source_upload_id": body.upload_id,
                "input": {
                    "version": body.version,
                    "transcript": transcript,
                    "transcript_source": provenance,
                    "save": body.save,
                },
            }
            result = await self.pre_post()
            if body.save:
                from app.models.engine import MediaUpload

                upload = await self.db.get(MediaUpload, body.upload_id)
                if upload and upload.user_id == self.user_id:
                    upload.status = "saved_draft"
        elif action == "daily3":
            result = await self.daily()
        elif action == "daily_stories":
            from app.schemas.support import DailyStoriesInput
            from app.services.content_support import daily_stories

            result = await daily_stories(
                self.db,
                self.user_id,
                self.run.id,
                DailyStoriesInput.model_validate(self.context["input"]),
                self.context.get("delivery_day"),
                self.context.get("scheduled", False),
            )
        elif action == "story_boosts":
            from app.schemas.support import StoryBoostInput
            from app.services.content_support import story_boosts

            result = await story_boosts(
                self.db,
                self.user_id,
                self.run.id,
                self.context["idea_id"],
                StoryBoostInput.model_validate(self.context["input"]),
            )
        elif action == "content_discovery":
            from app.schemas.discovery import DiscoveryInput
            from app.services.discovery_support import content_discovery

            result = await content_discovery(
                self.db,
                self.user_id,
                self.run.id,
                self.context["idea_id"],
                DiscoveryInput.model_validate(self.context["input"]),
            )
        elif action == "distribution_support":
            from app.services.content_support import distribution_support

            result = await distribution_support(
                self.db, self.user_id, self.run.id, self.context["idea_id"], self.context["version"]
            )
        elif action == "patterns_refresh":
            from app.services.learning import learning_state

            result = (
                await learning_state(
                    self.db, self.user_id, run_id=self.run.id, allow_model=True, persist=True
                )
            ).model_dump(mode="json")
        elif action == "patterns_discover":
            from app.schemas.learning import DiscoveryInput as PatternDiscoveryInput
            from app.services.learning import discover_patterns

            result = await discover_patterns(
                self.db,
                self.user_id,
                self.run.id,
                PatternDiscoveryInput.model_validate(self.context["input"]),
            )
        elif action == "winner_families":
            from app.schemas.winner_families import WinnerFamilyInput
            from app.services.winner_families import classify_families

            result = await classify_families(
                self.db,
                self.user_id,
                self.run.id,
                WinnerFamilyInput.model_validate(self.context["input"]),
            )
        elif action == "reignite":
            from app.schemas.reignite import ReigniteInput
            from app.services.reignite import generate_reignite

            result = await generate_reignite(
                self.db,
                self.user_id,
                self.run.id,
                ReigniteInput.model_validate(self.context["input"]),
            )
        elif action == "weekly_strategy":
            from app.schemas.weekly import WeeklyStrategyInput
            from app.services.weekly import generate_week

            result = await generate_week(
                self.db,
                self.user_id,
                self.run.id,
                WeeklyStrategyInput.model_validate(self.context["input"]),
            )
        elif action == "metrics_refresh":
            from app.services.metric_refresh import capture_metrics

            result = await capture_metrics(self.db, self.user_id, self.context["publication_id"])
        elif action == "metrics_sync":
            from app.services.metric_refresh import sync_owned_posts

            result = await sync_owned_posts(self.db, self.user_id)
        elif action == "visual_review":
            from app.schemas.vision import VisualReviewInput
            from app.services.vision import review_images

            result = await review_images(
                self.db,
                self.user_id,
                self.run.id,
                VisualReviewInput.model_validate(self.context["input"]),
            )
        elif action == "native_visual_review":
            from app.services.native_visual import review_native

            result = await review_native(
                self.db, self.user_id, self.run.id, self.context["publication_id"]
            )
        elif action == "creation":
            from app.schemas.strategy import CreativeRequest

            creative = CreativeRequest.model_validate(self.context["input"])
            generator = GenerationService(self.db, self.user_id, self.run.id)
            recent = [r["data"] for r in await generator.recent()]
            data = await generator.generate(
                creative.lane,
                creative.format,
                objective=creative.objective,
                instruction=f"Effort tier: {creative.effort}. Creator brief: {creative.brief}",
                exclude=recent,
            )
            idea = await generator.save(
                data,
                metadata={
                    "effort": creative.effort,
                    "series_id": creative.series_id,
                    "occasion_id": creative.occasion_id,
                },
            )
            result = {"idea_id": idea.id, **data}
        elif action == "story_support":
            from app.api.deps import owned
            from app.models.engine import IdeaVersion
            from app.schemas.engine import StoryPackage

            version = await owned(self.db, IdeaVersion, self.context["version_id"], self.user_id)
            generator = GenerationService(self.db, self.user_id, self.run.id)
            story = await generator.llm.generate(
                "story_support",
                {"selected_brief": version.data, "guidance_tier": "general"},
                StoryPackage,
            )
            story_data = {**story.model_dump(mode="json"), "guidance_tier": "general"}
            result_data = {
                "lane": "own",
                "format": "story",
                "objective": "engage",
                "content": story_data,
                "evidence": [],
                "rationale": "Story support for the selected brief; general guidance",
                "limitations": ["Own Story insights unavailable; no Story-performance claim."],
                "category": "topic",
            }
            saved = await generator.save(
                result_data,
                metadata={
                    "parent_idea_id": version.idea_id,
                    "parent_version": version.number,
                    "artifact_type": "story_support",
                },
            )
            result = {"idea_id": saved.id, "content": story_data, "guidance_tier": "general"}
        elif action == "refine_original":
            from pydantic import BaseModel

            from app.schemas.audit import ContentPiece
            from app.schemas.engine import CarouselPackage, OriginalIdeaInput, StaticPackage

            original = OriginalIdeaInput.model_validate(self.context["input"])
            schema_map: dict[str, type[BaseModel]] = {
                "reel": ContentPiece,
                "carousel": CarouselPackage,
                "static": StaticPackage,
            }
            generator = GenerationService(self.db, self.user_id, self.run.id)
            refined = await generator.llm.generate(
                "refine_original",
                {
                    "creator_original": original.original,
                    "format": original.format,
                    "instruction": original.instruction,
                },
                schema_map[original.format],
            )
            content = refined.model_dump(mode="json")
            if original.format == "reel":
                content["why_it_will_work"] = {
                    "text": "Creator-directed refinement; no measured performance claim.",
                    "evidence": ["creator_original"],
                }
                content["references"] = ["creator_original"]
            data = {
                "lane": "own",
                "format": original.format,
                "objective": "both",
                "content": content,
                "evidence": [],
                "rationale": "Creator-directed refinement",
                "limitations": ["Draft has no audience outcome yet."],
                "category": "topic",
            }
            idea = await generator.save(
                data,
                metadata={
                    "creator_original": original.original,
                    "original_fingerprint": fingerprint(original.original),
                    "user_directed": True,
                },
            )
            from app.models.engine import IdeaState

            state = await self.db.scalar(select(IdeaState).where(IdeaState.idea_id == idea.id))
            state.source = "creator_original"
            result = {"idea_id": idea.id, "content": content, "origin": "creator_refined"}
        elif action == "brand_pitch":
            from app.services.commercial import CommercialService

            result = await CommercialService(self.db, self.user_id).pitch(
                self.context["lead_id"], self.context["instruction"], self.run.id
            )
        elif action == "metadata_discovery":
            from app.services.discovery import DiscoveryService

            result = await DiscoveryService(self.db, self.user_id).discover(
                force=bool(self.context.get("force")), redis=self.redis
            )
        elif action == "source_refresh":
            from app.services.sources import SourceService

            result = await SourceService(self.db, self.redis, self.user_id).refresh(
                self.context.get("hashtags", [])
            )
        elif action == "bootstrap":
            from app.services.leaders import assign_curated_leaders
            from app.services.pipeline import Pipeline
            from app.services.sources import SourceService

            sources = SourceService(self.db, self.redis, self.user_id)
            metadata = (
                await sources.bootstrap(force=True)
                if self.context.get("force_refresh")
                else await sources.bootstrap()
            )
            leader_selection = await assign_curated_leaders(self.db, self.user_id)
            pipeline = Pipeline(self.db, self.redis, self.run)
            warnings = []
            for name in ["PROFILE", "INFLUENCERS"]:
                if self.run.context.get(name):
                    continue
                data, notes = await pipeline.execute(name)
                warnings.extend(notes)
                self.run.context = {
                    **self.run.context,
                    name: data,
                    "onboarding_progress": {"last_completed": name, "warnings": warnings},
                }
                await self.db.commit()
            from app.services.identity import refresh as refresh_identity

            identity_result = self.run.context.get("CREATOR_IDENTITY")
            if identity_result is None:
                identity_result = await refresh_identity(self.db, self.user_id, self.run.id)
                self.run.context = {**self.run.context, "CREATOR_IDENTITY": identity_result}
                await self.db.commit()
            sources = SourceService(self.db, self.redis, self.user_id)
            trend_refresh = {"observations": [], "qualified_trends": 0}
            try:
                tags = await sources.niche_hashtags()
                trend_refresh = await sources.refresh(tags, commit=False)
                self.run.context = {**self.run.context, "TREND_REFRESH": trend_refresh}
            except AppError as exc:
                warnings.append(f"trend_refresh_deferred:{exc.code}")
            own_ready = bool(self.run.context.get("REELS_ANALYSIS", {}).get("reels"))
            leaders_ready = bool(self.run.context.get("INFLUENCERS", {}).get("influencers"))
            identity_ready = bool(identity_result.get("observations"))
            trend_rows = await GenerationService(self.db, self.user_id, self.run.id).evidence(
                "trend"
            )
            # Trends are optional for onboarding exit — they keep refining in the
            # background and must not block dashboard or Daily 3 generation.
            result = {
                "metadata": metadata,
                "creator_identity": identity_result,
                "leader_selection": leader_selection,
                "analysis": self.run.context.get("REELS_ANALYSIS", {}),
                "leaders": self.run.context.get("INFLUENCERS", {}),
                "warnings": warnings,
                "trends": {
                    "status": "qualified" if trend_rows else "deferred_optional",
                    "count": len(trend_rows),
                    "refresh": {
                        "observations": len(trend_refresh.get("observations") or []),
                        "provisioned": trend_refresh.get("qualified_trends", 0),
                    },
                },
                "readiness": {
                    "identity_built": identity_ready,
                    "own_content_analyzed": own_ready,
                    "leader_content_analyzed": leaders_ready,
                    "trend_supply_qualified": bool(trend_rows),
                    "core_ready": own_ready and leaders_ready,
                },
            }
            if self.redis and (own_ready or leaders_ready):
                try:
                    from app.services.queue import create_job

                    follow_up = await create_job(
                        self.db,
                        self.redis,
                        self.user_id,
                        "engine",
                        {"action": "daily3", "input": {}, "source": "post_bootstrap"},
                        commit=False,
                    )
                    result["daily3_queued"] = True
                except AppError as exc:
                    warnings.append(f"daily3_deferred:{exc.code}")
                    result["daily3_queued"] = False
                    result["warnings"] = warnings
        elif action == "niche_mix":
            from app.services.niches import refresh_mix

            result = await refresh_mix(self.db, self.user_id, self.run.id)
        elif action == "comments":
            from app.services.comments import CommentService

            service = CommentService(self.db, self.user_id, self.run.id)
            result = {
                "analysis": await service.classify(self.context["post_id"]),
                "requests": await service.requests(self.context["post_id"]),
            }
        elif action == "comments_collect":
            from app.services.comments import CommentService

            comment_service = CommentService(self.db, self.user_id, self.run.id)
            comment_service.redis = self.redis
            result = await comment_service.collect(self.context["post_id"])
        else:
            raise AppError("UNKNOWN_ENGINE_ACTION", "Unregistered engine operation", 422)
        await self.db.commit()
        if follow_up is not None and self.redis:
            from app.services.queue import safe_dispatch

            await safe_dispatch(self.redis, follow_up)
        return result

    async def pre_post(self):
        from app.models.engine import IdeaVersion

        body = DraftInput.model_validate(self.context["input"])
        await VersionService(self.db, self.user_id).state(self.context["idea_id"])
        source = await self.db.scalar(
            select(IdeaVersion).where(
                IdeaVersion.idea_id == self.context["idea_id"],
                IdeaVersion.user_id == self.user_id,
                IdeaVersion.number == body.version,
            )
        )
        if not source:
            raise AppError("VERSION_NOT_FOUND", "Assigned version does not exist", 404)
        assessment = await GenerationService(self.db, self.user_id, self.run.id).llm.generate(
            "draft_review",
            {
                "assigned_brief": source.data,
                "assigned_version": source.number,
                "draft_transcript": body.transcript,
                "transcript_source": body.transcript_source,
            },
            DraftAssessment,
        )
        from app.services.draft_validation import validate_alignment

        validate_alignment(assessment, source.data, body.transcript)
        row = DraftReview(
            user_id=self.user_id,
            idea_id=source.idea_id,
            version=source.number,
            transcript=body.transcript,
            data={
                **assessment.model_dump(),
                "source_upload_id": self.context.get("source_upload_id"),
                "review_modality": "transcript_only",
                "visual_execution_verified": False,
                "published_performance": None,
                "checks": {
                    "spoken_brief_alignment": "quoted_evidence_validated",
                    "visual_execution": "not_checked_transcript_only",
                    "watermark": "not_checked_transcript_only",
                    "originality": "not_determinable_from_transcript_only",
                },
            },
            expires_at=now() + timedelta(days=30),
            saved=body.save,
        )
        self.db.add(row)
        await self.db.flush()
        return {"review_id": row.id, "assessment": row.data, "assigned_version": source.number}

    def _resolve_daily_platform(self, platform=None):
        """F049: Daily3 platform from arg/context, default instagram."""
        raw = (
            platform
            or self.context.get("platform")
            or (self.context.get("input") or {}).get("platform")
            or "instagram"
        )
        platform = str(raw).lower()
        from app.services.completion_platforms import PLATFORMS

        if platform not in PLATFORMS:
            raise AppError(
                "PLATFORM_UNKNOWN",
                f"Unknown platform: {platform}",
                422,
                known=sorted(PLATFORMS),
            )
        return platform

    async def _candidate_pool_gate(self, evidence, platform, llm):
        """F027: consume the top-10 freshness-gated pool + joint selection.

        Pool-ranked evidence is ordered first and pool-rejected evidence
        is dropped, per lane. Fallback is explicit and never empties a
        lane that had evidence: if the pool is unavailable, or a lane's
        pool is empty, or pool ids do not intersect the lane evidence
        (e.g. reel-derived items outside the pool universe), the
        existing evidence path is kept for that lane and labelled.
        """
        from app.services import completion_engine as ce

        try:
            pool_result = await ce.build_candidate_pool(
                self.db,
                self.user_id,
                limit_per_lane=10,
                platform=platform,
                llm=llm,
                persist=False,
            )
        except Exception:
            return evidence, {
                "feature": "F027",
                "available": False,
                "consumed": False,
                "platform": platform,
                "reason": "candidate_pool_unavailable_fallback_existing_path",
                "pool_sizes": {},
                "joint_selection": [],
                "fallback_lanes": list(evidence),
            }
        rejected_ids = {}
        for row in pool_result.get("rejected") or []:
            rejected_ids.setdefault(row.get("lane"), set()).add(row.get("id"))
        gated, fallback_lanes = {}, []
        for lane, items in evidence.items():
            entries = (pool_result.get("pool") or {}).get(lane) or []
            if not items or not entries:
                gated[lane] = items
                if items:
                    fallback_lanes.append(lane)
                continue
            by_id = {item.get("id"): item for item in items}
            pool_ids = [entry.get("id") for entry in entries]
            ordered = [by_id[pid] for pid in pool_ids if pid in by_id]
            rest = [
                item
                for item in items
                if item.get("id") not in pool_ids
                and item.get("id") not in rejected_ids.get(lane, set())
            ]
            if ordered or rest:
                gated[lane] = ordered + rest
            else:
                gated[lane] = items
                fallback_lanes.append(lane)
        summary = {
            "feature": "F027",
            "available": True,
            "consumed": True,
            "platform": platform,
            "limit_per_lane": pool_result.get("limit_per_lane", 10),
            "pool_sizes": pool_result.get("pool_sizes") or {},
            "joint_selection": [
                {
                    "lane": entry.get("lane"),
                    "id": entry.get("id"),
                    "lane_rank": entry.get("lane_rank"),
                    "rank_score": entry.get("rank_score"),
                    "joint_adjusted_score": entry.get("joint_adjusted_score"),
                    "origin": entry.get("origin"),
                }
                for entry in pool_result.get("joint_selection") or []
            ],
            "blocked_lanes": pool_result.get("blocked_lanes") or [],
            "rejected_count": len(pool_result.get("rejected") or []),
            "fallback_lanes": fallback_lanes,
        }
        return gated, summary

    @staticmethod
    def _apply_joint_selection(pools, candidate_pool_summary):
        """Boost candidates citing the F027 joint-selected evidence."""
        joint = {
            entry.get("lane"): entry.get("id")
            for entry in (candidate_pool_summary or {}).get("joint_selection") or []
        }
        if not joint:
            return
        for lane, pool in pools.items():
            joint_id = joint.get(lane)
            if not joint_id:
                continue
            for candidate in pool:
                cited = {
                    citation.get("source_id")
                    for citation in candidate.get("evidence") or []
                    if isinstance(citation, dict)
                }
                if joint_id in cited:
                    candidate["selection_score"] = candidate.get("selection_score", 0) + 5
                    candidate["candidate_pool_joint_selected"] = True
                    candidate["ranking_basis"] = (
                        str(candidate.get("ranking_basis") or "") + "+f027_joint_selection"
                    )

    async def daily(self, platform=None):
        # Soft 60 s budget for LLM work (see the generate rounds below):
        # a sequential Daily 3 took 80-110 s even on first-try success.
        started = monotonic()
        profile = await self.db.scalar(
            select(CreatorProfile).where(CreatorProfile.user_id == self.user_id)
        )
        zone = ZoneInfo(profile.timezone if profile else "Europe/London")
        day = now().astimezone(zone).date()
        # A delivery job queued before local midnight but executed after it
        # used to return an empty "delivery_expired" pack and burn the day.
        # Generate for the current local day instead.
        platform = self._resolve_daily_platform(platform)
        if profile and (
            profile.data.get("paused")
            or (profile.data.get("holiday_until") and str(day) <= profile.data["holiday_until"])
        ):
            return {"status": "paused", "cards": [], "platform": platform}
        try:
            account = await PlannerService(self.db, self.user_id).account()
        except AppError:
            if platform == "instagram":
                raise
            account = None  # non-Instagram Daily3 needs no Instagram account
        account_key = (
            account.id
            if account and platform == "instagram"
            else f"{account.id}:{platform}"
            if account
            else f"{platform}:{self.user_id}"
        )
        provider_user_id = account.ig_user_id if account else f"{platform}:default"
        if platform != "instagram":
            from app.services.completion_platforms import get_daily3_package

            prior_package = await get_daily3_package(self.db, self.user_id, platform, str(day))
            if prior_package and (prior_package.get("package") or {}).get("cards"):
                return prior_package["package"]
        prior = (
            await self.db.scalar(
                select(DailySet).where(
                    DailySet.user_id == self.user_id,
                    DailySet.account_id == account.id,
                    DailySet.provider_user_id == account.ig_user_id,
                    DailySet.day == day,
                )
            )
            if platform == "instagram" and account
            else None
        )
        prior_id = prior.id if prior else None
        brief_id = prior.brief_id if prior else None
        if prior:
            if prior.data.get("provider_user_id") != account.ig_user_id:
                raise AppError(
                    "ACCOUNT_CONTEXT_CHANGED",
                    "Today's historical set belongs to the previously connected account; use standalone creation or the next local delivery day",
                    409,
                )
            existing_cards = list((prior.data or {}).get("cards") or [])
            by_lane = {}
            for card in existing_cards:
                lane = card.get("lane") if isinstance(card, dict) else None
                if lane in {"own", "leader", "trend"} and lane not in by_lane:
                    by_lane[lane] = card
            existing_cards = [by_lane[lane] for lane in ("own", "leader", "trend") if lane in by_lane]
            have = set(by_lane)
            missing = [lane for lane in ("own", "leader", "trend") if lane not in have]
            if _daily3_complete(existing_cards):
                return prior.data
            # Top up missing lanes onto today's pack instead of replacing it.
            generator = GenerationService(self.db, self.user_id, self.run.id, platform=platform)
            brief = await self.db.get(IntelligenceBrief, prior.brief_id)
            if brief is None:
                raise AppError("BRIEF_EXPIRED", "Today's brief is missing; wait for the next day", 409)
            brief_id = brief.id
            evidence = _plain_json((brief.data or {}).get("evidence") or {})
            objective = (brief.data or {}).get("objective") or "both"
            # F091: refilling a lane creates a new brief version; the
            # frozen brief row is never mutated in place.
            updates = {}
            for lane in missing:
                if not evidence.get(lane):
                    fresh = await generator.evidence(lane, platform=platform)
                    if fresh:
                        updates[lane] = fresh
            if updates:
                from app.services import completion_engine as _ce

                brief = await _ce.create_brief_version(
                    self.db, self.user_id, brief.id, updates, commit=False
                )
                prior.brief_id = brief.id
                brief_id = brief.id
                evidence = _plain_json((brief.data or {}).get("evidence") or {})
                await self.db.commit()
            await self._report(25, "evidence_ready")
            blocked = list((prior.data or {}).get("blocked_lanes") or [])
            blocked = [b for b in blocked if isinstance(b, dict) and b.get("lane") not in missing]
            cards = list(existing_cards)
            exclude = [c.get("content") for c in cards if isinstance(c.get("content"), dict)]
            weekly_execution = _plain_json((brief.data or {}).get("weekly_strategy"))
            # The persisted brief is recursively frozen.  Candidate prompt
            # preparation must receive a detached mutable snapshot, just like
            # the normal three-lane path below; otherwise deepcopy() can hit
            # FrozenBriefDict and raise BRIEF_IMMUTABLE with brief_id=null.
            brief_ref = SimpleNamespace(id=brief.id, data=_plain_json(brief.data))
            # Missing lanes used to refill one after another. After a
            # premature empty DailySet, that sequential top-up made the
            # real Daily 3 wait on every lane in turn (live Dec 21 2026:
            # 128 s). Candidate and idea calls now run together, then
            # cards are saved in lane order, matching the fresh path.
            from app.db.session import Session

            shared_learning = (
                await generator.learning_context() if platform == "instagram" else None
            )
            refill_lanes = []
            for lane in missing:
                lane_evidence = evidence.get(lane) or []
                if not lane_evidence:
                    blocked.append(
                        {
                            "lane": lane,
                            "reason": generator.blocked_evidence_reasons.get(
                                lane, "source_unavailable"
                            ),
                        }
                    )
                    continue
                refill_lanes.append(lane)

            async def _topup_candidates(lane):
                async with Session() as lane_db:
                    gen = GenerationService(
                        lane_db, self.user_id, self.run.id, platform=platform
                    )
                    if shared_learning is not None:
                        gen._learning_state = shared_learning
                    pool, rejected = await gen.candidates(
                        lane,
                        objective,
                        evidence[lane],
                        list(exclude),
                        brief_ref,
                        cache=False,
                        platform=platform,
                    )
                    return lane, pool, rejected

            candidate_results = await asyncio.gather(
                *[_topup_candidates(lane) for lane in refill_lanes],
                return_exceptions=True,
            )
            selected = []
            for lane, lane_result in zip(refill_lanes, candidate_results):
                if isinstance(lane_result, asyncio.CancelledError):
                    raise lane_result
                if isinstance(lane_result, BaseException):
                    structlog.get_logger().warning(
                        "daily_candidate_lane_failed",
                        run_id=self.run.id,
                        user_id=self.user_id,
                        lane=lane,
                        error_type=type(lane_result).__name__,
                        error=str(lane_result)[:240],
                    )
                    blocked.append({"lane": lane, "reason": "candidate_generation_failed"})
                    continue
                _, pool, rejected = lane_result
                try:
                    await generator.cache_candidates(lane, pool, rejected, brief)
                except Exception as cache_exc:
                    structlog.get_logger().warning(
                        "daily_candidate_cache_failed",
                        run_id=self.run.id,
                        user_id=self.user_id,
                        lane=lane,
                        error_type=type(cache_exc).__name__,
                        error=str(cache_exc)[:240],
                    )
                if not pool:
                    blocked.append({"lane": lane, "reason": "freshness_or_format_exhausted"})
                    continue
                selected.append(max(pool, key=lambda row: row.get("selection_score", 0)))

            sanitize = (
                " Do not invent brand, product, dish, venue, or person names. "
                "Stay generic unless the evidence already names the subject."
            )
            soft_codes = {
                "PROTECTED_SUBJECT_REVIEW_REQUIRED",
                "SUBJECT_CONFIRMATION_REQUIRED",
                "RISK_POLICY_CONFLICT",
                "PERSISTENT_CONSTRAINT_CONFLICT",
                "CONCEPT_CHANGED",
                "SOURCE_MISMATCH",
                "LLM_UNAVAILABLE",
                "DUPLICATE_CONTENT",
                "DUPLICATE_HOOKS",
                "SOURCE_UNAVAILABLE",
            }

            async def _topup_generate(candidate, concept, instruction):
                async with Session() as lane_db:
                    gen = GenerationService(
                        lane_db, self.user_id, self.run.id, platform=platform
                    )
                    if shared_learning is not None:
                        gen._learning_state = shared_learning
                    return await gen.generate(
                        candidate["lane"],
                        candidate["format"],
                        objective=objective,
                        exclude=list(exclude),
                        frozen_evidence=evidence[candidate["lane"]],
                        concept=concept,
                        instruction=instruction,
                        platform=platform,
                    )

            lane_data = {}
            remaining = list(selected)
            for round_index, extra in enumerate(("", sanitize)):
                if not remaining:
                    break
                outcomes = await asyncio.gather(
                    *[
                        _topup_generate(
                            candidate,
                            concept=candidate if round_index == 0 else None,
                            instruction=extra.strip(),
                        )
                        for candidate in remaining
                    ],
                    return_exceptions=True,
                )
                next_remaining = []
                for candidate, outcome in zip(remaining, outcomes):
                    lane = candidate["lane"]
                    if isinstance(outcome, asyncio.CancelledError):
                        raise outcome
                    if isinstance(outcome, AppError):
                        if outcome.code in soft_codes and round_index == 0:
                            next_remaining.append(candidate)
                        elif outcome.code in soft_codes:
                            continue
                        else:
                            structlog.get_logger().warning(
                                "daily_lane_generate_failed",
                                run_id=self.run.id,
                                user_id=self.user_id,
                                lane=lane,
                                error_code=outcome.code,
                                error=str(outcome)[:240],
                            )
                            continue
                    elif isinstance(outcome, BaseException):
                        structlog.get_logger().warning(
                            "daily_lane_generate_failed",
                            run_id=self.run.id,
                            user_id=self.user_id,
                            lane=lane,
                            error_type=type(outcome).__name__,
                            error=str(outcome)[:240],
                        )
                        continue
                    else:
                        lane_data[lane] = outcome
                remaining = next_remaining
            for candidate in selected:
                lane = candidate["lane"]
                data = lane_data.get(lane)
                if data is None:
                    data = generator._fallback_idea(
                        lane,
                        candidate.get("format") or "reel",
                        objective,
                        evidence[lane],
                        candidate,
                    )
                data["content"] = ensure_fresh_content(
                    data.get("content") or {},
                    exclude,
                    salt=f"{lane}-{day}-topup",
                )
                data["category"] = candidate.get("category", lane)
                try:
                    idea = await generator.save(
                        data,
                        metadata={
                            "brief_id": brief.id,
                            "daily_date": str(day),
                            "candidate_index": candidate.get("index"),
                            "format_decision": candidate.get("format_decision"),
                            "weekly_strategy": weekly_execution,
                            "top_up": True,
                        },
                    )
                    await self.db.commit()
                except Exception as save_exc:
                    if isinstance(save_exc, asyncio.CancelledError):
                        raise
                    prior, brief = await _restore_daily_rows(self.db, prior_id, brief_id)
                    structlog.get_logger().warning(
                        "daily_lane_save_failed",
                        run_id=self.run.id,
                        user_id=self.user_id,
                        lane=lane,
                        error_type=type(save_exc).__name__,
                        error=str(save_exc)[:240],
                    )
                    continue
                exclude.append(data["content"])
                cards.append(
                    {
                        "idea_id": idea.id,
                        **data,
                        "format_decision": candidate.get("format_decision"),
                    }
                )
                await self._report(50 + round(25 * len(cards) / 3), "card_saved")
            have = {c.get("lane") for c in cards if isinstance(c, dict)}
            for lane in ("own", "leader", "trend"):
                if lane in have:
                    continue
                lane_evidence = evidence.get(lane) or await generator.evidence(
                    lane, platform=platform
                )
                lane_evidence = [
                    item for item in (lane_evidence or []) if isinstance(item, dict)
                ]
                if not lane_evidence:
                    if not any(b.get("lane") == lane for b in blocked if isinstance(b, dict)):
                        blocked.append(
                            {
                                "lane": lane,
                                "reason": generator.blocked_evidence_reasons.get(
                                    lane, "source_unavailable"
                                ),
                            }
                        )
                    continue
                fmt = (
                    lane_evidence[0].get("format")
                    if lane_evidence[0].get("format") in {"reel", "carousel", "static"}
                    else "reel"
                )
                data = generator._fallback_idea(lane, fmt, objective, lane_evidence)
                data["content"] = ensure_fresh_content(
                    data.get("content") or {},
                    exclude,
                    salt=f"{lane}-{day}-fill",
                )
                data["category"] = lane
                try:
                    idea = await generator.save(
                        data,
                        metadata={
                            "brief_id": brief.id,
                            "daily_date": str(day),
                            "forced_lane_fill": True,
                            "top_up": True,
                            "weekly_strategy": weekly_execution,
                        },
                    )
                    await self.db.commit()
                except Exception as save_exc:
                    if isinstance(save_exc, asyncio.CancelledError):
                        raise
                    prior, brief = await _restore_daily_rows(self.db, prior_id, brief_id)
                    structlog.get_logger().warning(
                        "daily_lane_save_failed",
                        run_id=self.run.id,
                        user_id=self.user_id,
                        lane=lane,
                        error_type=type(save_exc).__name__,
                        error=str(save_exc)[:240],
                    )
                    continue
                exclude.append(data["content"])
                cards.append(data | {"idea_id": idea.id})
                have.add(lane)
                blocked = [b for b in blocked if b.get("lane") != lane]
            from app.services import completion_engine as _ce

            await _ce.attach_predicted_ranges(self.db, self.user_id, cards, platform=platform)
            complete = _daily3_complete(cards)
            result = {
                **(prior.data or {}),
                "cards": cards,
                "blocked_lanes": [
                    b
                    for b in blocked
                    if isinstance(b, dict) and b.get("lane") not in have
                ],
                "complete": complete,
                "status": "ready" if complete else "partial",
                "platform": platform,
                "brief_id": brief.id,
                "brief_version": (brief.data or {}).get("brief_version", 1),
            }
            prior.data = result
            await self.db.commit()
            return result

        if platform == "instagram":
            from app.models.engine import Capability

            media_proof = await self.db.scalar(
                select(Capability).where(
                    Capability.user_id == self.user_id,
                    Capability.name == "media",
                    Capability.status == "proven",
                )
            )
            if media_proof:
                from app.services.discovery import DiscoveryService

                await DiscoveryService(self.db, self.user_id).discover(redis=self.redis)
        generator = GenerationService(self.db, self.user_id, self.run.id, platform=platform)
        # Instagram checkpoint key is unchanged (back-compat); other
        # platforms get their own frozen-brief checkpoint.
        checkpoint_key = (
            f"daily-brief:{account.id}:{account.ig_user_id}:{day}"
            if platform == "instagram" and account
            else f"daily-brief:{platform}:{account_key}:{day}"
        )
        checkpoint = await self.db.scalar(
            select(EngineEvent).where(
                EngineEvent.user_id == self.user_id, EngineEvent.event_key == checkpoint_key
            )
        )
        brief = None
        if checkpoint:
            brief = await self.db.get(IntelligenceBrief, checkpoint.data["brief_id"])
            from app.services.engine_policy import aware

            if brief is None or aware(brief.expires_at) <= now():
                # Expired/missing frozen brief must not dead-end the day:
                # fall through and freeze a fresh brief for today.
                brief = None
            elif (brief.data or {}).get("platform", "instagram") != platform:
                brief = None  # never reuse another platform's frozen brief
        candidate_pool_summary = None
        if brief is not None:
            evidence = _plain_json(brief.data.get("evidence") or {})
            objective = brief.data.get("objective") or "both"
            candidate_pool_summary = _plain_json((brief.data or {}).get("candidate_pool"))
            # F091: if a lane was empty when the brief froze (e.g. trends
            # arrived later), refill creates a NEW brief version; the
            # frozen brief is never mutated in place.
            updates = {}
            for lane in ("own", "leader", "trend"):
                if not evidence.get(lane):
                    fresh = await generator.evidence(lane, platform=platform)
                    if fresh:
                        updates[lane] = fresh
            if updates:
                evidence = {**evidence, **updates}
                evidence, candidate_pool_summary = await self._candidate_pool_gate(
                    evidence, platform, generator.llm
                )
                from app.services import completion_engine as _ce

                brief = await _ce.create_brief_version(
                    self.db,
                    self.user_id,
                    brief.id,
                    {lane: evidence[lane] for lane in updates},
                    commit=False,
                    data_updates={"candidate_pool": candidate_pool_summary},
                )
                checkpoint.subject_id = brief.id
                checkpoint.data = {"brief_id": brief.id}
                brief_id = brief.id
                await self.db.commit()
                evidence = _plain_json(brief.data.get("evidence") or {})
        else:
            evidence = {
                lane: await generator.evidence(lane, platform=platform)
                for lane in ("own", "leader", "trend")
            }
            # F027: top-10 freshness-gated pool + joint selection consumed
            # before the brief freezes, with labelled fallback per lane.
            evidence, candidate_pool_summary = await self._candidate_pool_gate(
                evidence, platform, generator.llm
            )
            objective = (profile.data.get("strategy") if profile else "both") or "both"
            if objective == "balanced":
                objective = "both"
            weekly = None
            if platform == "instagram":
                from app.services.weekly import strategy_for_day

                weekly = await strategy_for_day(self.db, self.user_id, day)
                if weekly:
                    objective = weekly["day"]["objective"]
            brief_data = {
                "learning_context": (
                    await generator.learning_prompt_context()
                    if platform == "instagram"
                    else {
                        "mode": "platform_scoped",
                        "platform": platform,
                        "status": "unavailable_no_platform_learning",
                        "cross_platform_data_used": False,
                    }
                ),
                "policy_versions": self.run.context.get("foundation_snapshot", {}),
                "platform": platform,
                "account_id": account.id if account else None,
                "account_key": account_key,
                "day": str(day),
                "timezone": str(zone),
                "objective": objective,
                "weekly_strategy": weekly,
                "evidence": evidence,
                "candidate_pool": candidate_pool_summary,
                "brief_version": 1,
                "immutable": True,
                "profile": (
                    await effective_profile(self.db, self.user_id)
                    if platform == "instagram"
                    else await generator._platform_profile(platform)
                ),
                "policy": "creator-2026-11-03.1",
            }
            if account is not None:
                brief = IntelligenceBrief(
                    user_id=self.user_id,
                    account_id=account.id,
                    data=brief_data,
                    fingerprint=fingerprint(brief_data),
                    expires_at=now().astimezone(zone).replace(
                        hour=0, minute=0, second=0, microsecond=0
                    )
                    + timedelta(days=1),
                )
                self.db.add(brief)
                await self.db.flush()
                if checkpoint is not None:
                    checkpoint.subject_id = brief.id
                    checkpoint.data = {"brief_id": brief.id}
                else:
                    self.db.add(
                        EngineEvent(
                            user_id=self.user_id,
                            event_key=checkpoint_key,
                            kind="brief_frozen",
                            subject_id=brief.id,
                            data={"brief_id": brief.id},
                        )
                    )
                await self.db.commit()
                brief_id = brief.id
            else:
                # No Instagram account to FK the brief to: in-memory frozen
                # brief for this run; package persists per-platform below.
                from uuid import uuid4

                brief = SimpleNamespace(
                    id=str(uuid4()),
                    data=brief_data,
                    fingerprint=fingerprint(brief_data),
                    expires_at=now() + timedelta(days=1),
                )
        await self._report(25, "evidence_ready")
        weekly_execution = _plain_json(brief.data.get("weekly_strategy"))
        effort_guidance = weekly_execution["day"] if weekly_execution else None
        if effort_guidance and effort_guidance["action"] == "rest":
            # A deliberate manual request can prepare bank content on a rest day.
            # Never ask the writer to fit a production package into zero minutes.
            effort_guidance = None
        recent = await generator.recent()
        exclude = [r["data"] for r in recent]
        cards, blocked = [], []
        pools = {}
        # Lanes run in parallel: 3 sequential candidates calls (~11 s each)
        # were a third of the 80-110 s Daily 3 floor. Each lane gets its own
        # DB session — one AsyncSession must never be shared across
        # concurrent tasks — and the same pre-loaded learning state, so the
        # lanes do not each re-run (and re-persist) learning_state. The
        # brief is passed as a plain namespace: the lanes only read its id
        # and data, and must not touch the main session's ORM object.
        from app.db.session import Session

        # Do not leak recursively frozen ORM JSON into concurrent lane
        # helpers.  The brief remains immutable; workers operate on a mutable
        # detached snapshot only.
        brief_ref = SimpleNamespace(id=brief.id, data=_plain_json(brief.data))
        shared_learning = (
            await generator.learning_context() if platform == "instagram" else None
        )

        async def _lane_candidates(lane):
            async with Session() as lane_db:
                gen = GenerationService(lane_db, self.user_id, self.run.id, platform=platform)
                if shared_learning is not None:
                    gen._learning_state = shared_learning
                # cache=False: the pool is cached on the main session below,
                # after the gather — concurrent lane sessions must not each
                # write the cache row (see cache_candidates).
                pool, rejected = await gen.candidates(
                    lane,
                    objective,
                    evidence[lane],
                    list(exclude),
                    brief_ref,
                    cache=False,
                    platform=platform,
                )
                return lane, pool, rejected

        for lane in ("own", "leader", "trend"):
            if not evidence.get(lane):
                blocked.append(
                    {
                        "lane": lane,
                        "reason": generator.blocked_evidence_reasons.get(
                            lane, "source_unavailable"
                        ),
                    }
                )
        candidate_lanes = [
            lane for lane in ("own", "leader", "trend") if evidence.get(lane)
        ]
        candidate_results = await asyncio.gather(
            *[_lane_candidates(lane) for lane in candidate_lanes],
            return_exceptions=True,
        )
        for lane, lane_result in zip(candidate_lanes, candidate_results):
            if isinstance(lane_result, asyncio.CancelledError):
                raise lane_result
            if isinstance(lane_result, BaseException):
                # Candidate lanes are independent. A malformed provider
                # response or a transient lane-specific exception must not
                # discard the other lanes or force a whole-step retry.
                structlog.get_logger().warning(
                    "daily_candidate_lane_failed",
                    run_id=self.run.id,
                    user_id=self.user_id,
                    lane=lane,
                    error_type=type(lane_result).__name__,
                    error=str(lane_result)[:240],
                )
                blocked.append({"lane": lane, "reason": "candidate_generation_failed"})
                continue
            _, pool, rejected = lane_result
            try:
                await generator.cache_candidates(lane, pool, rejected, brief)
            except Exception as cache_exc:
                structlog.get_logger().warning(
                    "daily_candidate_cache_failed",
                    run_id=self.run.id,
                    user_id=self.user_id,
                    lane=lane,
                    error_type=type(cache_exc).__name__,
                    error=str(cache_exc)[:240],
                )
            if pool:
                pools[lane] = pool
            else:
                blocked.append({"lane": lane, "reason": "freshness_or_format_exhausted"})
        # F027 joint selection consumed in candidate ranking.
        self._apply_joint_selection(pools, candidate_pool_summary)
        from itertools import product

        from app.services.engine_policy import freshness

        # When all three lanes have pools, prefer a diverse joint selection.
        # Otherwise pick the best candidate per ready lane so Daily 3 can still
        # return three cards as soon as starter evidence exists.
        selected = []
        if len(pools) == 3:
            eligible_sets = []
            for combination in product(*pools.values()):
                if len({c["category"] for c in combination}) == 1:
                    continue
                if any(
                    not freshness(
                        c,
                        [
                            {"id": str(j), "data": other}
                            for j, other in enumerate(combination[:i])
                        ],
                    )["eligible"]
                    for i, c in enumerate(combination)
                ):
                    continue
                eligible_sets.append(combination)
            if not eligible_sets:
                # Fall back to best-per-lane rather than failing the whole pack.
                selected = [
                    max(pool, key=lambda row: row.get("selection_score", 0))
                    for pool in pools.values()
                ]
            else:
                selected = list(
                    max(eligible_sets, key=lambda combo: sum(c["selection_score"] for c in combo))
                )
        elif pools:
            selected = [
                max(pool, key=lambda row: row.get("selection_score", 0))
                for pool in pools.values()
            ]
        await self._report(50, "candidates_ready")
        soft_codes = {
            "PROTECTED_SUBJECT_REVIEW_REQUIRED",
            "SUBJECT_CONFIRMATION_REQUIRED",
            "RISK_POLICY_CONFLICT",
            "PERSISTENT_CONSTRAINT_CONFLICT",
            "CONCEPT_CHANGED",
            "SOURCE_MISMATCH",
            "LLM_UNAVAILABLE",
            # Unchanged evidence on day 2 can legitimately produce a
            # too-similar card; that must degrade one lane (fallback /
            # previous-package reuse), never fail the whole Daily 3 job.
            "DUPLICATE_CONTENT",
            "DUPLICATE_HOOKS",
            "SOURCE_UNAVAILABLE",
        }
        sanitize = (
            " Do not invent brand, product, dish, venue, or person names. "
            "Stay generic unless the evidence already names the subject."
        )
        # Reuse of an already-saved idea for this brief is checked
        # sequentially on the main session; only the LLM generate calls
        # run in parallel, one DB session per lane (see _lane_candidates).
        existing_by_lane = {}
        pending = []
        for candidate in selected:
            lane = candidate["lane"]
            existing = await self.db.scalar(
                select(IdeaState).where(
                    IdeaState.user_id == self.user_id,
                    IdeaState.source == lane,
                    IdeaState.metadata_json["brief_id"].as_string() == brief.id,
                )
            )
            if existing:
                from app.models.entities import ContentIdea

                idea = await self.db.get(ContentIdea, existing.idea_id)
                existing_by_lane[lane] = {
                    "idea_id": idea.id,
                    "lane": lane,
                    "platform": platform,
                    "format": existing.format,
                    "objective": existing.objective,
                    "content": idea.data,
                    **existing.metadata_json,
                }
                continue
            pending.append(candidate)

        async def _generate_lane(candidate, concept, instruction):
            async with Session() as lane_db:
                gen = GenerationService(lane_db, self.user_id, self.run.id, platform=platform)
                if shared_learning is not None:
                    gen._learning_state = shared_learning
                return await gen.generate(
                    candidate["lane"],
                    candidate["format"],
                    objective=objective,
                    exclude=list(exclude),
                    frozen_evidence=evidence[candidate["lane"]],
                    concept=concept,
                    instruction=instruction,
                    platform=platform,
                )

        # Two attempt rounds, as before: round 0 with the selected concept,
        # round 1 (sanitize, no concept) only for lanes whose round 0 raised
        # a soft-code AppError. Rounds are gathered per round, not per lane,
        # so a lane that succeeds in round 0 is never re-run. LLM_INVALID_OUTPUT
        # is not retried here: GenerationService.generate() already falls back
        # to the deterministic idea inside, so it never escapes to this loop.
        lane_data = {}
        lane_code = {}
        remaining = list(pending)
        for round_index, extra in enumerate(("", sanitize)):
            if not remaining:
                break
            if monotonic() - started > 60:
                # Soft 60 s budget: stop spending LLM time and use the
                # deterministic fallback for the remaining lanes, as the
                # last-resort loop already does on AppError.
                for candidate in remaining:
                    lane_data[candidate["lane"]] = generator._fallback_idea(
                        candidate["lane"],
                        candidate["format"],
                        objective,
                        evidence[candidate["lane"]],
                    )
                remaining = []
                break
            base_instruction = (
                f"Weekly execution guidance: {effort_guidance}. Adapt production effort within the time budget; do not treat format tests as fixed quotas."
                if effort_guidance
                else ""
            )
            outcomes = await asyncio.gather(
                *[
                    _generate_lane(
                        candidate,
                        concept=candidate if round_index == 0 else None,
                        instruction=f"{base_instruction}{extra}".strip(),
                    )
                    for candidate in remaining
                ],
                return_exceptions=True,
            )
            next_remaining = []
            for candidate, outcome in zip(remaining, outcomes):
                lane = candidate["lane"]
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                if isinstance(outcome, AppError):
                    lane_code[lane] = outcome.code.lower()
                    if outcome.code in soft_codes and round_index == 0:
                        next_remaining.append(candidate)
                    elif outcome.code in soft_codes:
                        continue  # data stays None -> fallback below
                    else:
                        structlog.get_logger().warning(
                            "daily_lane_generate_failed",
                            run_id=self.run.id,
                            user_id=self.user_id,
                            lane=lane,
                            error_code=outcome.code,
                            error=str(outcome)[:240],
                        )
                        continue
                elif isinstance(outcome, BaseException):
                    structlog.get_logger().warning(
                        "daily_lane_generate_failed",
                        run_id=self.run.id,
                        user_id=self.user_id,
                        lane=lane,
                        error_type=type(outcome).__name__,
                        error=str(outcome)[:240],
                    )
                    continue
                else:
                    lane_data[lane] = outcome
            remaining = next_remaining
        # Save sequentially on the main session, in selected order, exactly
        # as the old sequential loop did.
        for candidate in selected:
            lane = candidate["lane"]
            if lane in existing_by_lane:
                cards.append(existing_by_lane[lane])
                continue
            data = lane_data.get(lane)
            if data is None:
                lane_evidence = evidence.get(lane) or []
                if not lane_evidence:
                    blocked.append(
                        {"lane": lane, "reason": lane_code.get(lane, "generation_failed")}
                    )
                    continue
                data = generator._fallback_idea(
                    lane,
                    candidate.get("format") or "reel",
                    objective,
                    lane_evidence,
                    candidate,
                )
            data["category"] = candidate["category"]
            data["content"] = ensure_fresh_content(
                data.get("content") or {},
                exclude,
                salt=f"{lane}-{day}",
            )
            try:
                idea = await generator.save(
                    data,
                    metadata={
                        "brief_id": brief.id,
                        "daily_date": str(day),
                        "candidate_index": candidate.get("index"),
                        "format_decision": candidate.get("format_decision"),
                        "weekly_strategy": weekly_execution,
                    },
                )
                await self.db.commit()
            except Exception as save_exc:
                if isinstance(save_exc, asyncio.CancelledError):
                    raise
                prior, brief = await _restore_daily_rows(self.db, prior_id, brief_id)
                structlog.get_logger().warning(
                    "daily_lane_save_failed",
                    run_id=self.run.id,
                    user_id=self.user_id,
                    lane=lane,
                    error_type=type(save_exc).__name__,
                    error=str(save_exc)[:240],
                )
                continue
            exclude.append(data["content"])
            cards.append(
                {"idea_id": idea.id, **data, "format_decision": candidate.get("format_decision")}
            )
            await self._report(50 + round(25 * len(cards) / 3), "card_saved")
        # Last-resort: never leave Daily 3 short of three cards for the demo path.
        have = {c.get("lane") for c in cards if isinstance(c, dict)}
        for lane in ("own", "leader", "trend"):
            if lane in have:
                continue
            lane_evidence = evidence.get(lane) or await generator.evidence(
                lane, platform=platform
            )
            if not lane_evidence:
                blocked.append(
                    {
                        "lane": lane,
                        "reason": generator.blocked_evidence_reasons.get(
                            lane, "source_unavailable"
                        ),
                    }
                )
                continue
            # Never use the same owned source again just to force the package
            # to three cards.  A previous source-id match is a hard duplicate
            # even when the deterministic fallback title is phrased differently.
            recent_source_ids = set()
            for previous in exclude:
                if not isinstance(previous, dict):
                    continue
                for citation in (previous.get("evidence") or []):
                    if isinstance(citation, dict) and citation.get("source_id"):
                        recent_source_ids.add(str(citation["source_id"]))
                content = previous.get("content")
                if isinstance(content, dict):
                    for citation in (content.get("references") or []):
                        if citation:
                            recent_source_ids.add(str(citation))
            fresh_lane_evidence = [
                item
                for item in lane_evidence
                if str(item.get("id")) not in recent_source_ids
            ]
            if fresh_lane_evidence:
                lane_evidence = fresh_lane_evidence
            # Same-lane evidence may be reused with a distinct angle. F090
            # forbids filling this lane from another lane's sources, not
            # writing a new card from the lane's own remaining evidence.
            fmt = (
                lane_evidence[0].get("format")
                if lane_evidence[0].get("format") in {"reel", "carousel", "static"}
                else "reel"
            )
            if monotonic() - started > 60:
                # Soft 60 s budget: do not spend more LLM time filling a
                # missing lane; use the deterministic fallback directly.
                data = generator._fallback_idea(lane, fmt, objective, lane_evidence)
            else:
                try:
                    data = await generator.generate(
                        lane,
                        fmt,
                        objective=objective,
                        exclude=exclude,
                        frozen_evidence=lane_evidence,
                        instruction="Keep this practical and generic for a first pack.",
                        platform=platform,
                    )
                except Exception as exc:
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    structlog.get_logger().warning(
                        "daily_lane_fallback",
                        run_id=self.run.id,
                        user_id=self.user_id,
                        lane=lane,
                        error_type=type(exc).__name__,
                        error=str(exc)[:240],
                    )
                    data = generator._fallback_idea(lane, fmt, objective, lane_evidence)
            data["content"] = ensure_fresh_content(
                data.get("content") or {},
                exclude,
                salt=f"{lane}-{day}-last",
            )
            data["category"] = lane
            try:
                idea = await generator.save(
                    data,
                    metadata={
                        "brief_id": brief.id,
                        "daily_date": str(day),
                        "forced_lane_fill": True,
                        "weekly_strategy": weekly_execution,
                    },
                )
                await self.db.commit()
            except Exception as save_exc:
                if isinstance(save_exc, asyncio.CancelledError):
                    raise
                prior, brief = await _restore_daily_rows(self.db, prior_id, brief_id)
                structlog.get_logger().warning(
                    "daily_lane_save_failed",
                    run_id=self.run.id,
                    user_id=self.user_id,
                    lane=lane,
                    error_type=type(save_exc).__name__,
                    error=str(save_exc)[:240],
                )
                continue
            exclude.append(data["content"])
            cards.append(data | {"idea_id": idea.id})
            await self._report(50 + round(25 * len(cards) / 3), "card_saved")
            blocked = [b for b in blocked if b.get("lane") != lane]
            have.add(lane)
        result_limitations = [
            "Personal priors require current registry proof; exploration remains separately gated."
        ]
        if any(
            b.get("lane") == "leader" and b.get("reason") == "no_public_reels"
            for b in blocked
        ):
            result_limitations.append(
                "Leader lane blocked: the selected influencer has no public reels, "
                "so no leader card was generated from this influencer."
            )
        # Previous-day package reuse: if a lane still has no card, reuse the
        # latest earlier package's card for that lane, honestly labelled.
        # This is the package-cache guarantee that Daily 3 is never empty
        # after a first successful day, even if evidence/LLM fail today.
        if len(cards) < 3:
            try:
                from app.services import ops_metrics
                from app.services.llm_cache import daily_package_latest_before

                previous = await daily_package_latest_before(
                    self.db, self.user_id, account_key, day
                )
                if previous is not None:
                    have = {c.get("lane") for c in cards if isinstance(c, dict)}
                    recent_source_ids = set()
                    for previous_card in exclude:
                        if not isinstance(previous_card, dict):
                            continue
                        for citation in (previous_card.get("evidence") or []):
                            if isinstance(citation, dict) and citation.get("source_id"):
                                recent_source_ids.add(str(citation["source_id"]))
                        previous_content = previous_card.get("content")
                        if isinstance(previous_content, dict):
                            for citation in previous_content.get("references") or []:
                                if citation:
                                    recent_source_ids.add(str(citation))
                    for card in (previous.package or {}).get("cards") or []:
                        lane = card.get("lane") if isinstance(card, dict) else None
                        card_platform = (
                            card.get("platform")
                            or (previous.package or {}).get("platform")
                            or "instagram"
                        )
                        if (
                            lane in ("own", "leader", "trend")
                            and lane not in have
                            and card_platform == platform
                        ):
                            card_sources = {
                                str(citation.get("source_id"))
                                for citation in (card.get("evidence") or [])
                                if isinstance(citation, dict) and citation.get("source_id")
                            }
                            card_content = card.get("content") or card
                            if card_sources.intersection(recent_source_ids):
                                continue
                            from app.services.engine_policy import freshness

                            if not freshness(
                                card_content,
                                [{"id": str(i), "data": row} for i, row in enumerate(exclude)],
                            )["eligible"]:
                                continue
                            cards.append(
                                {
                                    **card,
                                    "reused_from_day": str(previous.day),
                                    "reuse_reason": "evidence_or_generation_unavailable_today",
                                }
                            )
                            have.add(lane)
                            blocked = [b for b in blocked if b.get("lane") != lane]
                            ops_metrics.inc("daily3_package_hit")
                    if len(cards) < 3:
                        ops_metrics.inc("daily3_package_miss")
                else:
                    ops_metrics.inc("daily3_package_miss")
            except Exception:
                prior, brief = await _restore_daily_rows(self.db, prior_id, brief_id)
        # F026: every card carries a predicted range or the honest
        # unavailable envelope (previous-day reuse keeps its own).
        from app.services import completion_engine as _ce

        await _ce.attach_predicted_ranges(self.db, self.user_id, cards, platform=platform)
        result = {
            "status": "ready" if _daily3_complete(cards) else "partial",
            "day": str(day),
            "timezone": str(zone),
            "platform": platform,
            "provider_user_id": provider_user_id,
            "learning_mode_at_selection": (brief.data.get("learning_context") or {}).get(
                "mode", "peer_led"
            ),
            "cards": cards,
            "blocked_lanes": [
                item
                for item in blocked
                if isinstance(item, dict)
                and item.get("lane") not in {c.get("lane") for c in cards if isinstance(c, dict)}
            ],
            "brief_id": brief.id,
            "brief_version": (brief.data or {}).get("brief_version", 1),
            "candidate_pool": candidate_pool_summary,
            "weekly_guidance": weekly_execution,
            "complete": _daily3_complete(cards),
            "candidate_count": sum(len(pool) for pool in pools.values()),
            "selected_indices": {c["lane"]: c["index"] for c in selected},
            "limitations": result_limitations,
        }
        # Persist partial supply honestly. Same-day reads do not duplicate
        # model spend. DailySet carries platform since migration 0009;
        # non-Instagram sets persist via the per-platform
        # package record + platform-scoped package cache below.
        if platform == "instagram" and account is not None:
            # An empty same-day set forced the later real Daily 3 onto the
            # sequential top-up path. Leave GET as not_generated until at
            # least one truthful lane card exists.
            if cards:
                self.db.add(
                    DailySet(
                        user_id=self.user_id,
                        account_id=account.id,
                        provider_user_id=account.ig_user_id,
                        day=day,
                        platform=platform,
                        brief_id=brief.id,
                        data=result,
                    )
                )
        else:
            try:
                from app.services.completion_platforms import record_daily3_package

                await record_daily3_package(self.db, self.user_id, platform, str(day), result)
            except Exception:
                pass  # package record is resilience, never a failure source
        try:
            from app.models.platform import DailyPackageCache
            from app.services.llm_cache import fingerprint as _fp

            lane_fps = {
                lane: _fp(evidence.get(lane) or []) for lane in ("own", "leader", "trend")
            }
            existing_pkg = await self.db.scalar(
                select(DailyPackageCache).where(
                    DailyPackageCache.user_id == self.user_id,
                    DailyPackageCache.account_key == account_key,
                    DailyPackageCache.day == day,
                )
            )
            if cards:
                if existing_pkg is None:
                    existing_pkg = DailyPackageCache(
                        user_id=self.user_id, account_key=account_key, day=day
                    )
                    self.db.add(existing_pkg)
                existing_pkg.fingerprint = _fp(lane_fps)
                existing_pkg.lane_fingerprints = lane_fps
                existing_pkg.package = result
                existing_pkg.generated_at = now()
                existing_pkg.updated_at = now()
                result["evidence_fingerprint"] = existing_pkg.fingerprint
                result["lane_fingerprints"] = lane_fps
        except Exception:
            pass  # package cache is a resilience layer, never a failure source
        return result
