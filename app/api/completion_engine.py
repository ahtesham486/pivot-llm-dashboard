"""Engine/Daily3/steering completion routes (prefix /engine-completion).

Thin adapters over app.services.completion_engine; the coordinator wires
this router into app.main. All routes are creator-scoped via CurrentUser.
"""

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser
from app.services import completion_engine as svc

router = APIRouter(prefix="/engine-completion", tags=["Engine completion"])


class Body(BaseModel):
    model_config = {"extra": "allow"}


def _data(body: Body) -> dict[str, Any]:
    return body.model_dump()


# F001 / F003 / F005 / F007 / F008 -------------------------------------------
@router.get("/directed-iteration-contract")
async def directed_contract(user: CurrentUser, db: DB, idea_id: str | None = None):
    return await svc.directed_iteration_contract(db, user.id, idea_id)


@router.get("/steering-chips/context")
async def context_chips(
    user: CurrentUser, db: DB, element: str, idea_id: str | None = None, brief_text: str = ""
):
    return await svc.context_aware_chips(db, user.id, element, idea_id, brief_text)


@router.post("/steering/ambiguity")
async def ambiguity(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.semantic_ambiguity(
        db, user.id, data.get("instruction", ""), data.get("fields"), data.get("chips")
    )


@router.post("/steering/observations")
async def steering_observation(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.record_steering_observation(
        db,
        user.id,
        data.get("instruction", ""),
        data.get("chips"),
        data.get("elements"),
        data.get("input_mode", "text"),
    )


@router.get("/steering/patterns")
async def steering_patterns(user: CurrentUser, db: DB, window_days: int = Query(90, ge=1, le=365)):
    return await svc.steering_pattern_detection(db, user.id, window_days)


@router.post("/effort/durations")
async def effort_duration(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.record_effort_duration(
        db, user.id, data["tier"], data["actual_minutes"], data.get("format")
    )


@router.get("/effort/feasibility")
async def effort_feasibility(
    user: CurrentUser, db: DB, available_minutes: float, format: str | None = None
):
    return await svc.tier_feasibility(db, user.id, available_minutes, format)


# F012 / F017 / F018 / F024 ---------------------------------------------------
@router.post("/pattern-suppressions")
async def create_suppression(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.register_pattern_suppression(
        db,
        user.id,
        data["pattern_key"],
        data["reason"],
        data.get("scope", "daily3"),
        data.get("expires_days", 30),
        data.get("evidence_ids"),
    )


@router.get("/pattern-suppressions")
async def suppressions(user: CurrentUser, db: DB):
    return await svc.list_pattern_suppressions(db, user.id)


@router.post("/why-not")
async def why_not(body: Body, user: CurrentUser, db: DB):
    return await svc.why_not_explanation(db, user.id, _data(body))


@router.post("/layers")
async def create_layer(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.upsert_layer_entity(
        db,
        user.id,
        data["layer"],
        data["key"],
        data["name"],
        data.get("definition", ""),
        data.get("parent_key"),
        data.get("evidence_ids"),
        data.get("attributes"),
        data.get("origin", "creator_owned"),
    )


@router.get("/layers")
async def layers(user: CurrentUser, db: DB, layer: str | None = None):
    return await svc.list_layer_entities(db, user.id, layer)


@router.get("/layers/{layer}/{key}/lineage")
async def lineage(layer: str, key: str, user: CurrentUser, db: DB):
    return await svc.layer_lineage(db, user.id, layer, key)


@router.post("/negative-patterns")
async def create_negative(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.register_negative_pattern(
        db,
        user.id,
        data["pattern_key"],
        data["description"],
        data.get("evidence_ids"),
        data.get("sample_size", 0),
        data.get("safeguard_acknowledged", False),
        data.get("reframe_guidance", ""),
    )


@router.get("/negative-patterns")
async def negatives(user: CurrentUser, db: DB, qualified_only: bool = False):
    return await svc.list_negative_patterns(db, user.id, qualified_only)


@router.get("/negative-patterns/{pattern_key}/check")
async def negative_check(pattern_key: str, user: CurrentUser, db: DB):
    return await svc.check_negative_pattern(db, user.id, pattern_key)


@router.post("/tradeoff-flags")
async def tradeoff(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.steering_pattern_tradeoff(
        db,
        user.id,
        data.get("steering_directions") or [],
        data.get("pattern_key"),
        data.get("proven_pattern"),
        data.get("idea_id"),
    )


# F026 / F027 / F029 ----------------------------------------------------------
@router.get("/predicted-range")
async def predicted_range(
    user: CurrentUser,
    db: DB,
    metric: str = "views",
    format: str | None = None,
    lane: str | None = None,
    platform: str = "instagram",
):
    return await svc.predicted_performance_range(
        db, user.id, metric, format, lane, platform=platform
    )


@router.post("/candidates")
async def register_candidate(body: Body, user: CurrentUser, db: DB):
    return await svc.register_candidate(db, user.id, _data(body))


@router.post("/candidate-pool")
async def candidate_pool(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    from app.services.llm import LLMClient

    return await svc.build_candidate_pool(
        db,
        user.id,
        data.get("lanes"),
        data.get("limit_per_lane", 10),
        data.get("brief_id"),
        platform=data.get("platform") or "instagram",
        llm=LLMClient(db, user.id),
    )


@router.post("/families/{family_key}/events")
async def family_event(family_key: str, body: Body, user: CurrentUser, db: DB):
    return await svc.record_family_event(db, user.id, family_key, _data(body)["event"])


@router.get("/families/overuse")
async def family_overuse(user: CurrentUser, db: DB, family_key: str | None = None):
    return await svc.family_overuse_status(db, user.id, family_key)


# F037 / F039 / F040 ----------------------------------------------------------
@router.post("/why-grounding")
async def why_grounding(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.why_grounding_audit(
        db, user.id, data.get("rationale", ""), data.get("citations"), data.get("evidence")
    )


@router.post("/anti-repetition")
async def anti_repetition(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    from app.services.llm import LLMClient

    return await svc.seven_layer_anti_repetition(
        db,
        user.id,
        data.get("candidate") or data,
        data.get("candidate_embedding"),
        llm=LLMClient(db, user.id),
    )


@router.post("/execution-match")
async def execution_match(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.execution_match_score(
        db,
        user.id,
        data.get("brief") or {},
        data.get("execution") or {},
        data.get("idea_id"),
        data.get("published", False),
        data.get("visual_evidence_id"),
    )


# F090-F094 -------------------------------------------------------------------
@router.get("/lanes/truthful")
async def truthful_lanes(user: CurrentUser, db: DB, platform: str = "instagram"):
    return await svc.truthful_lanes(db, user.id, platform=platform)


@router.post("/briefs/{brief_id}/freeze")
async def freeze_brief(brief_id: str, user: CurrentUser, db: DB):
    return await svc.freeze_brief(db, user.id, brief_id)


@router.get("/briefs/{brief_id}/lifecycle")
async def brief_lifecycle(brief_id: str, user: CurrentUser, db: DB):
    return await svc.brief_lifecycle_status(db, user.id, brief_id)


@router.post("/briefs/{brief_id}/transition")
async def brief_transition(brief_id: str, body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.transition_brief(
        db, user.id, brief_id, data["action"], data.get("superseded_by")
    )


@router.post("/briefs/{brief_id}/versions")
async def brief_new_version(brief_id: str, body: Body, user: CurrentUser, db: DB):
    # F091: refill creates a new brief version; frozen brief untouched.
    data = _data(body)
    brief = await svc.create_brief_version(
        db, user.id, brief_id, data.get("evidence_updates") or {}
    )
    return {
        "feature": "F091",
        "available": True,
        "origin": "creator_owned",
        "brief_id": brief.id,
        "supersedes_brief_id": brief_id,
        "brief_version": (brief.data or {}).get("brief_version"),
        "fingerprint": brief.fingerprint,
        "immutable": True,
    }


@router.post("/pool-outcomes")
async def pool_outcome(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.record_pool_outcome(
        db,
        user.id,
        data["candidate_id"],
        data["lane_rank"],
        data["metric"],
        data["value"],
        data.get("selected", True),
    )


@router.get("/pool-calibration")
async def pool_calibration(user: CurrentUser, db: DB):
    return await svc.pool_ranking_calibration(db, user.id)


@router.post("/format-scoring/personal")
async def format_scoring(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.format_scoring_personal(
        db,
        user.id,
        data.get("fits") or {},
        data.get("objective", "reach"),
        data.get("streaks"),
        data.get("metric", "views"),
    )


@router.post("/intent/classify")
async def intent(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.classify_intent(
        db, user.id, data.get("text", ""), data.get("objective"), data.get("format")
    )


# F097-F104 -------------------------------------------------------------------
@router.post("/element-reviews")
async def element_review(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.create_element_review(
        db, user.id, data.get("original") or {}, data.get("refined") or {}, data.get("idea_id")
    )


@router.post("/element-reviews/{review_key}/decide")
async def element_decide(review_key: str, body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.decide_element(
        db, user.id, review_key, data["element"], data["decision"], data.get("edited_value")
    )


@router.post("/element-reviews/{review_key}/apply")
async def element_apply(review_key: str, user: CurrentUser, db: DB):
    return await svc.apply_element_review(db, user.id, review_key)


@router.post("/ideas/{idea_id}/undo")
async def undo(idea_id: str, body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.explicit_undo(
        db, user.id, idea_id, data.get("expected_version"), data.get("unlock")
    )


@router.get("/regenerations/status")
async def regeneration_status(user: CurrentUser, db: DB, idea_id: str | None = None):
    return await svc.regeneration_status(db, user.id, idea_id)


@router.post("/ideas/{idea_id}/regenerations/reserve")
async def reserve(idea_id: str, body: Body, user: CurrentUser, db: DB):
    return await svc.reserve_regeneration(db, user.id, idea_id, _data(body)["request_key"])


@router.post("/ideas/{idea_id}/feedback-semantics")
async def feedback(idea_id: str, body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.record_feedback_semantics(
        db, user.id, idea_id, data["action"], data.get("scheduled_for"), data.get("publication_id")
    )


@router.get("/feedback-semantics/audit")
async def feedback_audit(user: CurrentUser, db: DB, idea_id: str | None = None):
    return await svc.feedback_semantics_audit(db, user.id, idea_id)


@router.post("/freshness-dedupe")
async def freshness(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    from app.services.llm import LLMClient

    return await svc.freshness_dedupe(
        db,
        user.id,
        data.get("candidate") or data,
        data.get("candidate_embedding"),
        data.get("window_days", 90),
        llm=LLMClient(db, user.id),
    )


# F039/F101 embedding backfill (bounded, tenant-scoped, key-gated) -------
@router.post("/embeddings/backfill")
async def embeddings_backfill(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    from app.services.embeddings import backfill_embeddings
    from app.services.llm import LLMClient

    return await backfill_embeddings(
        db,
        LLMClient(db, user.id),
        user_id=user.id,
        limit=data.get("limit", 100),
        kinds=tuple(data.get("kinds") or ("content", "evidence")),
    )


@router.post("/diversity-fatigue")
async def diversity(body: Body, user: CurrentUser, db: DB):
    return await svc.diversity_fatigue_sequel(db, user.id, _data(body))


@router.get("/content-bank/age")
async def bank_age(user: CurrentUser, db: DB):
    return await svc.content_bank_age(db, user.id)


@router.post("/content-bank/{idea_id}/reschedule")
async def bank_reschedule(idea_id: str, body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.reschedule_bank_item(
        db, user.id, idea_id, data["new_date"], data.get("requalifying_evidence_ids")
    )


@router.post("/weekly-plan")
async def weekly_plan(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.set_weekly_plan(
        db,
        user.id,
        data["week_start"],
        data.get("format_quotas") or {},
        data.get("objective_mix"),
        data.get("trend_limit_share", 0.20),
    )


@router.get("/weekly-plan/status")
async def weekly_status(user: CurrentUser, db: DB, week_start: str):
    return await svc.weekly_quota_status(db, user.id, week_start)


@router.post("/weekly-plan/check-addition")
async def weekly_check(body: Body, user: CurrentUser, db: DB):
    data = _data(body)
    return await svc.check_weekly_addition(
        db,
        user.id,
        data["week_start"],
        data["format"],
        data.get("objective"),
        data.get("is_trend", False),
    )


# Admin: calibration contract inspection (no creator data) --------------------
@router.get("/admin/pool-contract", dependencies=[Depends(admin_access)])
async def admin_pool_contract():
    return {"feature": "F092", "available": True, "origin": "system", "contract": svc.POOL_CONTRACT}
