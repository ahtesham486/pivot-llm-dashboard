"""Account-bound ingestion and reconnect state; no historical metric backfill."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005"
down_revision = "0004"


def upgrade():
    for name, extra in [
        ("account_sync_states", []),
        (
            "ingested_posts",
            [
                sa.Column("media_id", sa.String(160), nullable=False),
                sa.Column("format", sa.String(30), nullable=False),
                sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
            ],
        ),
    ]:
        op.create_table(
            name,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "user_id",
                sa.String(36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "account_id",
                sa.String(36),
                sa.ForeignKey("instagram_accounts.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("provider_user_id", sa.String(100), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("data", JSONB(), nullable=False),
            *extra,
            sa.UniqueConstraint("account_id", "provider_user_id", *(["media_id"] if extra else [])),
        )
        op.create_index("ix_" + name + "_user_id", name, ["user_id"])


def downgrade():
    op.drop_table("ingested_posts")
    op.drop_table("account_sync_states")
