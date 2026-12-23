"""144-feature completion round (v3): generic tenant/admin completion records.

Additive and reversible. Feature services persist typed JSON payloads with
evidence origin in these two tables; no existing table is altered.
"""

from alembic import op

revision = "0008"
down_revision = "0007"

TABLES = ["completion_records", "admin_completion_records"]


def _metadata():
    from app.models import completion as _completion_models  # noqa: F401
    from app.models.entities import Base

    return Base.metadata


def upgrade():
    bind = op.get_bind()
    metadata = _metadata()
    for name in TABLES:
        metadata.tables[name].create(bind=bind, checkfirst=True)


def downgrade():
    bind = op.get_bind()
    metadata = _metadata()
    for name in reversed(TABLES):
        metadata.tables[name].drop(bind=bind, checkfirst=True)
