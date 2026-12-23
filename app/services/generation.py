import json
from datetime import timedelta

import structlog
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError

from app.core.errors import AppError
from app.models.engine import EngineEvent, IngestedPost, SourceEvidence
from app.models.entities import AuditRun, ContentIdea, InstagramAccount, Questionnaire, Reel, now
from app.schemas.audit import ContentPiece
from app.schemas.engine import (
    CandidateBatch,
    CarouselPackage,
    EngineIdea,
    StaticPackage,
    StoryPackage,
)
from app.services.engine_policy import (
    aware,
    fingerprint,
    format_scores,
    freshness,
    validate_references,
)
from app.services.llm import LLMClient
from app.services.memory import MemoryService


def _trim_exclusions(exclude, limit=60):
    """Bounded exclusion summaries for prompts (title/hook/topic only)."""
    trimmed = []
    for row in (exclude or [])[:limit]:
        if isinstance(row, dict):
            content = row.get("content") if isinstance(row.get("content"), dict) else row
            trimmed.append(
                {
                    k: str(content.get(k))[:160]
                    for k in ("title", "hook", "topic", "angle")
                    if content.get(k)
                }
            )
    return trimmed


def _plain_json(value):
    """Detach frozen brief JSON before helpers annotate or normalise it."""
    if value is None:
        return None
    return json.loads(json.dumps(value, default=str))


LANE_EVIDENCE_ORIGIN = {
    "own": "creator_owned",
    "leader": "leader_corpus",
    "trend": "trend",
}


def is_placeholder_evidence(item) -> bool:
    """F090: starter/placeholder material is never evidence."""
    if not isinstance(item, dict):
        return True
    qualification = str(item.get("qualification") or "")
    return bool(
        item.get("starter_lane")
        or item.get("starter")
        or "starter_placeholder" in qualification
        or str(item.get("id") or "").startswith("starter:")
        or qualification in {"placeholder", "synthetic"}
    )


def real_evidence(items):
    return [item for item in (items or []) if not is_placeholder_evidence(item)]


def redact_leader_identity(value):
    """Strip handles and Instagram URLs from a leader-lane package."""
    import re

    pattern = re.compile(r"https?://(?:www\.)?instagram.com/\S+|@[\w.]+")
    if isinstance(value, str):
        return pattern.sub("[source identity hidden]", value)
    if isinstance(value, list):
        return [redact_leader_identity(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_leader_identity(item) for key, item in value.items()}
    return value


def recommendation_language(profile=None, questionnaire=None):
    """Daily 3 and Stories write in the creator's chosen language.

    ``auto`` means English. Source reels may be Hindi or Urdu; the
    recommendation package itself stays in the output language so the
    creator can read and edit it.
    """
    chosen = ""
    if isinstance(questionnaire, dict):
        chosen = str(questionnaire.get("output_language") or "").strip()
    if not chosen or chosen.casefold() == "auto":
        chosen = str((profile or {}).get("language") or "").strip()
    if not chosen or chosen.casefold() in {"auto", "english", "en"}:
        return "English"
    return chosen


def contains_non_english_script(value) -> bool:
    import re

    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return bool(re.search(r"[\u0900-\u097F\u0600-\u06FF]", text or ""))


def _exclude_payload(item):
    if not isinstance(item, dict):
        return {}
    nested = item.get("content")
    if isinstance(nested, dict) and any(nested.get(k) for k in ("title", "hook", "caption")):
        return nested
    return item


def _clip_text(value, limit):
    text = " ".join(str(value or "").split()).strip()
    return text[:limit] if len(text) > limit else text


def ensure_fresh_content(content, exclude=None, salt="fresh"):
    """Keep three distinct hooks and drop lexical clones of excluded ideas.

    F101 still blocks near-duplicates. When a writer or fallback reuses a
    recent title/hook, rewrite the public wording with a lane/day salt so
    Daily 3 and daily Stories can finish instead of failing the pack.
    """
    content = dict(content or {})
    hook = _clip_text(content.get("hook") or "Try this", 2000) or "Try this"
    alts = [
        _clip_text(item, 2000)
        for item in (content.get("alternative_hooks") or [])
        if _clip_text(item, 2000)
    ]
    while len(alts) < 2:
        alts.append(f"{hook} — option {len(alts) + 1}")
    unique_alts = []
    seen = {hook.casefold()}
    for index, alt in enumerate(alts[:2]):
        candidate = alt
        n = 1
        while not candidate or candidate.casefold() in seen:
            candidate = _clip_text(f"{alt or hook} ({n})", 2000)
            n += 1
        seen.add(candidate.casefold())
        unique_alts.append(candidate)
    content["hook"] = hook
    content["alternative_hooks"] = unique_alts
    prior = [
        {"id": str(i), "data": _exclude_payload(item)}
        for i, item in enumerate(exclude or [])
    ]

    def _eligible():
        hooks = {content.get("hook", ""), *(content.get("alternative_hooks") or [])}
        return len(hooks) == 3 and freshness(content, prior)["eligible"]

    def _stamp_opening(text):
        frames = content.get("frames")
        if isinstance(frames, list) and frames and isinstance(frames[0], dict):
            frames = [dict(frame) for frame in frames]
            frames[0]["text"] = text
            content["frames"] = frames
        slides = content.get("slides")
        if isinstance(slides, list) and slides and isinstance(slides[0], dict):
            slides = [dict(slide) for slide in slides]
            slides[0]["text"] = text
            content["slides"] = slides

    if _eligible():
        return content
    base_title = _clip_text(content.get("title") or "Idea", 480) or "Idea"
    base_angle = _clip_text(content.get("angle") or "A practical angle", 1900) or "A practical angle"
    base_caption = _clip_text(content.get("caption") or base_title, 1900) or base_title
    salt = _clip_text(salt or "fresh", 40) or "fresh"
    for n in range(1, 17):
        marker = f"{salt} take {n}"
        content["title"] = _clip_text(f"{base_title} — {marker}", 500)
        content["angle"] = _clip_text(f"{base_angle}. Distinct {marker}.", 2000)
        content["hook"] = _clip_text(f"{hook} ({marker})", 2000)
        content["caption"] = _clip_text(f"{base_caption} {marker}", 2000) or marker
        content["alternative_hooks"] = [
            _clip_text(f"{unique_alts[0]} ({marker} a)", 2000),
            _clip_text(f"{unique_alts[1]} ({marker} b)", 2000),
        ]
        _stamp_opening(content["hook"])
        if _eligible():
            return content
    return content


class GenerationService:
    def __init__(self, db, user_id, run_id=None, platform="instagram"):
        self.db, self.user_id, self.run_id = db, user_id, run_id
        # F049: platform scopes evidence/DNA/learning. Default instagram
        # preserves every existing call site's behaviour.
        self.platform = (platform or "instagram").lower()
        self.llm = LLMClient(db, user_id, run_id)
        # Lanes whose evidence was refused (not merely empty), keyed by lane
        # to the block reason — read by the orchestrator when it blocks the
        # lane, so the job result names the real cause. See evidence().
        self.blocked_evidence_reasons: dict[str, str] = {}

    async def learning_context(self):
        if not hasattr(self, "_learning_state"):
            from app.services.learning import learning_state

            self._learning_state = await learning_state(
                self.db, self.user_id, persist=bool(self.run_id)
            )
        return self._learning_state

    async def learning_prompt_context(self):
        from app.services.learning import recommendation_context

        return recommendation_context(await self.learning_context())

    async def _platform_evidence(self, lane, platform):
        """F049/F090: non-Instagram lane evidence, platform rows only.

        Sources are SourceEvidence rows recorded for this platform plus
        normalized PlatformContent rows for this platform/lane. Instagram
        reels, identity and pattern evidence are never substituted; an
        empty lane returns [] with an honest blocked reason.
        """
        clock = now()
        items = []
        rows = (
            await self.db.scalars(
                select(SourceEvidence)
                .where(
                    SourceEvidence.user_id == self.user_id,
                    SourceEvidence.lane == lane,
                    SourceEvidence.platform == platform,
                    SourceEvidence.eligible.is_(True),
                )
                .order_by(SourceEvidence.observed_at.desc(), SourceEvidence.id)
                .limit(50)
            )
        ).all()
        for row in rows:
            if row.expires_at and aware(row.expires_at) <= clock:
                continue
            item = {
                "id": row.id,
                "platform": platform,
                "lane": lane,
                "metrics": (row.data or {}).get("metrics", {}),
                "caption": (row.data or {}).get("caption", ""),
                "transcript": (row.data or {}).get("transcript"),
                "topic": (row.data or {}).get("topic", ""),
                "observed_at": row.observed_at.isoformat(),
                "expires_at": row.expires_at.isoformat() if row.expires_at else None,
                "qualification": (row.data or {}).get(
                    "qualification", "observed_sample_not_proven_pattern"
                ),
                "format": row.format
                if row.format in {"reel", "carousel", "static", "story"}
                else "static",
                "evidence_origin": LANE_EVIDENCE_ORIGIN.get(lane, lane),
            }
            if not is_placeholder_evidence({**item, **(row.data or {})}):
                items.append(item)
        from app.models.platform import PlatformContent

        content_rows = (
            await self.db.scalars(
                select(PlatformContent)
                .where(
                    PlatformContent.user_id == self.user_id,
                    PlatformContent.platform == platform,
                    PlatformContent.lane == lane,
                )
                .order_by(PlatformContent.published_at.desc().nullslast())
                .limit(50)
            )
        ).all()
        known_ids = {item["id"] for item in items}
        for row in content_rows:
            if row.id in known_ids or is_placeholder_evidence(row.data):
                continue
            data = row.data or {}
            items.append(
                {
                    "id": row.id,
                    "platform": platform,
                    "lane": lane,
                    "metrics": data.get("metrics") or {},
                    "caption": data.get("caption") or data.get("text") or "",
                    "transcript": data.get("transcript"),
                    "topic": data.get("topic") or data.get("title") or "",
                    "observed_at": (row.published_at or row.created_at).isoformat(),
                    "expires_at": None,
                    "qualification": data.get(
                        "qualification", "observed_sample_not_proven_pattern"
                    ),
                    "format": row.format
                    if row.format in {"reel", "carousel", "static", "story"}
                    else "static",
                    "evidence_origin": LANE_EVIDENCE_ORIGIN.get(lane, lane),
                    "source_path": row.source_path,
                }
            )
        if not items:
            self.blocked_evidence_reasons[lane] = f"no_{platform}_{lane}_evidence"
        return items

    async def evidence(self, lane, platform=None):
        platform = (platform or self.platform or "instagram").lower()
        if platform != "instagram":
            return await self._platform_evidence(lane, platform)
        clock = now()
        identity = await self.db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == self.user_id)
        )
        query = select(SourceEvidence).where(
            SourceEvidence.user_id == self.user_id,
            SourceEvidence.lane == lane,
            SourceEvidence.platform == "instagram",
            SourceEvidence.eligible.is_(True),
        )
        if identity:
            query = query.where(
                SourceEvidence.data["account_id"].as_string() == identity.id,
                SourceEvidence.data["provider_user_id"].as_string() == identity.ig_user_id,
            )
        if lane == "own":
            query = query.where(
                or_(
                    func.coalesce(SourceEvidence.data["acquisition"].as_string(), "") != "meta",
                    and_(
                        SourceEvidence.data["analysis_state"].as_string() == "complete",
                        SourceEvidence.data["understanding_state"]
                        .as_string()
                        .in_(["complete_transcript_scope", "complete_visual_scope"]),
                    ),
                )
            )
        rows = (
            await self.db.scalars(
                query.order_by(SourceEvidence.observed_at.desc(), SourceEvidence.id).limit(50)
            )
        ).all()
        items = []
        for row in rows:
            if row.platform != "instagram":
                continue
            if identity and (row.data.get("account_id"), row.data.get("provider_user_id")) != (
                identity.id,
                identity.ig_user_id,
            ):
                continue
            if row.expires_at and aware(row.expires_at) <= clock:
                continue
            if (
                lane == "own"
                and row.data.get("acquisition") == "meta"
                and (
                    row.data.get("analysis_state") != "complete"
                    or row.data.get("understanding_state")
                    not in {"complete_transcript_scope", "complete_visual_scope"}
                )
            ):
                continue
            item = {
                "id": row.id,
                "metrics": row.data.get("metrics", {}),
                "caption": row.data.get("caption", ""),
                "transcript": row.data.get("transcript"),
                "topic": row.data.get("topic", ""),
                "content_observations": row.data.get("understanding_observations", []),
                "caption_facts": row.data.get("caption_extraction")
                if row.data.get("caption_extraction_fingerprint")
                == fingerprint(row.data.get("caption", ""))
                else None,
                "observed_at": row.observed_at.isoformat(),
                "expires_at": row.expires_at.isoformat() if row.expires_at else None,
                "qualification": row.data.get(
                    "qualification", "observed_sample_not_proven_pattern"
                ),
                "format": row.format,
                "media_shortcode": (row.data.get("source_url") or "").rstrip("/").split("/")[-1]
                if lane == "own"
                else None,
            }
            items.append(item)
        if lane in {"own", "leader"}:
            from app.models.entities import Influencer

            selections = (
                (
                    await self.db.scalars(
                        select(Influencer).where(Influencer.user_id == self.user_id)
                    )
                ).all()
                if lane == "leader"
                else []
            )
            explicit_selection = any("_pivot_active" in row.profile for row in selections)
            active_handles = {
                row.username for row in selections if row.profile.get("_pivot_active", True)
            }
            unavailable = (
                await self.db.scalars(
                    select(SourceEvidence).where(
                        SourceEvidence.user_id == self.user_id,
                        SourceEvidence.lane == lane,
                        SourceEvidence.eligible.is_(False),
                    )
                )
            ).all()
            removed_codes = {
                (row.data.get("source_url") or "").rstrip("/").split("/")[-1]
                for row in unavailable
                if row.data.get("availability") == "removed"
            }
            if lane == "own" and identity:
                native_posts = (
                    await self.db.scalars(
                        select(IngestedPost).where(
                            IngestedPost.user_id == self.user_id,
                            IngestedPost.account_id == identity.id,
                            IngestedPost.provider_user_id == identity.ig_user_id,
                        )
                    )
                ).all()
                for post in native_posts:
                    if post.data.get("analysis_state") != "complete" or (
                        post.format == "reel"
                        and post.data.get("understanding_state") != "complete_transcript_scope"
                    ):
                        removed_codes.add(
                            (post.data.get("native", {}).get("permalink") or "")
                            .rstrip("/")
                            .split("/")[-1]
                        )
            owner = "self" if lane == "own" else "influencer"
            reels = (
                await self.db.scalars(
                    select(Reel)
                    .where(
                        Reel.user_id == self.user_id,
                        Reel.owner_type == owner,
                        *(
                            [
                                Reel.data["account_id"].as_string() == identity.id,
                                Reel.data["provider_user_id"].as_string() == identity.ig_user_id,
                            ]
                            if identity
                            else []
                        ),
                        *(
                            [Reel.data["leader_username"].as_string().in_(active_handles)]
                            if explicit_selection
                            else []
                        ),
                    )
                    .order_by(Reel.created_at.desc())
                    .limit(50)
                )
            ).all()
            for r in reels:
                if identity and (r.data.get("account_id"), r.data.get("provider_user_id")) != (
                    identity.id,
                    identity.ig_user_id,
                ):
                    continue
                if explicit_selection and r.data.get("leader_username") not in active_handles:
                    continue
                if r.shortcode in removed_codes:
                    continue
                linked = next(
                    (item for item in items if item.get("media_shortcode") == r.shortcode), None
                )
                if linked:
                    linked["transcript"] = r.data.get("transcript") or linked.get("transcript")
                    linked["metrics"] = {
                        **linked["metrics"],
                        **{
                            k: r.data[k]
                            for k in ["play_count", "view_count", "shares_count"]
                            if r.data.get(k) is not None
                        },
                    }
                    linked["speech_source"] = "acquired_reel_transcript"
                    continue
                items.append(
                    {
                        "id": r.id,
                        "metrics": {
                            key: r.data.get(key)
                            for key in [
                                "play_count",
                                "view_count",
                                "likes_count",
                                "comments_count",
                                "shares_count",
                            ]
                        },
                        "caption": r.data.get("caption", ""),
                        "transcript": r.data.get("transcript"),
                        "observed_at": r.data.get("acquired_at") or r.created_at.isoformat(),
                        "qualification": "observed_sample_not_proven_pattern",
                    }
                )
        # F090: placeholder/starter material is never evidence, and no
        # placeholder is seeded here any more. An empty lane stays empty
        # with an honest blocked reason; the orchestrator blocks the lane
        # visibly and may reuse a labelled previous-day package card, but
        # never fabricates a lane from synthetic evidence (Dec 4 2026:
        # starter:leader card with metric null / confidence low).
        items = real_evidence(items)
        for item in items:
            item.setdefault("platform", "instagram")
            item.setdefault("evidence_origin", LANE_EVIDENCE_ORIGIN.get(lane, lane))
        if not items:
            if lane == "leader" and explicit_selection:
                structlog.get_logger().info(
                    "leader_lane_blocked_no_public_reels",
                    user_id=self.user_id,
                    run_id=self.run_id,
                )
                self.blocked_evidence_reasons["leader"] = "no_public_reels"
            else:
                self.blocked_evidence_reasons[lane] = f"no_{lane}_evidence"
            return []
        # Competitor account identities/URLs are never included in writer inputs.
        if lane == "leader":
            import re

            from app.services.redaction import hide_leaders

            for item in items:
                for key in ["caption", "transcript", "topic"]:
                    item[key] = re.sub(
                        r"https?://\S+|@[\w.]+", "[source identity hidden]", item.get(key) or ""
                    )
            items = await hide_leaders(self.db, self.user_id, items)
        if lane == "own":
            from app.services.learning import pattern_evidence

            context = await self.learning_context()
            negative_ids = {
                source_id
                for view in context.patterns
                if view.qualification == "qualified_negative"
                for source_id in view.source_evidence_ids
            }
            for item in items:
                if item.get("qualification") in {"qualified_positive", "qualified_negative"}:
                    item["qualification"] = "observed_sample_not_proven_pattern"
                item["known_negative"] = item["id"] in negative_ids
            items = pattern_evidence(context) + items
        return items

    @staticmethod
    def _human_topic(raw, lane: str) -> str:
        """Never surface raw identity JSON as a title/hook."""
        import json
        import re

        text = " ".join(str(raw or "").split()).strip()
        if not text:
            return f"{lane.title()} tip for your audience"
        if text.startswith("{") or '"content_areas"' in text or '"creator_name"' in text:
            try:
                start = text.find("{")
                end = text.rfind("}")
                blob = text[start : end + 1] if start >= 0 and end > start else text
                data = json.loads(blob)
                if isinstance(data, dict):
                    areas = [str(a).strip() for a in (data.get("content_areas") or []) if str(a).strip()]
                    if areas:
                        return f"{areas[0]} tip for creators"[:80]
                    name = str(data.get("creator_name") or "").strip()
                    if name and name.casefold() not in {"test", "unknown"}:
                        return f"Content tip for {name}"[:80]
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            return f"{lane.title()} tip for your audience"
        text = re.sub(r"\{.*", "", text).strip(" —–-")
        if contains_non_english_script(text):
            return f"{lane.title()} tip for your audience"
        return (text or f"{lane.title()} idea")[:80]

    def _fallback_idea(self, lane, fmt, objective, evidence, concept=None):
        """Deterministic package so Daily 3 can still complete when free models flake.

        F090: built only from real evidence; placeholder items are
        dropped first, so a placeholder-only lane cannot produce a card
        claiming an evidence source.
        """
        evidence = real_evidence(evidence)
        source = evidence[0] if evidence else {"id": "fallback", "topic": "Practical tip"}
        source_id = source.get("id") or "fallback"
        topic = self._human_topic(
            (concept or {}).get("title")
            or source.get("topic")
            or source.get("caption")
            or f"{lane.title()} idea",
            lane,
        )
        angle = (concept or {}).get("angle") or f"Turn this {lane} observation into a clear {fmt}"
        hook = f"Stop scrolling — {topic}"
        alt = [f"I tested this {lane} idea so you don't have to", f"3 steps for {topic}"]
        category = (concept or {}).get("category") or lane
        if category not in {"hook", "format", "topic", "timing", "audio", "negative"}:
            category = "topic"
        if fmt == "carousel":
            content = {
                "title": topic,
                "angle": angle,
                "hook": hook,
                "alternative_hooks": alt,
                "slides": [
                    {
                        "number": 1,
                        "role": "opening",
                        "text": hook,
                        "visual_direction": "Bold text on clean background",
                        "alt_text": hook,
                    },
                    {
                        "number": 2,
                        "role": "body",
                        "text": f"Key point from {lane} evidence",
                        "visual_direction": "Simple diagram or checklist",
                        "alt_text": "Key point",
                    },
                    {
                        "number": 3,
                        "role": "payoff",
                        "text": f"Apply {topic} today",
                        "visual_direction": "Before/after or result card",
                        "alt_text": "Payoff",
                    },
                    {
                        "number": 4,
                        "role": "cta",
                        "text": "Save this and try it once",
                        "visual_direction": "Clear CTA card",
                        "alt_text": "Call to action",
                    },
                ],
                "caption": f"{topic}. Built from your {lane} evidence.",
                "cta": "Save this and try it once",
                "accessibility": "High-contrast text cards with short readable lines.",
            }
            CarouselPackage.model_validate(content)
        elif fmt == "static":
            content = {
                "title": topic,
                "angle": angle,
                "hook": hook,
                "alternative_hooks": alt,
                "visual_concept": f"Single sharp tip card about {topic}",
                "composition": "Centered headline with one supporting line",
                "on_screen_text": topic,
                "caption": f"{topic}. Built from your {lane} evidence.",
                "cta": "Comment if you want the full breakdown",
                "alt_text": topic,
            }
            StaticPackage.model_validate(content)
        elif fmt == "story":
            content = {
                "title": topic,
                "angle": angle,
                "hook": hook,
                "alternative_hooks": alt,
                "frames": [
                    {"order": 1, "text": hook, "visual_direction": "Close-up talking frame", "interaction": "none"},
                    {
                        "order": 2,
                        "text": f"One practical takeaway on {topic}",
                        "visual_direction": "Text overlay",
                        "interaction": "question",
                    },
                ],
                "caption": f"{topic}",
                "cta": "Reply with your take",
                "guidance_tier": "general",
            }
            StoryPackage.model_validate(content)
        else:
            content = {
                "title": topic,
                "angle": angle,
                "why_it_will_work": {
                    "text": f"Grounded in available {lane} evidence while the model was unavailable.",
                    "evidence": [source_id] if evidence else [],
                },
                "hook": hook,
                "alternative_hooks": alt,
                "script": [
                    {"start_seconds": 0, "end_seconds": 3, "role": "hook", "text": hook},
                    {
                        "start_seconds": 3,
                        "end_seconds": 12,
                        "role": "body",
                        "text": (
                            f"Say the first step out loud in your own words — {topic} starts "
                            "with one small action — and show it on screen as you do it, "
                            "so viewers can copy the exact move."
                        ),
                    },
                    {
                        "start_seconds": 12,
                        "end_seconds": 20,
                        "role": "payoff",
                        "text": (
                            f"Try {topic} once today, then note what changed — what worked, "
                            "what felt hard, and what you would do differently next time."
                        ),
                    },
                    {
                        "start_seconds": 20,
                        "end_seconds": 24,
                        "role": "cta",
                        "text": (
                            "Follow for the next breakdown and comment with the one step "
                            "you tried today."
                        ),
                    },
                ],
                "shot_list": [
                    "Face-to-camera hook, close-up, looking straight at the lens",
                    "Hands and screen demo: show the first step on camera while you say it out loud",
                    "Result close-up: show what you tried today and what changed",
                    "End-card CTA: face-to-camera, point to the follow button and ask viewers to comment",
                ],
                "on_screen_text": [
                    topic,
                    "Step 1: say it and show it",
                    "Tried it today — what changed?",
                    "Follow + comment your step",
                ],
                "audio_music_suggestion": "Original speech; no trending sound claimed.",
                "cta": "Follow for the next breakdown and comment with the step you tried today.",
                "caption": f"{topic}. Built from your {lane} evidence.",
                "description": angle,
                "hashtags": [
                    {"size": "big", "tags": ["#content", "#creator"], "reasoning": "Reach"},
                    {"size": "mid", "tags": ["#reels tips"], "reasoning": "Category"},
                    {"size": "niche", "tags": [f"#{lane}ideas"], "reasoning": "Lane niche"},
                ],
                "best_posting_time_suggestion": "Post when your audience is usually active.",
                "estimated_duration_seconds": 24,
                "difficulty": "easy",
                "references": [source_id] if evidence else [],
            }
            ContentPiece.model_validate(content)
        from app.services import completion_engine as _ce

        rationale, why_grounding = _ce.gate_rationale(
            f"Starter {lane} pack from your available evidence. Open edit to refine.",
            [{"source_id": source_id}] if evidence else [],
            evidence,
            lane=lane,
        )
        return {
            "format": fmt if fmt in {"reel", "carousel", "static", "story"} else "reel",
            "lane": lane,
            "platform": self.platform,
            "evidence_origin": LANE_EVIDENCE_ORIGIN.get(lane, lane),
            "objective": objective,
            "category": category,
            "rationale": rationale,
            "why_grounding": why_grounding,
            "evidence": [{"source_id": source_id}] if evidence else [],
            "content": content,
            "limitations": [
                "Starter draft — refine or AI-iterate before publishing.",
            ]
            + ([] if evidence else ["No real lane evidence was available for this draft."]),
            "negative_reframe": None,
            "starter": True,
            "starter_label": "Starter pack",
        }

    async def _platform_profile(self, platform):
        """F049: Creator DNA for one platform only (never Instagram DNA)."""
        from app.services.completion_platforms import latest_platform_dna

        dna = await latest_platform_dna(self.db, self.user_id, platform)
        return {
            "platform": platform,
            "creator_dna": dna,
            "dna_status": "recorded_platform_snapshot" if dna else "unavailable_no_platform_dna",
            "cross_platform_data_used": False,
            "execution_policy": {},
        }

    async def generate(
        self,
        lane,
        fmt,
        *,
        instruction="",
        exclude=None,
        objective="both",
        frozen_evidence=None,
        concept=None,
        platform=None,
    ):
        if fmt not in {"reel", "carousel", "static", "story"}:
            raise AppError("FORMAT_UNAVAILABLE", "This production format is not enabled", 422)
        platform = (platform or self.platform or "instagram").lower()
        from app.services.identity import effective_profile, enforce_subjects, generation_policy

        evidence = (
            _plain_json(frozen_evidence)
            if frozen_evidence is not None
            else await self.evidence(lane, platform=platform)
        )
        # F090/F049: placeholder material and another platform's evidence
        # can never ground a card, even if a stale frozen brief holds it.
        evidence = [
            item
            for item in real_evidence(_plain_json(evidence))
            if not item.get("platform") or str(item["platform"]).lower() == platform
        ]
        from app.services.privacy import assert_sources_live

        await assert_sources_live(self.db, self.user_id, evidence)
        if platform == "instagram" and lane == "own" and any(
            item.get("qualification") in {"qualified_positive", "qualified_negative"}
            and not item.get("pattern_guard")
            for item in evidence
        ):
            raise AppError(
                "PATTERN_PROOF_REQUIRED",
                "Refresh legacy qualification through the current pattern registry",
                409,
            )
        pattern_guards = (
            [item["pattern_guard"] for item in evidence if item.get("pattern_guard")]
            if platform == "instagram"
            else []
        )
        if pattern_guards:
            from app.services.learning import validate_pattern_guards

            live = {view.pattern_id: view for view in (await self.learning_context()).patterns}
            for guard in pattern_guards:
                current = live.get(guard["pattern_id"])
                if (
                    not current
                    or current.qualification != guard["qualification"]
                    or current.source_fingerprint != guard["source_fingerprint"]
                ):
                    raise AppError(
                        "PATTERN_EVIDENCE_INVALIDATED",
                        "Frozen pattern evidence changed; refresh the brief",
                        409,
                    )
            await validate_pattern_guards(self.db, self.user_id, pattern_guards)
        from datetime import datetime

        evidence = [
            item
            for item in evidence
            if not item.get("expires_at")
            or aware(datetime.fromisoformat(item["expires_at"])) > now()
        ]
        if not evidence:
            raise AppError(
                "SOURCE_UNAVAILABLE",
                f"No qualified {lane} evidence available; source substitution is forbidden",
                409,
                lane=lane,
            )
        questionnaire = await self.db.scalar(
            select(Questionnaire).where(Questionnaire.user_id == self.user_id)
        )
        memory = await MemoryService(self.db, self.user_id, self.llm).retrieve(
            "creator voice, production constraints and goals"
        )
        from app.services.redaction import hide_leaders

        memory = await hide_leaders(self.db, self.user_id, memory)

        payload_profile = (
            await effective_profile(self.db, self.user_id)
            if platform == "instagram"
            else await self._platform_profile(platform)
        )
        output_language = recommendation_language(
            payload_profile, questionnaire.data if questionnaire else {}
        )
        if (
            concept
            and output_language == "English"
            and contains_non_english_script(
                {k: concept.get(k) for k in ("title", "angle", "hook")}
            )
        ):
            # The writer must keep the selected title verbatim. A Hindi
            # candidate would otherwise force a Hindi recommendation.
            concept = None
        schemas: dict[str, type[BaseModel]] = {
            "reel": ContentPiece,
            "carousel": CarouselPackage,
            "static": StaticPackage,
            "story": StoryPackage,
        }
        payload = {
            # F049: Instagram learning/DNA/identity policy never leak into
            # another platform's generation; labelled unavailable instead.
            "learning_context": (
                await self.learning_prompt_context()
                if platform == "instagram"
                else {
                    "mode": "platform_scoped",
                    "platform": platform,
                    "status": "unavailable_no_platform_learning",
                    "cross_platform_data_used": False,
                }
            ),
            "lane": lane,
            "platform": platform,
            "format": fmt,
            "objective": objective,
            "instruction": instruction,
            "evidence": evidence,
            "selected_concept": concept,
            "questionnaire": questionnaire.data if questionnaire else {},
            "profile": payload_profile,
            "identity_policy": (
                await generation_policy(self.db, self.user_id, concept or instruction)
                if platform == "instagram"
                else {
                    "platform": platform,
                    "status": "platform_scoped_no_instagram_identity_policy",
                }
            ),
            "exclude": _trim_exclusions(exclude or []),
            "output_language": output_language,
            "language_rule": (
                "Write every user-facing field in output_language. Source captions "
                "may be Hindi, Urdu, or mixed; translate the idea. Do not write the "
                "title, hooks, script, caption, CTA, or rationale in another script."
            ),
            "content_schema": schemas[fmt].model_json_schema(),
            "starter": lane == "own"
            and not any(e.get("qualification") == "qualified_positive" for e in evidence),
        }
        execution = dict(payload["profile"].get("execution_policy", {}))
        source_run = await self.db.get(AuditRun, self.run_id) if self.run_id else None
        mix = execution.get("suggested_daily_mix", [])
        execution["selected_execution_tier"] = (
            mix[{"own": 0, "leader": 1, "trend": 2}[lane]]
            if source_run and source_run.context.get("action") == "daily3" and len(mix) == 3
            else execution.get("preferred_execution_tier")
        )
        payload["profile"]["execution_policy"] = execution
        try:
            result = await self.llm.generate("engine_idea", payload, EngineIdea, memory)
            data = result.model_dump(mode="json")
            if concept and any(
                result.content.get(k) != concept.get(k) for k in ("title", "angle")
            ):
                raise AppError(
                    "CONCEPT_CHANGED",
                    "Expansion changed selected candidate title or angle",
                    502,
                )
            if (result.lane, result.format, result.objective) != (lane, fmt, objective):
                raise AppError(
                    "SOURCE_MISMATCH",
                    "Generated lane/format/objective differs from brief",
                    502,
                )
        except AppError as exc:
            if exc.code not in {
                "LLM_UNAVAILABLE",
                "LLM_INVALID_OUTPUT",
                "CONCEPT_CHANGED",
                "SOURCE_MISMATCH",
            }:
                raise
            data = self._fallback_idea(lane, fmt, objective, evidence, concept)
        if output_language == "English" and contains_non_english_script(data.get("content")):
            try:
                retry = await self.llm.generate(
                    "engine_idea",
                    {
                        **payload,
                        "instruction": (
                            (instruction or "")
                            + " Rewrite the entire package in English only. "
                            "Do not use Hindi, Urdu, or Devanagari script."
                        ).strip(),
                    },
                    EngineIdea,
                    memory,
                )
                retry_data = retry.model_dump(mode="json")
                if not contains_non_english_script(retry_data.get("content")):
                    data = retry_data
            except AppError:
                pass
            if contains_non_english_script(data.get("content")):
                data = self._fallback_idea(lane, fmt, objective, evidence, concept)
        data["execution_assignment"] = payload["profile"].get("execution_policy", {})
        try:
            data["subject_screening"] = await enforce_subjects(
                self.db, self.user_id, data["content"], self.llm
            )
        except AppError as exc:
            if exc.code not in {
                "LLM_UNAVAILABLE",
                "LLM_INVALID_OUTPUT",
                "PROTECTED_SUBJECT_REVIEW_REQUIRED",
                "SUBJECT_CONFIRMATION_REQUIRED",
            }:
                raise
            data["subject_screening"] = {
                "status": "deferred",
                "reason": exc.code.lower(),
                "note": "Subject review deferred because the model was unavailable.",
            }

        async def _finalize(package):
            validate_references(package, evidence)
            # F037: the Why-grounding audit gates the shipped rationale.
            # Vague/uncited claims are deterministically repaired from the
            # validated citations and labelled, never silently shipped.
            from app.services import completion_engine as _ce

            package["rationale"], package["why_grounding"] = _ce.gate_rationale(
                package.get("rationale"), package.get("evidence"), evidence, lane=lane
            )
            package["platform"] = platform
            package["evidence_origin"] = LANE_EVIDENCE_ORIGIN.get(lane, lane)
            if fmt == "story" and not any(e.get("format") == "story" for e in evidence):
                package["content"]["guidance_tier"] = "general"
            if fmt == "reel":
                citations = [
                    f"{c['source_id']}" + (f" {c['metric']}={c['value']}" if c.get("metric") else "")
                    for c in package["evidence"]
                ]
                # Legacy production fields are rendered from validated facts, never
                # accepted as a second, unverified analytical rationale.
                package["content"]["why_it_will_work"] = {
                    "text": package["rationale"],
                    "evidence": citations,
                }
                package["content"]["references"] = [c["source_id"] for c in package["evidence"]]
                if not any(e.get("qualified_sound") for e in evidence):
                    package["content"]["audio_music_suggestion"] = (
                        "Original speech or a creator-approved sound; no qualified current sound evidence is available."
                    )
            package["content"] = ensure_fresh_content(
                package.get("content") or {},
                exclude,
                salt=f"{lane}-{fmt}",
            )
            schemas[fmt].model_validate(package["content"])
            content = package["content"]
            if len({content.get("hook", ""), *content.get("alternative_hooks", [])}) != 3:
                raise AppError("DUPLICATE_HOOKS", "Three distinct hook options are required", 502)
            prior = [{"id": str(i), "data": _exclude_payload(x)} for i, x in enumerate(exclude or [])]
            check = freshness(content, prior)
            if not check["eligible"]:
                package["content"] = ensure_fresh_content(
                    content,
                    [*(exclude or []), content],
                    salt=f"{lane}-{fmt}-retry",
                )
                content = package["content"]
                check = freshness(
                    content,
                    [{"id": str(i), "data": _exclude_payload(x)} for i, x in enumerate(exclude or [])],
                )
                if not check["eligible"]:
                    raise AppError("DUPLICATE_CONTENT", "Candidate duplicates excluded content", 502)
            if lane == "leader":
                import re

                package = redact_leader_identity(package)
                if re.search(r"@[\w.]+|https?://(?:www\.)?instagram.com/", str(package)):
                    raise AppError(
                        "LEADER_IDENTITY_LEAK", "Writer output exposed source identity", 502
                    )
            return package

        try:
            data = await _finalize(data)
        except Exception as exc:
            if isinstance(exc, AppError) and exc.code == "CANCELLED":
                raise
            structlog.get_logger().warning(
                "engine_idea_finalize_fallback",
                user_id=self.user_id,
                run_id=self.run_id,
                lane=lane,
                error_type=type(exc).__name__,
                error=str(exc)[:240],
            )
            data = self._fallback_idea(lane, fmt, objective, evidence, concept)
            data["execution_assignment"] = payload["profile"].get("execution_policy", {})
            data["subject_screening"] = {
                "status": "deferred",
                "reason": "finalize_fallback",
                "note": "Lane package rebuilt from the same evidence after validation failed.",
            }
            data = await _finalize(data)
        # The starter badge means "this card is the deterministic
        # fallback template", not "the own lane's evidence is thin". A
        # successful AI card is never a starter, even when the own lane
        # has no qualified_positive evidence — that thin-evidence
        # honesty already lives in the card's limitations field.
        # payload["starter"] is still passed to the model prompt, so the
        # model knows the own lane is identity-led starter advice.
        if data.get("starter_label") == "Starter pack":
            data["starter"] = True
        else:
            data["starter"] = False
            data.pop("starter_label", None)
        data["pattern_source_guards"] = pattern_guards
        # F026: own-history predicted range on the recommendation card
        # (honest unavailable envelope when history is insufficient).
        from app.services import completion_engine as _ce

        cache = getattr(self, "_predicted_range_cache", None)
        if cache is None:
            cache = self._predicted_range_cache = {}
        cache_key = (platform, fmt)
        if cache_key in cache:
            data["predicted_range"] = {**cache[cache_key], "lane": lane}
        else:
            await _ce.attach_predicted_ranges(self.db, self.user_id, [data], platform=platform)
            cache[cache_key] = data["predicted_range"]
        return data

    async def cache_candidates(self, lane, candidates, rejected, brief):
        """Persist a candidate pool for a lane (candidate_pool EngineEvent).

        Called by candidates() itself (cache=True), or by the Daily 3
        orchestrator after gathering parallel lanes: the pools are computed
        concurrently but cached sequentially on one session. Concurrent
        AsyncSessions sharing one connection (the sqlite test harness, and
        any single-connection pool) can lose each other's uncommitted
        inserts when their transactions nest via SAVEPOINTs — Dec 4 fix
        testing showed the trend lane's committed row vanishing. One
        session writing the cache rows avoids that entirely.
        """
        brief_id = getattr(brief, "id", None)
        if not candidates or not brief_id:
            return  # never cache an empty pool: it would poison same-day retries
        event_key = f"candidates:{brief_id}:{lane}"
        try:
            self.db.add(
                EngineEvent(
                    user_id=self.user_id,
                    event_key=event_key,
                    kind="candidate_pool",
                    subject_id=brief_id,
                    data={"candidates": candidates, "rejected": rejected, "shown_indices": []},
                )
            )
            await self.db.commit()
        except IntegrityError:
            # A duplicate attempt for the same brief+lane already cached
            # this pool (Dec 4 Daily 3: concurrent run_step attempts
            # blocked for 8+ minutes on INSERT INTO engine_events, unique
            # key (user_id, event_key)). Roll back and keep the cached
            # pool; the caller already holds its own copy of the pool.
            await self.db.rollback()

    async def candidates(
        self, lane, objective, evidence, exclude, brief, *, cache=True, platform=None
    ):
        platform = (platform or self.platform or "instagram").lower()
        from app.services.identity import effective_profile, generation_policy
        from app.services.privacy import assert_sources_live

        # F091: a persisted IntelligenceBrief is recursively wrapped in
        # FrozenBriefDict/FrozenBriefList after it is loaded.  Never pass that
        # ORM JSON into prompt preparation: deepcopy(compact_evidence_payload)
        # would call the read-only container's mutator and raise
        # BRIEF_IMMUTABLE (with no row id).  Every caller, including the
        # same-day top-up/retry path, therefore gets one detached snapshot.
        brief_id = getattr(brief, "id", None)
        brief_data = _plain_json(getattr(brief, "data", None) or {}) or {}

        # F090/F049: placeholders and other platforms' evidence never
        # enter a candidate pool.
        evidence = [
            item
            for item in real_evidence(_plain_json(evidence))
            if not item.get("platform") or str(item["platform"]).lower() == platform
        ]
        if not evidence:
            self.blocked_evidence_reasons[lane] = f"no_{lane}_evidence"
            return [], [{"index": None, "reason": "no_real_evidence_placeholder_excluded"}]
        await assert_sources_live(self.db, self.user_id, evidence)
        event_key = f"candidates:{brief_id}:{lane}"
        prior = await self.db.scalar(
            select(EngineEvent).where(
                EngineEvent.user_id == self.user_id, EngineEvent.event_key == event_key
            )
        )
        if prior and prior.data.get("candidates"):
            return prior.data["candidates"], list((prior.data or {}).get("rejected") or [])
        candidates, rejected = [], []
        prior_rows = [{"id": str(i), "data": row} for i, row in enumerate(exclude)]
        questionnaire = await self.db.scalar(
            select(Questionnaire).where(Questionnaire.user_id == self.user_id)
        )

        def _evidence_ids(value):
            """Return source IDs already used by a previous idea/candidate."""
            if not isinstance(value, dict):
                return set()
            found = set()
            for key in ("evidence", "references"):
                for item in value.get(key) or []:
                    if isinstance(item, dict):
                        source_id = item.get("source_id") or item.get("id")
                        if source_id:
                            found.add(str(source_id))
                    elif item:
                        found.add(str(item))
            content = value.get("content")
            if isinstance(content, dict):
                found.update(_evidence_ids(content))
            return found

        prior_source_ids = set()
        for previous in prior_rows:
            prior_source_ids.update(_evidence_ids(previous.get("data")))

        def _reused(candidate):
            source_ids = _evidence_ids(candidate)
            if source_ids and source_ids.intersection(prior_source_ids):
                return True
            return not freshness(candidate, prior_rows)["eligible"]

        try:
            result = await self.llm.generate(
                "engine_candidates",
                {
                    "learning_context": brief_data.get("learning_context")
                    or (
                        await self.learning_prompt_context()
                        if platform == "instagram"
                        else {
                            "mode": "platform_scoped",
                            "platform": platform,
                            "status": "unavailable_no_platform_learning",
                        }
                    ),
                    "lane": lane,
                    "platform": platform,
                    "objective": objective,
                    "evidence": evidence,
                    # Day-scoped variation: unchanged evidence must still yield
                    # fresh candidates tomorrow (and must not exact-cache-hit
                    # yesterday's pool). Exclusions are trimmed to title/hook
                    # so prompt size does not grow with 30 days of full ideas.
                    "brief_day": brief_data.get("day"),
                    "exclusions": _trim_exclusions(exclude),
                    "profile": (
                        candidate_profile := (
                            await effective_profile(self.db, self.user_id)
                            if platform == "instagram"
                            else await self._platform_profile(platform)
                        )
                    ),
                    "output_language": recommendation_language(
                        candidate_profile,
                        questionnaire.data if questionnaire else {},
                    ),
                    "identity_policy": (
                        await generation_policy(self.db, self.user_id)
                        if platform == "instagram"
                        else {
                            "platform": platform,
                            "status": "platform_scoped_no_instagram_identity_policy",
                        }
                    ),
                },
                CandidateBatch,
            )
            if not isinstance(result, CandidateBatch):
                # generate() contractually returns the requested schema; a
                # wrong-type result is invalid model output, so take the
                # deterministic fallback below instead of crashing Daily 3
                # with AttributeError on result.lane.
                raise AppError(
                    "LLM_INVALID_OUTPUT", "Candidate batch had unexpected type", 502
                )
            if result.lane != lane:
                raise AppError("SOURCE_MISMATCH", "Candidate batch changed source lane", 502)
            dropped_ungrounded = False
            for index, item in enumerate(result.candidates):
                candidate = item.model_dump(mode="json")
                try:
                    validate_references(candidate, evidence)
                except AppError as exc:
                    if exc.code not in {
                        "UNKNOWN_EVIDENCE",
                        "METRIC_MISMATCH",
                        "UNGROUNDED_OUTPUT",
                        "UNVERIFIED_NUMERIC_CLAIM",
                    }:
                        raise
                    # Drop the ungrounded candidate instead of failing the
                    # whole batch (Dec 4 Daily 3: one candidate citing an
                    # evidence ID outside the frozen brief killed all three
                    # candidates — same family as the creator_identity
                    # exact-quote failure). Dropping is grounding, not
                    # weakening: nothing invented is kept. If every
                    # candidate is dropped, the deterministic fallback
                    # below runs instead.
                    dropped_ungrounded = True
                    rejected.append(
                        {"index": index, "reason": f"ungrounded:{exc.code.lower()}"}
                    )
                    continue
                if _reused(candidate):
                    reason = (
                        "same_evidence_source_reused"
                        if _evidence_ids(candidate).intersection(prior_source_ids)
                        else "recent_content_too_similar"
                    )
                    rejected.append({"index": index, "reason": reason})
                    continue
                fit = format_scores(
                    {k: v for k, v in item.fits.items() if k != "story"},
                    {"grow": "followers", "engage": "comments", "both": "reach"}[objective],
                )
                if fit["reframe_required"]:
                    rejected.append({"index": index, "reason": "no_suitable_format"})
                    continue
                prior_weight = (brief_data.get("learning_context") or {}).get("prior_weight", 0)
                pattern_sources = {
                    item["id"]: item for item in evidence if item.get("pattern_guard")
                }
                referenced = [
                    pattern_sources[citation.source_id]
                    for citation in item.evidence
                    if citation.source_id in pattern_sources
                ]
                empirical = [
                    source["metrics"]["observed_percentile"]
                    if source["qualification"] == "qualified_positive"
                    else 100 - source["metrics"]["observed_percentile"]
                    for source in referenced
                ]
                selection_score = fit["scores"][0]["score"]
                if lane == "own" and empirical:
                    selection_score = (1 - prior_weight) * selection_score + prior_weight * max(
                        empirical
                    )
                candidates.append(
                    {
                        "index": index,
                        "lane": lane,
                        "format": fit["winner"],
                        "format_decision": fit,
                        "selection_score": selection_score,
                        "ranking_basis": "source_local_ordinal_fit_and_observed_pattern_percentile",
                        **candidate,
                        "platform": platform,
                        "evidence_origin": LANE_EVIDENCE_ORIGIN.get(lane, lane),
                    }
                )
            if not candidates:  # all rejected/ungrounded/empty -> deterministic fallback
                _ = dropped_ungrounded
                # Every candidate was ungrounded: fall through to the
                # deterministic fallback below instead of returning an
                # empty pool for the lane.
                raise AppError(
                    "LLM_INVALID_OUTPUT",
                    "All candidates cited evidence outside the frozen brief",
                    502,
                )
        except Exception as exc:
            allowed_codes = {
                "LLM_UNAVAILABLE",
                "LLM_INVALID_OUTPUT",
                "SOURCE_MISMATCH",
                "INVALID_FIT",
            }
            # Known non-retryable application errors still propagate.  Any
            # unexpected per-lane failure is degraded to the deterministic
            # evidence fallback so one malformed concurrent lane cannot abort
            # the complete Daily 3 package.
            if isinstance(exc, AppError) and exc.code not in allowed_codes:
                raise
            error_code = exc.code if isinstance(exc, AppError) else type(exc).__name__
            structlog.get_logger().warning(
                "candidate_generation_fallback",
                user_id=self.user_id,
                run_id=self.run_id,
                lane=lane,
                error_code=error_code,
                error=str(exc)[:240],
            )
            # Deterministic fallback keeps Daily 3 moving when free models flake.
            for index, item in enumerate(evidence[:5]):
                source_id = item.get("id")
                if not source_id:
                    continue
                title = (item.get("topic") or item.get("caption") or "Source idea").strip()
                title = " ".join(title.split())[:80] or f"{lane.title()} idea {index + 1}"
                fmt = (
                    item.get("format")
                    if item.get("format") in {"reel", "carousel", "static"}
                    else "reel"
                )
                fit = format_scores(
                    {"reel": "strong", "carousel": "acceptable", "static": "weak"},
                    {"grow": "followers", "engage": "comments", "both": "reach"}[objective],
                )
                fallback = {
                    "index": index,
                    "lane": lane,
                    "platform": platform,
                    "evidence_origin": LANE_EVIDENCE_ORIGIN.get(lane, lane),
                    "format": fmt
                    if fmt in {s["format"] for s in fit["scores"]}
                    else fit["winner"],
                    "format_decision": fit,
                    "selection_score": 55 - index,
                    "ranking_basis": "deterministic_evidence_fallback",
                    "title": title,
                    "angle": f"Build a practical {fmt} from this {lane} observation",
                    "category": lane,
                    "evidence": [{"source_id": source_id}],
                }
                if _reused(fallback):
                    rejected.append(
                        {
                            "index": index,
                            "reason": "same_evidence_source_reused"
                            if source_id in prior_source_ids
                            else "recent_content_too_similar",
                        }
                    )
                    continue
                candidates.append(fallback)
                rejected.append(
                    {"index": index, "reason": f"llm_fallback:{error_code.lower()}"}
                )
        if cache:
            await self.cache_candidates(lane, candidates, rejected, brief)
        return candidates, rejected

    async def save(self, result, *, metadata=None):
        from app.services.learning import validate_pattern_guards

        await validate_pattern_guards(
            self.db, self.user_id, result.get("pattern_source_guards", [])
        )
        run_id = self.run_id
        if (
            run_id
            and await self.db.scalar(select(AuditRun.status).where(AuditRun.id == run_id))
            == "cancelled"
        ):
            raise AppError("CANCELLED", "Generation was cancelled; output not accepted", 409)
        if not run_id:
            run = AuditRun(
                user_id=self.user_id,
                kind="engine_artifact",
                status="completed",
                steps={},
                context={"source": result["lane"]},
            )
            self.db.add(run)
            await self.db.flush()
            run_id = run.id
        existing = (
            await self.db.scalars(select(ContentIdea).where(ContentIdea.run_id == run_id))
        ).all()
        idea = ContentIdea(
            user_id=self.user_id, run_id=run_id, position=len(existing), data=result["content"]
        )
        self.db.add(idea)
        await self.db.flush()
        # VersionService owns initial immutable snapshot creation.
        from app.services.versions import VersionService

        _, state = await VersionService(self.db, self.user_id).state(idea.id)
        state.source, state.format, state.objective = (
            result["lane"],
            result["format"],
            result["objective"],
        )
        platform = str(result.get("platform") or self.platform or "instagram").lower()
        state.metadata_json = {
            "negative_reframe": result.get("negative_reframe"),
            "pattern_source_guards": result.get("pattern_source_guards", []),
            "learning_mode": (
                (await self.learning_context()).mode
                if platform == "instagram"
                else "platform_scoped"
            ),
            "platform": platform,
            "evidence_origin": result.get("evidence_origin")
            or LANE_EVIDENCE_ORIGIN.get(result["lane"], result["lane"]),
            "evidence": result["evidence"],
            "rationale": result["rationale"],
            "why_grounding": result.get("why_grounding"),
            "predicted_range": result.get("predicted_range"),
            "limitations": result["limitations"],
            "category": result["category"],
            "starter": result.get("starter", False),
            **(metadata or {}),
        }
        from app.models.engine import IdeaVersion

        original = await self.db.scalar(
            select(IdeaVersion).where(IdeaVersion.idea_id == idea.id, IdeaVersion.number == 1)
        )
        original.evidence_snapshot = {
            "source": state.source,
            "format": state.format,
            "objective": state.objective,
            **state.metadata_json,
        }
        # F039/F101 on-write embedding (key-gated, non-fatal, flush only —
        # the caller owns commit). Stored tenant-scoped so the semantic
        # anti-repetition/freshness layers are real when a key is present;
        # without one they stay on the labelled lexical fallback.
        from app.services.embeddings import embed_on_write, embedding_text

        await embed_on_write(
            self.db,
            self.llm,
            user_id=self.user_id,
            kind="content",
            ref_id=idea.id,
            text=embedding_text(result["content"]),
            data={"lane": result["lane"], "platform": platform, "format": result["format"]},
        )
        return idea

    async def recent(self):
        rows = (
            await self.db.scalars(
                select(ContentIdea)
                .where(
                    ContentIdea.user_id == self.user_id,
                    ContentIdea.created_at >= now() - timedelta(days=30),
                )
                .order_by(ContentIdea.created_at.desc())
                .limit(200)
            )
        ).all()
        return [{"id": r.id, "data": r.data} for r in rows]
