"""Dynamic plans + Stripe Checkout/Portal/Webhooks (no Stripe SDK needed).

Stripe is called over HTTPS with the shared pooled client. Webhooks are
signature-verified (HMAC-SHA256, Stripe scheme) and idempotent via the
stripe_events table. Without keys, billing endpoints fail honestly (503).
"""

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.engine import Entitlement
from app.models.entities import now
from app.models.platform import StripeEvent, SubscriptionPlan, UserSubscription
from app.services.http_pool import get_http_client

STRIPE_API = "https://api.stripe.com/v1"


def require_stripe():
    s = get_settings()
    if not s.stripe_configured:
        raise AppError(
            "STRIPE_NOT_CONFIGURED",
            "Stripe is not configured (set STRIPE_SECRET_KEY / STRIPE_WEBHOOK_SECRET)",
            503,
        )
    return s


async def stripe_post(path: str, form: dict) -> dict:
    s = require_stripe()
    client = await get_http_client()
    r = await client.post(
        f"{STRIPE_API}/{path}",
        data=form,
        headers={"Authorization": f"Bearer {s.stripe_secret_key.get_secret_value()}"},
        timeout=30,
    )
    if r.status_code >= 400:
        raise AppError(
            "STRIPE_API_ERROR",
            f"Stripe request failed (HTTP {r.status_code})",
            502,
            body=r.text[:300],
        )
    return r.json()


def plan_view(plan: SubscriptionPlan) -> dict:
    return {
        "id": plan.id, "key": plan.key, "name": plan.name,
        "description": plan.description, "currency": plan.currency,
        "monthly_price_minor": plan.monthly_price_minor,
        "yearly_price_minor": plan.yearly_price_minor,
        "stripe_product_id": plan.stripe_product_id,
        "stripe_monthly_price_id": plan.stripe_monthly_price_id,
        "stripe_yearly_price_id": plan.stripe_yearly_price_id,
        "trial_days": plan.trial_days, "grace_days": plan.grace_days,
        "status": plan.status, "sort_order": plan.sort_order, "version": plan.version,
        "features": plan.features or [], "quotas": plan.quotas or {},
        "checkout_ready": bool(plan.stripe_monthly_price_id or plan.stripe_yearly_price_id)
        or (plan.monthly_price_minor == 0 and plan.yearly_price_minor == 0),
    }


async def get_plan(db, key: str) -> SubscriptionPlan | None:
    return await db.scalar(select(SubscriptionPlan).where(SubscriptionPlan.key == key))


async def sync_entitlement_from_subscription(db, sub: UserSubscription):
    """Mirror plan features into the existing entitlements table so every
    existing require_feature call site keeps working unchanged."""
    plan = await db.get(SubscriptionPlan, sub.plan_id) if sub.plan_id else None
    features = list(plan.features or []) if plan else []
    expires = sub.current_period_end
    if sub.status in {"past_due", "canceled"} and sub.grace_until:
        expires = sub.grace_until
    row = await db.scalar(select(Entitlement).where(Entitlement.user_id == sub.user_id))
    if row is None:
        row = Entitlement(user_id=sub.user_id, plan_key=sub.plan_key, data={})
        db.add(row)
    row.plan_key = sub.plan_key
    row.expires_at = expires
    row.data = {
        **(row.data or {}),
        "features": features,
        "quotas": dict(plan.quotas or {}) if plan else {},
        "subscription_status": sub.status,
        "source": "stripe" if sub.stripe_subscription_id else "admin",
    }
    sub.updated_at = now()


def verify_webhook_signature(payload: bytes, signature_header: str, secret: str,
                             tolerance_seconds: int = 300) -> bool:
    parts = dict(
        piece.split("=", 1) for piece in (signature_header or "").split(",") if "=" in piece
    )
    timestamp, signature = parts.get("t"), parts.get("v1")
    if not timestamp or not signature:
        return False
    try:
        if abs(time.time() - int(timestamp)) > tolerance_seconds:
            return False
    except ValueError:
        return False
    expected = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def _ts(value):
    return datetime.fromtimestamp(value, tz=UTC) if value else None


async def apply_stripe_event(db, event: dict) -> dict:
    """Idempotent webhook application. Returns {duplicate, applied, type}."""
    event_id, event_type = event.get("id"), event.get("type", "")
    if not event_id:
        raise AppError("STRIPE_EVENT_INVALID", "Event has no id", 422)
    existing = await db.scalar(select(StripeEvent).where(StripeEvent.event_id == event_id))
    if existing is not None:
        return {"duplicate": True, "applied": False, "type": event_type}
    obj = ((event.get("data") or {}).get("object") or {})
    metadata = obj.get("metadata") or {}
    user_id = metadata.get("user_id")
    record = StripeEvent(
        event_id=event_id, event_type=event_type, user_id=user_id,
        data={"object_id": obj.get("id"), "metadata": metadata},
    )
    db.add(record)
    await db.flush()

    async def find_sub():
        if user_id:
            sub = await db.scalar(
                select(UserSubscription).where(UserSubscription.user_id == user_id)
            )
            if sub:
                return sub
        stripe_sub_id = obj.get("subscription") or (
            obj.get("id") if event_type.startswith("customer.subscription") else None
        )
        if stripe_sub_id:
            return await db.scalar(
                select(UserSubscription).where(
                    UserSubscription.stripe_subscription_id == stripe_sub_id
                )
            )
        if obj.get("customer"):
            return await db.scalar(
                select(UserSubscription).where(
                    UserSubscription.stripe_customer_id == obj["customer"]
                )
            )
        return None

    applied = False
    if event_type == "checkout.session.completed" and metadata.get("kind") == "addon" and user_id:
        # F047 add-on purchase: grant entitlement, never touch the plan sub.
        from app.services.completion_brands import BrandsCompletionService

        await BrandsCompletionService(db, user_id).apply_addon_checkout_completed(obj)
        applied = True
    elif event_type in {
        "checkout.session.completed",
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
        "invoice.paid",
        "invoice.payment_failed",
    }:
        sub = await find_sub()
        if sub is None and user_id:
            sub = UserSubscription(user_id=user_id)
            db.add(sub)
        if sub is not None:
            plan_key = metadata.get("plan_key") or sub.plan_key
            plan = await get_plan(db, plan_key) if plan_key else None
            if plan:
                sub.plan_id, sub.plan_key = plan.id, plan.key
            if obj.get("customer"):
                sub.stripe_customer_id = obj["customer"]
            stripe_sub_id = obj.get("subscription") or (
                obj.get("id") if event_type.startswith("customer.subscription") else None
            )
            if stripe_sub_id:
                sub.stripe_subscription_id = stripe_sub_id
            if event_type == "checkout.session.completed":
                sub.status = "trialing" if (plan and plan.trial_days) else "active"
                if plan and plan.trial_days:
                    sub.trial_end = now() + timedelta(days=plan.trial_days)
            elif event_type == "customer.subscription.deleted":
                sub.status = "canceled"
                grace = plan.grace_days if plan else 3
                sub.grace_until = now() + timedelta(days=grace)
            elif event_type == "invoice.payment_failed":
                sub.status = "past_due"
                grace = plan.grace_days if plan else 3
                sub.grace_until = now() + timedelta(days=grace)
            elif event_type == "invoice.paid":
                sub.status = "active"
                sub.grace_until = None
            else:
                sub.status = obj.get("status") or sub.status
            sub.current_period_start = _ts(obj.get("current_period_start")) or sub.current_period_start
            sub.current_period_end = _ts(obj.get("current_period_end")) or sub.current_period_end
            sub.cancel_at_period_end = bool(obj.get("cancel_at_period_end"))
            await db.flush()
            await sync_entitlement_from_subscription(db, sub)
            applied = True
    record.processed = True
    await db.commit()
    return {"duplicate": False, "applied": applied, "type": event_type}


def sign_test_payload(payload: dict, secret: str) -> tuple[bytes, str]:
    """Test helper: build a Stripe-style signed webhook payload."""
    body = json.dumps(payload).encode()
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, f"t={ts},v1={sig}"
