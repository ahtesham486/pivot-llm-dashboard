"""Pivot v2 additive platform tables: dynamic plans/Stripe, taxonomy, leader
corpus, brand registry, LLM response cache, Daily 3 package cache, content
embeddings (pgvector HNSW), Creator DNA snapshots, social platform
accounts/content, admin audit log. Additive and reversible.
"""

from alembic import op

revision = "0007"
down_revision = "0006"

TABLES = [
    "subscription_plans",
    "user_subscriptions",
    "stripe_events",
    "usage_counters",
    "taxonomy_nodes",
    "leader_profiles",
    "brand_registry",
    "brand_programmes",
    "brand_fits",
    "llm_response_cache",
    "daily_package_cache",
    "content_embeddings",
    "creator_dna_snapshots",
    "platform_accounts",
    "platform_content",
    "admin_audit_log",
]


def _metadata():
    # Import models so metadata is complete; create only the new tables.
    from app.models import engine as _engine_models  # noqa: F401
    from app.models import platform as _platform_models  # noqa: F401
    from app.models.entities import Base

    return Base.metadata


def upgrade():
    bind = op.get_bind()
    metadata = _metadata()
    for name in TABLES:
        metadata.tables[name].create(bind=bind, checkfirst=True)
    if bind.dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
        # HNSW cosine indexes. Tenant filtering (user_id / scope+owner_key)
        # stays in the WHERE clause; the index only accelerates distance.
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_user_memories_embedding_hnsw "
            "ON user_memories USING hnsw (embedding vector_cosine_ops)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_content_embeddings_hnsw "
            "ON content_embeddings USING hnsw (embedding vector_cosine_ops)"
        )
        # Hot-path composite indexes for long-running stability.
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_audit_runs_user_created "
            "ON audit_runs (user_id, created_at)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_audit_runs_status_updated "
            "ON audit_runs (status, updated_at)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_llm_calls_user_created "
            "ON llm_calls (user_id, created_at)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS ix_engine_requests_created "
            "ON engine_requests (created_at)"
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for index in (
            "ix_engine_requests_created",
            "ix_llm_calls_user_created",
            "ix_audit_runs_status_updated",
            "ix_audit_runs_user_created",
            "ix_content_embeddings_hnsw",
            "ix_user_memories_embedding_hnsw",
        ):
            op.execute(f"DROP INDEX IF EXISTS {index}")
    metadata = _metadata()
    for name in reversed(TABLES):
        metadata.tables[name].drop(bind=bind, checkfirst=True)
