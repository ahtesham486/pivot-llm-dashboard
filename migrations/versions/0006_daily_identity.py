"""Keep separate delivery histories when a creator reconnects a different identity."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.add_column(
        "daily_sets",
        sa.Column("provider_user_id", sa.String(100), nullable=False, server_default="unverified"),
    )
    op.execute(
        "UPDATE daily_sets SET provider_user_id = COALESCE(NULLIF(data->>'provider_user_id', ''), 'unverified:' || id)"
    )
    op.drop_constraint("daily_sets_user_id_account_id_day_key", "daily_sets", type_="unique")
    op.create_unique_constraint(
        "uq_daily_set_identity_day",
        "daily_sets",
        ["user_id", "account_id", "provider_user_id", "day"],
    )
    op.alter_column("daily_sets", "provider_user_id", server_default=None)


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM daily_sets GROUP BY user_id, account_id, day HAVING count(*) > 1)"
        )
    ):
        raise RuntimeError(
            "Cannot discard identity-separated histories; export/reconcile before downgrade"
        )
    op.drop_constraint("uq_daily_set_identity_day", "daily_sets", type_="unique")
    op.create_unique_constraint(
        "daily_sets_user_id_account_id_day_key", "daily_sets", ["user_id", "account_id", "day"]
    )
    op.drop_column("daily_sets", "provider_user_id")
