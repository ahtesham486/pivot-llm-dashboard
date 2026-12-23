"""Pivot v4 worker trigger/status routes (slice B): F044/F069/F077/F144.

Coordinator registers both routers under /api/v1, e.g.::

    from app.api.v4_workers import admin_router as v4_workers_admin_router
    from app.api.v4_workers import router as v4_workers_router
    app.include_router(v4_workers_router, prefix="/api/v1")
    app.include_router(v4_workers_admin_router, prefix="/api/v1")

Creator routes enqueue single-user ARQ jobs (202) and show own status;
admin routes (same ``admin_access`` dependency as other completion
routers) show global status and enqueue bounded batch jobs. Execution
itself lives in app/services/v4_workers.py; these routes never scrape or
call an LLM inline. Deterministic ARQ job ids make duplicate triggers
single-flight (``already_queued``), and the service claim/due/idempotency
checks make any duplicate execution safe.
"""

from typing import Literal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser
from app.core.errors import AppError
from app.models.completion import CompletionRecord
from app.services import completion_leaders as leaders
from app.services import v4_workers as svc

router = APIRouter(prefix="/workers-completion", tags=["Workers completion"])
admin_router = APIRouter(
    prefix="/admin/workers-completion",
    tags=["Administration"],
    dependencies=[Depends(admin_access)],
)

JobName = Literal["fingerprint_refresh", "own_comments", "external_comments"]


def _redis(request: Request):
    return getattr(request.app.state, "redis", None)


@router.get("/status")
async def own_status(db: DB, user: CurrentUser):
    return await svc.worker_status(db, user.id)


@router.post("/{job}/run", status_code=202)
async def run_own_job(job: JobName, request: Request, user: CurrentUser):
    function = svc.USER_JOBS[job]
    return await svc.enqueue_worker_job(
        _redis(request), function, user.id, job_id=f"v4:{function}:{user.id}"
    )


@router.post("/profile-analysis/{analysis_id}/execute", status_code=202)
async def execute_profile_analysis(
    analysis_id: str, request: Request, db: DB, user: CurrentUser
):
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == analysis_id,
            CompletionRecord.user_id == user.id,
            CompletionRecord.kind == leaders.K_PROFILE_ANALYSIS,
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Profile analysis not found", 404)
    function = svc.USER_JOBS["profile_analysis"]
    return await svc.enqueue_worker_job(
        _redis(request), function, user.id, analysis_id,
        job_id=f"v4:{function}:{analysis_id}",
    )


@admin_router.get("/status")
async def global_status(db: DB):
    return await svc.worker_status(db)


@admin_router.post("/{job}/run", status_code=202)
async def run_batch_job(
    job: Literal["fingerprint_refresh", "own_comments", "external_comments",
                 "profile_analysis"],
    request: Request,
):
    function = svc.BATCH_JOBS[job]
    return await svc.enqueue_worker_job(
        _redis(request), function, job_id=f"v4:batch:{function}"
    )


@admin_router.post("/users/{user_id}/{job}/run", status_code=202)
async def run_user_job(user_id: str, job: JobName, request: Request):
    function = svc.USER_JOBS[job]
    return await svc.enqueue_worker_job(
        _redis(request), function, user_id, job_id=f"v4:{function}:{user_id}"
    )
