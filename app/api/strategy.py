from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from app.api.deps import DB, CurrentUser, owned
from app.api.engine import Key, engine_job, mutation
from app.core.errors import AppError
from app.models.engine import ContentSeries, CreatorProfile, EngineEvent, Occasion, SeriesEpisode
from app.models.entities import AuditRun, ContentIdea, InstagramAccount, Questionnaire, now
from app.schemas.constraints import ConstraintDecision, ConstraintDecisionResult, ConstraintState
from app.schemas.discovery import DiscoveryFieldsInput, DiscoveryInput
from app.schemas.engine import OriginalIdeaInput
from app.schemas.identity import DiscoveryAuditView, DiscoveryFieldsReceipt, NicheMixView
from app.schemas.ingestion import (
    AttributionReceipt,
    MeasurementView,
    NativeAssetsView,
    ObservationsView,
    PublicationBaselineView,
    PublicationPage,
)
from app.schemas.inputs import JobAccepted
from app.schemas.integrity import IntegrityView
from app.schemas.learning import CreatorDNAView
from app.schemas.reignite import ReigniteInput
from app.schemas.strategy import (
    AttributionCorrection,
    CreativeRequest,
    EpisodeAction,
    OccasionPreference,
    SeriesInput,
)
from app.schemas.support import DailyStoriesInput, StoryBoostInput, SupportInput
from app.schemas.vision import NativeVisualReviewInput, VisualReviewInput, VisualReviewView
from app.schemas.weekly import WeeklyStrategyInput
from app.schemas.winner_families import WinnerFamilyInput, WinnerFamilySnapshot

router = APIRouter(tags=["Content Strategy"])


@router.get("/visual-reviews/{review_id}/integrity", response_model=IntegrityView)
async def visual_integrity(review_id: str, user: CurrentUser, db: DB):
    from app.services.integrity import review_integrity

    return await review_integrity(db, user.id, review_id)


@router.post("/reignite/families/classify", status_code=202, response_model=JobAccepted)
async def generate_winner_families(
    body: WinnerFamilyInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await engine_job(
        request, db, user.id, "winner_families", {"input": body.model_dump()}, key
    )


@router.get("/reignite/families/{snapshot_id}", response_model=WinnerFamilySnapshot)
async def get_winner_families(snapshot_id: str, user: CurrentUser, db: DB):
    row = await owned(db, EngineEvent, snapshot_id, user.id)
    if row.kind != "winner_families":
        raise AppError("NOT_FOUND", "Winner-family snapshot not found", 404)
    return {"snapshot_id": row.id, **row.data["result"]}


@router.get("/creator/constraints", response_model=ConstraintState)
async def get_constraints(user: CurrentUser, db: DB):
    from app.services.constraints import confirmed_constraints

    return {
        "constraints": await confirmed_constraints(db, user.id),
        "temporary_steering_is_persistent": False,
    }


@router.get("/publications/{publication_id}/baseline", response_model=PublicationBaselineView)
async def publication_baseline(publication_id: str, user: CurrentUser, db: DB):
    from app.models.engine import Publication

    publication = await owned(db, Publication, publication_id, user.id)
    baseline = publication.baseline
    return {
        "publication_id": publication.id,
        "frozen_at_publication": baseline,
        "available_checkpoints": list(baseline.get("references", {}))
        or ([baseline["checkpoint"]] if baseline.get("checkpoint") else []),
        "historical_reconstruction": False,
        "causal_uplift_claim": False,
    }


@router.post("/creator/constraints/confirm", response_model=ConstraintDecisionResult)
async def confirm_constraint(
    body: ConstraintDecision, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.constraints import decide_constraint

    async def write():
        return await decide_constraint(db, user.id, body)

    return await mutation(
        request, db, user.id, "constraint_decision", key, body.model_dump(), write
    )


@router.post("/content-ideas/{idea_id}/story-boosts", status_code=202, response_model=JobAccepted)
async def generate_story_boosts(
    idea_id: str,
    body: StoryBoostInput,
    user: CurrentUser,
    db: DB,
    request: Request,
    key: Key,
):
    await owned(db, ContentIdea, idea_id, user.id)
    return await engine_job(
        request, db, user.id, "story_boosts", {"idea_id": idea_id, "input": body.model_dump()}, key
    )


@router.get("/story-boosts/{boost_id}")
async def get_story_boosts(boost_id: str, user: CurrentUser, db: DB):
    row = await owned(db, EngineEvent, boost_id, user.id)
    if row.kind != "story_boosts":
        raise AppError("NOT_FOUND", "Story Boost package not found", 404)
    return {"boost_id": row.id, **row.data}


@router.get("/metrics/definitions", response_model=MeasurementView)
async def metric_definitions(user: CurrentUser):
    from app.services.measurements import measurement_registry

    return measurement_registry()


@router.get("/creator/discovery-audit", response_model=DiscoveryAuditView)
async def discovery_audit(user: CurrentUser, db: DB):
    from app.services.discovery_support import profile_discovery

    return await profile_discovery(db, user.id)


@router.put("/creator/discovery-fields", response_model=DiscoveryFieldsReceipt)
async def set_discovery_fields(
    body: DiscoveryFieldsInput,
    user: CurrentUser,
    db: DB,
    request: Request,
    key: Key,
):
    async def write():
        from app.models.entities import uid
        from app.services.identity import account as identity_account

        linked = await identity_account(db, user.id)

        event = EngineEvent(
            user_id=user.id,
            event_key=f"creator-discovery-fields:{uid()}",
            kind="creator_discovery_fields",
            subject_id=user.id,
            data={
                **body.model_dump(mode="json"),
                "account_id": linked.id,
                "provider_user_id": linked.ig_user_id,
            },
        )
        db.add(event)
        await db.flush()
        return {
            "snapshot_id": event.id,
            "fields": event.data,
            "provenance": "creator_supplied",
            "instagram_profile_updated": False,
        }

    return await mutation(
        request, db, user.id, "creator_discovery_fields", key, body.model_dump(mode="json"), write
    )


@router.post("/content-ideas/{idea_id}/discovery", status_code=202, response_model=JobAccepted)
async def generate_discovery(
    idea_id: str,
    body: DiscoveryInput,
    user: CurrentUser,
    db: DB,
    request: Request,
    key: Key,
):
    await owned(db, ContentIdea, idea_id, user.id)
    return await engine_job(
        request,
        db,
        user.id,
        "content_discovery",
        {"idea_id": idea_id, "input": body.model_dump()},
        key,
    )


@router.get("/content-discovery/{discovery_id}")
async def get_discovery(discovery_id: str, user: CurrentUser, db: DB):
    row = await owned(db, EngineEvent, discovery_id, user.id)
    if row.kind != "content_discovery":
        raise AppError("NOT_FOUND", "Discovery package not found", 404)
    return {"discovery_id": row.id, **row.data}


@router.post(
    "/content-ideas/{idea_id}/distribution-support", status_code=202, response_model=JobAccepted
)
async def create_distribution_support(
    idea_id: str, body: SupportInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.models.engine import IdeaVersion

    await owned(db, ContentIdea, idea_id, user.id)
    selected = await db.scalar(
        select(IdeaVersion.id).where(
            IdeaVersion.user_id == user.id,
            IdeaVersion.idea_id == idea_id,
            IdeaVersion.number == body.version,
        )
    )
    if not selected:
        raise AppError("VERSION_NOT_FOUND", "Select an existing saved version", 404)
    return await engine_job(
        request,
        db,
        user.id,
        "distribution_support",
        {"idea_id": idea_id, "version": body.version},
        key,
    )


@router.get("/distribution-support/{support_id}")
async def get_distribution_support(support_id: str, user: CurrentUser, db: DB):
    row = await owned(db, EngineEvent, support_id, user.id)
    if row.kind != "distribution_support":
        raise AppError("NOT_FOUND", "Support package not found", 404)
    return {"support_id": row.id, **row.data}


@router.post("/stories/daily/generate", status_code=202, response_model=JobAccepted)
async def generate_daily_stories(
    body: DailyStoriesInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.planner import PlannerService

    day = (await PlannerService(db, user.id).clock()).date()
    return await engine_job(
        request,
        db,
        user.id,
        "daily_stories",
        {"input": body.model_dump(), "delivery_day": str(day)},
        key,
    )


@router.get("/stories/daily")
async def get_daily_stories(user: CurrentUser, db: DB):
    from app.services.planner import PlannerService

    planner = PlannerService(db, user.id)
    day = (await planner.clock()).date()
    account = await planner.account()
    row = await db.scalar(
        select(EngineEvent)
        .where(
            EngineEvent.user_id == user.id,
            EngineEvent.kind == "daily_stories",
            EngineEvent.subject_id == account.id,
            EngineEvent.data["day"].as_string() == str(day),
        )
        .order_by(EngineEvent.created_at.desc())
        .limit(1)
    )
    return row.data if row else {"day": str(day), "cards": [], "status": "not_generated"}


@router.get("/reignite/winners")
async def reignite_winners(
    user: CurrentUser, db: DB, days: int = Query(90, ge=1, le=365), metric: str = "play_count"
):
    from app.services.reignite import winners

    if metric not in {"play_count", "view_count", "likes_count", "comments_count"}:
        raise AppError("UNKNOWN_METRIC", "Choose an available observed counter", 422)
    return await winners(db, user.id, days, metric)


@router.post("/reignite/generate", status_code=202, response_model=JobAccepted)
async def reignite_generate(
    body: ReigniteInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.models.entities import Reel

    source = await owned(db, Reel, body.winner_id, user.id)
    if source.owner_type != "self":
        raise AppError("OWN_WINNER_REQUIRED", "Select your own past post", 422)
    return await engine_job(request, db, user.id, "reignite", {"input": body.model_dump()}, key)


@router.get("/publications/{publication_id}/media-assets", response_model=NativeAssetsView)
async def native_media_assets(publication_id: str, user: CurrentUser, db: DB):
    from fastapi.responses import JSONResponse

    from app.services.native_visual import native_manifest

    _, _, manifest = await native_manifest(db, user.id, publication_id)
    return JSONResponse(
        NativeAssetsView.model_validate(manifest).model_dump(mode="json"),
        headers={"Cache-Control": "private, no-store"},
    )


@router.post(
    "/publications/{publication_id}/visual-review", status_code=202, response_model=JobAccepted
)
async def native_media_review(
    publication_id: str,
    body: NativeVisualReviewInput,
    user: CurrentUser,
    db: DB,
    request: Request,
    key: Key,
):
    from app.models.engine import Publication

    await owned(db, Publication, publication_id, user.id)
    return await engine_job(
        request, db, user.id, "native_visual_review", {"publication_id": publication_id}, key
    )


@router.post("/visual-reviews", status_code=202, response_model=JobAccepted)
async def visual_review(
    body: VisualReviewInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.vision import image_uploads

    await image_uploads(db, user.id, body.upload_ids)
    return await engine_job(
        request, db, user.id, "visual_review", {"input": body.model_dump()}, key
    )


@router.get("/visual-reviews/{review_id}", response_model=VisualReviewView)
async def visual_review_result(review_id: str, user: CurrentUser, db: DB):
    from datetime import datetime

    from app.services.engine_policy import aware

    row = await owned(db, EngineEvent, review_id, user.id)
    if row.kind != "visual_result":
        raise AppError("NOT_FOUND", "Visual review not found", 404)
    if aware(datetime.fromisoformat(row.data["expires_at"])) <= now():
        raise AppError("VISUAL_REVIEW_EXPIRED", "The source uploads expired", 410)
    from app.services.vision import image_uploads

    await image_uploads(db, user.id, [asset["upload_id"] for asset in row.data["assets"]])
    return {"review_id": row.id, **row.data}


@router.post("/metrics/sync", status_code=202, response_model=JobAccepted)
async def sync_metrics(user: CurrentUser, db: DB, request: Request, key: Key):
    return await engine_job(request, db, user.id, "metrics_sync", {}, key)


@router.get("/publications", response_model=PublicationPage)
async def publication_list(
    user: CurrentUser, db: DB, offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100)
):
    from app.models.engine import Publication

    rows = (
        await db.scalars(
            select(Publication)
            .where(Publication.user_id == user.id)
            .order_by(Publication.published_at.desc(), Publication.id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return {
        "items": [
            {
                "id": row.id,
                "platform_post_id": row.platform_post_id,
                "idea_id": row.idea_id,
                "version": row.version,
                "origin": row.origin,
                "verified": row.verified,
                "published_at": row.published_at,
                "baseline": row.baseline,
            }
            for row in rows
        ],
        "offset": offset,
        "limit": limit,
    }


@router.patch("/publications/{publication_id}/attribution", response_model=AttributionReceipt)
async def correct_publication_attribution(
    publication_id: str,
    body: AttributionCorrection,
    user: CurrentUser,
    db: DB,
    request: Request,
    key: Key,
):
    from app.services.outcomes import OutcomeService

    return await mutation(
        request,
        db,
        user.id,
        f"attribution:{publication_id}",
        key,
        body.model_dump(),
        lambda: OutcomeService(db, user.id).correct_attribution(publication_id, body),
    )


@router.post(
    "/publications/{publication_id}/refresh-metrics", status_code=202, response_model=JobAccepted
)
async def refresh_publication_metrics(
    publication_id: str, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.models.engine import Publication

    await owned(db, Publication, publication_id, user.id)
    return await engine_job(
        request, db, user.id, "metrics_refresh", {"publication_id": publication_id}, key
    )


@router.get("/publications/{publication_id}/observations", response_model=ObservationsView)
async def publication_observations(publication_id: str, user: CurrentUser, db: DB):
    from app.models.engine import Outcome, Publication

    publication = await owned(db, Publication, publication_id, user.id)
    rows = (
        await db.scalars(
            select(Outcome)
            .where(Outcome.user_id == user.id, Outcome.publication_id == publication_id)
            .order_by(Outcome.observed_at)
        )
    ).all()
    return {
        "publication_id": publication.id,
        "baseline": publication.baseline,
        "observations": [
            {"id": row.id, "checkpoint": row.checkpoint, "observed_at": row.observed_at, **row.data}
            for row in rows
        ],
    }


@router.post("/strategy/weekly/generate", status_code=202, response_model=JobAccepted)
async def weekly_generate(
    body: WeeklyStrategyInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await engine_job(
        request, db, user.id, "weekly_strategy", {"input": body.model_dump(mode="json")}, key
    )


@router.get("/strategy/daily")
async def daily_strategy(user: CurrentUser, db: DB):
    from app.services.planner import PlannerService
    from app.services.weekly import strategy_for_day

    day = (await PlannerService(db, user.id).clock()).date()
    return {
        "day": str(day),
        "weekly_guidance": await strategy_for_day(db, user.id, day),
        "content_endpoint": "/api/v1/daily3",
        "generation_endpoint": "/api/v1/daily3/generate",
    }


@router.get("/strategy/weekly")
async def weekly_view(user: CurrentUser, db: DB):
    from app.services.planner import PlannerService
    from app.services.weekly import strategy_for_day

    day = (await PlannerService(db, user.id).clock()).date()
    guidance = await strategy_for_day(db, user.id, day)
    if not guidance:
        return {"status": "not_planned", "data": None}
    row = await owned(db, EngineEvent, guidance["strategy_id"], user.id)
    return {"status": "available", "data": row.data, "id": row.id}


@router.post("/creator/niche-mix/refresh", status_code=202, response_model=JobAccepted)
async def refresh_niche_mix(user: CurrentUser, db: DB, request: Request, key: Key):
    return await engine_job(request, db, user.id, "niche_mix", {}, key)


@router.get("/creator/niche-mix", response_model=NicheMixView)
async def niche_mix(user: CurrentUser, db: DB):
    from app.services.niches import latest_mix

    data = await latest_mix(db, user.id)
    return {"status": "available" if data else "not_inferred", "data": data}


@router.get("/creator/dna", response_model=CreatorDNAView)
async def dna(user: CurrentUser, db: DB):
    from app.services.learning import learning_state

    learning = await learning_state(db, user.id)
    from app.services.niches import latest_mix

    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user.id))
    questionnaire = await db.scalar(select(Questionnaire).where(Questionnaire.user_id == user.id))
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user.id))
    analysis = await db.scalar(
        select(AuditRun)
        .where(
            AuditRun.user_id == user.id,
            AuditRun.status == "completed",
            AuditRun.context["foundation_snapshot"]["provider_user_id"].as_string()
            == (account.ig_user_id if account else ""),
            AuditRun.context["foundation_snapshot"]["account_id"].as_string()
            == (account.id if account else ""),
        )
        .order_by(AuditRun.updated_at.desc())
        .limit(1)
    )
    observations = (
        analysis.context.get("REELS_ANALYSIS", {}).get("analysis", {}) if analysis else {}
    )
    if account:
        from app.services.ingestion import IngestionService

        ingested = await IngestionService(db, user.id).analysis_context()
        if ingested["counts"]["observed"]:
            observations = ingested["analysis"]
    from app.services.identity import identity_view

    corrected_identity = await identity_view(db, user.id) if account else None
    return {
        "identity": {
            "correctable_dna": corrected_identity,
            "profile": profile.data if profile else {},
            "preferences": questionnaire.data if questionnaire else {},
            "observed_themes": observations.get("themes", []),
            "observed_hooks": observations.get("hook_patterns", []),
            "observed_formats": observations.get("formats", []),
        },
        "qualified_performance_patterns": [
            view
            for view in learning.patterns
            if view.qualification in {"qualified_positive", "qualified_negative"}
        ],
        "multi_niche_profile": await latest_mix(db, user.id),
        "mode": learning.mode,
        "evidence_run_id": analysis.id if analysis else None,
        "limitations": [
            "Identity/preferences are separate from proven performance.",
            "Positive personal proof needs mature outcomes and approved peer qualification.",
            "Transcript-only analysis cannot infer visual identity reliably.",
        ],
    }


@router.post("/creation", status_code=202, response_model=JobAccepted)
async def create_content(
    body: CreativeRequest, user: CurrentUser, db: DB, request: Request, key: Key
):
    if body.series_id:
        await owned(db, ContentSeries, body.series_id, user.id)
    if body.occasion_id:
        occasion = await db.get(Occasion, body.occasion_id)
        if not occasion or not occasion.data.get("confirmed"):
            raise AppError(
                "OCCASION_UNCONFIRMED", "Occasion date must be confirmed before recommendation", 409
            )
    return await engine_job(
        request, db, user.id, "creation", {"input": body.model_dump(mode="json")}, key
    )


@router.post("/ideas/refine-original", status_code=202, response_model=JobAccepted)
async def refine_original(
    body: OriginalIdeaInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await engine_job(
        request, db, user.id, "refine_original", {"input": body.model_dump()}, key
    )


@router.post("/content-ideas/{idea_id}/story-support", status_code=202, response_model=JobAccepted)
async def story_support(idea_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    from app.models.engine import IdeaVersion
    from app.services.versions import VersionService

    _, state = await VersionService(db, user.id).state(idea_id)
    version = await db.scalar(
        select(IdeaVersion).where(
            IdeaVersion.idea_id == idea_id, IdeaVersion.number == state.current_version
        )
    )
    if version is None:
        raise AppError("VERSION_NOT_FOUND", "Saved idea version is unavailable", 409)
    return await engine_job(request, db, user.id, "story_support", {"version_id": version.id}, key)


@router.post("/series", status_code=201)
async def create_series(body: SeriesInput, user: CurrentUser, db: DB, request: Request, key: Key):
    async def write():
        if body.occasion_id and not await db.get(Occasion, body.occasion_id):
            raise AppError("OCCASION_NOT_FOUND", "Unknown occasion", 404)
        series = ContentSeries(
            user_id=user.id,
            title=body.title,
            status="active",
            data={
                "premise": body.premise,
                "occasion_id": body.occasion_id,
                "source": "creator_directed",
                "proven_success": False,
            },
        )
        db.add(series)
        await db.flush()
        for number, title in enumerate(body.episode_titles, 1):
            db.add(
                SeriesEpisode(
                    user_id=user.id,
                    series_id=series.id,
                    number=number,
                    status="planned",
                    data={"title": title, "performance_evidence": False},
                )
            )
        return {
            "id": series.id,
            "title": series.title,
            "episodes": len(body.episode_titles),
            "source": "creator_directed",
        }

    return await mutation(request, db, user.id, "series:create", key, body.model_dump(), write)


@router.get("/series")
async def series_list(user: CurrentUser, db: DB):
    rows = (await db.scalars(select(ContentSeries).where(ContentSeries.user_id == user.id))).all()
    items = []
    for row in rows:
        episodes = (
            await db.scalars(
                select(SeriesEpisode)
                .where(SeriesEpisode.series_id == row.id, SeriesEpisode.user_id == user.id)
                .order_by(SeriesEpisode.number)
            )
        ).all()
        items.append(
            {
                "id": row.id,
                "title": row.title,
                "status": row.status,
                "data": row.data,
                "episodes": [
                    {
                        "id": e.id,
                        "number": e.number,
                        "status": e.status,
                        "idea_id": e.idea_id,
                        "data": e.data,
                    }
                    for e in episodes
                ],
            }
        )
    return {"items": items}


@router.post("/series/episodes/{episode_id}/actions")
async def episode_action(
    episode_id: str, body: EpisodeAction, user: CurrentUser, db: DB, request: Request, key: Key
):
    async def write():
        episode = await owned(db, SeriesEpisode, episode_id, user.id)
        if body.idea_id:
            await owned(db, ContentIdea, body.idea_id, user.id)
            episode.idea_id = body.idea_id
        episode.status = {
            "complete": "completed",
            "undo": "planned",
            "skip": "skipped",
            "pause": "paused",
        }[body.action]
        db.add(
            EngineEvent(
                user_id=user.id,
                event_key=f"episode:{key}",
                kind="episode_" + body.action,
                subject_id=episode.id,
                data={"performance_evidence": False, "negative_signal": False},
            )
        )
        return {"id": episode.id, "status": episode.status, "performance_learning": False}

    return await mutation(
        request, db, user.id, f"episode:{episode_id}", key, body.model_dump(), write
    )


@router.get("/occasions")
async def occasions(user: CurrentUser, db: DB):
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user.id))
    preferences = profile.data.get("occasion_preferences", {}) if profile else {}
    if preferences.get("enabled") is False:
        return {"items": [], "enabled": False}
    country = profile.data.get("country") if profile else None
    rows = (
        await db.scalars(
            select(Occasion)
            .where(Occasion.end_date >= now().date())
            .order_by(Occasion.start_date)
            .limit(200)
        )
    ).all()
    return {
        "items": [
            {
                "id": r.id,
                "title": r.title,
                "start_date": str(r.start_date),
                "end_date": str(r.end_date),
                "confirmed": r.data.get("confirmed"),
                "sensitive": r.data.get("sensitive"),
                "relevance": "explicit_follow"
                if preferences.get(r.id) == "follow"
                else "country"
                if country in r.data.get("countries", [])
                else "global",
                "preference": preferences.get(r.id),
            }
            for r in rows
            if preferences.get(r.id) != "mute"
            and (
                preferences.get(r.id) == "follow"
                or not r.data.get("countries")
                or country in r.data["countries"]
            )
        ],
        "sensitive_traits_inferred": False,
    }


@router.post("/occasions/{occasion_id}/preferences")
async def occasion_preference(
    occasion_id: str,
    body: OccasionPreference,
    user: CurrentUser,
    db: DB,
    request: Request,
    key: Key,
):
    async def write():
        row = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user.id))
        if not row:
            row = CreatorProfile(user_id=user.id, data={})
            db.add(row)
        prefs = dict(row.data.get("occasion_preferences", {}))
        if body.action in {"off", "on"}:
            prefs["enabled"] = body.action == "on"
        else:
            if not await db.get(Occasion, occasion_id):
                raise AppError("OCCASION_NOT_FOUND", "Unknown occasion", 404)
            prefs[occasion_id] = body.action
        row.data = {**row.data, "occasion_preferences": prefs}
        return {"preferences": prefs}

    return await mutation(
        request,
        db,
        user.id,
        "occasion:preferences",
        key,
        {"occasion_id": occasion_id, **body.model_dump()},
        write,
    )
