"""Initial PostgreSQL schema, frozen independently of application models."""

from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(
        "CREATE TABLE deletion_requests (\n\tstatus VARCHAR(30) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id)\n)"
    )
    op.execute(
        "CREATE TABLE users (\n\temail VARCHAR(320) NOT NULL, \n\tpassword_hash TEXT NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (email)\n)"
    )
    op.execute(
        "CREATE TABLE audit_runs (\n\tkind VARCHAR(30) NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\tsteps JSONB NOT NULL, \n\twarnings JSONB NOT NULL, \n\tcontext JSONB NOT NULL, \n\tcost_totals JSONB NOT NULL, \n\tupdated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_audit_runs_status ON audit_runs (status)")
    op.execute("CREATE INDEX ix_audit_runs_user_id ON audit_runs (user_id)")
    op.execute(
        "CREATE TABLE influencers (\n\tusername VARCHAR(100) NOT NULL, \n\tprofile JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, username), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_influencers_user_id ON influencers (user_id)")
    op.execute(
        "CREATE TABLE instagram_accounts (\n\tig_user_id VARCHAR(100) NOT NULL, \n\tusername VARCHAR(100) NOT NULL, \n\taccount_type VARCHAR(30) NOT NULL, \n\tencrypted_token TEXT NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tlast_sync TIMESTAMP WITH TIME ZONE NOT NULL, \n\tprofile JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id), \n\tUNIQUE (ig_user_id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_instagram_accounts_user_id ON instagram_accounts (user_id)")
    op.execute(
        "CREATE TABLE questionnaires (\n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_questionnaires_user_id ON questionnaires (user_id)")
    op.execute(
        "CREATE TABLE reels (\n\tshortcode VARCHAR(100) NOT NULL, \n\towner_type VARCHAR(20) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, shortcode), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_reels_user_id ON reels (user_id)")
    op.execute(
        "CREATE TABLE refresh_tokens (\n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_refresh_tokens_user_id ON refresh_tokens (user_id)")
    op.execute(
        "CREATE TABLE scrape_cache (\n\tcache_key VARCHAR(64) NOT NULL, \n\tdata JSONB NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, cache_key), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_scrape_cache_user_id ON scrape_cache (user_id)")
    op.execute(
        "CREATE TABLE user_memories (\n\tfact_key VARCHAR(200) NOT NULL, \n\tkind VARCHAR(40) NOT NULL, \n\tcontent TEXT NOT NULL, \n\tsource VARCHAR(200) NOT NULL, \n\timportance INTEGER NOT NULL, \n\tembedding VECTOR(1536), \n\tupdated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tsuperseded_by VARCHAR(36), \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, fact_key), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_user_memories_user_id ON user_memories (user_id)")
    op.execute(
        "CREATE TABLE user_summaries (\n\tcontent TEXT NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_user_summaries_user_id ON user_summaries (user_id)")
    op.execute(
        "CREATE TABLE audit_results (\n\trun_id VARCHAR(36) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (run_id), \n\tFOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_audit_results_user_id ON audit_results (user_id)")
    op.execute(
        "CREATE TABLE content_ideas (\n\trun_id VARCHAR(36) NOT NULL, \n\tposition INTEGER NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (run_id, position), \n\tFOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_content_ideas_user_id ON content_ideas (user_id)")
    op.execute(
        "CREATE TABLE llm_calls (\n\trun_id VARCHAR(36), \n\tmodel TEXT NOT NULL, \n\ttask VARCHAR(40) NOT NULL, \n\tprompt_version VARCHAR(40) NOT NULL, \n\tusage JSONB NOT NULL, \n\tsuccess BOOLEAN NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_llm_calls_user_id ON llm_calls (user_id)")
    op.execute(
        "CREATE TABLE performance_snapshots (\n\trun_id VARCHAR(36) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (run_id), \n\tFOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_performance_snapshots_user_id ON performance_snapshots (user_id)")
    op.execute(
        "CREATE TABLE profile_snapshots (\n\trun_id VARCHAR(36), \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (run_id), \n\tFOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_profile_snapshots_user_id ON profile_snapshots (user_id)")
    op.execute(
        "CREATE TABLE idea_feedback (\n\tidea_id VARCHAR(36) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(idea_id) REFERENCES content_ideas (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_idea_feedback_user_id ON idea_feedback (user_id)")


def downgrade():
    op.execute("DROP TABLE idea_feedback")
    op.execute("DROP TABLE profile_snapshots")
    op.execute("DROP TABLE performance_snapshots")
    op.execute("DROP TABLE llm_calls")
    op.execute("DROP TABLE content_ideas")
    op.execute("DROP TABLE audit_results")
    op.execute("DROP TABLE user_summaries")
    op.execute("DROP TABLE user_memories")
    op.execute("DROP TABLE scrape_cache")
    op.execute("DROP TABLE refresh_tokens")
    op.execute("DROP TABLE reels")
    op.execute("DROP TABLE questionnaires")
    op.execute("DROP TABLE instagram_accounts")
    op.execute("DROP TABLE influencers")
    op.execute("DROP TABLE audit_runs")
    op.execute("DROP TABLE users")
    op.execute("DROP TABLE deletion_requests")
