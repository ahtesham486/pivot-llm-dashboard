"""Additive persistence for the 144-feature completion round (v3).

One generic, tenant-scoped record table plus an admin-scope twin. Feature
services store typed JSON payloads here instead of each inventing a table;
``kind`` namespaces the feature (e.g. ``brand_cooldown``), ``key`` is the
feature-local subject key, ``origin`` records evidence provenance
(creator_owned / leader_corpus / trend / brand / platform / system) and
``status`` the lifecycle state. Payloads must never contain fabricated
metrics: unavailable evidence is stored as an explicit unavailable marker.
"""

from sqlalchemy import Float, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.entities import Base, Identity, J, Owned


class CompletionRecord(Owned, Base):
    __tablename__ = "completion_records"
    __table_args__ = (
        Index("ix_completion_user_kind_key", "user_id", "kind", "key"),
        Index("ix_completion_user_kind_status", "user_id", "kind", "status"),
    )
    kind: Mapped[str] = mapped_column(String(80), index=True)
    key: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(40), default="active")
    origin: Mapped[str] = mapped_column(String(40), default="creator_owned")
    numeric_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    payload: Mapped[dict] = mapped_column(J, default=dict)


class AdminCompletionRecord(Identity, Base):
    __tablename__ = "admin_completion_records"
    __table_args__ = (Index("ix_admin_completion_kind_key", "kind", "key"),)
    kind: Mapped[str] = mapped_column(String(80), index=True)
    key: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(40), default="active")
    origin: Mapped[str] = mapped_column(String(40), default="system")
    numeric_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    payload: Mapped[dict] = mapped_column(J, default=dict)
