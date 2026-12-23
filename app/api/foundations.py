"""Frontend and admin controls for shared engine foundations."""

from datetime import timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import Field
from sqlalchemy import and_, or_, select

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser, owned
from app.core.errors import AppError
from app.models.engine import DailySet, EngineEvent
from app.models.entities import AuditRun, User, now, uid
from app.schemas.foundations import (
    AdapterView,
    AssetDeletionView,
    BenchmarkInput,
    CleanupView,
    ConfigurationView,
    ConsentInput,
    DeletionQueueView,
    DisplayInput,
    JobControlView,
    JobListView,
    PolicyInput,
    PrivacyView,
    RecordsView,
    RecordView,
    RouteInput,
    SharedCostInput,
    SharedCostView,
    StrictInput,
    UsageView,
)
from app.schemas.responses import ErrorResponse
from app.services.entitlements import configuration
from app.services.foundation_controls import (
    WORKLOADS,
    active_policy,
    consent_state,
    record_benchmark,
    set_consent,
    set_route,
    write_configuration,
)
from app.services.foundation_events import summarize_usage

ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse} for code in (400, 401, 403, 404, 409, 422, 429, 503)
}
router = APIRouter(tags=["Engine Foundations"], responses=ERRORS)
admin_router = APIRouter(
    prefix="/admin/foundations",
    tags=["Foundation Administration"],
    dependencies=[Depends(admin_access)],
    responses=ERRORS,
)


def config_view(key, row):
    return {"key": key, "version": row.version if row else 0, "value": row.data if row else None}


def event_view(row):
    return {
        "id": row.id,
        "kind": row.kind,
        "subject_id": row.subject_id,
        "data": row.data,
        "created_at": row.created_at,
    }


def job_budget(row):
    used = row.context.get("manual_retries", 0)
    return {
        "automatic_step_limit": 3,
        "maximum_manual_retries": 3,
        "manual_retries_used": used,
        "manual_retries_remaining": max(0, 3 - used),
    }


async def event_page(db, user_id, kind, cursor, limit):
    query = select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.kind == kind)
    if cursor:
        prior = await owned(db, EngineEvent, cursor, user_id)
        if prior.kind != kind:
            raise AppError("CURSOR_INVALID", "Cursor does not belong to this event stream", 422)
        query = query.where(
            or_(
                EngineEvent.created_at > prior.created_at,
                and_(EngineEvent.created_at == prior.created_at, EngineEvent.id > prior.id),
            )
        )
    rows = (
        await db.scalars(query.order_by(EngineEvent.created_at, EngineEvent.id).limit(limit + 1))
    ).all()
    return {
        "items": [event_view(row) for row in rows[:limit]],
        "next_cursor": rows[limit - 1].id if len(rows) > limit else None,
    }


@admin_router.get("/benchmarks/{user_id}", response_model=RecordsView)
async def benchmarks(
    user_id: str, db: DB, cursor: str | None = None, limit: int = Query(50, ge=1, le=100)
):
    return await event_page(db, user_id, "provider_benchmark", cursor, limit)


@router.get("/privacy/consent/history", response_model=RecordsView)
async def consent_history(
    user: CurrentUser, db: DB, cursor: str | None = None, limit: int = Query(50, ge=1, le=100)
):
    return await event_page(db, user.id, "consent_decision", cursor, limit)


@router.get("/jobs", response_model=JobListView)
async def jobs(
    user: CurrentUser, db: DB, cursor: str | None = None, limit: int = Query(20, ge=1, le=100)
):
    query = select(AuditRun).where(AuditRun.user_id == user.id)
    if cursor:
        prior = await owned(db, AuditRun, cursor, user.id)
        query = query.where(
            or_(
                AuditRun.created_at < prior.created_at,
                and_(AuditRun.created_at == prior.created_at, AuditRun.id < prior.id),
            )
        )
    rows = (
        await db.scalars(
            query.order_by(AuditRun.created_at.desc(), AuditRun.id.desc()).limit(limit + 1)
        )
    ).all()
    return {
        "items": [
            {
                "id": r.id,
                "kind": r.kind,
                "status": r.status,
                "steps": r.steps,
                "warnings": r.warnings,
                "cost_totals": r.cost_totals,
                "retry_budget": job_budget(r),
            }
            for r in rows[:limit]
        ],
        "next_cursor": rows[limit - 1].id if len(rows) > limit else None,
    }


@admin_router.post("/benchmarks/{user_id}", response_model=RecordView, status_code=201)
async def benchmark(
    user_id: str, body: BenchmarkInput, db: DB, actor: Annotated[str, Depends(admin_access)]
):
    if not await db.get(User, user_id):
        raise AppError("USER_NOT_FOUND", "Benchmark owner does not exist", 404)
    row = await record_benchmark(db, user_id, body, actor)
    await db.commit()
    return event_view(row)


@admin_router.post("/benchmarks/{benchmark_id}/revoke", response_model=RecordView)
async def revoke_benchmark(benchmark_id: str, db: DB):
    row = await db.get(EngineEvent, benchmark_id, with_for_update=True)
    if not row or row.kind != "provider_benchmark":
        raise AppError("BENCHMARK_NOT_FOUND", "Unknown provider benchmark", 404)
    row.data = {**row.data, "accepted": False, "revoked_at": now().isoformat()}
    await db.commit()
    return event_view(row)


@admin_router.get("/adapters", response_model=AdapterView)
async def adapters(db: DB):
    from app.core.config import get_settings

    settings = get_settings()
    routes = [
        config_view("provider-route:" + name, await configuration(db, "provider-route:" + name))
        for name in sorted(WORKLOADS)
    ]
    return {
        "adapters": [
            {
                "id": settings.llm_provider,
                "workloads": [
                    "analysis",
                    "vision",
                    "classification",
                    "brief",
                    "writing",
                    "memory",
                    "embedding",
                ],
                "configured": bool(
                    (
                        settings.openai_api_key
                        if settings.llm_provider == "openai"
                        else settings.openrouter_api_key
                    ).get_secret_value()
                ),
            },
            {
                "id": "apify",
                "workloads": ["acquisition_profile", "acquisition_reel", "acquisition_comment"],
                "configured": bool(settings.apify_token.get_secret_value()),
            },
            {
                "id": "speech",
                "provider": settings.transcription_provider,
                "configured": bool(
                    settings.local_speech_model
                    if settings.transcription_provider == "local"
                    else settings.transcription_model
                ),
            },
        ],
        "routes": routes,
        "secrets_exposed": False,
    }


@admin_router.put("/routes/{workload}", response_model=ConfigurationView)
async def route(
    workload: str, body: RouteInput, db: DB, actor: Annotated[str, Depends(admin_access)]
):
    row = await set_route(db, workload, body, actor)
    await db.commit()
    return config_view(row.key, row)


@admin_router.put("/platform-policies/{platform}", response_model=ConfigurationView)
async def policy(
    platform: Literal["instagram"],
    body: PolicyInput,
    db: DB,
    actor: Annotated[str, Depends(admin_access)],
):
    if body.expires_at <= now():
        raise AppError("POLICY_EXPIRED", "Policy expiry must be in the future", 422)
    row = await write_configuration(
        db,
        "platform-policy:" + platform,
        {**body.model_dump(mode="json", exclude={"expected_version"}), "actor": actor},
        body.expected_version,
    )
    await db.commit()
    return config_view(row.key, row)


@router.get("/engine/platform-policy", response_model=ConfigurationView)
async def get_policy(user: CurrentUser, db: DB):
    return config_view("platform-policy:instagram", await active_policy(db))


class ConsentPolicyInput(StrictInput):
    expected_version: int = Field(ge=0)
    document_reference: str = Field(min_length=1, max_length=300)
    processing_notice: str = Field(min_length=1, max_length=4000)
    collective_learning_notice: str = Field(min_length=1, max_length=4000)


@admin_router.put("/consent-policy", response_model=ConfigurationView)
async def consent_policy(body: ConsentPolicyInput, db: DB):
    row = await write_configuration(
        db, "consent_policy", body.model_dump(exclude={"expected_version"}), body.expected_version
    )
    await db.commit()
    return config_view(row.key, row)


@router.get("/privacy/consent", response_model=PrivacyView)
async def privacy(user: CurrentUser, db: DB):
    state, policy = await consent_state(db, user.id)
    return {
        "purposes": state,
        "policy": config_view("consent_policy", policy),
        "issued_report_policy": "Expired sources do not rewrite issued facts; account deletion removes private reports.",
    }


@router.post("/privacy/consent", response_model=RecordView, status_code=201)
async def privacy_decision(body: ConsentInput, user: CurrentUser, db: DB):
    await db.scalar(select(User).where(User.id == user.id).with_for_update())
    row = await set_consent(db, user.id, body)
    await db.commit()
    return event_view(row)


@router.post("/privacy/cleanup-expired", response_model=CleanupView)
async def privacy_cleanup(user: CurrentUser, db: DB):
    from app.services.privacy import cleanup_expired

    return await cleanup_expired(db, user.id)


@router.delete("/uploads/{upload_id}", response_model=AssetDeletionView)
async def remove_upload(upload_id: str, user: CurrentUser, db: DB, request: Request):
    from app.services.privacy import delete_upload

    lock = request.app.state.redis.lock(f"worker:user:{user.id}", timeout=60, blocking_timeout=1)
    if not await lock.acquire():
        raise AppError("ACCOUNT_BUSY", "Cancel active work before deleting the upload", 409)
    try:
        return await delete_upload(db, user.id, upload_id)
    finally:
        await lock.release()


@router.get("/learning/events", response_model=RecordsView)
async def events(
    user: CurrentUser, db: DB, cursor: str | None = None, limit: int = Query(50, ge=1, le=100)
):
    return await event_page(db, user.id, "learning_event", cursor, limit)


@router.post("/learning/displays", response_model=RecordView, status_code=201)
async def display(body: DisplayInput, user: CurrentUser, db: DB):
    from app.services.foundation_controls import require_processing

    await require_processing(db, user.id)
    await db.scalar(select(User).where(User.id == user.id).with_for_update())
    daily = await owned(db, DailySet, body.daily_set_id, user.id)
    key = "display:" + body.request_key
    row = await db.scalar(
        select(EngineEvent).where(EngineEvent.user_id == user.id, EngineEvent.event_key == key)
    )
    if row and row.subject_id != daily.id:
        raise AppError("IDEMPOTENCY_CONFLICT", "Display key already belongs to another set", 409)
    if not row:
        state, _ = await consent_state(db, user.id)
        row = EngineEvent(
            user_id=user.id,
            event_key=key,
            kind="learning_event",
            subject_id=daily.id,
            data={
                "version": "foundation-events-v1",
                "event": "display_confirmed",
                "platform": "instagram",
                "product_domain": "creator",
                "consent": state,
                "brief_id": daily.brief_id,
                "account_id": daily.account_id,
                "pooled_serving_enabled": False,
            },
        )
        db.add(row)
        await db.flush()
    await db.commit()
    return event_view(row)


async def usage_for(db, days, user_id=None, account_id=None):
    cutoff = now() - timedelta(days=days)
    query = select(EngineEvent).where(
        EngineEvent.kind == "operational_usage", EngineEvent.created_at >= cutoff
    )
    if user_id:
        query = query.where(EngineEvent.user_id == user_id)
    if account_id:
        query = query.where(EngineEvent.data["account_id"].as_string() == account_id)
    rows = (await db.scalars(query.order_by(EngineEvent.created_at.desc()).limit(10001))).all()
    measured = summarize_usage(rows[:10000])
    measured["scope"] = "truncated_sample" if len(rows) > 10000 else "observed_ledger_for_period"
    if len(rows) > 10000:
        measured["all_in_cost_usd"] = None
    return {
        "since": cutoff,
        "platform": "instagram",
        "account_id": account_id,
        "measured": measured,
        "truncated": len(rows) > 10000,
    }


@router.get("/operations/usage", response_model=UsageView)
async def own_usage(
    user: CurrentUser, db: DB, days: int = Query(7, ge=1, le=90), account_id: str | None = None
):
    return await usage_for(db, days, user.id, account_id)


@admin_router.get("/usage", response_model=UsageView)
async def admin_usage(
    db: DB,
    days: int = Query(7, ge=1, le=90),
    user_id: str | None = None,
    account_id: str | None = None,
):
    return await usage_for(db, days, user_id, account_id)


@admin_router.get("/deletion-queue", response_model=DeletionQueueView)
async def deletion_queue(db: DB):
    from sqlalchemy import func

    from app.models.engine import AssetCleanup

    pending, oldest, attempts = (
        await db.execute(
            select(
                func.count(AssetCleanup.id),
                func.min(AssetCleanup.created_at),
                func.max(AssetCleanup.attempts),
            )
        )
    ).one()
    return {
        "pending_assets": pending,
        "oldest_created_at": oldest,
        "maximum_attempts": attempts or 0,
    }


@admin_router.post("/deletion-queue/retry", response_model=DeletionQueueView)
async def retry_deletions(db: DB):
    from app.services.privacy import drain_asset_cleanup

    await drain_asset_cleanup(db)
    return await deletion_queue(db)


@admin_router.post("/cost-allocations", response_model=SharedCostView, status_code=201)
async def allocate_cost(body: SharedCostInput, db: DB):
    from app.services.engine_policy import fingerprint
    from app.services.foundation_events import usage_record

    # The globally versioned receipt prevents reallocation to a different user set
    # from charging a shared invoice twice.
    key = "cost-allocation:" + body.request_key
    prior = await configuration(db, key)
    digest = fingerprint(body.model_dump(mode="json"))
    if prior and prior.data["fingerprint"] != digest:
        raise AppError(
            "IDEMPOTENCY_CONFLICT", "Invoice allocation already has different input", 409
        )
    if not prior:
        await write_configuration(
            db,
            key,
            {"fingerprint": digest, "reference": body.reference, "cost_usd": body.cost_usd},
            0,
        )
        for allocation in body.allocations:
            if not await db.get(User, allocation.user_id):
                raise AppError("USER_NOT_FOUND", "An allocation owner does not exist", 404)
            usage_record(
                db,
                allocation.user_id,
                key,
                body.category,
                cost=body.cost_usd * allocation.fraction,
                reference=body.reference,
                allocation_fraction=allocation.fraction,
                success=True,
            )
        await db.commit()
    return {
        "reference": body.reference,
        "allocated_cost_usd": body.cost_usd,
        "allocation_count": len(body.allocations),
        "replayed": bool(prior),
    }


@router.get("/jobs/{job_id}", response_model=JobControlView)
async def job(job_id: str, user: CurrentUser, db: DB):
    from app.services.redaction import hide_leaders

    row = await owned(db, AuditRun, job_id, user.id)
    result = row.context.get("result")
    return {
        "id": row.id,
        "kind": row.kind,
        "status": row.status,
        "steps": row.steps,
        "warnings": row.warnings,
        "cost_totals": row.cost_totals,
        "retry_budget": job_budget(row),
        "result": await hide_leaders(db, user.id, result) if isinstance(result, dict) else None,
    }


@router.post("/jobs/{job_id}/cancel", response_model=JobControlView)
async def cancel_job(job_id: str, user: CurrentUser, db: DB, request: Request):
    from app.api.audits import cancel

    await cancel(job_id, user, db, request)
    return await job(job_id, user, db)


@router.post("/jobs/{job_id}/retry", response_model=JobControlView)
async def retry_job(
    job_id: str,
    user: CurrentUser,
    db: DB,
    request: Request,
    key: Annotated[
        str | None, Header(alias="Idempotency-Key", min_length=8, max_length=100)
    ] = None,
):
    from app.services.foundation_controls import require_processing
    from app.services.queue import safe_dispatch

    await require_processing(db, user.id)
    await db.scalar(select(User).where(User.id == user.id).with_for_update())
    row = await owned(db, AuditRun, job_id, user.id)
    await db.refresh(row, with_for_update=True)
    retry_key = "job-retry:" + (key or uid())
    prior = await db.scalar(
        select(EngineEvent).where(
            EngineEvent.user_id == user.id, EngineEvent.event_key == retry_key
        )
    )
    if prior:
        if prior.subject_id != row.id:
            raise AppError("IDEMPOTENCY_CONFLICT", "Retry key belongs to another job", 409)
        return await job(job_id, user, db)
    if row.status != "failed":
        raise AppError("JOB_NOT_RETRYABLE", "Only failed jobs can be retried", 409)
    count = row.context.get("manual_retries", 0)
    if count >= 3:
        raise AppError("JOB_RETRY_LIMIT", "Manual retry allowance is exhausted", 409)
    failed_step = next((k for k, v in row.steps.items() if v["status"] != "completed"), None)
    if not failed_step:
        raise AppError("JOB_NOT_RETRYABLE", "No unfinished step remains", 409)
    step_budgets = dict(row.context.get("step_manual_retries", {}))
    step_budgets[failed_step] = step_budgets.get(failed_step, 0) + 1
    row.context = {**row.context, "manual_retries": count + 1, "step_manual_retries": step_budgets}
    row.steps = {
        k: {**v, "status": "pending"} if v["status"] != "completed" else v
        for k, v in row.steps.items()
    }
    row.status, row.updated_at = "queued", now()
    db.add(
        EngineEvent(
            user_id=user.id,
            event_key=retry_key,
            kind="job_retry",
            subject_id=row.id,
            data={"attempt": count + 1},
        )
    )
    await db.commit()
    await safe_dispatch(request.app.state.redis, row)
    return await job(job_id, user, db)
