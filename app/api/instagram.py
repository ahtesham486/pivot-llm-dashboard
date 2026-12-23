import json
from datetime import datetime
from html import escape
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.auth import issue
from app.api.deps import DB, CurrentUser
from app.core.config import get_settings
from app.core.errors import AppError
from app.models.entities import DeletionRequest, InstagramAccount, User, now, uid
from app.services.engine_policy import aware
from app.services.instagram import InstagramService, purge_instagram

router = APIRouter(prefix="/instagram", tags=["Instagram"])


async def _finish_login(db, redis, user, session_id: str | None = None):
    session_id = session_id or uid()
    tokens = await issue(db, user.id, username=user.username)
    await redis.set(f"auth_session:{session_id}", json.dumps(tokens.model_dump()), ex=300)
    return session_id, user.username


def _success_html(username: str, session_id: str) -> HTMLResponse:
    return HTMLResponse(
        "<h1>Instagram connected</h1>"
        f"<p>Signed in as <strong>@{escape(username or '')}</strong>.</p>"
        f"<p>Session ID: <code>{escape(session_id)}</code></p>"
        "<p>Claim API tokens once (5 minutes):</p>"
        f"<p><a href='/api/v1/auth/session/{escape(session_id)}'>"
        f"http://127.0.0.1:8000/api/v1/auth/session/{escape(session_id)}</a></p>"
        "<p>Postman → Claim session, OR open that link and copy <code>access_token</code>.</p>"
        "<p><a href='http://127.0.0.1:8000/docs'>Open API docs</a></p>"
    )


class ConnectionURL(BaseModel):
    authorization_url: str


class AccountView(BaseModel):
    connected: bool
    profile: dict[str, Any] | None
    expires_at: datetime | None
    status: str


class SuccessView(BaseModel):
    success: bool


class DeletionReceipt(BaseModel):
    confirmation_code: str
    url: str


class DeletionStatus(BaseModel):
    confirmation_code: str
    status: str


@router.get("/connect", response_model=ConnectionURL)
async def connect(
    user: CurrentUser, request: Request, frontend_origin: str | None = None
):
    """Reconnect Instagram while already logged in.

    Optional `frontend_origin` (or the browser Origin header) must match an
    entry in FRONTEND_URL so OAuth can return to localhost or the live app.
    """
    s = get_settings()
    origin = s.resolve_frontend_origin(
        origin_header=request.headers.get("origin"), explicit=frontend_origin
    )
    return {
        "authorization_url": await InstagramService().authorization_url(
            user.id, request.app.state.redis, frontend_origin=origin or None
        )
    }


@router.get("/callback", response_class=HTMLResponse)
async def callback(request: Request, db: DB, state: str = "", code: str = "", error: str = ""):
    """Instagram OAuth redirect.

    Supports:
    - Postman `/auth/connect` URLs (signed `state` + claimed username)
    - Meta dashboard Embed URL (code only, no state) — common for local setup
    """
    s = get_settings()
    service = InstagramService()
    session_id = None
    username = None
    sync_mode = "bootstrap"
    # Prefer the origin captured when Connect started (localhost vs live).
    frontend = (
        await service.pop_frontend_origin(state, request.app.state.redis)
        if state
        else None
    ) or s.primary_frontend_url
    try:
        if error:
            raise AppError("OAUTH_DENIED", "Instagram authorization was denied")
        if not code:
            raise AppError(
                "OAUTH_DENIED",
                "Missing authorization code. Start again from Meta Embed URL or Postman Connect.",
                400,
            )

        claimed = None
        subject = None
        if state:
            subject = await service.consume_state(state, request.app.state.redis)
            claimed = await service.pop_login_username(subject, request.app.state.redis)

        if claimed is not None:
            user = await service.login_or_register(db, code, claimed)
            # Username/password-less Instagram login reuses the existing owner.
            sync_mode = "skip"
            session_id, username = await _finish_login(
                db, request.app.state.redis, user, session_id=subject
            )
        elif subject is not None:
            if not await db.get(User, subject):
                raise AppError("USER_NOT_FOUND", "User no longer exists", 404)
            user, sync_mode = await service.connect(db, subject, code)
            # Always mint a short-lived web session so Flutter can reclaim JWTs
            # after same-tab OAuth even if sessionStorage was cleared/mismatched.
            session_id, username = await _finish_login(db, request.app.state.redis, user)
        else:
            if s.environment == "production" or not s.allow_code_only_oauth:
                raise AppError(
                    "INVALID_STATE", "Start connection using a fresh signed authorization URL", 400
                )
            user = await service.login_or_register(db, code, claimed_username=None)
            sync_mode = "bootstrap"
            session_id, username = await _finish_login(db, request.app.state.redis, user)
    except (AppError, IntegrityError) as exc:
        await db.rollback()
        reason = exc.code if isinstance(exc, AppError) else "IG_ALREADY_CONNECTED"
        message = exc.message if isinstance(exc, AppError) else "Instagram account already linked"
        if not frontend:
            return HTMLResponse(
                f"<h1>Instagram connection failed</h1><p>{escape(reason)}</p>"
                f"<p>{escape(message)}</p>"
                "<p>Open a <strong>fresh</strong> Meta Embed URL or Postman Connect link, "
                "then Allow once. Do not refresh this error page.</p>"
                "<p><a href='http://127.0.0.1:8000/docs'>Return to API docs</a></p>",
                status_code=400,
            )
        return RedirectResponse(
            f"{frontend}/connect/error?reason={quote(reason)}", status_code=303
        )
    from app.services.ingestion import IngestionService

    # OAuth tokens are already committed. Sync bootstrap must never turn a
    # successful Connect into INTERNAL_ERROR on the browser callback page.
    try:
        await IngestionService(db, user.id, request.app.state.redis).connection_ready(
            mode=sync_mode
        )
    except Exception:
        await db.rollback()
    if session_id:
        if not frontend:
            return _success_html(username or "", session_id)
        return RedirectResponse(
            f"{frontend}/connect/success?session_id={quote(session_id)}",
            status_code=303,
        )
    if not frontend:
        return HTMLResponse(
            "<h1>Instagram connected</h1>"
            f"<p>Account @{escape(username or '')} is linked.</p>"
            "<p><a href='http://127.0.0.1:8000/docs'>Open API docs</a></p>"
        )
    return RedirectResponse(f"{frontend}/connect/success", status_code=303)


@router.get("/account", response_model=AccountView)
async def account(user: CurrentUser, db: DB):
    item = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user.id))
    from app.models.engine import AccountSync

    sync = (
        await db.scalar(
            select(AccountSync).where(
                AccountSync.user_id == user.id,
                AccountSync.account_id == item.id,
                AccountSync.provider_user_id == item.ig_user_id,
            )
        )
        if item
        else None
    )
    return {
        "connected": bool(item),
        "profile": item.profile if item else None,
        "expires_at": item.expires_at if item else None,
        "status": (sync.data.get("connection_status", "connected") if sync else "connected")
        if item and aware(item.expires_at) > now()
        else "reconnect_required"
        if item
        else "not_connected",
    }


@router.delete("/disconnect", status_code=204)
async def disconnect(user: CurrentUser, db: DB):
    from app.services.privacy import disconnect_platform_data

    # Disconnect stops acquisition while preserving the creator's saved/planned
    # production packages. Meta data-deletion callbacks still purge derived data.
    await disconnect_platform_data(db, user.id)


async def meta_delete(signed_request, db, request):
    ig_id = InstagramService().signed_request(signed_request)
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.ig_user_id == ig_id))
    if account:
        async with request.app.state.redis.lock(
            f"worker:user:{account.user_id}", timeout=1800, blocking_timeout=2
        ):
            await purge_instagram(db, account.user_id)
    confirmation = DeletionRequest(id=uid())
    db.add(confirmation)
    await db.commit()
    return {
        "confirmation_code": confirmation.id,
        "url": f"{get_settings().public_api_url}/api/v1/instagram/data-deletion/status/{confirmation.id}",
    }


@router.post("/deauthorize", response_model=SuccessView)
async def deauthorize(db: DB, request: Request, signed_request: Annotated[str, Form()]):
    await meta_delete(signed_request, db, request)
    return {"success": True}


@router.post("/data-deletion", response_model=DeletionReceipt)
async def deletion(db: DB, request: Request, signed_request: Annotated[str, Form()]):
    return await meta_delete(signed_request, db, request)


@router.get("/data-deletion/status/{code}", response_model=DeletionStatus)
async def deletion_status(code: str, db: DB):
    item = await db.get(DeletionRequest, code)
    if not item:
        raise AppError("NOT_FOUND", "Unknown confirmation code", 404)
    return {"confirmation_code": code, "status": item.status}
