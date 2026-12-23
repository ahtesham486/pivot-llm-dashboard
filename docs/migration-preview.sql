BEGIN;

CREATE TABLE alembic_version (
    version_num VARCHAR(32) NOT NULL, 
    CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);

-- Running upgrade  -> 0001

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE deletion_requests (
    status VARCHAR(30) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id)
);

CREATE TABLE users (
    email VARCHAR(320) NOT NULL, 
    password_hash TEXT NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (email)
);

CREATE TABLE audit_runs (
    kind VARCHAR(30) NOT NULL, 
    status VARCHAR(30) NOT NULL, 
    steps JSONB NOT NULL, 
    warnings JSONB NOT NULL, 
    context JSONB NOT NULL, 
    cost_totals JSONB NOT NULL, 
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_audit_runs_status ON audit_runs (status);

CREATE INDEX ix_audit_runs_user_id ON audit_runs (user_id);

CREATE TABLE influencers (
    username VARCHAR(100) NOT NULL, 
    profile JSONB NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (user_id, username), 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_influencers_user_id ON influencers (user_id);

CREATE TABLE instagram_accounts (
    ig_user_id VARCHAR(100) NOT NULL, 
    username VARCHAR(100) NOT NULL, 
    account_type VARCHAR(30) NOT NULL, 
    encrypted_token TEXT NOT NULL, 
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    last_sync TIMESTAMP WITH TIME ZONE NOT NULL, 
    profile JSONB NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (user_id), 
    UNIQUE (ig_user_id), 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_instagram_accounts_user_id ON instagram_accounts (user_id);

CREATE TABLE questionnaires (
    data JSONB NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (user_id), 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_questionnaires_user_id ON questionnaires (user_id);

CREATE TABLE reels (
    shortcode VARCHAR(100) NOT NULL, 
    owner_type VARCHAR(20) NOT NULL, 
    data JSONB NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (user_id, shortcode), 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_reels_user_id ON reels (user_id);

CREATE TABLE refresh_tokens (
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_refresh_tokens_user_id ON refresh_tokens (user_id);

CREATE TABLE scrape_cache (
    cache_key VARCHAR(64) NOT NULL, 
    data JSONB NOT NULL, 
    expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (user_id, cache_key), 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_scrape_cache_user_id ON scrape_cache (user_id);

CREATE TABLE user_memories (
    fact_key VARCHAR(200) NOT NULL, 
    kind VARCHAR(40) NOT NULL, 
    content TEXT NOT NULL, 
    source VARCHAR(200) NOT NULL, 
    importance INTEGER NOT NULL, 
    embedding VECTOR(1536), 
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    superseded_by VARCHAR(36), 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (user_id, fact_key), 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_user_memories_user_id ON user_memories (user_id);

CREATE TABLE user_summaries (
    content TEXT NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (user_id), 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_user_summaries_user_id ON user_summaries (user_id);

CREATE TABLE audit_results (
    run_id VARCHAR(36) NOT NULL, 
    data JSONB NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (run_id), 
    FOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_audit_results_user_id ON audit_results (user_id);

CREATE TABLE content_ideas (
    run_id VARCHAR(36) NOT NULL, 
    position INTEGER NOT NULL, 
    data JSONB NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (run_id, position), 
    FOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_content_ideas_user_id ON content_ideas (user_id);

CREATE TABLE llm_calls (
    run_id VARCHAR(36), 
    model TEXT NOT NULL, 
    task VARCHAR(40) NOT NULL, 
    prompt_version VARCHAR(40) NOT NULL, 
    usage JSONB NOT NULL, 
    success BOOLEAN NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_llm_calls_user_id ON llm_calls (user_id);

CREATE TABLE performance_snapshots (
    run_id VARCHAR(36) NOT NULL, 
    data JSONB NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (run_id), 
    FOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_performance_snapshots_user_id ON performance_snapshots (user_id);

CREATE TABLE profile_snapshots (
    run_id VARCHAR(36), 
    data JSONB NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    UNIQUE (run_id), 
    FOREIGN KEY(run_id) REFERENCES audit_runs (id) ON DELETE CASCADE, 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_profile_snapshots_user_id ON profile_snapshots (user_id);

CREATE TABLE idea_feedback (
    idea_id VARCHAR(36) NOT NULL, 
    data JSONB NOT NULL, 
    user_id VARCHAR(36) NOT NULL, 
    id VARCHAR(36) NOT NULL, 
    created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
    PRIMARY KEY (id), 
    FOREIGN KEY(idea_id) REFERENCES content_ideas (id) ON DELETE CASCADE, 
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX ix_idea_feedback_user_id ON idea_feedback (user_id);

INSERT INTO alembic_version (version_num) VALUES ('0001') RETURNING alembic_version.version_num;

COMMIT;

