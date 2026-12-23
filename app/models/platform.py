"""Additive platform tables (Pivot v2): dynamic plans/Stripe, taxonomy, leader
corpus, brand registry, LLM response cache, Daily 3 package cache, content
embeddings, Creator DNA snapshots, social-platform accounts/content, admin audit.

All tables are additive; nothing here replaces existing engine tables.
Evidence-origin rule: leader-corpus rows are admin scope, creator rows are
user scope, trend/brand discovery rows carry their source in ``data``.
"""

from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.entities import Base, Identity, J, Owned, now


class SubscriptionPlan(Identity, Base):
    __tablename__ = "subscription_plans"
    __table_args__ = (UniqueConstraint("key"),)
    key: Mapped[str] = mapped_column(String(80), index=True)
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    currency: Mapped[str] = mapped_column(String(3), default="GBP")
    monthly_price_minor: Mapped[int] = mapped_column(Integer, default=0)
    yearly_price_minor: Mapped[int] = mapped_column(Integer, default=0)
    stripe_product_id: Mapped[str | None] = mapped_column(String(120))
    stripe_monthly_price_id: Mapped[str | None] = mapped_column(String(120))
    stripe_yearly_price_id: Mapped[str | None] = mapped_column(String(120))
    trial_days: Mapped[int] = mapped_column(Integer, default=0)
    grace_days: Mapped[int] = mapped_column(Integer, default=3)
    status: Mapped[str] = mapped_column(String(30), default="active")  # active|archived|draft
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[int] = mapped_column(Integer, default=1)
    features: Mapped[list] = mapped_column(J, default=list)
    quotas: Mapped[dict] = mapped_column(J, default=dict)
    data: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class UserSubscription(Owned, Base):
    __tablename__ = "user_subscriptions"
    __table_args__ = (
        UniqueConstraint("user_id"),
        Index("ix_user_subscriptions_stripe", "stripe_subscription_id"),
    )
    plan_id: Mapped[str | None] = mapped_column(
        ForeignKey("subscription_plans.id", ondelete="SET NULL")
    )
    plan_key: Mapped[str] = mapped_column(String(80), default="free")
    # trialing|active|past_due|canceled|incomplete|expired|manual
    status: Mapped[str] = mapped_column(String(30), default="manual")
    billing_interval: Mapped[str] = mapped_column(String(20), default="monthly")
    stripe_customer_id: Mapped[str | None] = mapped_column(String(120), index=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(120))
    current_period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trial_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False)
    grace_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class StripeEvent(Identity, Base):
    __tablename__ = "stripe_events"
    __table_args__ = (UniqueConstraint("event_id"),)
    event_id: Mapped[str] = mapped_column(String(160), index=True)
    event_type: Mapped[str] = mapped_column(String(120), index=True)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    processed: Mapped[bool] = mapped_column(Boolean, default=False)
    data: Mapped[dict] = mapped_column(J, default=dict)


class UsageCounter(Owned, Base):
    __tablename__ = "usage_counters"
    __table_args__ = (UniqueConstraint("user_id", "metric", "period_key"),)
    metric: Mapped[str] = mapped_column(String(80))
    period_key: Mapped[str] = mapped_column(String(20))  # YYYY-MM-DD or YYYY-MM
    count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class TaxonomyNode(Identity, Base):
    __tablename__ = "taxonomy_nodes"
    __table_args__ = (
        UniqueConstraint("parent_id", "slug"),
        Index("ix_taxonomy_kind_active", "kind", "active"),
    )
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("taxonomy_nodes.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(30), default="industry")  # industry|subcategory|tag
    slug: Mapped[str] = mapped_column(String(120))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    data: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class LeaderProfile(Identity, Base):
    """Admin-curated leader corpus row (admin scope; never creator-owned)."""

    __tablename__ = "leader_profiles"
    __table_args__ = (
        UniqueConstraint("platform", "username"),
        Index("ix_leader_status_tier", "status", "tier"),
    )
    platform: Mapped[str] = mapped_column(String(30), default="instagram")
    username: Mapped[str] = mapped_column(String(120), index=True)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    tier: Mapped[str] = mapped_column(String(20), default="micro")  # mega|macro|mid|micro
    # candidate|screening|approved|rejected|rotated_out|expired
    status: Mapped[str] = mapped_column(String(30), default="candidate")
    country: Mapped[str] = mapped_column(String(100), default="")
    language: Mapped[str] = mapped_column(String(100), default="")
    source_url: Mapped[str] = mapped_column(String(500), default="")
    screening_notes: Mapped[str] = mapped_column(Text, default="")
    content_areas: Mapped[list] = mapped_column(J, default=list)
    taxonomy_ids: Mapped[list] = mapped_column(J, default=list)
    reviewed_by: Mapped[str | None] = mapped_column(String(120))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assign_count: Mapped[int] = mapped_column(Integer, default=0)
    data: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class BrandRegistry(Identity, Base):
    __tablename__ = "brand_registry"
    __table_args__ = (UniqueConstraint("domain"), Index("ix_brand_status", "status"))
    name: Mapped[str] = mapped_column(String(300))
    domain: Mapped[str] = mapped_column(String(300))
    website: Mapped[str] = mapped_column(String(500), default="")
    industry: Mapped[str] = mapped_column(String(160), default="")
    country: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(30), default="discovered")
    source: Mapped[str] = mapped_column(String(60), default="manual")  # manual|google_search|places
    data: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class BrandProgramme(Identity, Base):
    __tablename__ = "brand_programmes"
    brand_id: Mapped[str] = mapped_column(
        ForeignKey("brand_registry.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(60), default="affiliate")
    status: Mapped[str] = mapped_column(String(30), default="open")
    source_url: Mapped[str] = mapped_column(String(500), default="")
    data: Mapped[dict] = mapped_column(J, default=dict)


class BrandFit(Owned, Base):
    __tablename__ = "brand_fits"
    __table_args__ = (UniqueConstraint("user_id", "brand_id"),)
    brand_id: Mapped[str] = mapped_column(ForeignKey("brand_registry.id", ondelete="CASCADE"))
    score: Mapped[float] = mapped_column(Float, default=0.0)
    reasons: Mapped[list] = mapped_column(J, default=list)
    data: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class LLMResponseCache(Identity, Base):
    """Exact-match structured LLM output cache (Postgres long window)."""

    __tablename__ = "llm_response_cache"
    __table_args__ = (
        UniqueConstraint("cache_key"),
        Index("ix_llm_cache_task_expires", "task", "expires_at"),
    )
    cache_key: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    task: Mapped[str] = mapped_column(String(60))
    model: Mapped[str] = mapped_column(String(160))
    prompt_version: Mapped[str] = mapped_column(String(80), default="")
    evidence_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    result: Mapped[dict] = mapped_column(J)
    hits: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DailyPackageCache(Owned, Base):
    """Persisted Daily 3 three-lane package per user/day with fingerprints."""

    __tablename__ = "daily_package_cache"
    __table_args__ = (UniqueConstraint("user_id", "account_key", "day"),)
    account_key: Mapped[str] = mapped_column(String(160), default="default")
    day: Mapped[date] = mapped_column(Date)
    fingerprint: Mapped[str] = mapped_column(String(64), default="")
    lane_fingerprints: Mapped[dict] = mapped_column(J, default=dict)
    package: Mapped[dict] = mapped_column(J, default=dict)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ContentEmbedding(Identity, Base):
    """pgvector embeddings with scope isolation.

    scope='user' rows must always be filtered by user_id before distance;
    scope='admin' rows are leader-corpus patterns (no creator access to raw
    internal profiles; only similarity-derived, redacted output may surface).
    """

    __tablename__ = "content_embeddings"
    __table_args__ = (
        UniqueConstraint("scope", "owner_key", "kind", "ref_id", "model", "version"),
        Index("ix_content_emb_scope_kind", "scope", "kind"),
    )
    scope: Mapped[str] = mapped_column(String(20), default="user")  # user|admin
    owner_key: Mapped[str] = mapped_column(String(80), index=True)  # user_id or 'admin'
    kind: Mapped[str] = mapped_column(String(60))  # dna|content|leader_pattern|evidence_brief
    ref_id: Mapped[str] = mapped_column(String(160))
    model: Mapped[str] = mapped_column(String(160))
    dimensions: Mapped[int] = mapped_column(Integer, default=1536)
    version: Mapped[str] = mapped_column(String(40), default="v1")
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    embedding: Mapped[list | None] = mapped_column(
        Vector(1536).with_variant(JSON(), "sqlite")
    )
    data: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CreatorDNASnapshot(Owned, Base):
    __tablename__ = "creator_dna_snapshots"
    __table_args__ = (Index("ix_dna_user_version", "user_id", "version"),)
    version: Mapped[int] = mapped_column(Integer, default=1)
    fingerprint: Mapped[str] = mapped_column(String(64), default="")
    data: Mapped[dict] = mapped_column(J, default=dict)
    corrections: Mapped[dict] = mapped_column(J, default=dict)


class PlatformAccount(Owned, Base):
    """Normalized social-platform account (all platforms, honest status)."""

    __tablename__ = "platform_accounts"
    __table_args__ = (UniqueConstraint("user_id", "platform", "external_id"),)
    platform: Mapped[str] = mapped_column(String(30), index=True)
    external_id: Mapped[str] = mapped_column(String(200))
    username: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(30), default="connected")
    source_path: Mapped[str] = mapped_column(String(60), default="official")
    coverage: Mapped[str] = mapped_column(String(30), default="metadata_only")
    data: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class PlatformContent(Owned, Base):
    """Normalized content item shared across social platforms."""

    __tablename__ = "platform_content"
    __table_args__ = (
        UniqueConstraint("user_id", "platform", "external_id"),
        Index("ix_platform_content_lane", "user_id", "lane"),
    )
    platform: Mapped[str] = mapped_column(String(30), index=True)
    external_id: Mapped[str] = mapped_column(String(200))
    lane: Mapped[str] = mapped_column(String(30), default="own")  # own|leader|trend
    format: Mapped[str] = mapped_column(String(30), default="post")
    source_path: Mapped[str] = mapped_column(String(60), default="official")
    coverage: Mapped[str] = mapped_column(String(30), default="metadata_only")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AdminAuditLog(Identity, Base):
    __tablename__ = "admin_audit_log"
    __table_args__ = (Index("ix_admin_audit_created", "created_at"),)
    actor: Mapped[str] = mapped_column(String(160))
    action: Mapped[str] = mapped_column(String(120), index=True)
    subject_type: Mapped[str] = mapped_column(String(80), default="")
    subject_id: Mapped[str] = mapped_column(String(160), default="")
    data: Mapped[dict] = mapped_column(J, default=dict)
