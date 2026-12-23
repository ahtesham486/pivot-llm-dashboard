"""Creator engine records. Media facts, planning and outcomes have separate lifecycles."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.entities import Base, Identity, J, Owned, now


class CreatorProfile(Owned, Base):
    __tablename__ = "creator_profiles"
    __table_args__ = (UniqueConstraint("user_id"),)
    timezone: Mapped[str] = mapped_column(String(100), default="Europe/London")
    data: Mapped[dict] = mapped_column(J, default=dict)
    consent_version: Mapped[str | None] = mapped_column(String(100))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AssetCleanup(Identity, Base):
    """Opaque local asset keys survive account deletion until disk cleanup succeeds."""

    __tablename__ = "asset_cleanup"
    storage_key: Mapped[str] = mapped_column(String(160), unique=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(80))


class AccountSync(Owned, Base):
    __tablename__ = "account_sync_states"
    __table_args__ = (UniqueConstraint("account_id", "provider_user_id"),)
    account_id: Mapped[str] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="CASCADE"))
    provider_user_id: Mapped[str] = mapped_column(String(100))
    data: Mapped[dict] = mapped_column(J, default=dict)


class IngestedPost(Owned, Base):
    __tablename__ = "ingested_posts"
    __table_args__ = (UniqueConstraint("account_id", "provider_user_id", "media_id"),)
    account_id: Mapped[str] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="CASCADE"))
    provider_user_id: Mapped[str] = mapped_column(String(100))
    media_id: Mapped[str] = mapped_column(String(160))
    format: Mapped[str] = mapped_column(String(30))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(J, default=dict)


class IdeaState(Owned, Base):
    __tablename__ = "idea_states"
    __table_args__ = (UniqueConstraint("idea_id"),)
    idea_id: Mapped[str] = mapped_column(ForeignKey("content_ideas.id", ondelete="CASCADE"))
    current_version: Mapped[int] = mapped_column(Integer, default=1)
    regenerations: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(40), default="saved")
    locks: Mapped[list] = mapped_column(J, default=list)
    source: Mapped[str] = mapped_column(String(30), default="unknown")
    format: Mapped[str] = mapped_column(String(30), default="reel")
    objective: Mapped[str] = mapped_column(String(40), default="both")
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_json: Mapped[dict] = mapped_column(J, default=dict)


class IdeaVersion(Owned, Base):
    __tablename__ = "idea_versions"
    __table_args__ = (UniqueConstraint("idea_id", "number"),)
    idea_id: Mapped[str] = mapped_column(ForeignKey("content_ideas.id", ondelete="CASCADE"))
    number: Mapped[int] = mapped_column(Integer)
    parent_number: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(40))
    data: Mapped[dict] = mapped_column(J)
    locks: Mapped[list] = mapped_column(J, default=list)
    instruction: Mapped[str] = mapped_column(Text, default="")
    changes: Mapped[dict] = mapped_column(J, default=dict)
    evidence_snapshot: Mapped[dict] = mapped_column(J, default=dict)


class EngineEvent(Owned, Base):
    __tablename__ = "engine_events"
    __table_args__ = (
        UniqueConstraint("user_id", "event_key"),
        Index("ix_engine_events_owner_kind_time", "user_id", "kind", "created_at", "id"),
    )
    event_key: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(60), index=True)
    subject_id: Mapped[str | None] = mapped_column(String(100), index=True)
    data: Mapped[dict] = mapped_column(J, default=dict)


class EngineRequest(Owned, Base):
    __tablename__ = "engine_requests"
    __table_args__ = (UniqueConstraint("user_id", "operation", "request_key"),)
    operation: Mapped[str] = mapped_column(String(60))
    request_key: Mapped[str] = mapped_column(String(100))
    fingerprint: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(J, default=dict)


class SourceEvidence(Owned, Base):
    __tablename__ = "source_evidence"
    __table_args__ = (UniqueConstraint("user_id", "platform", "lane", "external_id"),)
    platform: Mapped[str] = mapped_column(String(30), default="instagram")
    lane: Mapped[str] = mapped_column(String(30))
    external_id: Mapped[str] = mapped_column(String(160))
    format: Mapped[str] = mapped_column(String(30), default="reel")
    data: Mapped[dict] = mapped_column(J)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    eligible: Mapped[bool] = mapped_column(default=False)


class IntelligenceBrief(Owned, Base):
    __tablename__ = "intelligence_briefs"
    account_id: Mapped[str] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="CASCADE"))
    data: Mapped[dict] = mapped_column(J)
    fingerprint: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DailySet(Owned, Base):
    __tablename__ = "daily_sets"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "account_id",
            "provider_user_id",
            "day",
            "platform",
            name="uq_daily_set_identity_day",
        ),
    )
    provider_user_id: Mapped[str] = mapped_column(String(100), default="unverified")
    account_id: Mapped[str] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="CASCADE"))
    # F049 v4: per-platform Daily 3 sets (migration 0009).
    platform: Mapped[str] = mapped_column(String(30), default="instagram", server_default="instagram")
    day: Mapped[date] = mapped_column(Date)
    brief_id: Mapped[str] = mapped_column(ForeignKey("intelligence_briefs.id", ondelete="CASCADE"))
    data: Mapped[dict] = mapped_column(J)


class ContentPlan(Owned, Base):
    __tablename__ = "content_plans"
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(30), default="active")
    timezone: Mapped[str] = mapped_column(String(100))
    data: Mapped[dict] = mapped_column(J)


class PlanSlot(Owned, Base):
    __tablename__ = "plan_slots"
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("content_plans.id", ondelete="CASCADE"), index=True
    )
    publish_date: Mapped[date] = mapped_column(Date)
    format: Mapped[str] = mapped_column(String(30))
    platforms: Mapped[list] = mapped_column(J)
    is_trend: Mapped[bool] = mapped_column(default=False)
    generation_state: Mapped[str] = mapped_column(String(30), default="pending")
    production_status: Mapped[str] = mapped_column(String(40), default="idea_ready")
    idea_id: Mapped[str | None] = mapped_column(ForeignKey("content_ideas.id", ondelete="SET NULL"))
    error: Mapped[str | None] = mapped_column(String(100))


class Allowance(Owned, Base):
    __tablename__ = "planner_allowances"
    __table_args__ = (UniqueConstraint("user_id", "month"),)
    month: Mapped[str] = mapped_column(String(7))
    generations: Mapped[int] = mapped_column(Integer, default=0)
    replacements: Mapped[int] = mapped_column(Integer, default=0)
    reserved_generations: Mapped[int] = mapped_column(Integer, default=0)
    reserved_replacements: Mapped[int] = mapped_column(Integer, default=0)


class AllowanceTransaction(Owned, Base):
    __tablename__ = "allowance_transactions"
    __table_args__ = (UniqueConstraint("user_id", "transaction_key"),)
    transaction_key: Mapped[str] = mapped_column(String(160))
    month: Mapped[str] = mapped_column(String(7))
    kind: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(30), default="reserved")
    slot_id: Mapped[str] = mapped_column(ForeignKey("plan_slots.id", ondelete="CASCADE"))


class DraftReview(Owned, Base):
    __tablename__ = "draft_reviews"
    idea_id: Mapped[str] = mapped_column(ForeignKey("content_ideas.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    transcript: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(J)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    saved: Mapped[bool] = mapped_column(default=False)


class Publication(Owned, Base):
    __tablename__ = "publications"
    __table_args__ = (UniqueConstraint("user_id", "platform_post_id"),)
    platform_post_id: Mapped[str] = mapped_column(String(160))
    idea_id: Mapped[str | None] = mapped_column(ForeignKey("content_ideas.id", ondelete="SET NULL"))
    version: Mapped[int | None] = mapped_column(Integer)
    origin: Mapped[str] = mapped_column(String(50), default="unknown")
    verified: Mapped[bool] = mapped_column(default=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    baseline: Mapped[dict] = mapped_column(J)
    data: Mapped[dict] = mapped_column(J, default=dict)


class Outcome(Owned, Base):
    __tablename__ = "post_outcomes"
    __table_args__ = (UniqueConstraint("publication_id", "checkpoint"),)
    publication_id: Mapped[str] = mapped_column(ForeignKey("publications.id", ondelete="CASCADE"))
    checkpoint: Mapped[str] = mapped_column(String(20))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(J)


class IssuedReport(Owned, Base):
    __tablename__ = "issued_reports"
    __table_args__ = (UniqueConstraint("user_id", "kind", "period_start", "period_end"),)
    kind: Mapped[str] = mapped_column(String(20))
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    facts: Mapped[dict] = mapped_column(J)
    fingerprint: Mapped[str] = mapped_column(String(64))


class Capability(Owned, Base):
    __tablename__ = "platform_capabilities"
    __table_args__ = (UniqueConstraint("user_id", "platform", "name"),)
    platform: Mapped[str] = mapped_column(String(30), default="instagram")
    name: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(30), default="unproven")
    data: Mapped[dict] = mapped_column(J, default=dict)


class FeatureDefinition(Identity, Base):
    __tablename__ = "feature_definitions"
    code: Mapped[str] = mapped_column(String(40), unique=True)
    data: Mapped[dict] = mapped_column(J)


class CommentRecord(Owned, Base):
    __tablename__ = "comment_records"
    __table_args__ = (UniqueConstraint("user_id", "post_id", "external_id"),)
    post_id: Mapped[str] = mapped_column(String(160), index=True)
    external_id: Mapped[str] = mapped_column(String(160))
    account_pseudonym: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    likes: Mapped[int | None] = mapped_column(Integer)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    classification: Mapped[dict] = mapped_column(J, default=dict)
    deleted: Mapped[bool] = mapped_column(default=False)


class AudienceRequest(Owned, Base):
    __tablename__ = "audience_requests"
    topic: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(30), default="open")
    support_ids: Mapped[list] = mapped_column(J)
    data: Mapped[dict] = mapped_column(J, default=dict)


class ContentSeries(Owned, Base):
    __tablename__ = "content_series"
    title: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(30), default="active")
    data: Mapped[dict] = mapped_column(J, default=dict)


class SeriesEpisode(Owned, Base):
    __tablename__ = "series_episodes"
    __table_args__ = (UniqueConstraint("series_id", "number"),)
    series_id: Mapped[str] = mapped_column(ForeignKey("content_series.id", ondelete="CASCADE"))
    number: Mapped[int] = mapped_column(Integer)
    idea_id: Mapped[str | None] = mapped_column(ForeignKey("content_ideas.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(30), default="planned")
    data: Mapped[dict] = mapped_column(J, default=dict)


class Occasion(Identity, Base):
    __tablename__ = "occasions"
    title: Mapped[str] = mapped_column(String(300))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    data: Mapped[dict] = mapped_column(J)


class BrandLead(Owned, Base):
    __tablename__ = "brand_leads"
    brand_key: Mapped[str] = mapped_column(String(300), index=True)
    stage: Mapped[str] = mapped_column(String(40), default="discovered")
    data: Mapped[dict] = mapped_column(J)


class Campaign(Owned, Base):
    __tablename__ = "campaigns"
    lead_id: Mapped[str] = mapped_column(ForeignKey("brand_leads.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(30), default="planned")
    data: Mapped[dict] = mapped_column(J)


class Invoice(Owned, Base):
    __tablename__ = "invoices"
    __table_args__ = (UniqueConstraint("user_id", "number"),)
    lead_id: Mapped[str | None] = mapped_column(ForeignKey("brand_leads.id", ondelete="SET NULL"))
    number: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(30), default="draft")
    total_minor: Mapped[int] = mapped_column(Integer)
    due_date: Mapped[date] = mapped_column(Date)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(J)


class PaymentEvent(Owned, Base):
    __tablename__ = "payment_events"
    __table_args__ = (UniqueConstraint("user_id", "event_key"),)
    invoice_id: Mapped[str] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"))
    event_key: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(30))
    amount_minor: Mapped[int] = mapped_column(Integer)
    data: Mapped[dict] = mapped_column(J)


class PublishingJob(Owned, Base):
    __tablename__ = "publishing_jobs"
    idea_id: Mapped[str] = mapped_column(ForeignKey("content_ideas.id", ondelete="CASCADE"))
    account_id: Mapped[str | None] = mapped_column(
        ForeignKey("instagram_accounts.id", ondelete="SET NULL")
    )
    version: Mapped[int] = mapped_column(Integer)
    approved_hash: Mapped[str] = mapped_column(String(64))
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(30), default="scheduled")
    data: Mapped[dict] = mapped_column(J)


class AdminConfiguration(Identity, Base):
    __tablename__ = "admin_configurations"
    __table_args__ = (UniqueConstraint("key", "version"),)
    key: Mapped[str] = mapped_column(String(160))
    version: Mapped[int] = mapped_column(Integer)
    data: Mapped[dict] = mapped_column(J)


class Entitlement(Owned, Base):
    __tablename__ = "entitlements"
    __table_args__ = (UniqueConstraint("user_id"),)
    plan_key: Mapped[str] = mapped_column(String(100))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(J)


class MediaUpload(Owned, Base):
    __tablename__ = "media_uploads"
    storage_key: Mapped[str] = mapped_column(String(160))
    mime_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(Integer)
    fingerprint: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(30), default="uploaded")
    data: Mapped[dict] = mapped_column(J, default=dict)


class UserRole(Owned, Base):
    __tablename__ = "user_roles"
    __table_args__ = (UniqueConstraint("user_id", "role"),)
    role: Mapped[str] = mapped_column(String(30))
