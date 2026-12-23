from typing import Any, Literal

from fastapi import APIRouter, Depends, Request

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser, owned
from app.api.engine import Key, engine_job, mutation
from app.schemas.inputs import JobAccepted
from app.schemas.learning import (
    DiscoveryInput,
    LearningPolicy,
    LearningPolicyView,
    LearningState,
    LifecycleReceipt,
    PatternDetail,
    PatternInput,
    PatternLifecycle,
    PatternReceipt,
)
from app.schemas.performance import (
    CohortImport,
    CohortSummary,
    NormalizedResult,
    NormalizeInput,
    PerformancePolicy,
    PerformanceRevocation,
    PolicyView,
    ReliabilityResult,
    RevocationResult,
    SuccessScoreInput,
    SuccessScoreResult,
)
from app.schemas.responses import ErrorResponse
from app.services.performance import (
    import_cohort,
    normalize,
    policy_record,
    reliability,
    save_configuration,
    success_score,
)

ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 422, 500, 503)
}
router = APIRouter(prefix="/performance", tags=["Performance Learning"], responses=ERRORS)
admin_router = APIRouter(
    prefix="/admin/performance",
    tags=["Administration"],
    dependencies=[Depends(admin_access)],
    responses=ERRORS,
)


@admin_router.get("/learning-policy", response_model=LearningPolicyView)
async def get_learning_policy(db: DB):
    from app.services.learning import learning_policy, prompt_version

    row, policy = await learning_policy(db)
    return {
        "version": row.version if row else 0,
        "active": bool(policy),
        "policy": policy,
        "current_prompt_version": prompt_version(),
    }


@admin_router.put("/learning-policy", response_model=LearningPolicyView)
async def put_learning_policy(body: LearningPolicy, db: DB):
    from app.core.errors import AppError
    from app.models.entities import now
    from app.services.engine_policy import aware
    from app.services.learning import prompt_version

    if aware(body.expires_at) <= now() or body.classifier_prompt_version != prompt_version():
        raise AppError(
            "LEARNING_POLICY_INVALID",
            "Approve the current classifier prompt with a future expiry",
            422,
        )
    row = await save_configuration(db, "learning_policy", body.model_dump(mode="json"))
    await db.commit()
    return {
        "version": row.version,
        "active": True,
        "policy": body,
        "current_prompt_version": prompt_version(),
    }


@admin_router.post("/learning-policy/revoke", response_model=RevocationResult)
async def revoke_learning_policy(body: PerformanceRevocation, db: DB):
    row = await save_configuration(db, "learning_policy", {"revoked": True, "reason": body.reason})
    await db.commit()
    return {"key": row.key, "version": row.version, "active": False}


@router.post("/patterns", response_model=PatternReceipt, status_code=201)
async def create_pattern(body: PatternInput, user: CurrentUser, db: DB, request: Request, key: Key):
    from app.services.learning import register_pattern

    return await mutation(
        request,
        db,
        user.id,
        "pattern_register",
        key,
        body.model_dump(),
        lambda: register_pattern(db, user.id, body),
    )


@router.post("/patterns/{pattern_id}/revise", response_model=PatternReceipt, status_code=201)
async def revise_pattern(
    pattern_id: str, body: PatternInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.learning import learning_state, register_pattern

    async def write():
        result = await register_pattern(db, user.id, body, pattern_id)
        await learning_state(db, user.id, persist=True)
        return result

    return await mutation(
        request, db, user.id, f"pattern_revise:{pattern_id}", key, body.model_dump(), write
    )


@router.post("/patterns/{pattern_id}/lifecycle", response_model=LifecycleReceipt)
async def pattern_lifecycle(
    pattern_id: str, body: PatternLifecycle, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.learning import learning_state, set_lifecycle

    async def write():
        result = await set_lifecycle(db, user.id, pattern_id, body)
        await db.flush()
        await learning_state(db, user.id, persist=True)
        return result

    return await mutation(
        request, db, user.id, f"pattern_lifecycle:{pattern_id}", key, body.model_dump(), write
    )


@router.get("/patterns", response_model=LearningState)
async def get_patterns(user: CurrentUser, db: DB):
    from app.services.learning import learning_state

    return await learning_state(db, user.id)


@router.get("/patterns/{pattern_id}", response_model=PatternDetail)
async def get_pattern(pattern_id: str, user: CurrentUser, db: DB):
    from app.core.errors import AppError
    from app.models.engine import EngineEvent
    from app.services.learning import learning_state

    row = await owned(db, EngineEvent, pattern_id, user.id)
    if row.kind != "pattern_definition":
        raise AppError("PATTERN_NOT_FOUND", "Pattern not found", 404)
    state = await learning_state(db, user.id)
    return {
        "pattern_id": row.id,
        "root_pattern_id": row.data.get("root_pattern_id") or row.id,
        "parent_id": row.data.get("parent_id"),
        "definition": row.data["definition"],
        "current_qualification": next(
            (item for item in state.patterns if item.pattern_id == row.id), None
        ),
    }


@router.post("/patterns/refresh", response_model=JobAccepted, status_code=202)
async def refresh_patterns(user: CurrentUser, db: DB, request: Request, key: Key):
    return await engine_job(request, db, user.id, "patterns_refresh", {}, key)


@router.post("/patterns/discover", response_model=JobAccepted, status_code=202)
async def discover_pattern_jobs(
    body: DiscoveryInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await engine_job(
        request, db, user.id, "patterns_discover", {"input": body.model_dump()}, key
    )


@admin_router.put("/policy", response_model=PolicyView)
async def set_policy(body: PerformancePolicy, db: DB):
    from app.core.errors import AppError
    from app.models.entities import now
    from app.services.engine_policy import aware

    if aware(body.expires_at) <= now():
        raise AppError("POLICY_EXPIRED", "Approved policy must have a future expiry", 422)
    row = await save_configuration(db, "performance_policy", body.model_dump(mode="json"))
    await db.commit()
    return {"version": row.version, "active": True, "policy": body}


@admin_router.get("/policy", response_model=PolicyView)
async def get_policy(db: DB):
    row, policy = await policy_record(db)
    return {"version": row.version if row else 0, "active": bool(policy), "policy": policy}


@admin_router.post("/cohorts", response_model=CohortSummary, status_code=201)
async def create_cohort(body: CohortImport, db: DB):
    result = await import_cohort(db, body)
    await db.commit()
    return result


@admin_router.post("/policy/revoke", response_model=RevocationResult)
async def revoke_policy(body: PerformanceRevocation, db: DB):
    row = await save_configuration(
        db, "performance_policy", {"revoked": True, "reason": body.reason}
    )
    await db.commit()
    return {"key": row.key, "version": row.version, "active": False}


@admin_router.post("/cohorts/{cohort_key}/revoke", response_model=RevocationResult)
async def revoke_cohort(cohort_key: str, body: PerformanceRevocation, db: DB):
    from app.core.errors import AppError
    from app.services.entitlements import configuration

    if not cohort_key.startswith("performance-cohort:instagram:") or not await configuration(
        db, cohort_key
    ):
        raise AppError("COHORT_NOT_FOUND", "Select an existing performance cohort", 404)
    row = await save_configuration(db, cohort_key, {"revoked": True, "reason": body.reason})
    await db.commit()
    return {"key": row.key, "version": row.version, "active": False}


@router.post("/publications/{publication_id}/normalize", response_model=NormalizedResult)
async def normalize_post(publication_id: str, body: NormalizeInput, user: CurrentUser, db: DB):
    return await normalize(db, user.id, publication_id, body)


@router.post("/publications/{publication_id}/success-score", response_model=SuccessScoreResult)
async def score_post(
    publication_id: str,
    body: SuccessScoreInput,
    user: CurrentUser,
    db: DB,
    request: Request,
):
    # Recheck current authorization on every call, including repeated requests after
    # revocation. Immutable result snapshots are cached inside the service.
    async with request.app.state.redis.lock(
        f"worker:user:{user.id}", timeout=120, blocking_timeout=2
    ):
        result = await success_score(db, user.id, publication_id, body)
        await db.commit()
        return result


@router.get("/reliability", response_model=ReliabilityResult)
async def get_reliability(
    user: CurrentUser,
    db: DB,
    format: Literal["reel", "carousel", "static", "story"] = "reel",
    metric: Literal[
        "play_count", "view_count", "likes_count", "comments_count", "saves_count", "shares_count"
    ] = "likes_count",
):
    return await reliability(db, user.id, format, metric)
