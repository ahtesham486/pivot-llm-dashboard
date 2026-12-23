"""Frontend-facing Creator API. All sensitive writes are server-authoritative."""

import asyncio
import json
from datetime import date
from typing import Annotated, Literal

from argon2.exceptions import VerificationError
from fastapi import APIRouter, File, Header, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.auth import Tokens, auth_limit, issue
from app.api.deps import DB, CurrentUser, owned
from app.core.errors import AppError
from app.core.security import passwords
from app.models.engine import (
    ContentPlan,
    CreatorProfile,
    DraftReview,
    EngineEvent,
    EngineRequest,
    IdeaState,
    PlanSlot,
    SourceEvidence,
)
from app.models.entities import ContentIdea, InstagramAccount, User, now, uid
from app.schemas.daily_views import DailySetView
from app.schemas.engine import (
    CreatorProfileInput,
    DraftInput,
    DraftUploadInput,
    ExtendPlanInput,
    HookSelectionInput,
    IdeaActionInput,
    IdeaEditInput,
    IterateInput,
    LockInput,
    LoginInput,
    MergeInput,
    ObservationInput,
    OnboardingProgressInput,
    PlanInput,
    PublicationInput,
    RegisterInput,
    RestoreInput,
    ScheduleInput,
    SlotGenerateInput,
    SlotPatchInput,
    SteeringPreferenceInput,
)
from app.schemas.identity import CreatorProfileView
from app.schemas.ingestion import ObservationReceipt, OnboardingView, PublicationReceipt
from app.schemas.inputs import JobAccepted
from app.services.engine_policy import POLICY_VERSION, aware, fingerprint, format_scores, freshness
from app.services.generation import GenerationService
from app.services.planner import PlannerService
from app.services.queue import create_job, safe_dispatch
from app.services.versions import VersionService

router = APIRouter(tags=["Creator Engine"])
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=100)]


@router.get("/content-ideas/{idea_id}/export")
async def export_idea(
    idea_id: str,
    user: CurrentUser,
    db: DB,
    version: int = Query(ge=1),
    format: Literal["json", "markdown", "pdf"] = "json",
    section: Literal["full", "brief", "script", "slides"] = "full",
):
    from fastapi.responses import Response

    from app.models.engine import IdeaVersion
    from app.services.exports import export_content, markdown_export

    await owned(db, ContentIdea, idea_id, user.id)
    await VersionService(db, user.id).state(idea_id)
    saved = await db.scalar(
        select(IdeaVersion).where(
            IdeaVersion.user_id == user.id,
            IdeaVersion.idea_id == idea_id,
            IdeaVersion.number == version,
        )
    )
    if saved is None:
        raise AppError("VERSION_NOT_FOUND", "Select a saved content version", 404)
    data = export_content(saved, section)
    await db.commit()
    if format == "json":
        return data
    if format == "pdf":
        from starlette.concurrency import run_in_threadpool

        from app.services.pdf_exports import render_content_pdf

        return Response(
            await run_in_threadpool(render_content_pdf, data),
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="content-{idea_id}-v{version}.pdf"',
                "Cache-Control": "private, no-store",
            },
        )
    return Response(
        markdown_export(data),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="content-{idea_id}-v{version}.md"',
            "Cache-Control": "private, no-store",
        },
    )


@router.post("/uploads", status_code=201)
async def upload(file: Annotated[UploadFile, File()], user: CurrentUser, db: DB, request: Request):
    from app.services.uploads import save_upload

    async with request.app.state.redis.lock(
        f"api:user:{user.id}", timeout=120, blocking_timeout=5
    ):
        row = await save_upload(db, user.id, file)
        await db.commit()
        return {
            "id": row.id,
            "mime_type": row.mime_type,
            "size_bytes": row.size_bytes,
            "expires_at": row.expires_at,
            "transcription_required": row.mime_type.startswith(("audio/", "video/")),
        }


@router.get("/uploads/{upload_id}")
async def uploaded_file(upload_id: str, user: CurrentUser, db: DB):
    from fastapi.responses import FileResponse

    from app.models.engine import MediaUpload
    from app.services.engine_policy import aware
    from app.services.uploads import upload_path

    row = await owned(db, MediaUpload, upload_id, user.id)
    if row.status not in {"profile_photo", "saved_draft"} and aware(row.expires_at) <= now():
        raise AppError("UPLOAD_EXPIRED", "Upload expired", 410)
    path = upload_path(row.storage_key)
    if not path.is_file():
        raise AppError("ASSET_UNAVAILABLE", "Upload file is unavailable", 404)
    return FileResponse(
        path,
        media_type=row.mime_type,
        filename=path.name,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.post("/uploads/{upload_id}/transcription", status_code=202, response_model=JobAccepted)
async def transcribe_upload(upload_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    from app.models.engine import MediaUpload
    from app.services.engine_policy import aware

    row = await owned(db, MediaUpload, upload_id, user.id)
    if row.status != "saved_draft" and aware(row.expires_at) <= now():
        raise AppError("UPLOAD_EXPIRED", "Upload expired", 410)
    if row.mime_type.startswith("image/"):
        raise AppError("VISUAL_ANALYSIS_DISABLED", "Images do not contain a speech transcript", 409)
    return await engine_job(
        request, db, user.id, "transcribe_upload", {"upload_id": upload_id}, key
    )


@router.post(
    "/content-ideas/{idea_id}/pre-post/upload", status_code=202, response_model=JobAccepted
)
async def draft_upload(
    idea_id: str, body: "DraftUploadInput", user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.models.engine import MediaUpload

    await owned(db, ContentIdea, idea_id, user.id)
    from app.models.engine import IdeaVersion
    from app.services.engine_policy import aware

    row = await owned(db, MediaUpload, body.upload_id, user.id)
    if row.status != "saved_draft" and aware(row.expires_at) <= now():
        raise AppError("UPLOAD_EXPIRED", "Upload expired", 410)
    await VersionService(db, user.id).state(idea_id)
    if not await db.scalar(
        select(IdeaVersion.id).where(
            IdeaVersion.idea_id == idea_id,
            IdeaVersion.user_id == user.id,
            IdeaVersion.number == body.version,
        )
    ):
        raise AppError("VERSION_NOT_FOUND", "Assigned version does not exist", 404)
    return await engine_job(
        request,
        db,
        user.id,
        "pre_post_upload",
        {"idea_id": idea_id, "input": body.model_dump()},
        key,
    )


async def mutation(
    request, db, user_id, operation, key, payload, callback, *, lock_timeout: int = 120
):
    digest = fingerprint(payload)
    # API mutations must NOT share worker:user locks. Instagram ingest can hold
    # that key for minutes and would otherwise block onboarding ("Start Analysis"
    # → onboarding progress) with RESOURCE_BUSY.
    async with request.app.state.redis.lock(
        f"api:user:{user_id}", timeout=lock_timeout, blocking_timeout=25
    ):
        await db.scalar(select(User).where(User.id == user_id).with_for_update())
        record = await db.scalar(
            select(EngineRequest).where(
                EngineRequest.user_id == user_id,
                EngineRequest.operation == operation,
                EngineRequest.request_key == key,
            )
        )
        if record:
            if record.fingerprint != digest:
                raise AppError("IDEMPOTENCY_CONFLICT", "Key was used with different input", 409)
            return record.result
        result = await callback()
        self_result = result.model_dump(mode="json") if hasattr(result, "model_dump") else result
        self_result = __import__("json").loads(__import__("json").dumps(self_result, default=str))
        db.add(
            EngineRequest(
                user_id=user_id,
                operation=operation,
                request_key=key,
                fingerprint=digest,
                result=self_result,
            )
        )
        await db.commit()
        return self_result


async def engine_job(request, db, user_id, action, context, key):
    async def create():
        run = await create_job(
            db,
            request.app.state.redis,
            user_id,
            "engine",
            {"action": action, "request_key": key, **context},
            commit=False,
        )
        return {"job_id": run.id, "status": run.status}

    operation = f"job:{action}"
    if action == "daily3":
        # Scope the idempotency record to the creator-local day. Previously a
        # stable client Idempotency-Key replayed day 1's completed job forever,
        # so Daily 3 silently never generated again on subsequent days.
        from zoneinfo import ZoneInfo

        from app.models.engine import CreatorProfile
        from app.models.entities import now as _now

        profile = await db.scalar(
            select(CreatorProfile).where(CreatorProfile.user_id == user_id)
        )
        zone = ZoneInfo(profile.timezone if profile else "Europe/London")
        platform = str(context.get("platform") or "instagram").lower()
        operation = f"job:daily3:{_now().astimezone(zone).date()}:{platform}"
    result = await mutation(request, db, user_id, operation, key, context, create)
    from app.models.entities import AuditRun

    run = await db.get(AuditRun, result["job_id"])
    await safe_dispatch(request.app.state.redis, run)
    return result


@router.post("/auth/register", response_model=Tokens, status_code=201)
async def register(body: RegisterInput, request: Request, db: DB):
    await auth_limit(request)
    user = User(
        username=f"creator_{uid().replace('-', '')[:20]}",
        email=body.email,
        password_hash=passwords.hash(body.password),
    )
    db.add(user)
    try:
        await db.flush()
        db.add(
            CreatorProfile(
                user_id=user.id,
                timezone=body.timezone,
                consent_version=body.consent_version,
                data={"first_name": body.first_name, "last_name": body.last_name},
            )
        )
        return await issue(db, user.id, user.username)
    except IntegrityError:
        await db.rollback()
        raise AppError("ACCOUNT_EXISTS", "An account with this email already exists", 409) from None


@router.post("/auth/login", response_model=Tokens)
async def login(body: LoginInput, request: Request, db: DB):
    await auth_limit(request)
    user = await db.scalar(select(User).where(User.email == body.email.strip().lower()))
    valid = False
    if user and user.password_hash:
        try:
            valid = passwords.verify(user.password_hash, body.password)
        except VerificationError:
            pass
    if not valid or user is None:
        raise AppError("INVALID_CREDENTIALS", "Invalid email or password", 401)
    return await issue(db, user.id, user.username)


@router.get("/creator/profile", response_model=CreatorProfileView)
async def profile(user: CurrentUser, db: DB):
    row = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user.id))
    return {
        "data": row.data if row else {},
        "timezone": row.timezone if row else "Europe/London",
        "consent_version": row.consent_version if row else None,
    }


@router.put(
    "/creator/profile", response_model=CreatorProfileView, response_model_exclude_unset=True
)
async def put_profile(
    body: CreatorProfileInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    async def write():
        row = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user.id))
        if body.photo_upload_id:
            from app.models.engine import MediaUpload

            photo = await owned(db, MediaUpload, body.photo_upload_id, user.id)
            if not photo.mime_type.startswith("image/"):
                raise AppError("PROFILE_PHOTO_TYPE", "Choose a JPEG or PNG profile photo", 422)
            if row and row.data.get("photo_upload_id") and row.data["photo_upload_id"] != photo.id:
                previous = await db.get(MediaUpload, row.data["photo_upload_id"])
                if previous:
                    previous.status = "uploaded"
            photo.status = "profile_photo"
        if not row:
            row = CreatorProfile(user_id=user.id, data={})
            db.add(row)
        row.data = {**row.data, **body.model_dump(mode="json")}
        row.timezone, row.updated_at = body.timezone, now()
        return {"data": row.data, "timezone": row.timezone}

    return await mutation(request, db, user.id, "profile", key, body.model_dump(), write)


@router.get("/onboarding", response_model=OnboardingView)
async def onboarding(user: CurrentUser, db: DB):
    from app.models.entities import AuditRun

    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user.id))
    creator = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user.id))
    latest = await db.scalar(
        select(AuditRun)
        .where(
            AuditRun.user_id == user.id,
            AuditRun.kind == "engine",
            AuditRun.context["action"].as_string() == "bootstrap",
            AuditRun.context["foundation_snapshot"]["provider_user_id"].as_string()
            == (account.ig_user_id if account else ""),
            AuditRun.context["foundation_snapshot"]["account_id"].as_string()
            == (account.id if account else ""),
        )
        .order_by(AuditRun.created_at.desc())
        .limit(1)
    )
    from app.services.leaders import selected_leaders

    leaders = (await db.scalars(selected_leaders(user.id))).all()
    readiness: dict[str, bool] = {}
    if latest:
        readiness = (latest.context.get("result") or {}).get("readiness") or {
            "own_content_analyzed": bool(latest.context.get("REELS_ANALYSIS", {}).get("reels")),
            "leader_content_analyzed": bool(
                latest.context.get("INFLUENCERS", {}).get("influencers")
            ),
            "trend_supply_qualified": False,
        }
    ingestion_counts = {}
    if account:
        from app.services.ingestion import IngestionService

        ingestion_counts = (await IngestionService(db, user.id).analysis_context())["counts"]
        if ingestion_counts.get("observed"):
            readiness["own_content_analyzed"] = bool(
                ingestion_counts.get("complete")
            ) and not ingestion_counts.get("pending")
        else:
            readiness.setdefault("own_content_analyzed", False)
    return {
        "progress": (creator.data.get("onboarding_ui") or {}) if creator else {},
        "ingestion": ingestion_counts,
        "steps": [
            {"id": "platforms", "complete": bool(account and aware(account.expires_at) > now())},
            {
                "id": "creator_profile",
                "complete": bool(creator and creator.data.get("creator_name")),
            },
            {"id": "leading_creators", "complete": bool(leaders)},
            {
                "id": "analysis",
                # Trends are optional; core own+leader analysis unlocks completion.
                "complete": bool(
                    latest
                    and latest.status == "completed"
                    and (
                        readiness.get("core_ready")
                        or (
                            readiness.get("own_content_analyzed")
                            and readiness.get("leader_content_analyzed")
                        )
                    )
                ),
            },
        ],
        "platforms": [
            {
                "id": "instagram",
                "connected": bool(account),
                "username": account.username if account else None,
                "followers": (account.profile or {}).get("followers_count") if account else None,
            }
        ],
        "leading_creators": {"count": len(leaders), "identities_hidden": True},
        "analysis": {
            "job_id": latest.id,
            "status": latest.status,
            "steps": latest.steps,
            "warnings": latest.warnings,
            "readiness": readiness,
        }
        if latest
        else None,
        "unsupported_platforms": ["tiktok", "facebook", "linkedin", "pinterest", "youtube_shorts"],
        "policy_version": POLICY_VERSION,
    }


@router.put("/onboarding/progress", response_model=OnboardingView)
async def put_onboarding_progress(
    body: OnboardingProgressInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    async def write():
        account = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user.id)
        )
        row = await db.scalar(
            select(CreatorProfile).where(CreatorProfile.user_id == user.id).with_for_update()
        )
        if body.current_step > 1 and not (account and aware(account.expires_at) > now()):
            raise AppError("INSTAGRAM_REQUIRED", "Connect or reconnect Instagram first", 409)
        if body.current_step > 2 and not (row and row.data.get("creator_name")):
            raise AppError("PROFILE_REQUIRED", "Save your creator profile first", 409)
        # Selection runs asynchronously. Acceptance, not completed analysis, unlocks the dashboard.
        if body.current_step == 4 or body.dashboard_ready:
            assert account is not None  # Connection prerequisite was checked above.
            from app.models.entities import AuditRun
            from app.services.leaders import selected_leaders

            leaders = await db.scalar(selected_leaders(user.id).limit(1))
            accepted_selection = await db.scalar(
                select(AuditRun.id)
                .where(
                    AuditRun.user_id == user.id,
                    AuditRun.kind == "influencer_select",
                    AuditRun.context["foundation_snapshot"]["account_id"].as_string() == account.id,
                    AuditRun.context["foundation_snapshot"]["provider_user_id"].as_string()
                    == account.ig_user_id,
                )
                .limit(1)
            )
            if not leaders and not accepted_selection:
                raise AppError("LEADERS_REQUIRED", "Submit your leading creators first", 409)
        if row is None:
            row = CreatorProfile(user_id=user.id, data={})
            db.add(row)
        row.data = {**row.data, "onboarding_ui": body.model_dump()}
        row.updated_at = now()
        await db.flush()
        return await onboarding(user, db)

    return await mutation(
        request, db, user.id, "onboarding-progress", key, body.model_dump(), write
    )


@router.post("/onboarding/start-analysis", status_code=202, response_model=JobAccepted)
async def start_onboarding_analysis(user: CurrentUser, db: DB, request: Request, key: Key):
    return await engine_job(request, db, user.id, "bootstrap", {}, key)


def _job_progress(row):
    """Progress + stage of the currently running step, for the poller.

    The job-status responses (GET /analysis/{job_id}, GET /audits/{id},
    SSE streams) return run.steps verbatim, so the stage/progress fields
    written by the worker surface there automatically. workspace/status
    only listed id/kind/action/status, so it gets the same numbers here.
    """
    steps = row.steps or {}
    for name, state in steps.items():
        if isinstance(state, dict) and state.get("status") == "running":
            return {
                "step": name,
                "progress": state.get("progress", 0),
                "stage": state.get("stage", "running"),
            }
    for name, state in steps.items():
        if isinstance(state, dict) and state.get("status") not in {"completed", None}:
            return {
                "step": name,
                "progress": state.get("progress", 0),
                "stage": state.get("stage", state.get("status")),
            }
    return {"step": None, "progress": 0, "stage": "queued"}


async def workspace_snapshot(user_id: str, db) -> dict:
    """Single lightweight board used by SSE and polling (avoids multi-endpoint storms)."""
    from app.models.engine import DailySet
    from app.models.entities import AuditRun

    class _User:
        id = user_id

    board = await onboarding(_User(), db)
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    today = (await PlannerService(db, user_id).clock()).date()
    daily = None
    if account:
        daily = await db.scalar(
            select(DailySet).where(
                DailySet.user_id == user_id,
                DailySet.account_id == account.id,
                DailySet.day == today,
                DailySet.provider_user_id == account.ig_user_id,
            )
        )
    active = (
        await db.scalars(
            select(AuditRun)
            .where(
                AuditRun.user_id == user_id,
                AuditRun.status.in_(["queued", "running", "waiting_questionnaire"]),
            )
            .order_by(AuditRun.created_at.desc())
            .limit(8)
        )
    ).all()
    trends = await db.scalar(
        select(SourceEvidence.id)
        .where(
            SourceEvidence.user_id == user_id,
            SourceEvidence.lane == "trend",
            SourceEvidence.eligible.is_(True),
        )
        .limit(1)
    )
    cards = list((daily.data or {}).get("cards") or []) if daily else []
    return {
        "onboarding": board,
        "analysis_status": (board.get("analysis") or {}).get("status"),
        "readiness": ((board.get("analysis") or {}).get("readiness") or {}),
        "trends_ready": bool(trends),
        "daily3": {
            "status": (daily.data or {}).get("status") if daily else "not_generated",
            "card_count": len(cards),
            "daily_set_id": daily.id if daily else None,
        },
        "active_jobs": [
            {
                "id": row.id,
                "kind": row.kind,
                "action": (row.context or {}).get("action"),
                "status": row.status,
                **_job_progress(row),
            }
            for row in active
        ],
    }


@router.get("/workspace/status")
async def workspace_status(user: CurrentUser, db: DB):
    return await workspace_snapshot(user.id, db)


@router.get("/workspace/stream")
async def workspace_stream(user: CurrentUser, request: Request):
    """Authenticated SSE so the web UI learns when analysis / Daily 3 finish."""
    from app.db.session import Session

    user_id = user.id

    async def events():
        previous = None
        payload_obj: dict = {}
        for _ in range(180):
            if await request.is_disconnected():
                break
            async with Session() as session:
                payload_obj = await workspace_snapshot(user_id, session)
                payload = json.dumps(payload_obj, default=str)
            if payload != previous:
                yield f"event: workspace\ndata: {payload}\n\n"
                previous = payload
            else:
                yield ": heartbeat\n\n"
            done = (
                payload_obj.get("analysis_status") in {"completed", "failed", "cancelled"}
                and not payload_obj.get("active_jobs")
                and (payload_obj.get("daily3") or {}).get("card_count", 0) > 0
            )
            if done:
                yield f"event: done\ndata: {payload}\n\n"
                break
            await asyncio.sleep(2)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/content-bank")
async def bank(
    user: CurrentUser,
    db: DB,
    status: str | None = None,
    format: str | None = None,
    search: str | None = Query(None, max_length=200),
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    query = (
        select(ContentIdea)
        .where(ContentIdea.user_id == user.id)
        .order_by(ContentIdea.created_at.desc())
    )
    if status or format:
        query = query.join(IdeaState, IdeaState.idea_id == ContentIdea.id)
        if status:
            query = query.where(IdeaState.status == status)
        if format:
            query = query.where(IdeaState.format == format)
    rows = (await db.scalars(query.offset(offset).limit(limit))).all()
    items = []
    for idea in rows:
        if search and search.lower() not in str(idea.data).lower():
            continue
        state = await db.scalar(select(IdeaState).where(IdeaState.idea_id == idea.id))
        items.append(
            {
                "id": idea.id,
                "content": idea.data,
                "status": state.status if state else "saved",
                "version": state.current_version if state else 1,
                "format": state.format if state else "reel",
                "source": state.source if state else "unknown",
                "objective": state.objective if state else None,
                "created_at": idea.created_at.isoformat(),
            }
        )
    return {"items": items, "offset": offset, "limit": limit}


@router.get("/content-ideas/{idea_id}")
async def get_idea(idea_id: str, user: CurrentUser, db: DB, request: Request):
    async with request.app.state.redis.lock(
        f"api:user:{user.id}", timeout=30, blocking_timeout=5
    ):
        idea, state = await VersionService(db, user.id).state(idea_id)
        await db.commit()
        return {
            "idea_id": idea.id,
            "id": idea.id,
            "content": idea.data,
            "status": state.status,
            "version": state.current_version,
            "locks": state.locks,
            "format": state.format,
            "source": state.source,
            "lane": state.source,
            "objective": state.objective,
            "created_at": idea.created_at.isoformat(),
        }


@router.get("/content-ideas/{idea_id}/versions")
async def versions(idea_id: str, user: CurrentUser, db: DB, request: Request):
    async with request.app.state.redis.lock(
        f"api:user:{user.id}", timeout=30, blocking_timeout=5
    ):
        result = await VersionService(db, user.id).history(idea_id)
        await db.commit()
        return result


@router.patch("/content-ideas/{idea_id}")
async def edit(
    idea_id: str, body: IdeaEditInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await mutation(
        request,
        db,
        user.id,
        f"edit:{idea_id}",
        key,
        body.model_dump(),
        lambda: VersionService(db, user.id).edit(idea_id, body),
    )


@router.put("/content-ideas/{idea_id}/locks")
async def locks(
    idea_id: str, body: LockInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await mutation(
        request,
        db,
        user.id,
        f"lock:{idea_id}",
        key,
        body.model_dump(),
        lambda: VersionService(db, user.id).lock(idea_id, body),
    )


@router.post("/content-ideas/{idea_id}/hook-selection")
async def select_hook(
    idea_id: str, body: HookSelectionInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await mutation(
        request,
        db,
        user.id,
        f"hook-selection:{idea_id}",
        key,
        body.model_dump(),
        lambda: VersionService(db, user.id).select_hook(idea_id, body),
    )


@router.post("/content-ideas/{idea_id}/merge")
async def merge(
    idea_id: str, body: MergeInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await mutation(
        request,
        db,
        user.id,
        f"merge:{idea_id}",
        key,
        body.model_dump(),
        lambda: VersionService(db, user.id).merge(idea_id, body),
    )


@router.post("/content-ideas/{idea_id}/iterate")
async def iterate(
    idea_id: str, body: IterateInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    """Run AI rewrite inline so the UI gets the new version (or a clear error) immediately."""
    await owned(db, ContentIdea, idea_id, user.id)
    from app.services.generation import GenerationService

    async def write():
        return await VersionService(db, user.id).iterate(
            idea_id, body, GenerationService(db, user.id).llm
        )

    return await mutation(
        request,
        db,
        user.id,
        f"iterate:{idea_id}",
        key,
        body.model_dump(),
        write,
        lock_timeout=600,
    )


@router.get("/steering-chips")
async def chips(user: CurrentUser, db: DB, element: str = "script", idea_id: str | None = None):
    from app.services.steering import ranked_chips

    return await ranked_chips(db, user.id, element, idea_id)


@router.get("/steering-preferences/suggestions")
async def steering_suggestions(user: CurrentUser, db: DB):
    from app.services.steering import preference_suggestions

    return await preference_suggestions(db, user.id)


@router.post("/steering-preferences")
async def steering_preference(
    body: SteeringPreferenceInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.steering import decide_preference

    async def write():
        return await decide_preference(db, user.id, body)

    return await mutation(
        request, db, user.id, "steering:preference", key, body.model_dump(), write
    )


@router.post("/content-ideas/{idea_id}/restore")
async def restore_idea(
    idea_id: str, body: RestoreInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    async def write():
        return await VersionService(db, user.id).restore(idea_id, body)

    return await mutation(
        request, db, user.id, f"idea:restore:{idea_id}", key, body.model_dump(), write
    )


@router.post("/content-ideas/{idea_id}/actions")
async def action(
    idea_id: str, body: IdeaActionInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    async def write():
        _, state = await VersionService(db, user.id).state(idea_id)
        mapping = {
            "use": "in_development",
            "save": "saved",
            "archive": "archived",
            "restore": "saved",
        }
        if body.action not in {"not_for_me", "not_now"}:
            state.status = mapping.get(body.action, body.action)
        db.add(
            EngineEvent(
                user_id=user.id,
                event_key=f"action:{key}",
                kind=body.action,
                subject_id=idea_id,
                data={"performance_evidence": False, "preference": body.action == "not_for_me"},
            )
        )
        return {
            "idea_id": idea_id,
            "status": state.status,
            "performance_learning": False,
            "preference_learning": body.action == "not_for_me",
        }

    return await mutation(request, db, user.id, f"action:{idea_id}", key, body.model_dump(), write)


@router.post("/content-ideas/{idea_id}/schedule")
async def schedule(
    idea_id: str, body: ScheduleInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    async def write():
        idea, state = await VersionService(db, user.id).state(idea_id)
        if body.planned_at < now():
            raise AppError("PAST_DATE", "Choose a future planned time", 422)
        check = freshness(
            idea.data,
            [r for r in await GenerationService(db, user.id).recent() if r["id"] != idea_id],
        )
        state.scheduled_at = body.planned_at
        db.add(
            EngineEvent(
                user_id=user.id,
                event_key=f"schedule:{key}",
                kind="scheduled",
                subject_id=idea_id,
                data={"planned_at": body.planned_at.isoformat(), "performance_evidence": False},
            )
        )
        return {
            "idea_id": idea_id,
            "planned_at": body.planned_at.isoformat(),
            "publishing_state": "planned",
            "auto_publish": False,
            "freshness": check,
        }

    return await mutation(
        request, db, user.id, f"schedule:{idea_id}", key, body.model_dump(), write
    )


@router.get("/calendar")
async def calendar(user: CurrentUser, db: DB):
    rows = (
        await db.scalars(
            select(IdeaState)
            .where(IdeaState.user_id == user.id, IdeaState.scheduled_at.is_not(None))
            .order_by(IdeaState.scheduled_at)
        )
    ).all()
    return {
        "items": [
            {
                "idea_id": r.idea_id,
                "planned_at": r.scheduled_at.isoformat() if r.scheduled_at else None,
                "format": r.format,
                "state": "planned",
                "version": r.current_version,
            }
            for r in rows
        ]
    }


@router.get("/planner/allowance")
async def allowance(user: CurrentUser, db: DB):
    result = await PlannerService(db, user.id).balance()
    await db.commit()
    return result


@router.post("/plans", status_code=201)
async def create_plan(body: PlanInput, user: CurrentUser, db: DB, request: Request, key: Key):
    return await mutation(
        request,
        db,
        user.id,
        "plan:create",
        key,
        body.model_dump(),
        lambda: PlannerService(db, user.id).create(body),
    )


@router.get("/plans")
async def plans(user: CurrentUser, db: DB):
    service = PlannerService(db, user.id)
    await service.reconcile()
    rows = (
        await db.scalars(
            select(ContentPlan)
            .where(ContentPlan.user_id == user.id)
            .order_by(ContentPlan.created_at.desc())
            .limit(100)
        )
    ).all()
    result = [await service.view(r.id) for r in rows]
    await db.commit()
    return {"plans": result}


@router.get("/plans/{plan_id}")
async def plan(plan_id: str, user: CurrentUser, db: DB):
    result = await PlannerService(db, user.id).view(plan_id)
    await db.commit()
    return result


@router.post("/plans/{plan_id}/extend")
async def extend_plan(
    plan_id: str, body: ExtendPlanInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await mutation(
        request,
        db,
        user.id,
        f"plan:extend:{plan_id}",
        key,
        body.model_dump(),
        lambda: PlannerService(db, user.id).extend(plan_id, body),
    )


@router.post("/plans/{plan_id}/archive")
async def archive_plan(plan_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    async def write():
        row = await owned(db, ContentPlan, plan_id, user.id)
        row.status = "archived"
        return {"id": row.id, "status": row.status, "allowance_restored": False}

    return await mutation(request, db, user.id, f"plan:archive:{plan_id}", key, {}, write)


@router.post("/plans/{plan_id}/generate", status_code=202, response_model=JobAccepted)
async def generate_plan(plan_id: str, user: CurrentUser, db: DB, request: Request, key: Key):
    await owned(db, ContentPlan, plan_id, user.id)
    return await engine_job(request, db, user.id, "planner_generate", {"plan_id": plan_id}, key)


@router.patch("/planner/slots/{slot_id}")
async def patch_slot(
    slot_id: str, body: SlotPatchInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    return await mutation(
        request,
        db,
        user.id,
        f"slot:patch:{slot_id}",
        key,
        body.model_dump(),
        lambda: PlannerService(db, user.id).patch_slot(slot_id, body),
    )


@router.post("/planner/slots/{slot_id}/generate", status_code=202, response_model=JobAccepted)
async def generate_slot(
    slot_id: str, body: SlotGenerateInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    await owned(db, PlanSlot, slot_id, user.id)
    return await engine_job(
        request, db, user.id, "planner_slot", {"slot_id": slot_id, "input": body.model_dump()}, key
    )


@router.get("/plans/{plan_id}/batch")
async def batch(plan_id: str, user: CurrentUser, db: DB):
    view = await PlannerService(db, user.id).view(plan_id)
    groups: dict[str, list[dict]] = {"reel": [], "carousel": [], "static": [], "pending_trends": []}
    for slot in view["slots"]:
        if slot["trend"] and not slot["idea_id"]:
            groups["pending_trends"].append(slot)
        elif slot["idea_id"]:
            idea = await owned(db, ContentIdea, slot["idea_id"], user.id)
            groups[slot["format"]].append(
                {
                    **slot,
                    "content": idea.data,
                    "complete": slot["status"] in {"ready_to_publish", "published"},
                }
            )
    await db.commit()
    return {
        "plan_id": plan_id,
        "groups": groups,
        "completion_action": "PATCH /planner/slots/{id} status=ready_to_publish",
    }


@router.post("/content-ideas/{idea_id}/pre-post", status_code=202, response_model=JobAccepted)
async def draft(
    idea_id: str, body: DraftInput, user: CurrentUser, db: DB, request: Request, key: Key
):
    await owned(db, ContentIdea, idea_id, user.id)
    if body.transcript_source != "creator_supplied":
        raise AppError(
            "INVALID_PROVENANCE", "Provider provenance is assigned only by server adapters", 422
        )
    return await engine_job(
        request, db, user.id, "pre_post", {"idea_id": idea_id, "input": body.model_dump()}, key
    )


@router.get("/pre-post/{review_id}")
async def draft_result(review_id: str, user: CurrentUser, db: DB):
    row = await owned(db, DraftReview, review_id, user.id)
    from app.services.engine_policy import aware

    if not row.saved and aware(row.expires_at) <= now():
        raise AppError("DRAFT_EXPIRED", "Draft review has expired", 410)
    return {
        "id": row.id,
        "idea_id": row.idea_id,
        "version": row.version,
        "assessment": row.data,
        "expires_at": row.expires_at,
    }


@router.post("/daily3/generate", status_code=202, response_model=JobAccepted)
async def daily_generate(
    user: CurrentUser, db: DB, request: Request, key: Key, platform: str = "instagram"
):
    # F049: per-platform Daily 3; platform threaded into job context/input.
    return await engine_job(
        request, db, user.id, "daily3", {"platform": platform, "input": {"platform": platform}}, key
    )


@router.get("/daily3", response_model=DailySetView, response_model_exclude_unset=True)
async def daily_view(user: CurrentUser, db: DB):
    from app.models.engine import DailySet

    today = (await PlannerService(db, user.id).clock()).date()
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user.id))
    if not account:
        return {"day": str(today), "cards": [], "status": "not_generated"}
    row = await db.scalar(
        select(DailySet).where(
            DailySet.user_id == user.id,
            DailySet.account_id == account.id,
            DailySet.day == today,
            DailySet.provider_user_id == account.ig_user_id,
        )
    )
    if row and row.data.get("provider_user_id") != account.ig_user_id:
        return {"day": str(today), "cards": [], "status": "account_context_changed"}
    return (
        {**row.data, "daily_set_id": row.id}
        if row
        else {"day": str(today), "cards": [], "status": "not_generated"}
    )


@router.get("/trends")
async def trends(user: CurrentUser, db: DB):
    rows = (
        await db.scalars(
            select(SourceEvidence)
            .where(SourceEvidence.user_id == user.id, SourceEvidence.lane == "trend")
            .order_by(SourceEvidence.observed_at.desc())
            .limit(100)
        )
    ).all()
    from app.services.engine_policy import aware, trend_identity_fields

    return {
        "items": [
            {
                "id": r.id,
                "topic": r.data.get("topic"),
                "eligible": r.eligible and bool(r.expires_at and aware(r.expires_at) > now()),
                "observed_at": r.observed_at,
                "expires_at": r.expires_at,
                "qualification": r.data.get("qualification_block"),
                "metrics": r.data.get("metrics"),
                **trend_identity_fields(r.data),
            }
            for r in rows
        ]
    }


@router.get("/daily3/decisions")
async def daily_decisions(user: CurrentUser, db: DB):
    from app.models.engine import DailySet
    from app.services.redaction import hide_leaders

    today = (await PlannerService(db, user.id).clock()).date()
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user.id))
    daily = await db.scalar(
        select(DailySet).where(
            DailySet.user_id == user.id,
            DailySet.day == today,
            DailySet.account_id == (account.id if account else ""),
            DailySet.data["provider_user_id"].as_string()
            == (account.ig_user_id if account else ""),
        )
    )
    if daily is None:
        return {"day": str(today), "decisions": [], "status": "not_generated"}
    pools = (
        await db.scalars(
            select(EngineEvent).where(
                EngineEvent.user_id == user.id,
                EngineEvent.subject_id == daily.brief_id,
                EngineEvent.kind == "candidate_pool",
            )
        )
    ).all()
    selected = daily.data.get("selected_indices", {})
    decisions = []
    for pool in pools:
        lane = pool.event_key.rsplit(":", 1)[-1]
        for candidate in pool.data.get("candidates", []):
            shown = selected.get(lane) == candidate["index"]
            decisions.append(
                {
                    "lane": lane,
                    "candidate_index": candidate["index"],
                    "title": candidate.get("title"),
                    "selected": shown,
                    "format": candidate["format"],
                    "fit_score": candidate["selection_score"],
                    "format_options": candidate["format_decision"]["scores"],
                    "reason": "selected_in_highest_scoring_diverse_combination"
                    if shown
                    else "alternative_combination_did_not_outrank_selected_set_under_diversity_rules",
                }
            )
        decisions.extend(
            {"lane": lane, "selected": False, **item} for item in pool.data.get("rejected", [])
        )
    return {
        "day": str(today),
        "decisions": await hide_leaders(db, user.id, decisions),
        "blocked_lanes": daily.data.get("blocked_lanes", []),
        "score_meaning": "Content-format suitability; not predicted views or performance probability",
        "qualified_pattern_suppression_explanations_available": False,
    }


@router.post("/trends/refresh", status_code=202, response_model=JobAccepted)
async def refresh_trends(
    user: CurrentUser,
    db: DB,
    request: Request,
    key: Key,
    hashtags: list[str] = Query(min_length=1, max_length=3),
):
    return await engine_job(request, db, user.id, "source_refresh", {"hashtags": hashtags}, key)


@router.post("/sources/discover", status_code=202, response_model=JobAccepted)
async def discover_sources(
    user: CurrentUser, db: DB, request: Request, key: Key, force: bool = False
):
    return await engine_job(request, db, user.id, "metadata_discovery", {"force": force}, key)


@router.get("/dashboard")
async def dashboard(user: CurrentUser, db: DB):
    from app.core.config import get_settings
    from app.models.engine import Capability

    settings = get_settings()
    proofs = (
        await db.scalars(
            select(Capability).where(
                Capability.user_id == user.id,
                Capability.platform == "instagram",
                Capability.status == "proven",
                Capability.name.in_(["publish_reel", "publish_static", "publish_carousel"]),
            )
        )
    ).all()
    return {
        "onboarding": await onboarding(user, db),
        "daily3": await daily_view(user, db),
        "calendar": await calendar(user, db),
        "planner": await PlannerService(db, user.id).balance(),
        "publishing": {
            "configured": settings.meta_publish_enabled,
            "proven_formats": [r.name.removeprefix("publish_") for r in proofs],
            "manual_available": True,
            "requires_current_account_and_exact_version_approval": True,
        },
    }


@router.post("/format-scoring")
async def score_format(user: CurrentUser, fits: dict[str, str], objective: str = "reach"):
    return format_scores(fits, objective)


@router.post("/publications", status_code=201, response_model=PublicationReceipt)
async def record_publication(
    body: "PublicationInput", user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.outcomes import OutcomeService

    async def write():
        row = await OutcomeService(db, user.id).register(body)
        return {
            "id": row.id,
            "origin": row.origin,
            "verified": row.verified,
            "baseline": row.baseline,
        }

    return await mutation(request, db, user.id, "publication:record", key, body.model_dump(), write)


@router.post(
    "/publications/{publication_id}/observations",
    status_code=201,
    response_model=ObservationReceipt,
)
async def record_observation(
    publication_id: str,
    body: "ObservationInput",
    user: CurrentUser,
    db: DB,
    request: Request,
    key: Key,
):
    from app.services.outcomes import OutcomeService

    async def write():
        row = await OutcomeService(db, user.id).observe(
            publication_id, body.checkpoint, body.observed_at, body.metrics, "creator_recorded"
        )
        return {"id": row.id, "checkpoint": row.checkpoint, "data": row.data}

    return await mutation(
        request, db, user.id, f"observation:{publication_id}", key, body.model_dump(), write
    )


@router.post("/reports/{kind}")
async def issue_report(
    kind: str, start: "date", end: "date", user: CurrentUser, db: DB, request: Request, key: Key
):
    from app.services.outcomes import OutcomeService

    if kind not in {"weekly", "monthly"}:
        raise AppError("REPORT_KIND", "Use weekly or monthly", 422)

    async def write():
        row = await OutcomeService(db, user.id).report(kind, start, end)
        return {"id": row.id, "facts": row.facts, "fingerprint": row.fingerprint, "immutable": True}

    return await mutation(
        request,
        db,
        user.id,
        "report:issue",
        key,
        {"kind": kind, "start": str(start), "end": str(end)},
        write,
    )
