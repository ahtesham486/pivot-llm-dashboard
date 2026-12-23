"""Durable disk deletion. Never retain content inside deletion receipts."""

import re
from typing import Any

from sqlalchemy import delete, select

from app.models.engine import AssetCleanup, DraftReview, EngineEvent, MediaUpload, SourceEvidence
from app.models.entities import now
from app.services.uploads import upload_path

# --- Retention policy (client spec) -----------------------------------------
RAW_MEDIA_RETENTION_DAYS = 30
IDENTIFIABLE_COMMENT_RETENTION_DAYS = 90
DRAFT_REVIEW_RETENTION_DAYS = 30

RETENTION_POLICY = {
    "raw_media_days": RAW_MEDIA_RETENTION_DAYS,
    "identifiable_comments_days": IDENTIFIABLE_COMMENT_RETENTION_DAYS,
    "draft_reviews_days": DRAFT_REVIEW_RETENTION_DAYS,
}

# Disconnect (not account deletion): platform-acquired records are deleted,
# user-created work (ideas, plans, daily sets, saved drafts) is preserved.
DISCONNECT_DELETE_MODELS = (
    "AudienceRequest",
    "CommentRecord",
    "SourceEvidence",
    "Capability",
    "Reel",
    "Influencer",
    "ScrapeCache",
    "InstagramAccount",
)
DISCONNECT_PRESERVE_MODELS = (
    "ContentIdea",
    "IdeaVersion",
    "PlanSlot",
    "DailySet",
    "DraftReview",
    "CreatorProfile",
)


def retention_cutoffs(instant):
    """Pure helper: expiry cutoffs for each retention class at ``instant``."""
    from datetime import timedelta

    return {
        "raw_media": instant - timedelta(days=RAW_MEDIA_RETENTION_DAYS),
        "identifiable_comments": instant
        - timedelta(days=IDENTIFIABLE_COMMENT_RETENTION_DAYS),
        "draft_reviews": instant - timedelta(days=DRAFT_REVIEW_RETENTION_DAYS),
    }


def disconnect_deletion_plan():
    """What a platform disconnect deletes vs preserves (never user work)."""
    return {
        "delete": list(DISCONNECT_DELETE_MODELS),
        "preserve": list(DISCONNECT_PRESERVE_MODELS),
    }


async def disconnect_platform_data(db, user_id):
    """Delete platform-acquired records on disconnect; preserve user work.

    Same rows/order the Instagram disconnect endpoint always deleted;
    account deletion / provider data-deletion callbacks purge more.
    """
    from app.models.engine import AudienceRequest, Capability, CommentRecord
    from app.models.entities import Influencer, InstagramAccount, Reel, ScrapeCache

    for model in (
        AudienceRequest,
        CommentRecord,
        SourceEvidence,
        Capability,
        Reel,
        Influencer,
        ScrapeCache,
        InstagramAccount,
    ):
        await db.execute(delete(model).where(model.user_id == user_id))
    await db.commit()
    return disconnect_deletion_plan()


async def purge_identity_caches(redis, user_id, usernames):
    import json

    from app.core.errors import AppError
    from app.core.security import decode

    for prefix in ("oauth:", "oauth_session:", "auth_session:"):
        async for key in redis.scan_iter(match=prefix + "*", count=100):
            value = await redis.get(key)
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            remove = value == user_id if prefix == "oauth:" else value in usernames
            if prefix == "auth_session:" and value:
                try:
                    payload = json.loads(value)
                    remove = decode(payload["access_token"], "access")["sub"] == user_id
                except (ValueError, KeyError, TypeError, AppError):
                    remove = False
            if remove:
                await redis.delete(key)


def references(value, needles):
    if isinstance(value, str):
        return value in needles or bool(
            set(
                re.findall(
                    r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}|[0-9a-fA-F]{64}", value
                )
            )
            & needles
        )
    if isinstance(value, dict):
        return any(references(v, needles) for v in value.values())
    if isinstance(value, list):
        return any(references(v, needles) for v in value)
    return False


async def delete_upload(db, user_id, upload_id):
    from app.api.deps import owned
    from app.core.errors import AppError
    from app.models.engine import CreatorProfile, EngineRequest
    from app.models.entities import AuditRun, User, UserMemory, UserSummary

    await db.scalar(select(User).where(User.id == user_id).with_for_update())
    upload = await owned(db, MediaUpload, upload_id, user_id)
    running = await db.scalar(
        select(AuditRun.id)
        .where(AuditRun.user_id == user_id, AuditRun.status == "running")
        .limit(1)
    )
    if running:
        raise AppError("ACCOUNT_BUSY", "Cancel active processing before deleting an asset", 409)
    await queue_asset_cleanup(db, [upload])
    from app.models.engine import (
        AccountSync,
        DailySet,
        IdeaState,
        IdeaVersion,
        IngestedPost,
        IntelligenceBrief,
        PlanSlot,
    )
    from app.models.entities import Base, ContentIdea, uid

    needles = {upload.id, upload.fingerprint, upload.storage_key, upload.storage_key.split(".")[0]}
    definitions: list[tuple[Any, list[str]]] = [
        (AuditRun, ["context"]),
        (SourceEvidence, ["data"]),
        (IngestedPost, ["data"]),
        (AccountSync, ["data"]),
        (IntelligenceBrief, ["data"]),
        (DailySet, ["data", "brief_id"]),
        (IdeaVersion, ["data", "evidence_snapshot", "idea_id"]),
        (IdeaState, ["metadata_json", "idea_id"]),
        (ContentIdea, ["data", "run_id"]),
        (DraftReview, ["data", "idea_id"]),
        (EngineEvent, ["data", "subject_id"]),
        (EngineRequest, ["result"]),
        (UserMemory, ["source"]),
    ]
    # Follow IDs to a fixed point, including references added by a later model in
    # the list. A single pass can leave a frozen brief or version behind.
    records = {
        model: (await db.scalars(select(model).where(model.user_id == user_id))).all()
        for model, _ in definitions
    }
    selected: dict[Any, set[str]] = {model: set() for model, _ in definitions}
    changed = True
    while changed:
        changed = False
        for model, fields in definitions:
            for row in records[model]:
                if row.id in selected[model]:
                    continue
                if isinstance(row, EngineEvent) and row.kind in {
                    "operational_usage",
                    "consent_decision",
                    "provider_benchmark",
                    "source_deletion",
                }:
                    continue
                if row.id in needles or any(
                    references(getattr(row, field), needles) for field in fields
                ):
                    selected[model].add(row.id)
                    needles.add(row.id)
                    if isinstance(row, IdeaVersion):
                        needles.add(row.idea_id)  # Never leave a broken current-version pointer.
                    changed = True
    table_order = {table.name: index for index, table in enumerate(Base.metadata.sorted_tables)}
    if selected[ContentIdea]:
        slots = (
            await db.scalars(
                select(PlanSlot).where(
                    PlanSlot.user_id == user_id, PlanSlot.idea_id.in_(selected[ContentIdea])
                )
            )
        ).all()
        for slot in slots:
            slot.generation_state, slot.error = "failed", "SOURCE_DELETED"
            slot.production_status = "idea_ready"
    for model in sorted(selected, key=lambda m: table_order[m.__tablename__], reverse=True):
        if selected[model]:
            await db.execute(
                delete(model).where(model.user_id == user_id, model.id.in_(selected[model]))
            )
    removed = sum(len(ids) for ids in selected.values())
    db.add(
        EngineEvent(
            user_id=user_id,
            event_key="source-deletion:" + uid(),
            kind="source_deletion",
            data={"ids": sorted(needles), "version": "privacy-source-invalidation-v1"},
        )
    )
    # A synthesized summary may contain a removed memory; rebuild from remaining
    # facts on the next memory refresh rather than retain an untraceable copy.
    await db.execute(delete(UserSummary).where(UserSummary.user_id == user_id))
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    if profile and profile.data.get("photo_upload_id") == upload.id:
        profile.data = {**profile.data, "photo_upload_id": None}
    await db.delete(upload)
    await db.commit()
    await drain_asset_cleanup(db)
    pending = await db.scalar(
        select(AssetCleanup.id).where(AssetCleanup.storage_key == upload.storage_key)
    )
    return {
        "upload_id": upload.id,
        "status": "deleted",
        "derived_rows": removed,
        "disk_cleanup_pending": pending is not None,
    }


async def assert_sources_live(db, user_id, evidence):
    from app.core.errors import AppError

    rows = (
        await db.scalars(
            select(EngineEvent).where(
                EngineEvent.user_id == user_id, EngineEvent.kind == "source_deletion"
            )
        )
    ).all()
    removed = {key for row in rows for key in row.data.get("ids", [])}
    if removed and references(evidence, removed):
        raise AppError("SOURCE_DELETED", "Refresh the brief after source deletion", 409)


async def queue_asset_cleanup(db, uploads):
    for upload in uploads:
        pending = await db.scalar(
            select(AssetCleanup).where(AssetCleanup.storage_key == upload.storage_key)
        )
        if not pending:
            db.add(AssetCleanup(storage_key=upload.storage_key))


async def drain_asset_cleanup(db):
    rows = (
        await db.scalars(
            select(AssetCleanup)
            .order_by(AssetCleanup.created_at)
            .limit(100)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for row in rows:
        try:
            path = upload_path(row.storage_key)
            path.unlink(missing_ok=True)
            path.with_suffix(".speech.wav").unlink(missing_ok=True)
            await db.delete(row)
        except OSError:
            row.attempts += 1
            row.last_error = "LOCAL_ASSET_DELETE_FAILED"
    await db.commit()


async def cleanup_expired(db, user_id=None):
    from app.models.entities import ScrapeCache

    query = select(MediaUpload).where(
        MediaUpload.expires_at <= now(), MediaUpload.status.not_in(["profile_photo", "saved_draft"])
    )
    if user_id:
        query = query.where(MediaUpload.user_id == user_id)
    rows = (await db.scalars(query)).all()
    saved_query = select(DraftReview).where(DraftReview.saved.is_(True))
    if user_id:
        saved_query = saved_query.where(DraftReview.user_id == user_id)
    saved = (await db.scalars(saved_query)).all()
    saved_uploads = {r.data.get("source_upload_id") for r in saved}
    rows = [r for r in rows if r.id not in saved_uploads]
    await queue_asset_cleanup(db, rows)
    for row in rows:
        await db.delete(row)
    removed = 0
    cleanup_models: list[tuple[Any, list[Any]]] = [
        (DraftReview, [DraftReview.expires_at <= now(), DraftReview.saved.is_(False)]),
        (ScrapeCache, [ScrapeCache.expires_at <= now()]),
    ]
    for model, conditions in cleanup_models:
        stmt = delete(model).where(*conditions)
        if user_id:
            stmt = stmt.where(model.user_id == user_id)
        result = await db.execute(stmt)
        removed += result.rowcount
    # Identifiable comments expire after 90 days (client retention spec).
    from app.models.engine import CommentRecord

    comment_stmt = delete(CommentRecord).where(
        CommentRecord.created_at <= retention_cutoffs(now())["identifiable_comments"]
    )
    if user_id:
        comment_stmt = comment_stmt.where(CommentRecord.user_id == user_id)
    comments_deleted = (await db.execute(comment_stmt)).rowcount
    removed += comments_deleted
    sources = select(SourceEvidence).where(
        SourceEvidence.expires_at <= now(), SourceEvidence.eligible.is_(True)
    )
    if user_id:
        sources = sources.where(SourceEvidence.user_id == user_id)
    evidence = (await db.scalars(sources)).all()
    for item in evidence:
        item.eligible = False
    # Delete expired model caches containing private source observations.
    events_query = select(EngineEvent).where(
        EngineEvent.kind.in_(["visual_asset", "visual_sequence", "visual_result", "content_understanding"])
    )
    if user_id:
        events_query = events_query.where(EngineEvent.user_id == user_id)
    from datetime import datetime, timedelta

    from app.services.engine_policy import aware

    for item in (await db.scalars(events_query)).all():
        expiry = item.data.get("expires_at")
        if aware(item.created_at) <= now() - timedelta(days=30) or (
            expiry and aware(datetime.fromisoformat(expiry)) <= now()
        ):
            await db.delete(item)
            removed += 1
    # Unsaved draft text can also live in resumable job checkpoints/results.
    # Removing the review row alone would leave a private transcript copy behind.
    from app.models.entities import AuditRun

    expired_runs = select(AuditRun).where(
        AuditRun.created_at <= now() - timedelta(days=30),
        AuditRun.kind == "engine",
        AuditRun.status.in_(["completed", "failed", "cancelled"]),
    )
    if user_id:
        expired_runs = expired_runs.where(AuditRun.user_id == user_id)
    saved_ids = {r.id for r in saved}
    for run in (await db.scalars(expired_runs)).all():
        if run.context.get("action") in {
            "pre_post",
            "pre_post_upload",
            "transcribe_upload",
            "visual_review",
        }:
            if (run.context.get("result") or {}).get("review_id") not in saved_ids:
                await db.delete(run)
                removed += 1
    await db.commit()
    await drain_asset_cleanup(db)
    return {
        "uploads": len(rows),
        "derived_rows": removed,
        "source_evidence_disabled": len(evidence),
        "comments_deleted": comments_deleted,
        "retention_policy": dict(RETENTION_POLICY),
    }
