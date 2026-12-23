from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import decode
from app.db.session import get_db
from app.models.entities import User

DB = Annotated[AsyncSession, Depends(get_db)]
bearer = HTTPBearer(auto_error=False)


async def quota(redis, key: str, limit: int, seconds: int):
    # Atomic increment + expiry; a crash cannot leave an immortal counter.
    count = await redis.eval(
        "local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[1]) end; return n",
        1,
        key,
        seconds,
    )
    if count > limit:
        raise AppError("RATE_LIMITED", "Request limit reached; try again later", 429)


async def get_current_user(
    request: Request,
    db: DB,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    if not credentials:
        raise AppError("AUTH_REQUIRED", "Bearer access token required", 401)
    claims = decode(credentials.credentials, "access")
    user = await db.get(User, claims["sub"])
    if not user:
        raise AppError("AUTH_REQUIRED", "User no longer exists", 401)
    key = request.headers.get("Idempotency-Key")
    if key is not None and not 8 <= len(key) <= 100:
        raise AppError("IDEMPOTENCY_KEY_INVALID", "Use an 8 to 100 character request key", 422)
    db.info["request_idempotency_key"] = key
    # Reads must stay cheap for the SPA. Only count mutating traffic toward the
    # per-minute quota so dashboard/edit refreshes cannot lock the creator out.
    if request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        await quota(
            request.app.state.redis,
            f"rate:{user.id}",
            get_settings().rate_limit_per_minute,
            60,
        )
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def owned(db, model, object_id, user_id):
    item = await db.scalar(select(model).where(model.id == object_id, model.user_id == user_id))
    if not item:
        raise AppError("NOT_FOUND", "Resource not found", 404)
    return item
