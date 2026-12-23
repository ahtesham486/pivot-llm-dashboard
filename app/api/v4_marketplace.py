"""F036 v4 API: reviewer self-service marketplace + Stripe Connect.

Router prefix ``/marketplace`` — coordinator registers it (expected mount:
``/api/v1/marketplace``). Reviewer endpoints require a marketplace-scoped
bearer token (``marketplace_reviewer_access``); creator tokens are rejected.
Unconfigured Stripe Connect surfaces as honest 503 with external-payment
labelling; the assignment workflow itself never depends on Stripe.
"""

from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from app.api.deps import DB, quota
from app.core.errors import AppError
from app.services import v4_marketplace as svc
from app.services.billing import verify_webhook_signature

router = APIRouter(prefix="/marketplace", tags=["Marketplace Reviewers"])
_bearer = HTTPBearer(auto_error=False)


async def _auth_limit(request: Request) -> None:
    redis = getattr(request.app.state, "redis", None)
    if redis is not None and request.client is not None:
        await quota(redis, f"marketplace-auth:{request.client.host}", 10, 60)


async def current_reviewer(
    db: DB,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
):
    if not credentials:
        raise AppError("AUTH_REQUIRED", "Bearer reviewer token required", 401)
    row = await svc.authenticate_reviewer(db, credentials.credentials)
    return row.key  # reviewer_id


ReviewerId = Annotated[str, Depends(current_reviewer)]


class RegisterInput(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=10, max_length=200)
    display_name: str = Field(min_length=1, max_length=200)
    expertise: list[str] = Field(min_length=1, max_length=20)
    languages: list[str] = Field(default_factory=list, max_length=10)
    rate_minor: int | None = Field(default=None, ge=0)
    currency: str = Field(default="GBP", min_length=3, max_length=3)
    capacity: int = Field(default=3, ge=1, le=100)
    bio: str = Field(default="", max_length=2000)
    timezone: str = Field(default="", max_length=80)


class LoginInput(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=200)


class RefreshInput(BaseModel):
    refresh_token: str = Field(min_length=1)


class ProfileInput(BaseModel):
    display_name: str | None = Field(default=None, max_length=200)
    expertise: list[str] | None = Field(default=None, max_length=20)
    languages: list[str] | None = Field(default=None, max_length=10)
    rate_minor: int | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    capacity: int | None = Field(default=None, ge=1, le=100)
    bio: str | None = Field(default=None, max_length=2000)
    timezone: str | None = Field(default=None, max_length=80)
    payout_ref_external: str | None = Field(default=None, max_length=200)


class WeeklyHours(BaseModel):
    day: str = Field(min_length=1, max_length=12)
    start: str = Field(default="", max_length=8)
    end: str = Field(default="", max_length=8)


class AvailabilityInput(BaseModel):
    available: bool
    weekly_hours: list[WeeklyHours] | None = Field(default=None, max_length=28)
    timezone: str | None = Field(default=None, max_length=80)


class DeclineInput(BaseModel):
    reason: str = Field(default="", max_length=500)


class CompleteInput(BaseModel):
    feedback: str = Field(min_length=1, max_length=8000)
    score: float | None = None


class PayoutInput(BaseModel):
    amount_minor: int | None = Field(default=None, ge=1)


@router.get("/status")
async def get_status():
    return svc.marketplace_status()


@router.post("/reviewers/register", status_code=201)
async def register(body: RegisterInput, request: Request, db: DB):
    await _auth_limit(request)
    reviewer = await svc.register_reviewer_self_service(db, **body.model_dump())
    tokens = await svc.login_reviewer(db, email=body.email, password=body.password)
    return {**tokens, "reviewer": reviewer}


@router.post("/reviewers/login")
async def login(body: LoginInput, request: Request, db: DB):
    await _auth_limit(request)
    return await svc.login_reviewer(db, email=body.email, password=body.password)


@router.post("/reviewers/refresh")
async def refresh(body: RefreshInput, request: Request, db: DB):
    await _auth_limit(request)
    return await svc.refresh_reviewer_token(db, refresh_token=body.refresh_token)


@router.post("/reviewers/logout")
async def logout(body: RefreshInput, db: DB):
    return await svc.logout_reviewer(db, refresh_token=body.refresh_token)


@router.get("/reviewers/me")
async def me(db: DB, reviewer_id: ReviewerId):
    return await svc.get_reviewer(db, reviewer_id)


@router.patch("/reviewers/me")
async def update_me(body: ProfileInput, db: DB, reviewer_id: ReviewerId):
    return await svc.update_reviewer_profile(db, reviewer_id, **body.model_dump(exclude_unset=True))


@router.put("/reviewers/me/availability")
async def availability(body: AvailabilityInput, db: DB, reviewer_id: ReviewerId):
    return await svc.set_reviewer_availability(
        db,
        reviewer_id,
        available=body.available,
        weekly_hours=(
            [h.model_dump() for h in body.weekly_hours] if body.weekly_hours is not None else None
        ),
        timezone=body.timezone,
    )


@router.get("/reviewers/me/assignments")
async def assignments(db: DB, reviewer_id: ReviewerId, status: str | None = None):
    return await svc.list_assignments(db, reviewer_id, status=status)


@router.get("/reviewers/me/open-requests")
async def open_requests(db: DB, reviewer_id: ReviewerId):
    return await svc.list_open_requests(db, reviewer_id)


@router.post("/assignments/{request_id}/claim")
async def claim(request_id: str, db: DB, reviewer_id: ReviewerId):
    return await svc.claim_assignment(db, reviewer_id, request_id)


@router.post("/assignments/{request_id}/accept")
async def accept(request_id: str, db: DB, reviewer_id: ReviewerId):
    return await svc.accept_assignment(db, reviewer_id, request_id)


@router.post("/assignments/{request_id}/decline")
async def decline(request_id: str, body: DeclineInput, db: DB, reviewer_id: ReviewerId):
    return await svc.decline_assignment(db, reviewer_id, request_id, reason=body.reason)


@router.post("/assignments/{request_id}/complete")
async def complete(request_id: str, body: CompleteInput, db: DB, reviewer_id: ReviewerId):
    return await svc.complete_assignment(
        db, reviewer_id, request_id, feedback=body.feedback, score=body.score
    )


@router.get("/reviewers/me/payment-status")
async def payment_status(db: DB, reviewer_id: ReviewerId):
    return await svc.marketplace_payment_status(db, reviewer_id)


@router.post("/reviewers/me/stripe-connect/onboarding")
async def connect_onboarding(db: DB, reviewer_id: ReviewerId):
    return await svc.start_connect_onboarding(db, reviewer_id)


@router.post("/reviewers/me/stripe-connect/refresh-status")
async def connect_refresh(db: DB, reviewer_id: ReviewerId):
    return await svc.refresh_connect_status(db, reviewer_id)


@router.post("/assignments/{request_id}/payout")
async def payout(request_id: str, body: PayoutInput, db: DB, reviewer_id: ReviewerId):
    return await svc.create_payout(db, reviewer_id, request_id, amount_minor=body.amount_minor)


@router.post("/stripe-connect/webhook")
async def connect_webhook(request: Request, db: DB):
    """Stripe Connect webhook: signature-verified, idempotent.

    Coordinator: point the Connect webhook endpoint here (or route
    account.*/transfer.*/payout.* events from the main Stripe webhook to
    ``v4_marketplace.handle_connect_event``)."""
    payload = await request.body()
    secret = svc._env("STRIPE_CONNECT_WEBHOOK_SECRET") or svc._env("STRIPE_WEBHOOK_SECRET")
    if not secret:
        raise AppError(
            "MARKETPLACE_PAYMENT_UNAVAILABLE",
            "Stripe Connect webhook secret is not configured",
            503,
            payment_mode="external_only",
        )
    signature = request.headers.get("stripe-signature", "")
    if not verify_webhook_signature(payload, signature, secret):
        raise AppError("STRIPE_SIGNATURE_INVALID", "Invalid Stripe signature", 400)
    try:
        event = json.loads(payload)
    except ValueError as exc:
        raise AppError("STRIPE_EVENT_INVALID", "Webhook body is not JSON", 400) from exc
    return await svc.handle_connect_event(db, event)
