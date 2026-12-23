from datetime import UTC, datetime
from uuid import uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now():
    return datetime.now(UTC)


def uid():
    return str(uuid4())


class Base(DeclarativeBase):
    pass


J = JSON().with_variant(JSONB(), "postgresql")


class Identity:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Owned(Identity):
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)


class User(Identity, Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True, nullable=True)
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)


class RefreshToken(Owned, Base):
    __tablename__ = "refresh_tokens"
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class InstagramAccount(Owned, Base):
    __tablename__ = "instagram_accounts"
    __table_args__ = (UniqueConstraint("user_id"),)
    ig_user_id: Mapped[str] = mapped_column(String(100), unique=True)
    username: Mapped[str] = mapped_column(String(100))
    account_type: Mapped[str] = mapped_column(String(30))
    encrypted_token: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_sync: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    profile: Mapped[dict] = mapped_column(J, default=dict)


class ProfileSnapshot(Owned, Base):
    __tablename__ = "profile_snapshots"
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey("audit_runs.id", ondelete="CASCADE"), unique=True
    )
    data: Mapped[dict] = mapped_column(J)


class Reel(Owned, Base):
    __tablename__ = "reels"
    __table_args__ = (UniqueConstraint("user_id", "shortcode"),)
    shortcode: Mapped[str] = mapped_column(String(100))
    owner_type: Mapped[str] = mapped_column(String(20))
    data: Mapped[dict] = mapped_column(J)


class Influencer(Owned, Base):
    __tablename__ = "influencers"
    __table_args__ = (UniqueConstraint("user_id", "username"),)
    username: Mapped[str] = mapped_column(String(100))
    profile: Mapped[dict] = mapped_column(J)


class Questionnaire(Owned, Base):
    __tablename__ = "questionnaires"
    __table_args__ = (UniqueConstraint("user_id"),)
    data: Mapped[dict] = mapped_column(J)


class AuditRun(Owned, Base):
    __tablename__ = "audit_runs"
    kind: Mapped[str] = mapped_column(String(30), default="audit")
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    steps: Mapped[dict] = mapped_column(J, default=dict)
    warnings: Mapped[list] = mapped_column(J, default=list)
    context: Mapped[dict] = mapped_column(J, default=dict)
    cost_totals: Mapped[dict] = mapped_column(J, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AuditResult(Owned, Base):
    __tablename__ = "audit_results"
    run_id: Mapped[str] = mapped_column(
        ForeignKey("audit_runs.id", ondelete="CASCADE"), unique=True
    )
    data: Mapped[dict] = mapped_column(J)


class ContentIdea(Owned, Base):
    __tablename__ = "content_ideas"
    __table_args__ = (UniqueConstraint("run_id", "position"),)
    run_id: Mapped[str] = mapped_column(ForeignKey("audit_runs.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    data: Mapped[dict] = mapped_column(J)


class IdeaFeedback(Owned, Base):
    __tablename__ = "idea_feedback"
    idea_id: Mapped[str] = mapped_column(ForeignKey("content_ideas.id", ondelete="CASCADE"))
    data: Mapped[dict] = mapped_column(J)


class UserMemory(Owned, Base):
    __tablename__ = "user_memories"
    __table_args__ = (UniqueConstraint("user_id", "fact_key"),)
    fact_key: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(40))
    content: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(200))
    importance: Mapped[int] = mapped_column(Integer, default=3)
    embedding: Mapped[list | None] = mapped_column(Vector(1536).with_variant(JSON(), "sqlite"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    superseded_by: Mapped[str | None] = mapped_column(String(36))


class UserSummary(Owned, Base):
    __tablename__ = "user_summaries"
    __table_args__ = (UniqueConstraint("user_id"),)
    content: Mapped[str] = mapped_column(Text)


class PerformanceSnapshot(Owned, Base):
    __tablename__ = "performance_snapshots"
    run_id: Mapped[str] = mapped_column(
        ForeignKey("audit_runs.id", ondelete="CASCADE"), unique=True
    )
    data: Mapped[dict] = mapped_column(J)


class ScrapeCache(Owned, Base):
    __tablename__ = "scrape_cache"
    __table_args__ = (UniqueConstraint("user_id", "cache_key"),)
    cache_key: Mapped[str] = mapped_column(String(64))
    data: Mapped[list] = mapped_column(J)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class LLMCall(Owned, Base):
    __tablename__ = "llm_calls"
    run_id: Mapped[str | None] = mapped_column(ForeignKey("audit_runs.id", ondelete="CASCADE"))
    model: Mapped[str] = mapped_column(Text)
    task: Mapped[str] = mapped_column(String(40))
    prompt_version: Mapped[str] = mapped_column(String(40))
    usage: Mapped[dict] = mapped_column(J)
    success: Mapped[bool]


class DeletionRequest(Identity, Base):
    __tablename__ = "deletion_requests"
    status: Mapped[str] = mapped_column(String(30), default="completed")
