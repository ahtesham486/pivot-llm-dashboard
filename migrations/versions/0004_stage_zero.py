"""Durable asset deletion and account-scoped operational event indexes."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.create_table(
        "asset_cleanup",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("storage_key", sa.String(160), nullable=False, unique=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(80), nullable=True),
    )
    op.create_index(
        "ix_engine_events_owner_kind_time", "engine_events", ["user_id", "kind", "created_at", "id"]
    )


def downgrade():
    op.drop_index("ix_engine_events_owner_kind_time", table_name="engine_events")
    op.drop_table("asset_cleanup")
