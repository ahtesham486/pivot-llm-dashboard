from fastapi import APIRouter, Request
from sqlalchemy import select

from app.api.deps import DB, CurrentUser, owned
from app.api.engine import Key, mutation
from app.core.errors import AppError
from app.models.engine import PublishingJob
from app.schemas.engine import PublishInput
from app.schemas.publishing_views import (
    PublishingApproval,
    PublishingCancellation,
    PublishingCapabilities,
    PublishingDetail,
    PublishingList,
)
from app.services.publishing import PublishingService

router = APIRouter(prefix="/publishing", tags=["Publishing"])


@router.post("/ideas/{idea_id}/approve", status_code=201, response_model=PublishingApproval)
async def approve(
    idea_id: str, body: PublishInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    async def write():
        row = await PublishingService(db, user.id).create(idea_id, body)
        return {
            "id": row.id,
            "status": row.status,
            "scheduled_at": row.scheduled_at,
            "approved_version": row.version,
            "mode": body.mode,
        }

    return await mutation(
        request, db, user.id, f"publish:approve:{idea_id}", key, body.model_dump(), write
    )


@router.get("/jobs", response_model=PublishingList)
async def jobs(user: CurrentUser, db: DB):
    rows = (
        await db.scalars(
            select(PublishingJob)
            .where(PublishingJob.user_id == user.id)
            .order_by(PublishingJob.scheduled_at.desc())
            .limit(100)
        )
    ).all()
    return {
        "items": [
            {
                "id": r.id,
                "idea_id": r.idea_id,
                "version": r.version,
                "status": r.status,
                "scheduled_at": r.scheduled_at,
                "error": r.data.get("error"),
                "platform_post_id": r.data.get("platform_post_id"),
            }
            for r in rows
        ]
    }


@router.get("/jobs/{job_id}", response_model=PublishingDetail)
async def job(job_id: str, user: CurrentUser, db: DB):
    row = await owned(db, PublishingJob, job_id, user.id)
    return {
        "id": row.id,
        "idea_id": row.idea_id,
        "version": row.version,
        "status": row.status,
        "scheduled_at": row.scheduled_at,
        "data": row.data,
    }


@router.post("/jobs/{job_id}/cancel", response_model=PublishingCancellation)
async def cancel(job_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    async def write():
        row = await owned(db, PublishingJob, job_id, user.id)
        if row.status == "published" or row.data.get("publish_attempted"):
            raise AppError(
                "PUBLICATION_ALREADY_SUBMITTED",
                "Submission already occurred; reconcile its result first",
                409,
            )
        row.status = "cancelled"
        return {"id": row.id, "status": "cancelled", "submitted": False}

    return await mutation(request, db, user.id, f"publish:cancel:{job_id}", key, {}, write)


@router.get("/capabilities", response_model=PublishingCapabilities)
async def capabilities(user: CurrentUser, db: DB):
    from app.models.engine import Capability
    from app.services.trial_capabilities import trial_capabilities

    rows = (await db.scalars(select(Capability).where(Capability.user_id == user.id))).all()
    return {
        "platform": "instagram",
        "capabilities": [{"name": r.name, "status": r.status, "proof": r.data} for r in rows],
        "missing_is_unproven": True,
        "trial": await trial_capabilities(db, user.id),
    }
