"""Pivot v4: F091 brief immutability trigger + F049 daily_sets.platform.

Additive/reversible. The trigger is PostgreSQL-only (production); on other
dialects the SQLAlchemy guard in completion_engine still enforces
BRIEF_IMMUTABLE. Deletion stays allowed (privacy erasure).
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"

_TRIGGER_FN = """
CREATE OR REPLACE FUNCTION forbid_brief_mutation() RETURNS trigger AS $$
BEGIN
  IF NEW.data IS DISTINCT FROM OLD.data
     OR NEW.fingerprint IS DISTINCT FROM OLD.fingerprint
     OR NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.account_id IS DISTINCT FROM OLD.account_id
     OR NEW.expires_at IS DISTINCT FROM OLD.expires_at THEN
    RAISE EXCEPTION 'BRIEF_IMMUTABLE: create a new brief version';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
"""


def _columns(bind, table):
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade():
    bind = op.get_bind()
    if "platform" not in _columns(bind, "daily_sets"):
        op.add_column(
            "daily_sets",
            sa.Column("platform", sa.String(30), nullable=False, server_default="instagram"),
        )
    # Rebuild identity unique to include platform (batch for sqlite).
    with op.batch_alter_table("daily_sets") as batch:
        try:
            batch.drop_constraint("uq_daily_set_identity_day", type_="unique")
        except Exception:
            pass
        batch.create_unique_constraint(
            "uq_daily_set_identity_day",
            ["user_id", "account_id", "provider_user_id", "day", "platform"],
        )
    if bind.dialect.name == "postgresql":
        op.execute(_TRIGGER_FN)
        op.execute("DROP TRIGGER IF EXISTS trg_intelligence_briefs_immutable ON intelligence_briefs")
        op.execute(
            "CREATE TRIGGER trg_intelligence_briefs_immutable "
            "BEFORE UPDATE ON intelligence_briefs "
            "FOR EACH ROW EXECUTE FUNCTION forbid_brief_mutation()"
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_intelligence_briefs_immutable ON intelligence_briefs")
        op.execute("DROP FUNCTION IF EXISTS forbid_brief_mutation()")
    with op.batch_alter_table("daily_sets") as batch:
        try:
            batch.drop_constraint("uq_daily_set_identity_day", type_="unique")
        except Exception:
            pass
        batch.create_unique_constraint(
            "uq_daily_set_identity_day",
            ["user_id", "account_id", "provider_user_id", "day"],
        )
        if "platform" in _columns(bind, "daily_sets"):
            batch.drop_column("platform")
