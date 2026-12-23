"""Stage 1 account, ingestion, baseline and matching controls."""

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import and_, or_, select

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser, owned
from app.api.engine import Key, engine_job
from app.core.errors import AppError
from app.models.engine import AccountSync, Capability, EngineEvent, IngestedPost
from app.models.entities import InstagramAccount, now
from app.schemas.ingestion import (
    AnalysisMigrationInput,
    MatchInput,
    MatchIntent,
    MatchIntentView,
    MatchView,
    PostList,
    SyncInput,
    SyncView,
)
from app.schemas.inputs import JobAccepted
from app.schemas.responses import ErrorResponse
from app.services.engine_policy import aware, fingerprint
from app.services.ingestion import PLATFORMS, IngestionService

router = APIRouter(
    tags=["Instagram Ingestion"],
    responses={k: {"model": ErrorResponse} for k in [401, 403, 404, 409, 422, 429, 502, 503]},
)


class PlatformEntry(BaseModel):
    id: str
    supported: bool
    connected: bool
    status: str
    capabilities: dict[str, str]
    account_id: str | None


class PlatformRegistry(BaseModel):
    items: list[PlatformEntry]
    launch_scope: str = "instagram_first"


class BaselineView(BaseModel):
    account_id: str
    provider_user_id: str
    pre_connection: dict[str, Any] | None = None
    rolling: dict[str, Any] | None = None
    growth_rate: dict[str, Any] | None = None
    first_8_weeks: dict[str, Any] | None = None
    historical_d7_reconstructed: bool = False


class SyncPreference(BaseModel):
    automatic_discovery: bool


@router.put("/instagram/sync-preferences", response_model=SyncPreference)
async def sync_preferences(body: SyncPreference, user: CurrentUser, db: DB):
    service = IngestionService(db, user.id)
    account = await service.account()
    state = await service.state(account)
    state.data = {**state.data, **body.model_dump()}
    await db.commit()
    return body


@router.get("/platforms", response_model=PlatformRegistry)
async def platforms(user: CurrentUser, db: DB):
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user.id))
    proofs = (await db.scalars(select(Capability).where(Capability.user_id == user.id))).all()
    caps = {
        p.name: p
        for p in proofs
        if account
        and p.platform == "instagram"
        and p.data.get("account_id") == account.id
        and p.data.get("provider_user_id") == account.ig_user_id
    }
    valid = bool(account and aware(account.expires_at) > now())
    state = (
        await db.scalar(
            select(AccountSync).where(
                AccountSync.user_id == user.id,
                AccountSync.account_id == account.id,
                AccountSync.provider_user_id == account.ig_user_id,
            )
        )
        if account
        else None
    )
    valid = valid and not (state and state.data.get("connection_status") == "reconnect_required")
    return {
        "items": [
            {
                "id": platform,
                "supported": platform == "instagram",
                "connected": bool(account) if platform == "instagram" else False,
                "status": (
                    state.data.get("connection_status", "connected") if state else "connected"
                )
                if platform == "instagram" and valid
                else "reconnect_required"
                if platform == "instagram" and account
                else "not_connected"
                if platform == "instagram"
                else "deferred_not_integrated",
                "capabilities": {
                    name: (
                        "proven"
                        if valid
                        and (name == "identity" or name in caps and caps[name].status == "proven")
                        else "unproven"
                    )
                    for name in [
                        "identity",
                        "media",
                        "metrics",
                        "comments",
                        "stories",
                        "leaders",
                        "trends",
                    ]
                }
                if platform == "instagram"
                else {},
                "account_id": account.id if platform == "instagram" and account else None,
            }
            for platform in PLATFORMS
        ]
    }


@router.get("/instagram/sync", response_model=SyncView)
async def sync_state(user: CurrentUser, db: DB):
    service = IngestionService(db, user.id)
    account = await service.account()
    row = await db.scalar(
        select(AccountSync).where(
            AccountSync.user_id == user.id,
            AccountSync.account_id == account.id,
            AccountSync.provider_user_id == account.ig_user_id,
        )
    )
    posts = await service.posts(account)
    statuses = {
        state: sum(p.data.get("analysis_state") == state for p in posts)
        for state in ["pending", "complete", "metadata_only", "failed"]
    }
    return {
        "account_id": account.id,
        "provider_user_id": account.ig_user_id,
        "status": "reconnect_required"
        if aware(account.expires_at) <= now()
        else row.data.get("connection_status", "connected")
        if row
        else "not_synced",
        "data": {**(row.data if row else {}), "analysis_counts": statuses, "posts": len(posts)},
    }


@router.post("/instagram/sync", status_code=202, response_model=JobAccepted)
async def synchronize(body: SyncInput, user: CurrentUser, db: DB, request: Request, key: Key):
    return await engine_job(
        request, db, user.id, "instagram_sync", {"input": body.model_dump()}, key
    )


@router.get("/instagram/posts", response_model=PostList)
async def posts(
    user: CurrentUser, db: DB, cursor: str | None = None, limit: int = Query(50, ge=1, le=100)
):
    account = await IngestionService(db, user.id).account()
    query = select(IngestedPost).where(
        IngestedPost.user_id == user.id,
        IngestedPost.account_id == account.id,
        IngestedPost.provider_user_id == account.ig_user_id,
    )
    if cursor:
        prior = await owned(db, IngestedPost, cursor, user.id)
        if (prior.account_id, prior.provider_user_id) != (account.id, account.ig_user_id):
            raise AppError("CURSOR_CONTEXT_CHANGED", "Use a cursor from the current account", 409)
        query = query.where(
            or_(
                IngestedPost.published_at < prior.published_at,
                and_(IngestedPost.published_at == prior.published_at, IngestedPost.id < prior.id),
            )
        )
    rows = (
        await db.scalars(
            query.order_by(IngestedPost.published_at.desc(), IngestedPost.id.desc()).limit(
                limit + 1
            )
        )
    ).all()
    return {
        "items": [
            {
                "id": r.id,
                "media_id": r.media_id,
                "format": r.format,
                "published_at": r.published_at,
                "data": r.data,
            }
            for r in rows[:limit]
        ],
        "next_cursor": rows[limit - 1].id if len(rows) > limit else None,
    }


@router.post("/instagram/posts/{post_id}/analyze", status_code=202, response_model=JobAccepted)
async def analyze(post_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    post = await owned(db, IngestedPost, post_id, user.id)
    account = await IngestionService(db, user.id).account()
    if (post.account_id, post.provider_user_id) != (account.id, account.ig_user_id):
        raise AppError("ACCOUNT_CONTEXT_CHANGED", "Select a post from the current account", 409)
    return await engine_job(
        request, db, user.id, "ingest_content", {"ingested_post_id": post.id}, key
    )


@router.get("/instagram/baselines", response_model=BaselineView)
async def baselines(user: CurrentUser, db: DB):
    account = await IngestionService(db, user.id).account()
    row = await db.scalar(
        select(AccountSync).where(
            AccountSync.user_id == user.id,
            AccountSync.account_id == account.id,
            AccountSync.provider_user_id == account.ig_user_id,
        )
    )
    data = row.data if row else {}
    return {
        "account_id": account.id,
        "provider_user_id": account.ig_user_id,
        "pre_connection": data.get("pre_connection_baseline"),
        "rolling": data.get("rolling_baseline"),
        "growth_rate": data.get("growth_rate_reference"),
        "first_8_weeks": data.get("first_8_week_reference"),
    }


class MigrationReceipt(BaseModel):
    queued: int
    target_revision: str


@router.post(
    "/instagram/posts/{post_id}/extract-caption", status_code=202, response_model=JobAccepted
)
async def extract_caption(post_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    post = await owned(db, IngestedPost, post_id, user.id)
    account = await IngestionService(db, user.id).account()
    if (post.account_id, post.provider_user_id) != (account.id, account.ig_user_id):
        raise AppError("ACCOUNT_CONTEXT_CHANGED", "Select a current account post", 409)
    return await engine_job(
        request,
        db,
        user.id,
        "caption_extract",
        {"ingested_post_id": post.id, "caption_fingerprint": post.data["caption_fingerprint"]},
        key,
    )


@router.post(
    "/admin/instagram/{user_id}/analysis-migrations",
    response_model=MigrationReceipt,
    dependencies=[Depends(admin_access)],
)
async def migrate_analysis(user_id: str, body: AnalysisMigrationInput, db: DB, request: Request):
    from app.services.queue import create_job

    service = IngestionService(db, user_id, request.app.state.redis)
    account = await service.account()
    rows = await service.posts(account)
    count = 0
    for row in [
        r
        for r in rows
        if r.data.get("availability") == "active" and r.data.get("admission") == "full_analysis"
    ][:50]:
        if row.data.get("analysis_revision") == body.target_revision:
            continue
        key = "migration-admission:" + fingerprint([row.id, body.target_revision])
        if await db.scalar(
            select(EngineEvent.id).where(
                EngineEvent.user_id == user_id, EngineEvent.event_key == key
            )
        ):
            continue
        row.data = {
            **row.data,
            "analysis_revision": body.target_revision,
            "analysis_state": "pending",
        }
        job = await create_job(
            db,
            request.app.state.redis,
            user_id,
            "engine",
            {"action": "ingest_content", "ingested_post_id": row.id, "ingestion_admission": True},
            commit=False,
        )
        db.add(
            EngineEvent(
                user_id=user_id,
                event_key=key,
                kind="analysis_migration",
                subject_id=row.id,
                data={"job_id": job.id, "target_revision": body.target_revision},
            )
        )
        count += 1
    await db.commit()
    return {"queued": count, "target_revision": body.target_revision}


@router.post("/publications/match-intents", status_code=201, response_model=MatchIntentView)
async def publication_intent(
    body: "MatchIntent", user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.api.engine import mutation
    from app.services.attribution import intent

    return await mutation(
        request,
        db,
        user.id,
        "match-intent",
        key,
        body.model_dump(),
        lambda: intent(db, user.id, body),
    )


@router.post("/publications/{publication_id}/match", response_model=MatchView)
async def publication_match(
    publication_id: str, body: MatchInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.api.engine import mutation
    from app.services.attribution import match

    return await mutation(
        request,
        db,
        user.id,
        "match:" + publication_id,
        key,
        body.model_dump(),
        lambda: match(db, user.id, publication_id, body.confirm_inference),
    )
