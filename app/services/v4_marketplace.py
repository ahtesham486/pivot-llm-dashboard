"""F036 v4: human-review marketplace self-service + Stripe Connect payouts.

Builds on the existing marketplace workflow in
``app.services.completion_leaders`` (reviewer registry = AdminCompletionRecord
kind ``human_reviewer``; requests = CompletionRecord kind
``human_review_request``) without changing it: self-registered reviewers are
the same records, so admin assign/auto-match/list keep working unchanged.

Auth: reuses existing primitives — argon2 ``app.core.security.passwords``
and HS256 ``token``/``decode`` — with marketplace-scoped token types
(``marketplace_reviewer_access`` / ``marketplace_reviewer_refresh``), so a
creator ``access`` token is rejected here and a reviewer token is rejected
by creator endpoints. Refresh JTIs are stored hashed-scope records
(AdminCompletionRecord) and rotated/revoked; no new tables/migration.

Payments: Stripe Connect (Express accounts, account links, transfers) is
code-complete but env-gated. When Stripe Connect is not configured every
payment action fails honestly with 503 and the workflow stays usable with
external payment explicitly labelled (existing
``completion_leaders.set_review_payment_state``). No payment state is ever
fabricated: payout records mirror Stripe responses / webhook events only.

Env vars (read via os.environ, existing Settings as fallback; coordinator
mirrors into .env.example):
  STRIPE_SECRET_KEY (existing), STRIPE_WEBHOOK_SECRET (existing),
  STRIPE_CONNECT_ENABLED, STRIPE_CONNECT_ACCOUNT_TYPE (default express),
  STRIPE_CONNECT_REFRESH_URL, STRIPE_CONNECT_RETURN_URL,
  STRIPE_CONNECT_WEBHOOK_SECRET (falls back to STRIPE_WEBHOOK_SECRET),
  MARKETPLACE_FEE_BPS (default 0; platform fee withheld from transfer),
  MARKETPLACE_REVIEWER_ACCESS_MINUTES (default: access_token_minutes),
  MARKETPLACE_REVIEWER_REFRESH_DAYS (default: refresh_token_days)
"""

from __future__ import annotations

import os
import re
from datetime import timedelta

import httpx
from argon2.exceptions import VerificationError
from sqlalchemy import select

from app.core.errors import AppError
from app.core.security import decode, passwords, token
from app.models.completion import AdminCompletionRecord, CompletionRecord
from app.models.entities import now, uid
from app.services.completion_leaders import (
    K_REVIEW_REQUEST,
    K_REVIEWER,
    complete_review,
)

ROLE = "marketplace_reviewer"
ACCESS_KIND = "marketplace_reviewer_access"
REFRESH_KIND = "marketplace_reviewer_refresh"
K_REFRESH = "marketplace_reviewer_refresh"
K_PAYOUT = "marketplace_payout"
K_CONNECT_EVENT = "marketplace_stripe_event"
STRIPE_API = "https://api.stripe.com/v1"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")


def _env(name: str, env: dict | None = None) -> str:
    source = os.environ if env is None else env
    value = str(source.get(name, "") or "").strip()
    if value:
        return value
    if env is not None:
        return ""
    # Existing Settings fallbacks for Stripe keys already in config.
    field = {
        "STRIPE_SECRET_KEY": "stripe_secret_key",
        "STRIPE_WEBHOOK_SECRET": "stripe_webhook_secret",
    }.get(name)
    if field:
        try:
            from app.core.config import get_settings

            raw = getattr(get_settings(), field, "")
            return str(raw.get_secret_value() if hasattr(raw, "get_secret_value") else raw).strip()
        except Exception:
            return ""
    return ""


def _env_bool(name: str, default: bool, env: dict | None = None) -> bool:
    raw = _env(name, env).lower()
    return default if not raw else raw in {"1", "true", "yes", "on"}


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


# --------------------------------------------------------------------------
# Reviewer records / views (never leak password hash)
# --------------------------------------------------------------------------


async def _reviewer_row(db, reviewer_id: str) -> AdminCompletionRecord | None:
    return await db.scalar(
        select(AdminCompletionRecord).where(
            AdminCompletionRecord.kind == K_REVIEWER,
            AdminCompletionRecord.key == reviewer_id,
        )
    )


async def _reviewer_by_email(db, email: str) -> AdminCompletionRecord | None:
    rows = (
        await db.scalars(
            select(AdminCompletionRecord).where(AdminCompletionRecord.kind == K_REVIEWER)
        )
    ).all()
    return next(
        (r for r in rows if str((r.payload or {}).get("email", "")).casefold() == email),
        None,
    )


def reviewer_view(row: AdminCompletionRecord) -> dict:
    payload = dict(row.payload or {})
    payload.pop("password_hash", None)
    connect = payload.get("stripe_connect") or {}
    return {
        **payload,
        "reviewer_id": payload.get("reviewer_id") or row.key,
        "role": ROLE,
        "status": row.status,
        "available": row.status == "active"
        and bool((payload.get("availability") or {}).get("available", True)),
        "stripe_connect": {
            "account_id": connect.get("account_id"),
            "onboarding_state": connect.get("onboarding_state", "not_started"),
            "charges_enabled": connect.get("charges_enabled"),
            "payouts_enabled": connect.get("payouts_enabled"),
            "details_submitted": connect.get("details_submitted"),
            "requirements_currently_due": connect.get("requirements_currently_due", []),
        },
        "payment_processed_in_app": bool(connect.get("account_id")),
    }


async def get_reviewer(db, reviewer_id: str) -> dict:
    row = await _reviewer_row(db, reviewer_id)
    if row is None:
        raise AppError("NOT_FOUND", "Reviewer not found", 404)
    return reviewer_view(row)


# --------------------------------------------------------------------------
# Self-service auth (register / login / refresh / logout)
# --------------------------------------------------------------------------


def _validate_profile_fields(display_name, expertise, currency, capacity):
    if not str(display_name or "").strip():
        raise AppError("REVIEWER_INVALID", "Display name is required", 422)
    if not expertise:
        raise AppError("REVIEWER_INVALID", "At least one expertise area is required", 422)
    if not CURRENCY_RE.match(str(currency or "")):
        raise AppError("REVIEWER_INVALID", "Currency must be a 3-letter code", 422)
    if not 1 <= int(capacity) <= 100:
        raise AppError("REVIEWER_INVALID", "Capacity must be 1-100", 422)


async def register_reviewer_self_service(
    db,
    *,
    email,
    password,
    display_name,
    expertise,
    languages=None,
    rate_minor=None,
    currency="GBP",
    capacity=3,
    bio="",
    timezone="",
):
    email = str(email or "").strip().casefold()
    if not EMAIL_RE.match(email):
        raise AppError("REVIEWER_INVALID", "A valid email is required", 422)
    if len(str(password or "")) < 10:
        raise AppError("REVIEWER_INVALID", "Password must be at least 10 characters", 422)
    _validate_profile_fields(display_name, expertise, currency, capacity)
    if rate_minor is not None and int(rate_minor) < 0:
        raise AppError("REVIEWER_INVALID", "rate_minor must be >= 0", 422)
    if await _reviewer_by_email(db, email) is not None:
        raise AppError("ACCOUNT_EXISTS", "A reviewer account with this email exists", 409)
    reviewer_id = uid()
    payload = {
        "reviewer_id": reviewer_id,
        "email": email,
        "password_hash": passwords.hash(str(password)),
        "role": ROLE,
        "auth_provider": "password",
        "self_service": True,
        "display_name": str(display_name)[:200],
        "expertise": [str(e).casefold() for e in expertise][:20],
        "languages": [str(lang).casefold() for lang in (languages or [])][:10],
        "rate_minor": rate_minor,
        "currency": str(currency).upper(),
        "capacity": int(capacity),
        "bio": str(bio)[:2000],
        "timezone": str(timezone)[:80],
        "availability": {"available": True, "weekly_hours": [], "timezone": str(timezone)[:80]},
        "payout_ref_external": "",
        "stripe_connect": {"account_id": None, "onboarding_state": "not_started"},
        "registered_by": "self_service",
        "registered_at": _iso(now()),
    }
    row = AdminCompletionRecord(
        kind=K_REVIEWER, key=reviewer_id, status="active", origin="system", payload=payload
    )
    db.add(row)
    await db.commit()
    return reviewer_view(row)


async def _issue_tokens(db, reviewer_id: str, env: dict | None = None) -> dict:
    from app.core.config import get_settings

    settings = get_settings()
    try:
        access_minutes = int(
            _env("MARKETPLACE_REVIEWER_ACCESS_MINUTES", env) or settings.access_token_minutes
        )
    except ValueError:
        access_minutes = settings.access_token_minutes
    try:
        refresh_days = int(
            _env("MARKETPLACE_REVIEWER_REFRESH_DAYS", env) or settings.refresh_token_days
        )
    except ValueError:
        refresh_days = settings.refresh_token_days
    refresh_jti = uid()
    expires = now() + timedelta(days=max(1, refresh_days))
    db.add(
        AdminCompletionRecord(
            kind=K_REFRESH,
            key=refresh_jti,
            status="active",
            origin="system",
            payload={"reviewer_id": reviewer_id, "expires_at": _iso(expires)},
        )
    )
    await db.commit()
    return {
        "access_token": token(reviewer_id, ACCESS_KIND, max(60, access_minutes * 60)),
        "refresh_token": token(
            reviewer_id, REFRESH_KIND, max(1, refresh_days) * 86400, jti=refresh_jti
        ),
        "token_type": "bearer",
        "role": ROLE,
        "reviewer_id": reviewer_id,
    }


async def login_reviewer(db, *, email, password, env: dict | None = None) -> dict:
    email = str(email or "").strip().casefold()
    row = await _reviewer_by_email(db, email)
    valid = False
    if row is not None and (row.payload or {}).get("password_hash"):
        try:
            valid = passwords.verify(row.payload["password_hash"], str(password or ""))
        except VerificationError:
            valid = False
    if not valid or row is None:
        raise AppError("INVALID_CREDENTIALS", "Invalid email or password", 401)
    if row.status == "suspended":
        raise AppError("REVIEWER_SUSPENDED", "Reviewer account is suspended", 403)
    tokens = await _issue_tokens(db, row.key, env)
    return {**tokens, "reviewer": reviewer_view(row)}


async def refresh_reviewer_token(db, *, refresh_token, env: dict | None = None) -> dict:
    claims = decode(str(refresh_token or ""), REFRESH_KIND)  # 401 on wrong kind
    row = await db.scalar(
        select(AdminCompletionRecord).where(
            AdminCompletionRecord.kind == K_REFRESH,
            AdminCompletionRecord.key == claims["jti"],
            AdminCompletionRecord.status == "active",
        )
    )
    if row is None or (row.payload or {}).get("reviewer_id") != claims["sub"]:
        raise AppError("INVALID_TOKEN", "Refresh token was revoked or already used", 401)
    row.status = "revoked"  # rotate: old refresh token is single-use
    await db.commit()
    reviewer = await _reviewer_row(db, claims["sub"])
    if reviewer is None or reviewer.status == "suspended":
        raise AppError("INVALID_TOKEN", "Reviewer no longer active", 401)
    return await _issue_tokens(db, claims["sub"], env)


async def logout_reviewer(db, *, refresh_token) -> dict:
    claims = decode(str(refresh_token or ""), REFRESH_KIND)
    row = await db.scalar(
        select(AdminCompletionRecord).where(
            AdminCompletionRecord.kind == K_REFRESH,
            AdminCompletionRecord.key == claims["jti"],
        )
    )
    if row is not None:
        row.status = "revoked"
        await db.commit()
    return {"logged_out": True}


async def authenticate_reviewer(db, access_token: str) -> AdminCompletionRecord:
    """Role-scoped auth: only marketplace_reviewer_access tokens pass."""
    claims = decode(str(access_token or ""), ACCESS_KIND)
    row = await _reviewer_row(db, claims["sub"])
    if row is None:
        raise AppError("AUTH_REQUIRED", "Reviewer no longer exists", 401)
    if row.status == "suspended":
        raise AppError("REVIEWER_SUSPENDED", "Reviewer account is suspended", 403)
    return row


# --------------------------------------------------------------------------
# Profile / availability
# --------------------------------------------------------------------------


async def update_reviewer_profile(db, reviewer_id: str, **fields) -> dict:
    row = await _reviewer_row(db, reviewer_id)
    if row is None:
        raise AppError("NOT_FOUND", "Reviewer not found", 404)
    payload = dict(row.payload or {})
    allowed = {
        "display_name",
        "expertise",
        "languages",
        "rate_minor",
        "currency",
        "capacity",
        "bio",
        "timezone",
        "payout_ref_external",
    }
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    merged = {**payload, **updates}
    _validate_profile_fields(
        merged.get("display_name"),
        merged.get("expertise"),
        merged.get("currency", "GBP"),
        merged.get("capacity", 3),
    )
    if "expertise" in updates:
        updates["expertise"] = [str(e).casefold() for e in updates["expertise"]][:20]
    if "languages" in updates:
        updates["languages"] = [str(x).casefold() for x in updates["languages"]][:10]
    if "currency" in updates:
        updates["currency"] = str(updates["currency"]).upper()
    if "display_name" in updates:
        updates["display_name"] = str(updates["display_name"])[:200]
    if "bio" in updates:
        updates["bio"] = str(updates["bio"])[:2000]
    payload.update(updates)
    payload["profile_updated_at"] = _iso(now())
    row.payload = payload
    await db.commit()
    return reviewer_view(row)


async def set_reviewer_availability(
    db, reviewer_id: str, *, available: bool, weekly_hours=None, timezone=None
) -> dict:
    row = await _reviewer_row(db, reviewer_id)
    if row is None:
        raise AppError("NOT_FOUND", "Reviewer not found", 404)
    if row.status == "suspended":
        raise AppError(
            "REVIEWER_SUSPENDED",
            "Suspended reviewers cannot change availability; contact admin",
            403,
        )
    hours = []
    for entry in (weekly_hours or [])[:28]:
        if not isinstance(entry, dict) or not entry.get("day"):
            raise AppError("AVAILABILITY_INVALID", "weekly_hours entries need a day", 422)
        hours.append(
            {
                "day": str(entry["day"]).casefold()[:12],
                "start": str(entry.get("start", ""))[:8],
                "end": str(entry.get("end", ""))[:8],
            }
        )
    payload = dict(row.payload or {})
    availability = dict(payload.get("availability") or {})
    availability.update(
        {
            "available": bool(available),
            "weekly_hours": hours
            if weekly_hours is not None
            else availability.get("weekly_hours", []),
            "timezone": str(timezone)[:80] if timezone else availability.get("timezone", ""),
            "updated_at": _iso(now()),
        }
    )
    payload["availability"] = availability
    row.payload = payload
    # Paused reviewers drop out of admin auto-match/list (active-only there);
    # coming back available reactivates unless admin suspended them.
    row.status = "active" if available else "paused"
    await db.commit()
    return reviewer_view(row)


# --------------------------------------------------------------------------
# Assignments: inbox, open requests, claim, accept/decline, complete
# --------------------------------------------------------------------------


def _assignment_view(row: CompletionRecord) -> dict:
    payload = dict(row.payload or {})
    # Reviewer sees the work, not creator identity/account internals.
    return {
        "request_id": row.id,
        "status": row.status,
        "topic": payload.get("topic"),
        "content_ref": payload.get("content_ref"),
        "niche": payload.get("niche"),
        "language": payload.get("language"),
        "notes": payload.get("notes"),
        "reviewer_id": payload.get("reviewer_id"),
        "acceptance": payload.get("acceptance"),
        "requested_at": payload.get("requested_at"),
        "assigned_at": payload.get("assigned_at"),
        "accepted_at": payload.get("accepted_at"),
        "completed_at": payload.get("completed_at"),
        "rate_minor": payload.get("rate_minor"),
        "currency": payload.get("currency"),
        "payment_state": payload.get("payment_state"),
        "marketplace_payment": payload.get("marketplace_payment"),
        "payment_mode": (
            "stripe_connect"
            if (payload.get("marketplace_payment") or {}).get("mode") == "stripe_connect"
            else "external_only"
        ),
    }


async def _request_row(db, request_id: str) -> CompletionRecord | None:
    return await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == request_id,
            CompletionRecord.kind == K_REVIEW_REQUEST,
        )
    )


async def _open_load(db, reviewer_id: str) -> int:
    rows = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.kind == K_REVIEW_REQUEST,
                CompletionRecord.status.in_(["assigned", "in_progress"]),
            )
        )
    ).all()
    return sum(1 for r in rows if (r.payload or {}).get("reviewer_id") == reviewer_id)


async def list_assignments(db, reviewer_id: str, *, status: str | None = None) -> dict:
    rows = (
        await db.scalars(
            select(CompletionRecord)
            .where(CompletionRecord.kind == K_REVIEW_REQUEST)
            .order_by(CompletionRecord.created_at.desc())
        )
    ).all()
    mine = [r for r in rows if (r.payload or {}).get("reviewer_id") == reviewer_id]
    if status:
        mine = [r for r in mine if r.status == status]
    return {"assignments": [_assignment_view(r) for r in mine]}


async def list_open_requests(db, reviewer_id: str) -> dict:
    reviewer = await get_reviewer(db, reviewer_id)
    rows = (
        await db.scalars(
            select(CompletionRecord)
            .where(
                CompletionRecord.kind == K_REVIEW_REQUEST,
                CompletionRecord.status == "requested",
            )
            .order_by(CompletionRecord.created_at.desc())
        )
    ).all()
    out = []
    for row in rows:
        payload = row.payload or {}
        if reviewer_id in (payload.get("declined_reviewer_ids") or []):
            continue
        niche = payload.get("niche") or ""
        language = payload.get("language") or ""
        if niche and niche not in reviewer.get("expertise", []):
            continue
        if language and language not in reviewer.get("languages", []):
            continue
        out.append(_assignment_view(row))
    return {"open_requests": out, "matching_basis": "expertise_and_language"}


async def claim_assignment(db, reviewer_id: str, request_id: str) -> dict:
    reviewer_row = await _reviewer_row(db, reviewer_id)
    if reviewer_row is None:
        raise AppError("NOT_FOUND", "Reviewer not found", 404)
    if reviewer_row.status != "active":
        raise AppError("REVIEWER_UNAVAILABLE", "Reviewer is not active/available", 409)
    row = await _request_row(db, request_id)
    if row is None:
        raise AppError("NOT_FOUND", "Review request not found", 404)
    if row.status != "requested":
        raise AppError("REVIEW_NOT_CLAIMABLE", f"Request is {row.status}", 409)
    payload = dict(row.payload or {})
    if reviewer_id in (payload.get("declined_reviewer_ids") or []):
        raise AppError("REVIEW_DECLINED", "You previously declined this request", 409)
    reviewer = reviewer_view(reviewer_row)
    niche, language = payload.get("niche") or "", payload.get("language") or ""
    if niche and niche not in reviewer.get("expertise", []):
        raise AppError("NO_REVIEWER_MATCH", "Request niche is outside your expertise", 409)
    if language and language not in reviewer.get("languages", []):
        raise AppError("NO_REVIEWER_MATCH", "Request language is outside your languages", 409)
    if await _open_load(db, reviewer_id) >= int(reviewer.get("capacity") or 1):
        raise AppError("REVIEWER_AT_CAPACITY", "Reviewer is at capacity", 409)
    payload.update(
        {
            "reviewer_id": reviewer_id,
            "reviewer_display_name": reviewer.get("display_name"),
            "assigned_at": _iso(now()),
            "assigned_by": f"reviewer_claim:{reviewer_id}",
            "acceptance": "pending",
            "rate_minor": reviewer.get("rate_minor"),
            "currency": reviewer.get("currency"),
        }
    )
    row.payload = payload
    row.status = "assigned"
    await db.commit()
    return _assignment_view(row)


async def _own_assignment(db, reviewer_id: str, request_id: str) -> CompletionRecord:
    row = await _request_row(db, request_id)
    if row is None:
        raise AppError("NOT_FOUND", "Review request not found", 404)
    if (row.payload or {}).get("reviewer_id") != reviewer_id:
        raise AppError("NOT_YOUR_ASSIGNMENT", "Assignment belongs to another reviewer", 403)
    return row


async def accept_assignment(db, reviewer_id: str, request_id: str) -> dict:
    row = await _own_assignment(db, reviewer_id, request_id)
    if row.status == "in_progress" and (row.payload or {}).get("acceptance") == "accepted":
        return _assignment_view(row)  # idempotent re-accept
    if row.status != "assigned":
        raise AppError("REVIEW_NOT_ACCEPTABLE", f"Request is {row.status}", 409)
    row.payload = {
        **(row.payload or {}),
        "acceptance": "accepted",
        "accepted_at": _iso(now()),
    }
    row.status = "in_progress"
    await db.commit()
    return _assignment_view(row)


async def decline_assignment(db, reviewer_id: str, request_id: str, *, reason="") -> dict:
    row = await _own_assignment(db, reviewer_id, request_id)
    if row.status not in {"assigned", "in_progress"}:
        raise AppError("REVIEW_NOT_DECLINABLE", f"Request is {row.status}", 409)
    payload = dict(row.payload or {})
    declined = list(payload.get("declined_reviewer_ids") or [])
    if reviewer_id not in declined:
        declined.append(reviewer_id)
    payload.update(
        {
            "reviewer_id": None,
            "reviewer_display_name": None,
            "acceptance": None,
            "declined_reviewer_ids": declined,
            "last_declined_at": _iso(now()),
            "last_decline_reason": str(reason)[:500],
        }
    )
    row.payload = payload
    row.status = "requested"  # back to the pool for admin assign / other claim
    await db.commit()
    return _assignment_view(row)


async def complete_assignment(
    db, reviewer_id: str, request_id: str, *, feedback, score=None
) -> dict:
    row = await _own_assignment(db, reviewer_id, request_id)
    if row.status == "assigned":
        raise AppError("REVIEW_NOT_ACCEPTED", "Accept the assignment before completing it", 409)
    result = await complete_review(
        db, request_id, feedback=feedback, score=score, actor=f"reviewer:{reviewer_id}"
    )
    return {
        **_assignment_view(await _request_row(db, request_id)),
        "feedback_recorded": True,
        "completed_by": result.get("completed_by"),
    }


# --------------------------------------------------------------------------
# Stripe Connect (env-gated, mockable transport, honest 503 unconfigured)
# --------------------------------------------------------------------------


def stripe_connect_status(env: dict | None = None) -> dict:
    secret = _env("STRIPE_SECRET_KEY", env)
    enabled = _env_bool("STRIPE_CONNECT_ENABLED", False, env)
    refresh_url = _env("STRIPE_CONNECT_REFRESH_URL", env)
    return_url = _env("STRIPE_CONNECT_RETURN_URL", env)
    webhook_secret = _env("STRIPE_CONNECT_WEBHOOK_SECRET", env) or _env(
        "STRIPE_WEBHOOK_SECRET", env
    )
    missing = []
    if not enabled:
        missing.append("STRIPE_CONNECT_ENABLED")
    if not secret:
        missing.append("STRIPE_SECRET_KEY")
    if not refresh_url:
        missing.append("STRIPE_CONNECT_REFRESH_URL")
    if not return_url:
        missing.append("STRIPE_CONNECT_RETURN_URL")
    return {
        "configured": not missing,
        "enabled": enabled,
        "secret_key_present": bool(secret),
        "webhook_secret_present": bool(webhook_secret),
        "account_type": _env("STRIPE_CONNECT_ACCOUNT_TYPE", env) or "express",
        "missing_env": missing,
        "payment_mode": "stripe_connect" if not missing else "external_only",
        "note": (
            "Stripe Connect transfers to reviewer Express accounts"
            if not missing
            else "Stripe Connect not configured: payments stay external-only "
            "and must be labelled as such; workflow remains usable"
        ),
    }


def _require_connect(env: dict | None = None) -> dict:
    status = stripe_connect_status(env)
    if not status["configured"]:
        raise AppError(
            "MARKETPLACE_PAYMENT_UNAVAILABLE",
            "Stripe Connect is not configured (missing: "
            f"{', '.join(status['missing_env'])}); payment is external-only",
            503,
            payment_mode="external_only",
            missing_env=status["missing_env"],
        )
    return status


async def _stripe_request(
    method: str,
    path: str,
    *,
    env: dict | None = None,
    form: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
    idempotency_key: str | None = None,
    stripe_account: str | None = None,
) -> dict:
    secret = _env("STRIPE_SECRET_KEY", env)
    headers = {"Authorization": f"Bearer {secret}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    if stripe_account:
        headers["Stripe-Account"] = stripe_account
    own = client is None
    http = client or httpx.AsyncClient(transport=transport, timeout=30)
    try:
        response = await http.request(
            method, f"{STRIPE_API}/{path}", data=form or {}, headers=headers
        )
    except httpx.HTTPError as exc:
        raise AppError(
            "STRIPE_API_ERROR", f"Stripe unreachable: {type(exc).__name__}", 502
        ) from exc
    finally:
        if own:
            await http.aclose()
    if response.status_code >= 400:
        raise AppError(
            "STRIPE_API_ERROR",
            f"Stripe request failed (HTTP {response.status_code})",
            502,
            body=response.text[:300],
            provider_status=response.status_code,
        )
    return response.json()


async def _save_connect(db, row: AdminCompletionRecord, connect: dict) -> None:
    payload = dict(row.payload or {})
    payload["stripe_connect"] = {**(payload.get("stripe_connect") or {}), **connect}
    row.payload = payload
    await db.commit()


async def start_connect_onboarding(
    db,
    reviewer_id: str,
    *,
    env: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict:
    status = _require_connect(env)
    row = await _reviewer_row(db, reviewer_id)
    if row is None:
        raise AppError("NOT_FOUND", "Reviewer not found", 404)
    payload = row.payload or {}
    connect = dict(payload.get("stripe_connect") or {})
    account_id = connect.get("account_id")
    if not account_id:
        account = await _stripe_request(
            "POST",
            "accounts",
            env=env,
            transport=transport,
            client=client,
            idempotency_key=f"marketplace-connect-account-{reviewer_id}",
            form={
                "type": status["account_type"],
                "email": payload.get("email", ""),
                "capabilities[transfers][requested]": "true",
                "metadata[reviewer_id]": reviewer_id,
                "metadata[role]": ROLE,
            },
        )
        account_id = account.get("id")
        if not account_id:
            raise AppError("STRIPE_API_ERROR", "Stripe returned no account id", 502)
        await _save_connect(
            db,
            row,
            {"account_id": account_id, "onboarding_state": "account_created"},
        )
    link = await _stripe_request(
        "POST",
        "account_links",
        env=env,
        transport=transport,
        client=client,
        form={
            "account": account_id,
            "refresh_url": _env("STRIPE_CONNECT_REFRESH_URL", env),
            "return_url": _env("STRIPE_CONNECT_RETURN_URL", env),
            "type": "account_onboarding",
        },
    )
    await _save_connect(db, row, {"onboarding_state": "link_issued"})
    return {
        "reviewer_id": reviewer_id,
        "stripe_account_id": account_id,
        "onboarding_url": link.get("url"),
        "expires_at": link.get("expires_at"),
        "onboarding_state": "link_issued",
        "payment_mode": "stripe_connect",
    }


async def refresh_connect_status(
    db,
    reviewer_id: str,
    *,
    env: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict:
    _require_connect(env)
    row = await _reviewer_row(db, reviewer_id)
    if row is None:
        raise AppError("NOT_FOUND", "Reviewer not found", 404)
    account_id = ((row.payload or {}).get("stripe_connect") or {}).get("account_id")
    if not account_id:
        raise AppError("CONNECT_NOT_STARTED", "Reviewer has no Stripe Connect account yet", 409)
    account = await _stripe_request(
        "GET", f"accounts/{account_id}", env=env, transport=transport, client=client
    )
    return await _apply_account_state(db, row, account)


async def _apply_account_state(db, row: AdminCompletionRecord, account: dict) -> dict:
    requirements = account.get("requirements") or {}
    currently_due = requirements.get("currently_due") or []
    payouts_enabled = bool(account.get("payouts_enabled"))
    details = bool(account.get("details_submitted"))
    if payouts_enabled and details and not currently_due:
        state = "complete"
    elif requirements.get("disabled_reason"):
        state = "restricted"
    else:
        state = "pending"
    await _save_connect(
        db,
        row,
        {
            "account_id": account.get("id"),
            "onboarding_state": state,
            "charges_enabled": bool(account.get("charges_enabled")),
            "payouts_enabled": payouts_enabled,
            "details_submitted": details,
            "requirements_currently_due": currently_due,
            "disabled_reason": requirements.get("disabled_reason"),
            "status_checked_at": _iso(now()),
        },
    )
    return reviewer_view(row)["stripe_connect"] | {"reviewer_id": row.key}


def _fee_bps(env: dict | None = None) -> int:
    try:
        return max(0, min(int(_env("MARKETPLACE_FEE_BPS", env) or 0), 10_000))
    except ValueError:
        return 0


async def _payout_rows(db, reviewer_id: str | None = None):
    rows = (
        await db.scalars(
            select(AdminCompletionRecord).where(AdminCompletionRecord.kind == K_PAYOUT)
        )
    ).all()
    if reviewer_id:
        rows = [r for r in rows if (r.payload or {}).get("reviewer_id") == reviewer_id]
    return rows


def _payout_view(row: AdminCompletionRecord) -> dict:
    return {"payout_id": row.key, "state": row.status, **(row.payload or {})}


async def create_payout(
    db,
    reviewer_id: str,
    request_id: str,
    *,
    amount_minor: int | None = None,
    env: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict:
    """Transfer the review fee to the reviewer's Connect account.

    Idempotent per request: an existing created/paid payout is returned
    instead of transferring twice; the Stripe call also carries a
    deterministic Idempotency-Key. Unconfigured Stripe -> honest 503,
    external-payment workflow untouched.
    """
    _require_connect(env)
    row = await _own_assignment(db, reviewer_id, request_id)
    if row.status != "completed":
        raise AppError("REVIEW_NOT_COMPLETED", "Payout requires a completed review", 409)
    existing = [
        r
        for r in await _payout_rows(db, reviewer_id)
        if (r.payload or {}).get("request_id") == request_id
        and r.status in {"transfer_created", "paid"}
    ]
    if existing:
        return {**_payout_view(existing[0]), "duplicate": True}
    reviewer_row = await _reviewer_row(db, reviewer_id)
    connect = (reviewer_row.payload or {}).get("stripe_connect") or {}
    account_id = connect.get("account_id")
    if not account_id:
        raise AppError(
            "CONNECT_NOT_STARTED",
            "Reviewer must finish Stripe Connect onboarding before payout",
            409,
            payment_mode="external_only",
        )
    if connect.get("payouts_enabled") is False and connect.get("onboarding_state") in {
        "pending",
        "restricted",
        "link_issued",
        "account_created",
    }:
        raise AppError(
            "CONNECT_PAYOUTS_NOT_ENABLED",
            "Stripe Connect payouts are not enabled for this reviewer yet",
            409,
            onboarding_state=connect.get("onboarding_state"),
        )
    payload = row.payload or {}
    gross = amount_minor if amount_minor is not None else payload.get("rate_minor")
    if gross is None or int(gross) <= 0:
        raise AppError(
            "PAYOUT_AMOUNT_REQUIRED",
            "No rate recorded for this review; supply amount_minor",
            422,
        )
    gross = int(gross)
    fee = gross * _fee_bps(env) // 10_000
    net = gross - fee
    currency = str(payload.get("currency") or "GBP").lower()
    transfer = await _stripe_request(
        "POST",
        "transfers",
        env=env,
        transport=transport,
        client=client,
        idempotency_key=f"marketplace-payout-{request_id}",
        form={
            "amount": str(net),
            "currency": currency,
            "destination": account_id,
            "transfer_group": request_id,
            "metadata[request_id]": request_id,
            "metadata[reviewer_id]": reviewer_id,
            "metadata[role]": ROLE,
        },
    )
    payout_id = uid()
    record = AdminCompletionRecord(
        kind=K_PAYOUT,
        key=payout_id,
        status="transfer_created",
        origin="system",
        payload={
            "reviewer_id": reviewer_id,
            "request_id": request_id,
            "gross_minor": gross,
            "platform_fee_minor": fee,
            "amount_minor": net,
            "currency": currency.upper(),
            "stripe_account_id": account_id,
            "stripe_transfer_id": transfer.get("id"),
            "transfer_group": request_id,
            "payment_mode": "stripe_connect",
            "created_at": _iso(now()),
        },
    )
    db.add(record)
    row.payload = {
        **payload,
        "payout_completed": True,
        "marketplace_payment": {
            "mode": "stripe_connect",
            "state": "transfer_created",
            "payout_id": payout_id,
            "stripe_transfer_id": transfer.get("id"),
            "amount_minor": net,
            "currency": currency.upper(),
        },
    }
    await db.commit()
    return {**_payout_view(record), "duplicate": False}


async def marketplace_payment_status(db, reviewer_id: str, *, env: dict | None = None) -> dict:
    reviewer = await get_reviewer(db, reviewer_id)
    payouts = [_payout_view(r) for r in await _payout_rows(db, reviewer_id)]
    status = stripe_connect_status(env)
    return {
        "reviewer_id": reviewer_id,
        "payment_mode": status["payment_mode"],
        "stripe_connect": {**status, **reviewer["stripe_connect"]},
        "payouts": payouts,
        "external_payment_label": (
            None
            if status["configured"]
            else "external_only: record invoice/paid references via admin "
            "payment-state workflow; nothing is charged in-app"
        ),
    }


async def handle_connect_event(db, event: dict) -> dict:
    """Idempotent Stripe Connect webhook application (own event ledger, so
    it composes with billing.apply_stripe_event without double-applying)."""
    event_id, event_type = event.get("id"), event.get("type", "")
    if not event_id:
        raise AppError("STRIPE_EVENT_INVALID", "Event has no id", 422)
    existing = await db.scalar(
        select(AdminCompletionRecord).where(
            AdminCompletionRecord.kind == K_CONNECT_EVENT,
            AdminCompletionRecord.key == event_id,
        )
    )
    if existing is not None:
        return {"duplicate": True, "applied": False, "type": event_type}
    obj = (event.get("data") or {}).get("object") or {}
    metadata = obj.get("metadata") or {}
    db.add(
        AdminCompletionRecord(
            kind=K_CONNECT_EVENT,
            key=event_id,
            status="processed",
            origin="system",
            payload={"type": event_type, "object_id": obj.get("id")},
        )
    )
    await db.flush()
    applied = False
    if event_type == "account.updated":
        reviewer_id = metadata.get("reviewer_id")
        row = await _reviewer_row(db, reviewer_id) if reviewer_id else None
        if row is None:  # match by connected account id
            rows = (
                await db.scalars(
                    select(AdminCompletionRecord).where(AdminCompletionRecord.kind == K_REVIEWER)
                )
            ).all()
            row = next(
                (
                    r
                    for r in rows
                    if ((r.payload or {}).get("stripe_connect") or {}).get("account_id")
                    == obj.get("id")
                ),
                None,
            )
        if row is not None:
            await _apply_account_state(db, row, obj)
            applied = True
    elif event_type in {"transfer.created", "transfer.reversed", "payout.paid", "payout.failed"}:
        request_id = metadata.get("request_id") or obj.get("transfer_group")
        payouts = await _payout_rows(db)
        match = next(
            (
                r
                for r in payouts
                if (request_id and (r.payload or {}).get("request_id") == request_id)
                or (r.payload or {}).get("stripe_transfer_id") == obj.get("id")
            ),
            None,
        )
        if match is not None:
            new_state = {
                "transfer.created": "transfer_created",
                "transfer.reversed": "reversed",
                "payout.paid": "paid",
                "payout.failed": "payout_failed",
            }[event_type]
            match.status = new_state
            match.payload = {
                **(match.payload or {}),
                "last_event_type": event_type,
                "last_event_at": _iso(now()),
            }
            request = await _request_row(db, (match.payload or {}).get("request_id", ""))
            if request is not None:
                mp = dict((request.payload or {}).get("marketplace_payment") or {})
                mp["state"] = new_state
                request.payload = {
                    **(request.payload or {}),
                    "marketplace_payment": mp,
                    "payout_completed": new_state in {"transfer_created", "paid"},
                }
            applied = True
    await db.commit()
    return {"duplicate": False, "applied": applied, "type": event_type}


def marketplace_status(env: dict | None = None) -> dict:
    return {
        "feature": "F036",
        "reviewer_self_service_auth": True,
        "auth_role": ROLE,
        "assignment_accept_decline_claim": True,
        "stripe_connect": stripe_connect_status(env),
        "external_payment_fallback": True,
        "fabricated": False,
    }
