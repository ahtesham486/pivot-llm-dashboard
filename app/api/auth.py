import json
import re
from datetime import timedelta

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete

from app.api.deps import DB, CurrentUser, quota
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import decode, token
from app.models.entities import RefreshToken, now, uid
from app.services.instagram import InstagramService

router = APIRouter()

USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")


class ConnectInput(BaseModel):
    username: str = Field(min_length=1, max_length=30)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        handle = value.strip().lstrip("@")
        if not USERNAME_RE.fullmatch(handle):
            raise ValueError("Instagram username may only contain letters, numbers, . and _")
        return handle


class RefreshInput(BaseModel):
    refresh_token: str


class LogoutInput(BaseModel):
    refresh_token: str = Field(
        description="Current session's refresh token returned by login or token refresh.",
        examples=["YOUR_REFRESH_TOKEN"],
    )


class Tokens(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    username: str | None = None


class ConnectResponse(BaseModel):
    session_id: str
    authorization_url: str
    username: str


async def issue(db, user_id, username: str | None = None):
    s = get_settings()
    jti = uid()
    db.add(
        RefreshToken(
            id=jti, user_id=user_id, expires_at=now() + timedelta(days=s.refresh_token_days)
        )
    )
    await db.commit()
    return Tokens(
        access_token=token(user_id, "access", s.access_token_minutes * 60),
        refresh_token=token(user_id, "refresh", s.refresh_token_days * 86400, jti),
        username=username,
    )


async def auth_limit(request):
    await quota(request.app.state.redis, f"auth:{request.client.host}", 10, 60)


@router.post("/auth/connect", response_model=ConnectResponse, tags=["Auth"])
async def connect_with_username(
    body: ConnectInput, request: Request, frontend_origin: str | None = None
):
    """Start Instagram OAuth login/signup. No password — Meta is the identity provider."""
    await auth_limit(request)
    from app.core.config import get_settings

    origin = get_settings().resolve_frontend_origin(
        origin_header=request.headers.get("origin"), explicit=frontend_origin
    )
    session_id, url = await InstagramService().start_login(
        request.app.state.redis, body.username, frontend_origin=origin or None
    )
    return ConnectResponse(session_id=session_id, authorization_url=url, username=body.username)


@router.get("/auth/session/{session_id}", response_model=Tokens, tags=["Auth"])
async def claim_session(session_id: str, request: Request):
    """One-time exchange after Instagram OAuth callback. Returns API JWTs."""
    await auth_limit(request)
    raw = await request.app.state.redis.getdel(f"auth_session:{session_id}")
    if isinstance(raw, bytes):
        raw = raw.decode()
    if not raw:
        raise AppError(
            "SESSION_NOT_READY",
            "OAuth session not found, expired, or already claimed",
            404,
        )
    data = json.loads(raw)
    return Tokens(**data)


@router.post("/auth/refresh", response_model=Tokens, tags=["Auth"])
async def refresh(body: RefreshInput, request: Request, db: DB):
    await auth_limit(request)
    claims = decode(body.refresh_token, "refresh")
    deleted = await db.execute(
        delete(RefreshToken)
        .where(
            RefreshToken.id == claims["jti"],
            RefreshToken.user_id == claims["sub"],
            RefreshToken.expires_at > now(),
        )
        .returning(RefreshToken.id)
    )
    if not deleted.scalar_one_or_none():
        raise AppError("INVALID_TOKEN", "Refresh token was revoked or already used", 401)
    return await issue(db, claims["sub"])


@router.post(
    "/auth/logout",
    status_code=204,
    response_class=Response,
    tags=["Auth"],
    summary="Log out the current session",
    responses={
        204: {"description": "Refresh token revoked (or already revoked). No response body."},
        401: {"description": "Refresh token is invalid, expired, or the wrong token type."},
        429: {"description": "Authentication rate limit exceeded. Try again later."},
    },
)
async def logout(body: LogoutInput, request: Request, db: DB):
    """Revoke this refresh token. Clients must also discard both local tokens.

    Existing access JWTs remain valid until expiry. Other sessions and the
    Instagram connection are preserved. A repeat logout is a successful no-op.
    No access token is required, so logout also works after access JWT expiry.
    """
    await auth_limit(request)
    claims = decode(body.refresh_token, "refresh")
    await db.execute(
        delete(RefreshToken).where(
            RefreshToken.id == claims["jti"], RefreshToken.user_id == claims["sub"]
        )
    )
    await db.commit()
    return Response(status_code=204)


@router.get("/me", tags=["User"])
async def me(user: CurrentUser, db: DB):
    from sqlalchemy import select

    from app.models.engine import UserRole
    from app.models.entities import InstagramAccount

    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user.id))
    return {
        "id": user.id,
        "username": user.username,
        "instagram_connected": bool(account),
        "instagram_username": account.username if account else None,
        "roles": list(
            (await db.scalars(select(UserRole.role).where(UserRole.user_id == user.id))).all()
        ),
    }


@router.delete("/me", status_code=204, tags=["User"])
async def remove_me(user: CurrentUser, db: DB, request: Request):
    from sqlalchemy import select

    from app.models.engine import MediaUpload
    from app.services.privacy import drain_asset_cleanup, purge_identity_caches, queue_asset_cleanup

    lock = request.app.state.redis.lock(f"worker:user:{user.id}", timeout=60, blocking_timeout=1)
    if not await lock.acquire():
        raise AppError("ACCOUNT_BUSY", "Cancel active work before deleting the account", 409)
    try:
        from app.models.entities import User

        await db.scalar(select(User).where(User.id == user.id).with_for_update())
        uploads = (
            await db.scalars(select(MediaUpload).where(MediaUpload.user_id == user.id))
        ).all()
        from app.services.foundation_controls import revoke_contributions

        await revoke_contributions(db, user.id)
        await queue_asset_cleanup(db, uploads)
        await purge_identity_caches(request.app.state.redis, user.id, {user.username})
        await db.delete(user)
        await db.commit()
        await drain_asset_cleanup(db)
    finally:
        await lock.release()
