"""Pivot v2 platform APIs: dynamic plans + Stripe, admin taxonomy/leaders,
brand registry/discovery, Content Intelligence contract, Creator DNA
snapshots, social-platform registry, integrations/metrics/audit.

Additive only: existing routes/models are untouched. Evidence origins stay
separate (creator-owned vs admin leader corpus vs verified trend/brand
discovery) and every external dependency fails honestly when unconfigured.
"""

import re
from datetime import timedelta
from typing import Annotated, Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser
from app.core.config import get_settings
from app.core.errors import AppError
from app.models.engine import DailySet, EngineEvent
from app.models.entities import AuditRun, InstagramAccount, Reel, User, now
from app.models.platform import (
    AdminAuditLog,
    BrandFit,
    BrandProgramme,
    BrandRegistry,
    CreatorDNASnapshot,
    LeaderProfile,
    PlatformAccount,
    SubscriptionPlan,
    TaxonomyNode,
    UserSubscription,
)
from app.services import ops_metrics
from app.services.billing import (
    apply_stripe_event,
    get_plan,
    plan_view,
    require_stripe,
    stripe_post,
    sync_entitlement_from_subscription,
    verify_webhook_signature,
)
from app.services.entitlements import effective_entitlement, require_feature, usage_summary
from app.services.feature_catalogue import (
    DEFAULT_PLANS,
    FEATURE_CODES,
    FEATURES,
    QUOTA_CODES,
    QUOTA_METRICS,
    api_catalogue,
)
from app.services.google_apis import custom_search, google_status, places_search, youtube_search
from app.services.llm_cache import fingerprint
from app.services.social_platforms import platform_registry, require_platform_ingestion

admin_router = APIRouter(
    prefix="/admin", tags=["Administration"], dependencies=[Depends(admin_access)]
)
billing_router = APIRouter(prefix="/billing", tags=["Billing"])
platform_router = APIRouter(tags=["Platform"])


async def _audit(db, actor, action, subject_type="", subject_id="", data=None):
    db.add(
        AdminAuditLog(
            actor=str(actor), action=action, subject_type=subject_type,
            subject_id=str(subject_id), data=data or {},
        )
    )


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:120]


# --- Plans (admin CRUD + public list) ---------------------------------------


class PlanInput(BaseModel):
    key: str = Field(pattern=r"^[a-z0-9_]{2,80}$")
    name: str = Field(min_length=1, max_length=160)
    description: str = ""
    currency: str = Field(default="GBP", min_length=3, max_length=3)
    monthly_price_minor: int = Field(default=0, ge=0)
    yearly_price_minor: int = Field(default=0, ge=0)
    stripe_product_id: str | None = None
    stripe_monthly_price_id: str | None = None
    stripe_yearly_price_id: str | None = None
    trial_days: int = Field(default=0, ge=0, le=90)
    grace_days: int = Field(default=3, ge=0, le=30)
    status: Literal["active", "archived", "draft"] = "active"
    sort_order: int = 0
    features: list[str] = Field(default_factory=list)
    quotas: dict[str, int] = Field(default_factory=dict)


def _validate_plan(body: PlanInput):
    unknown = set(body.features) - FEATURE_CODES
    if unknown:
        raise AppError("FEATURE_UNKNOWN", f"Unknown features: {sorted(unknown)}", 422)
    unknown_q = set(body.quotas) - QUOTA_CODES
    if unknown_q:
        raise AppError("QUOTA_UNKNOWN", f"Unknown quotas: {sorted(unknown_q)}", 422)
    if any(v < 0 for v in body.quotas.values()):
        raise AppError("QUOTA_INVALID", "Quotas must be >= 0", 422)


@billing_router.get("/plans")
async def public_plans(db: DB):
    rows = (
        await db.scalars(
            select(SubscriptionPlan)
            .where(SubscriptionPlan.status == "active")
            .order_by(SubscriptionPlan.sort_order, SubscriptionPlan.monthly_price_minor)
        )
    ).all()
    return {"plans": [plan_view(r) for r in rows], "stripe_configured": get_settings().stripe_configured}


@admin_router.get("/plans")
async def admin_plans(db: DB):
    rows = (
        await db.scalars(select(SubscriptionPlan).order_by(SubscriptionPlan.sort_order))
    ).all()
    return {"plans": [plan_view(r) for r in rows]}


@admin_router.post("/plans", status_code=201)
async def create_plan(body: PlanInput, db: DB, actor: Annotated[str, Depends(admin_access)]):
    _validate_plan(body)
    if await get_plan(db, body.key):
        raise AppError("PLAN_EXISTS", "A plan with this key already exists", 409)
    plan = SubscriptionPlan(**body.model_dump())
    db.add(plan)
    await db.flush()
    await _audit(db, actor, "plan.create", "plan", plan.id, {"key": plan.key})
    await db.commit()
    return plan_view(plan)


@admin_router.put("/plans/{plan_id}")
async def update_plan(plan_id: str, body: PlanInput, db: DB,
                      actor: Annotated[str, Depends(admin_access)]):
    _validate_plan(body)
    plan = await db.get(SubscriptionPlan, plan_id)
    if plan is None:
        plan = await get_plan(db, plan_id)
    if plan is None:
        raise AppError("PLAN_NOT_FOUND", "Unknown plan", 404)
    for field, value in body.model_dump().items():
        setattr(plan, field, value)
    plan.version = (plan.version or 1) + 1
    plan.updated_at = now()
    await _audit(db, actor, "plan.update", "plan", plan.id, {"key": plan.key, "version": plan.version})
    await db.commit()
    return plan_view(plan)


@admin_router.post("/plans/{plan_id}/archive")
async def archive_plan(plan_id: str, db: DB, actor: Annotated[str, Depends(admin_access)]):
    plan = await db.get(SubscriptionPlan, plan_id) or await get_plan(db, plan_id)
    if plan is None:
        raise AppError("PLAN_NOT_FOUND", "Unknown plan", 404)
    plan.status = "archived"
    plan.version = (plan.version or 1) + 1
    plan.updated_at = now()
    await _audit(db, actor, "plan.archive", "plan", plan.id, {"key": plan.key})
    await db.commit()
    return plan_view(plan)


@admin_router.post("/plans/seed-defaults")
async def seed_plans(db: DB, actor: Annotated[str, Depends(admin_access)]):
    created = []
    for spec in DEFAULT_PLANS:
        if await get_plan(db, spec["key"]) is None:
            plan = SubscriptionPlan(**spec)
            db.add(plan)
            created.append(spec["key"])
    await _audit(db, actor, "plan.seed_defaults", "plan", "", {"created": created})
    await db.commit()
    return {"created": created}


@admin_router.get("/feature-catalogue")
async def feature_catalogue(db: DB):
    return {"features": FEATURES, "quotas": QUOTA_METRICS}


@admin_router.get("/api-catalogue")
async def api_catalogue_view(request: Request):
    rows = api_catalogue(request.app)
    return {"count": len(rows), "apis": rows}


@admin_router.put("/users/{user_id}/plan")
async def assign_plan(user_id: str, plan_key: str, db: DB,
                      actor: Annotated[str, Depends(admin_access)]):
    """Admin manual plan assignment (trials/comps) without Stripe."""
    if not await db.get(User, user_id):
        raise AppError("USER_NOT_FOUND", "Unknown user", 404)
    plan = await get_plan(db, plan_key)
    if plan is None:
        raise AppError("PLAN_NOT_FOUND", "Unknown plan", 404)
    sub = await db.scalar(select(UserSubscription).where(UserSubscription.user_id == user_id))
    if sub is None:
        sub = UserSubscription(user_id=user_id)
        db.add(sub)
    sub.plan_id, sub.plan_key = plan.id, plan.key
    sub.status = "trialing" if plan.trial_days else "manual"
    sub.trial_end = now() + timedelta(days=plan.trial_days) if plan.trial_days else None
    sub.current_period_end = now() + timedelta(days=30)
    await db.flush()
    await sync_entitlement_from_subscription(db, sub)
    await _audit(db, actor, "plan.assign", "user", user_id, {"plan": plan_key})
    await db.commit()
    return await effective_entitlement(db, user_id)


# --- Billing (checkout / portal / subscription / webhook) --------------------


class CheckoutInput(BaseModel):
    plan_key: str
    interval: Literal["monthly", "yearly"] = "monthly"


@billing_router.get("/subscription")
async def my_subscription(user: CurrentUser, db: DB):
    eff = await effective_entitlement(db, user.id)
    return {**eff, "usage": (await usage_summary(db, user.id))["usage"]}


@billing_router.post("/checkout")
async def checkout(body: CheckoutInput, user: CurrentUser, db: DB):
    s = require_stripe()
    plan = await get_plan(db, body.plan_key)
    if plan is None or plan.status != "active":
        raise AppError("PLAN_NOT_FOUND", "Unknown or archived plan", 404)
    price_id = (
        plan.stripe_monthly_price_id if body.interval == "monthly"
        else plan.stripe_yearly_price_id
    )
    if not price_id:
        raise AppError(
            "STRIPE_PRICE_NOT_SET",
            "Admin must set the Stripe Price ID for this plan/interval first",
            503,
        )
    form = {
        "mode": "subscription",
        "line_items[0][price]": price_id,
        "line_items[0][quantity]": "1",
        "success_url": s.stripe_success_url or f"{s.primary_frontend_url}/billing/success",
        "cancel_url": s.stripe_cancel_url or f"{s.primary_frontend_url}/billing/cancel",
        "client_reference_id": user.id,
        "metadata[user_id]": user.id,
        "metadata[plan_key]": plan.key,
        "subscription_data[metadata][user_id]": user.id,
        "subscription_data[metadata][plan_key]": plan.key,
    }
    if user.email:
        form["customer_email"] = user.email
    if plan.trial_days:
        form["subscription_data[trial_period_days]"] = str(plan.trial_days)
    session = await stripe_post("checkout/sessions", form)
    return {"checkout_url": session.get("url"), "session_id": session.get("id")}


@billing_router.post("/portal")
async def portal(user: CurrentUser, db: DB):
    s = require_stripe()
    sub = await db.scalar(select(UserSubscription).where(UserSubscription.user_id == user.id))
    if sub is None or not sub.stripe_customer_id:
        raise AppError("NO_STRIPE_CUSTOMER", "No Stripe customer for this user yet", 409)
    session = await stripe_post(
        "billing_portal/sessions",
        {
            "customer": sub.stripe_customer_id,
            "return_url": s.stripe_portal_return_url or f"{s.primary_frontend_url}/billing",
        },
    )
    return {"portal_url": session.get("url")}


@billing_router.post("/stripe/webhook")
async def stripe_webhook(request: Request, db: DB):
    s = get_settings()
    secret = s.stripe_webhook_secret.get_secret_value()
    if not secret:
        raise AppError("STRIPE_NOT_CONFIGURED", "STRIPE_WEBHOOK_SECRET is not set", 503)
    payload = await request.body()
    if not verify_webhook_signature(
        payload, request.headers.get("stripe-signature", ""), secret
    ):
        raise AppError("STRIPE_SIGNATURE_INVALID", "Webhook signature verification failed", 400)
    import json

    event = json.loads(payload)
    return await apply_stripe_event(db, event)


# --- Taxonomy (industry / subcategory) ---------------------------------------


class TaxonomyInput(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["industry", "subcategory", "tag"] = "industry"
    parent_id: str | None = None
    slug: str | None = None
    description: str = ""
    active: bool = True
    sort_order: int = 0


def _taxonomy_view(row: TaxonomyNode) -> dict:
    return {
        "id": row.id, "parent_id": row.parent_id, "kind": row.kind, "slug": row.slug,
        "name": row.name, "description": row.description, "active": row.active,
        "sort_order": row.sort_order,
    }


async def _validate_taxonomy(db, body: TaxonomyInput, exclude_id=None):
    if body.kind == "subcategory":
        if not body.parent_id:
            raise AppError("TAXONOMY_PARENT_REQUIRED", "Subcategory needs an industry parent", 422)
        parent = await db.get(TaxonomyNode, body.parent_id)
        if parent is None or parent.kind != "industry":
            raise AppError("TAXONOMY_PARENT_INVALID", "Parent must be an industry", 422)
    slug = body.slug or _slug(body.name)
    clash = await db.scalar(
        select(TaxonomyNode).where(
            TaxonomyNode.parent_id == body.parent_id, TaxonomyNode.slug == slug
        )
    )
    if clash is not None and clash.id != exclude_id:
        raise AppError("TAXONOMY_EXISTS", "Slug already exists under this parent", 409)
    return slug


@admin_router.post("/taxonomy", status_code=201)
async def create_taxonomy(body: TaxonomyInput, db: DB,
                          actor: Annotated[str, Depends(admin_access)]):
    slug = await _validate_taxonomy(db, body)
    row = TaxonomyNode(**{**body.model_dump(), "slug": slug})
    db.add(row)
    await db.flush()
    await _audit(db, actor, "taxonomy.create", "taxonomy", row.id, {"slug": slug})
    await db.commit()
    return _taxonomy_view(row)


@admin_router.put("/taxonomy/{node_id}")
async def update_taxonomy(node_id: str, body: TaxonomyInput, db: DB,
                          actor: Annotated[str, Depends(admin_access)]):
    row = await db.get(TaxonomyNode, node_id)
    if row is None:
        raise AppError("NOT_FOUND", "Taxonomy node not found", 404)
    slug = await _validate_taxonomy(db, body, exclude_id=node_id)
    for field, value in {**body.model_dump(), "slug": slug}.items():
        setattr(row, field, value)
    row.updated_at = now()
    await _audit(db, actor, "taxonomy.update", "taxonomy", row.id, {"slug": slug})
    await db.commit()
    return _taxonomy_view(row)


@admin_router.delete("/taxonomy/{node_id}")
async def delete_taxonomy(node_id: str, db: DB, actor: Annotated[str, Depends(admin_access)]):
    row = await db.get(TaxonomyNode, node_id)
    if row is None:
        raise AppError("NOT_FOUND", "Taxonomy node not found", 404)
    await db.delete(row)  # children cascade
    await _audit(db, actor, "taxonomy.delete", "taxonomy", node_id, {})
    await db.commit()
    return {"deleted": node_id}


@platform_router.get("/taxonomy")
async def taxonomy_tree(db: DB):
    rows = (
        await db.scalars(
            select(TaxonomyNode).where(TaxonomyNode.active.is_(True))
            .order_by(TaxonomyNode.sort_order, TaxonomyNode.name)
        )
    ).all()
    by_parent: dict[str | None, list] = {}
    for row in rows:
        by_parent.setdefault(row.parent_id, []).append(row)

    def build(parent_id):
        return [
            {**_taxonomy_view(r), "children": build(r.id)} for r in by_parent.get(parent_id, [])
        ]

    return {"taxonomy": build(None)}


# --- Leader corpus (admin) ----------------------------------------------------


class LeaderInput(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_.]{1,60}$")
    platform: str = "instagram"
    display_name: str = ""
    tier: Literal["mega", "macro", "mid", "micro"] = "micro"
    country: str = ""
    language: str = ""
    source_url: str = ""
    screening_notes: str = ""
    content_areas: list[str] = Field(default_factory=list)
    taxonomy_ids: list[str] = Field(default_factory=list)
    expires_at: str | None = None


def _leader_view(row: LeaderProfile) -> dict:
    return {
        "id": row.id, "platform": row.platform, "username": row.username,
        "display_name": row.display_name, "tier": row.tier, "status": row.status,
        "country": row.country, "language": row.language, "source_url": row.source_url,
        "screening_notes": row.screening_notes, "content_areas": row.content_areas or [],
        "taxonomy_ids": row.taxonomy_ids or [], "reviewed_by": row.reviewed_by,
        "reviewed_at": row.reviewed_at, "expires_at": row.expires_at,
        "last_assigned_at": row.last_assigned_at, "assign_count": row.assign_count,
        "evidence_origin": "admin_curated_leader_corpus",
    }


@admin_router.get("/leaders")
async def list_leaders(db: DB, status: str | None = None, tier: str | None = None,
                       limit: int = Query(100, ge=1, le=500)):
    query = select(LeaderProfile).order_by(LeaderProfile.updated_at.desc()).limit(limit)
    if status:
        query = query.where(LeaderProfile.status == status)
    if tier:
        query = query.where(LeaderProfile.tier == tier)
    return {"leaders": [_leader_view(r) for r in (await db.scalars(query)).all()]}


@admin_router.post("/leaders", status_code=201)
async def create_leader(body: LeaderInput, db: DB, actor: Annotated[str, Depends(admin_access)]):
    existing = await db.scalar(
        select(LeaderProfile).where(
            LeaderProfile.platform == body.platform,
            LeaderProfile.username == body.username.lower(),
        )
    )
    if existing:
        raise AppError("LEADER_EXISTS", "Leader already in corpus", 409)
    data = body.model_dump()
    expires = data.pop("expires_at")
    row = LeaderProfile(**{**data, "username": body.username.lower()}, status="candidate")
    if expires:
        from datetime import datetime

        row.expires_at = datetime.fromisoformat(expires)
    db.add(row)
    await db.flush()
    await _audit(db, actor, "leader.create", "leader", row.id, {"username": row.username})
    await db.commit()
    return _leader_view(row)


async def _leader_or_404(db, leader_id):
    row = await db.get(LeaderProfile, leader_id)
    if row is None:
        raise AppError("NOT_FOUND", "Leader not found", 404)
    return row


@admin_router.put("/leaders/{leader_id}")
async def update_leader(leader_id: str, body: LeaderInput, db: DB,
                        actor: Annotated[str, Depends(admin_access)]):
    row = await _leader_or_404(db, leader_id)
    data = body.model_dump()
    expires = data.pop("expires_at")
    for field, value in {**data, "username": body.username.lower()}.items():
        setattr(row, field, value)
    if expires:
        from datetime import datetime

        row.expires_at = datetime.fromisoformat(expires)
    row.updated_at = now()
    await _audit(db, actor, "leader.update", "leader", row.id, {})
    await db.commit()
    return _leader_view(row)


@admin_router.post("/leaders/{leader_id}/review")
async def review_leader(leader_id: str, decision: Literal["approved", "rejected", "screening"],
                        db: DB, actor: Annotated[str, Depends(admin_access)],
                        tier: Literal["mega", "macro", "mid", "micro"] | None = None):
    row = await _leader_or_404(db, leader_id)
    if decision == "approved" and not (row.screening_notes or row.content_areas):
        raise AppError(
            "LEADER_SCREENING_REQUIRED",
            "Approval requires screening notes or content areas (evidence first)",
            422,
        )
    row.status = decision
    row.reviewed_by = str(actor)
    row.reviewed_at = now()
    if tier:
        row.tier = tier
    row.updated_at = now()
    await _audit(db, actor, "leader.review", "leader", row.id, {"decision": decision})
    await db.commit()
    return _leader_view(row)


@admin_router.post("/leaders/{leader_id}/analyze")
async def analyze_leader(leader_id: str, db: DB, actor: Annotated[str, Depends(admin_access)]):
    """Screening analysis from stored evidence only; live scrape needs Apify
    and a creator job context, so it is reported honestly, never invented."""
    row = await _leader_or_404(db, leader_id)
    s = get_settings()
    row.status = "screening" if row.status == "candidate" else row.status
    row.updated_at = now()
    await _audit(db, actor, "leader.analyze", "leader", row.id, {})
    await db.commit()
    return {
        **_leader_view(row),
        "analysis": {
            "source": "stored_corpus_evidence",
            "content_areas": row.content_areas or [],
            "tier": row.tier,
            "live_scrape": "available_via_creator_job" if s.apify_effective else "apify_disabled",
            "metrics": None,
            "note": "No metrics fabricated; run influencer analyze from a creator account for live evidence",
        },
    }


@admin_router.post("/leaders/rotate")
async def rotate_leaders(db: DB, actor: Annotated[str, Depends(admin_access)],
                         stale_days: int = Query(90, ge=1, le=730),
                         max_assignments: int = Query(50, ge=1, le=10000)):
    rows = (
        await db.scalars(select(LeaderProfile).where(LeaderProfile.status == "approved"))
    ).all()
    rotated = expired = 0
    cutoff = now() - timedelta(days=stale_days)
    for row in rows:
        if row.expires_at and row.expires_at <= now():
            row.status, expired = "expired", expired + 1
        elif row.assign_count >= max_assignments and (
            row.last_assigned_at is None or row.last_assigned_at <= cutoff
        ):
            row.status, rotated = "rotated_out", rotated + 1
        row.updated_at = now()
    await _audit(db, actor, "leader.rotate", "leader", "",
                 {"rotated_out": rotated, "expired": expired})
    await db.commit()
    return {"rotated_out": rotated, "expired": expired, "approved_remaining": len(rows) - rotated - expired}


@admin_router.post("/leaders/assign")
async def assign_leaders(db: DB, content_areas: list[str], actor: Annotated[str, Depends(admin_access)],
                         tier: str | None = None, country: str = "", limit: int = Query(3, ge=1, le=10)):
    rows = (
        await db.scalars(
            select(LeaderProfile).where(LeaderProfile.status == "approved")
            .order_by(LeaderProfile.assign_count, LeaderProfile.updated_at)
        )
    ).all()
    wanted = {a.casefold() for a in content_areas}
    scored = []
    for row in rows:
        overlap = wanted & {a.casefold() for a in (row.content_areas or [])}
        if not overlap:
            continue
        if row.expires_at and row.expires_at <= now():
            continue
        score = len(overlap) * 10 - row.assign_count
        if tier and row.tier == tier:
            score += 3
        if country and row.country.casefold() == country.casefold():
            score += 2
        scored.append((score, row))
    chosen = [r for _, r in sorted(scored, key=lambda p: p[0], reverse=True)[:limit]]
    for row in chosen:
        row.assign_count += 1
        row.last_assigned_at = now()
    await _audit(db, actor, "leader.assign", "leader", "",
                 {"assigned": [r.username for r in chosen]})
    await db.commit()
    return {"leaders": [_leader_view(r) for r in chosen]}


@admin_router.post("/leaders/sync-catalogue")
async def sync_leader_catalogue(db: DB, actor: Annotated[str, Depends(admin_access)]):
    """Import the legacy leader_catalogue config blob into typed corpus rows."""
    from app.services.entitlements import configuration

    config = await configuration(db, "leader_catalogue")
    leaders = ((config.data or {}).get("leaders") if config else []) or []
    created = updated = 0
    for item in leaders:
        username = str(item.get("username", "")).lower()
        if not username:
            continue
        row = await db.scalar(
            select(LeaderProfile).where(
                LeaderProfile.platform == "instagram", LeaderProfile.username == username
            )
        )
        if row is None:
            row = LeaderProfile(platform="instagram", username=username)
            db.add(row)
            created += 1
        else:
            updated += 1
        row.tier = item.get("tier", row.tier or "micro")
        row.country = item.get("country", "")
        row.language = item.get("language", "")
        row.source_url = str(item.get("source_url", ""))
        row.screening_notes = item.get("screening_notes", "")
        row.content_areas = item.get("content_areas", [])
        row.status = "approved" if item.get("active", True) else "rotated_out"
        row.updated_at = now()
    await _audit(db, actor, "leader.sync_catalogue", "leader", "",
                 {"created": created, "updated": updated})
    await db.commit()
    return {"created": created, "updated": updated, "total_in_catalogue": len(leaders)}


# --- Brands registry / programmes / discovery / fit ---------------------------


class BrandInput(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    domain: str = Field(min_length=3, max_length=300)
    website: str = ""
    industry: str = ""
    country: str = ""
    status: Literal["discovered", "verified", "active", "archived"] = "discovered"


def _brand_view(row: BrandRegistry) -> dict:
    return {
        "id": row.id, "name": row.name, "domain": row.domain, "website": row.website,
        "industry": row.industry, "country": row.country, "status": row.status,
        "source": row.source, "data": row.data or {},
    }


def _clean_domain(value: str) -> str:
    parsed = urlparse(value if "://" in value else f"https://{value}")
    return (parsed.hostname or value).lower().removeprefix("www.")


@platform_router.get("/brands")
async def list_brands(user: CurrentUser, db: DB, industry: str | None = None,
                      limit: int = Query(50, ge=1, le=200)):
    await require_feature(db, user.id, "brand_outreach")
    query = select(BrandRegistry).where(BrandRegistry.status != "archived").limit(limit)
    if industry:
        query = query.where(BrandRegistry.industry == industry)
    rows = (await db.scalars(query.order_by(BrandRegistry.updated_at.desc()))).all()
    fits = {
        f.brand_id: f
        for f in (await db.scalars(select(BrandFit).where(BrandFit.user_id == user.id))).all()
    }
    return {
        "brands": [
            {**_brand_view(r),
             "fit": ({"score": fits[r.id].score, "reasons": fits[r.id].reasons}
                     if r.id in fits else None)}
            for r in rows
        ]
    }


@admin_router.post("/brands", status_code=201)
async def create_brand(body: BrandInput, db: DB, actor: Annotated[str, Depends(admin_access)]):
    domain = _clean_domain(body.domain)
    existing = await db.scalar(select(BrandRegistry).where(BrandRegistry.domain == domain))
    if existing:
        raise AppError("BRAND_EXISTS", "Brand domain already registered", 409)
    row = BrandRegistry(**{**body.model_dump(), "domain": domain}, source="manual")
    db.add(row)
    await db.flush()
    await _audit(db, actor, "brand.create", "brand", row.id, {"domain": domain})
    await db.commit()
    return _brand_view(row)


class ProgrammeInput(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    kind: str = "affiliate"
    status: Literal["open", "closed", "invite_only"] = "open"
    source_url: str = ""
    data: dict = Field(default_factory=dict)


@platform_router.post("/brands/{brand_id}/programmes", status_code=201)
async def add_programme(brand_id: str, body: ProgrammeInput, user: CurrentUser, db: DB):
    await require_feature(db, user.id, "brand_outreach")
    brand = await db.get(BrandRegistry, brand_id)
    if brand is None:
        raise AppError("NOT_FOUND", "Brand not found", 404)
    row = BrandProgramme(brand_id=brand_id, **body.model_dump())
    db.add(row)
    await db.commit()
    return {"id": row.id, "brand_id": brand_id, **body.model_dump()}


@platform_router.get("/brands/{brand_id}/programmes")
async def list_programmes(brand_id: str, user: CurrentUser, db: DB):
    await require_feature(db, user.id, "brand_outreach")
    rows = (
        await db.scalars(select(BrandProgramme).where(BrandProgramme.brand_id == brand_id))
    ).all()
    return {"programmes": [
        {"id": r.id, "name": r.name, "kind": r.kind, "status": r.status,
         "source_url": r.source_url, "data": r.data or {}} for r in rows
    ]}


@platform_router.post("/brands/discovery/google")
async def brand_discovery_google(user: CurrentUser, db: DB, query: str,
                                 limit: int = Query(10, ge=1, le=10)):
    """Google Custom Search brand discovery; registers found domains as
    discovered (unverified) brands. 503 honestly when Google is unset."""
    await require_feature(db, user.id, "brand_discovery")
    results = await custom_search(query, limit)
    registered = []
    for item in results:
        link = item.get("link") or ""
        domain = _clean_domain(link)
        if not domain or "." not in domain:
            continue
        row = await db.scalar(select(BrandRegistry).where(BrandRegistry.domain == domain))
        if row is None:
            row = BrandRegistry(
                name=(item.get("title") or domain)[:300], domain=domain, website=link,
                status="discovered", source="google_custom_search",
                data={"snippet": item.get("snippet"), "query": query},
            )
            db.add(row)
            await db.flush()
        registered.append(_brand_view(row))
    await db.commit()
    return {"source": "google_custom_search", "results": results, "brands": registered}


@platform_router.post("/brands/discovery/local")
async def brand_discovery_local(user: CurrentUser, db: DB, query: str):
    await require_feature(db, user.id, "brand_discovery")
    return {"source": "google_places", "results": await places_search(query)}


@platform_router.get("/trends/youtube")
async def youtube_trends(user: CurrentUser, db: DB, query: str):
    return {"source": "youtube_data_api", "lane": "trend",
            "results": await youtube_search(query)}


@platform_router.post("/brands/{brand_id}/fit")
async def compute_brand_fit(brand_id: str, user: CurrentUser, db: DB):
    """Deterministic fit from stored evidence (industry/content-area overlap).
    No invented audience metrics."""
    await require_feature(db, user.id, "brand_outreach")
    brand = await db.get(BrandRegistry, brand_id)
    if brand is None:
        raise AppError("NOT_FOUND", "Brand not found", 404)
    from app.models.engine import CreatorProfile

    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user.id))
    areas = {a.casefold() for a in ((profile.data or {}).get("content_areas", []) if profile else [])}
    reasons, score = [], 0.0
    if brand.industry and brand.industry.casefold() in areas:
        score += 60
        reasons.append(f"Industry '{brand.industry}' matches creator content areas")
    if brand.status in {"verified", "active"}:
        score += 20
        reasons.append(f"Brand status is {brand.status}")
    programmes = await db.scalar(
        select(func.count()).select_from(BrandProgramme)
        .where(BrandProgramme.brand_id == brand_id, BrandProgramme.status == "open")
    )
    if programmes:
        score += min(20, programmes * 10)
        reasons.append(f"{programmes} open programme(s)")
    if not reasons:
        reasons.append("No stored evidence of fit yet; score reflects absence, not a prediction")
    row = await db.scalar(
        select(BrandFit).where(BrandFit.user_id == user.id, BrandFit.brand_id == brand_id)
    )
    if row is None:
        row = BrandFit(user_id=user.id, brand_id=brand_id)
        db.add(row)
    row.score, row.reasons, row.updated_at = score, reasons, now()
    await db.commit()
    return {"brand_id": brand_id, "score": score, "reasons": reasons,
            "basis": "stored_evidence_only"}


# --- Content Intelligence contract --------------------------------------------


@platform_router.get("/content-intelligence/overview")
async def ci_overview(user: CurrentUser, db: DB):
    from app.models.engine import IngestedPost, Publication

    async def count(model, *where):
        return await db.scalar(
            select(func.count()).select_from(model).where(model.user_id == user.id, *where)
        ) or 0

    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user.id))
    latest_daily = await db.scalar(
        select(DailySet).where(DailySet.user_id == user.id)
        .order_by(DailySet.day.desc()).limit(1)
    )
    return {
        "evidence_origin": "creator_owned",
        "account": {"username": account.username, "platform": "instagram"} if account else None,
        "counts": {
            "scanned_posts": await count(IngestedPost),
            "reels": await count(Reel),
            "patterns": await count(EngineEvent, EngineEvent.kind == "pattern_definition"),
            "publications": await count(Publication),
            "jobs": await count(AuditRun),
            "daily_sets": await count(DailySet),
        },
        "latest_daily3": (
            {"day": str(latest_daily.day),
             "cards": len((latest_daily.data or {}).get("cards") or []),
             "status": (latest_daily.data or {}).get("status")}
            if latest_daily else None
        ),
    }


@platform_router.get("/content-intelligence/posts")
async def ci_posts(user: CurrentUser, db: DB, limit: int = Query(50, ge=1, le=200)):
    from app.models.engine import IngestedPost

    rows = (
        await db.scalars(
            select(IngestedPost).where(IngestedPost.user_id == user.id)
            .order_by(IngestedPost.published_at.desc()).limit(limit)
        )
    ).all()
    return {"posts": [
        {"id": r.id, "media_id": r.media_id, "format": r.format,
         "published_at": r.published_at, "platform": "instagram",
         "analysis_state": (r.data or {}).get("analysis_state"),
         "coverage": (r.data or {}).get("coverage", "metadata_only"),
         "source_path": (r.data or {}).get("source_path", "official")}
        for r in rows
    ]}


@platform_router.get("/content-intelligence/patterns")
async def ci_patterns(user: CurrentUser, db: DB, limit: int = Query(50, ge=1, le=200)):
    rows = (
        await db.scalars(
            select(EngineEvent)
            .where(EngineEvent.user_id == user.id, EngineEvent.kind == "pattern_definition")
            .order_by(EngineEvent.created_at.desc()).limit(limit)
        )
    ).all()
    return {"patterns": [{"id": r.id, "created_at": r.created_at, "data": r.data} for r in rows]}


@platform_router.get("/content-intelligence/activity")
async def ci_activity(user: CurrentUser, db: DB, limit: int = Query(50, ge=1, le=200)):
    events = (
        await db.scalars(
            select(EngineEvent).where(EngineEvent.user_id == user.id)
            .order_by(EngineEvent.created_at.desc()).limit(limit)
        )
    ).all()
    jobs = (
        await db.scalars(
            select(AuditRun).where(AuditRun.user_id == user.id)
            .order_by(AuditRun.created_at.desc()).limit(limit)
        )
    ).all()
    return {
        "events": [{"id": e.id, "kind": e.kind, "created_at": e.created_at,
                    "subject_id": e.subject_id} for e in events],
        "jobs": [{"id": j.id, "kind": j.kind, "status": j.status,
                  "created_at": j.created_at} for j in jobs],
    }


# --- Creator DNA snapshots ------------------------------------------------------


@platform_router.post("/creator/dna/snapshot", status_code=201)
async def dna_snapshot(user: CurrentUser, db: DB, request: Request):
    from app.models.engine import CreatorProfile

    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user.id))
    data = {
        "profile": profile.data if profile else {},
        "evidence_origin": "creator_owned",
        "captured_at": now().isoformat(),
    }
    latest = await db.scalar(
        select(CreatorDNASnapshot).where(CreatorDNASnapshot.user_id == user.id)
        .order_by(CreatorDNASnapshot.version.desc()).limit(1)
    )
    row = CreatorDNASnapshot(
        user_id=user.id, version=(latest.version + 1 if latest else 1),
        fingerprint=fingerprint(data), data=data,
        corrections=latest.corrections if latest else {},
    )
    db.add(row)
    await db.commit()
    # DNA fingerprint embedding for dedupe/similarity (best-effort).
    try:
        from app.services.embeddings import upsert_embedding
        from app.services.llm import LLMClient

        areas = ", ".join((profile.data or {}).get("content_areas", [])) if profile else ""
        await upsert_embedding(
            db, LLMClient(db, user.id, redis=request.app.state.redis),
            scope="user", owner_key=user.id, kind="dna", ref_id=row.id,
            text=f"Creator DNA v{row.version}: {areas} {data['profile']}"[:2000],
            data={"version": row.version},
        )
    except Exception:
        pass
    return {"id": row.id, "version": row.version, "fingerprint": row.fingerprint, "data": data}


@platform_router.get("/creator/dna/snapshots")
async def dna_snapshots(user: CurrentUser, db: DB):
    rows = (
        await db.scalars(
            select(CreatorDNASnapshot).where(CreatorDNASnapshot.user_id == user.id)
            .order_by(CreatorDNASnapshot.version.desc()).limit(50)
        )
    ).all()
    return {"snapshots": [
        {"id": r.id, "version": r.version, "fingerprint": r.fingerprint,
         "corrections": r.corrections, "created_at": r.created_at} for r in rows
    ]}


class DNACorrection(BaseModel):
    corrections: dict


@platform_router.patch("/creator/dna/snapshot/{snapshot_id}")
async def dna_correct(snapshot_id: str, body: DNACorrection, user: CurrentUser, db: DB):
    row = await db.scalar(
        select(CreatorDNASnapshot).where(
            CreatorDNASnapshot.id == snapshot_id, CreatorDNASnapshot.user_id == user.id
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "DNA snapshot not found", 404)
    row.corrections = {**(row.corrections or {}), **body.corrections}
    await db.commit()
    return {"id": row.id, "version": row.version, "corrections": row.corrections}


# --- Social platforms -----------------------------------------------------------


@platform_router.get("/platforms/social")
async def social_platforms():
    return {"platforms": platform_registry()}


class PlatformAccountInput(BaseModel):
    platform: str
    external_id: str
    username: str = ""


@platform_router.post("/platforms/accounts", status_code=201)
async def connect_platform_account(body: PlatformAccountInput, user: CurrentUser, db: DB):
    require_platform_ingestion(body.platform)  # honest 503 for unimplemented adapters
    row = await db.scalar(
        select(PlatformAccount).where(
            PlatformAccount.user_id == user.id,
            PlatformAccount.platform == body.platform,
            PlatformAccount.external_id == body.external_id,
        )
    )
    if row is None:
        row = PlatformAccount(user_id=user.id, **body.model_dump())
        db.add(row)
    row.username = body.username or row.username
    row.updated_at = now()
    await db.commit()
    return {"id": row.id, "platform": row.platform, "external_id": row.external_id,
            "username": row.username, "status": row.status,
            "source_path": row.source_path, "coverage": row.coverage}


@platform_router.get("/platforms/accounts")
async def list_platform_accounts(user: CurrentUser, db: DB):
    rows = (
        await db.scalars(select(PlatformAccount).where(PlatformAccount.user_id == user.id))
    ).all()
    return {"accounts": [
        {"id": r.id, "platform": r.platform, "external_id": r.external_id,
         "username": r.username, "status": r.status, "coverage": r.coverage} for r in rows
    ]}


@platform_router.get("/usage")
async def my_usage(user: CurrentUser, db: DB):
    return await usage_summary(db, user.id)


# --- Admin extras -----------------------------------------------------------------


@admin_router.get("/integrations/status")
async def integrations_status(db: DB):
    s = get_settings()
    return {
        "apify": {"enabled": s.apify_enabled, "token_configured": bool(s.apify_token.get_secret_value()),
                  "effective": s.apify_effective,
                  "fallback": "official/metadata-only, labelled coverage"},
        "stripe": {"configured": s.stripe_configured,
                   "webhook_configured": bool(s.stripe_webhook_secret.get_secret_value())},
        "google": google_status(),
        "llm": {"provider": s.llm_provider, "cache_enabled": s.llm_cache_enabled,
                "embeddings_enabled": s.embeddings_enabled,
                "analysis_reuse_days": s.analysis_reuse_days},
        "platforms": platform_registry(),
    }


@admin_router.get("/metrics")
async def admin_metrics(db: DB):
    return ops_metrics.snapshot()


@admin_router.get("/audit-log")
async def admin_audit_log(db: DB, limit: int = Query(100, ge=1, le=500)):
    rows = (
        await db.scalars(
            select(AdminAuditLog).order_by(AdminAuditLog.created_at.desc()).limit(limit)
        )
    ).all()
    return {"entries": [
        {"id": r.id, "actor": r.actor, "action": r.action, "subject_type": r.subject_type,
         "subject_id": r.subject_id, "data": r.data, "created_at": r.created_at} for r in rows
    ]}


@admin_router.get("/users")
async def admin_users(db: DB, limit: int = Query(100, ge=1, le=500)):
    rows = (await db.scalars(select(User).order_by(User.created_at.desc()).limit(limit))).all()
    return {"users": [
        {"id": u.id, "username": u.username, "email": u.email, "created_at": u.created_at}
        for u in rows
    ]}


@admin_router.get("/entitlements/{user_id}")
async def admin_entitlement(user_id: str, db: DB):
    return await effective_entitlement(db, user_id)
