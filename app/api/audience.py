from fastapi import APIRouter, Request
from sqlalchemy import select

from app.api.deps import DB, CurrentUser, owned
from app.api.engine import Key, engine_job, mutation
from app.models.engine import AudienceRequest, CommentRecord, EngineEvent
from app.models.entities import ContentIdea
from app.schemas.comments import CommentImport, RequestAction
from app.services.comments import CommentService

router = APIRouter(prefix="/audience", tags=["Audience Intelligence"])


@router.post("/posts/{post_id}/comments")
async def import_comments(
    post_id: str, body: CommentImport, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await mutation(
        request,
        db,
        user.id,
        f"comments:{post_id}"[:60],
        key,
        body.model_dump(),
        lambda: CommentService(db, user.id).ingest(post_id, body),
    )


@router.post("/posts/{post_id}/classify", status_code=202)
async def classify_comments(post_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    return await engine_job(request, db, user.id, "comments", {"post_id": post_id}, key)


@router.post("/posts/{post_id}/collect", status_code=202)
async def collect_comments(post_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    return await engine_job(request, db, user.id, "comments_collect", {"post_id": post_id}, key)


@router.delete("/comments/{comment_id}")
async def delete_comment(comment_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    async def write():
        row = await owned(db, CommentRecord, comment_id, user.id)
        row.deleted, row.text, row.classification = True, "", {}
        groups = (
            await db.scalars(select(AudienceRequest).where(AudienceRequest.user_id == user.id))
        ).all()
        for group in groups:
            if comment_id not in group.support_ids:
                continue
            group.support_ids = [i for i in group.support_ids if i != comment_id]
            remaining = (
                await db.scalars(
                    select(CommentRecord).where(
                        CommentRecord.id.in_(group.support_ids),
                        CommentRecord.user_id == user.id,
                        CommentRecord.deleted.is_(False),
                    )
                )
            ).all()
            count = len({r.account_pseudonym for r in remaining})
            group.data = {**group.data, "distinct_accounts": count}
            if count < 5:
                group.status = "insufficient_support"
        return {"deleted": True, "propagated": True}

    return await mutation(request, db, user.id, f"comment:delete:{comment_id}", key, {}, write)


@router.get("/requests")
async def requests(user: CurrentUser, db: DB):
    rows = (
        await db.scalars(
            select(AudienceRequest)
            .where(
                AudienceRequest.user_id == user.id, AudienceRequest.status != "insufficient_support"
            )
            .order_by(AudienceRequest.created_at.desc())
            .limit(100)
        )
    ).all()
    return {
        "items": [
            {
                "id": r.id,
                "topic": r.topic,
                "status": r.status,
                "distinct_accounts": r.data.get("distinct_accounts"),
            }
            for r in rows
        ]
    }


@router.post("/requests/{request_id}/actions")
async def request_action(
    request_id: str, body: RequestAction, user: CurrentUser, db: DB, request: Request, key: Key
):
    async def write():
        row = await owned(db, AudienceRequest, request_id, user.id)
        if body.answer_idea_id:
            await owned(db, ContentIdea, body.answer_idea_id, user.id)
        row.status = "answered" if body.action == "answered" else "open"
        row.data = {
            **row.data,
            "answer_events": [
                *row.data.get("answer_events", []),
                {
                    "action": body.action,
                    "idea_id": body.answer_idea_id,
                    "method": "creator_confirmation",
                },
            ],
        }
        db.add(
            EngineEvent(
                user_id=user.id,
                event_key=f"request:{key}",
                kind="request_" + body.action,
                subject_id=row.id,
                data={"idea_id": body.answer_idea_id},
            )
        )
        return {"id": row.id, "status": row.status}

    return await mutation(
        request, db, user.id, f"request:action:{request_id}", key, body.model_dump(), write
    )
