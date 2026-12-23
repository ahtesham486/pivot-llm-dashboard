from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from app.api.creator import accepted
from app.api.deps import DB, CurrentUser, owned
from app.models.entities import ContentIdea, IdeaFeedback, UserMemory, UserSummary, now
from app.schemas.inputs import FeedbackInput, JobAccepted, MemoryPatch, RecommendationInput
from app.services.llm import LLMClient
from app.services.memory import MemoryService
from app.services.queue import create_job, safe_dispatch

router = APIRouter(tags=["Memory"])


@router.get("/memory")
async def memories(
    user: CurrentUser, db: DB, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)
):
    rows = (
        await db.scalars(
            select(UserMemory)
            .where(UserMemory.user_id == user.id, UserMemory.superseded_by.is_(None))
            .order_by(UserMemory.updated_at.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "content": row.content,
            "importance": row.importance,
            "source": row.source,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
        for row in rows
    ]


@router.get("/memory/summary")
async def summary(user: CurrentUser, db: DB):
    item = await db.scalar(select(UserSummary).where(UserSummary.user_id == user.id))
    return {"summary": item.content if item else ""}


@router.patch("/memory/{memory_id}")
async def update_memory(
    memory_id: str, body: MemoryPatch, user: CurrentUser, db: DB, request: Request
):
    async with request.app.state.redis.lock(
        f"api:user:{user.id}", timeout=30, blocking_timeout=5
    ):
        item = await owned(db, UserMemory, memory_id, user.id)
        item.content, item.importance, item.source = body.content, body.importance, "user_edit"
        item.embedding, item.updated_at = None, now()
        await db.commit()
        await MemoryService(db, user.id, LLMClient(db, user.id)).rebuild_summary()
    return {"id": item.id, "content": item.content, "importance": item.importance}


@router.delete("/memory/{memory_id}", status_code=204)
async def delete_memory(memory_id: str, user: CurrentUser, db: DB, request: Request):
    async with request.app.state.redis.lock(
        f"api:user:{user.id}", timeout=30, blocking_timeout=5
    ):
        await db.delete(await owned(db, UserMemory, memory_id, user.id))
        await db.commit()
        await MemoryService(db, user.id, LLMClient(db, user.id)).rebuild_summary()


@router.post("/content-ideas/{idea_id}/feedback", status_code=202)
async def feedback(idea_id: str, body: FeedbackInput, user: CurrentUser, db: DB, request: Request):
    idea = await owned(db, ContentIdea, idea_id, user.id)
    run = await create_job(
        db,
        request.app.state.redis,
        user.id,
        "memory",
        {"idea": idea.data, "feedback": body.model_dump(), "source": "feedback"},
        commit=False,
    )
    item = IdeaFeedback(user_id=user.id, idea_id=idea.id, data=body.model_dump())
    db.add(item)
    await db.commit()
    await safe_dispatch(request.app.state.redis, run)
    return {"feedback_id": item.id, "memory_job_id": run.id, "status": run.status}


@router.post("/recommendations", response_model=JobAccepted, status_code=202)
async def recommendations(body: RecommendationInput, user: CurrentUser, db: DB, request: Request):
    return accepted(
        await create_job(db, request.app.state.redis, user.id, "recommendations", body.model_dump())
    )
