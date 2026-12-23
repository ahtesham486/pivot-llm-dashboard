"""Creator engine tables, frozen PostgreSQL DDL; no provider calls or data rewrite."""

from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute(
        "CREATE TABLE admin_configurations (\n\tkey VARCHAR(160) NOT NULL, \n\tversion INTEGER NOT NULL, \n\tdata JSONB NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (key, version)\n)"
    )
    op.execute(
        "CREATE TABLE feature_definitions (\n\tcode VARCHAR(40) NOT NULL, \n\tdata JSONB NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (code)\n)"
    )
    op.execute(
        "CREATE TABLE occasions (\n\ttitle VARCHAR(300) NOT NULL, \n\tstart_date DATE NOT NULL, \n\tend_date DATE NOT NULL, \n\tdata JSONB NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id)\n)"
    )
    op.execute(
        "CREATE TABLE audience_requests (\n\ttopic VARCHAR(500) NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\tsupport_ids JSONB NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_audience_requests_user_id ON audience_requests (user_id)")
    op.execute(
        "CREATE TABLE brand_leads (\n\tbrand_key VARCHAR(300) NOT NULL, \n\tstage VARCHAR(40) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_brand_leads_brand_key ON brand_leads (brand_key)")
    op.execute("CREATE INDEX ix_brand_leads_user_id ON brand_leads (user_id)")
    op.execute(
        "CREATE TABLE comment_records (\n\tpost_id VARCHAR(160) NOT NULL, \n\texternal_id VARCHAR(160) NOT NULL, \n\taccount_pseudonym VARCHAR(64) NOT NULL, \n\ttext TEXT NOT NULL, \n\tlikes INTEGER, \n\tpublished_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tclassification JSONB NOT NULL, \n\tdeleted BOOLEAN NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, post_id, external_id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_comment_records_post_id ON comment_records (post_id)")
    op.execute("CREATE INDEX ix_comment_records_user_id ON comment_records (user_id)")
    op.execute(
        "CREATE TABLE content_plans (\n\tstart_date DATE NOT NULL, \n\tend_date DATE NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\ttimezone VARCHAR(100) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_content_plans_user_id ON content_plans (user_id)")
    op.execute(
        "CREATE TABLE content_series (\n\ttitle VARCHAR(300) NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_content_series_user_id ON content_series (user_id)")
    op.execute(
        "CREATE TABLE creator_profiles (\n\ttimezone VARCHAR(100) NOT NULL, \n\tdata JSONB NOT NULL, \n\tconsent_version VARCHAR(100), \n\tupdated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_creator_profiles_user_id ON creator_profiles (user_id)")
    op.execute(
        "CREATE TABLE engine_events (\n\tevent_key VARCHAR(160) NOT NULL, \n\tkind VARCHAR(60) NOT NULL, \n\tsubject_id VARCHAR(100), \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, event_key), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_engine_events_kind ON engine_events (kind)")
    op.execute("CREATE INDEX ix_engine_events_subject_id ON engine_events (subject_id)")
    op.execute("CREATE INDEX ix_engine_events_user_id ON engine_events (user_id)")
    op.execute(
        "CREATE TABLE engine_requests (\n\toperation VARCHAR(60) NOT NULL, \n\trequest_key VARCHAR(100) NOT NULL, \n\tfingerprint VARCHAR(64) NOT NULL, \n\tresult JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, operation, request_key), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_engine_requests_user_id ON engine_requests (user_id)")
    op.execute(
        "CREATE TABLE entitlements (\n\tplan_key VARCHAR(100) NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_entitlements_user_id ON entitlements (user_id)")
    op.execute(
        "CREATE TABLE issued_reports (\n\tkind VARCHAR(20) NOT NULL, \n\tperiod_start DATE NOT NULL, \n\tperiod_end DATE NOT NULL, \n\tfacts JSONB NOT NULL, \n\tfingerprint VARCHAR(64) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, kind, period_start, period_end), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_issued_reports_user_id ON issued_reports (user_id)")
    op.execute(
        "CREATE TABLE media_uploads (\n\tstorage_key VARCHAR(160) NOT NULL, \n\tmime_type VARCHAR(100) NOT NULL, \n\tsize_bytes INTEGER NOT NULL, \n\tfingerprint VARCHAR(64) NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_media_uploads_user_id ON media_uploads (user_id)")
    op.execute(
        "CREATE TABLE planner_allowances (\n\tmonth VARCHAR(7) NOT NULL, \n\tgenerations INTEGER NOT NULL, \n\treplacements INTEGER NOT NULL, \n\treserved_generations INTEGER NOT NULL, \n\treserved_replacements INTEGER NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, month), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_planner_allowances_user_id ON planner_allowances (user_id)")
    op.execute(
        "CREATE TABLE platform_capabilities (\n\tplatform VARCHAR(30) NOT NULL, \n\tname VARCHAR(50) NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, platform, name), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_platform_capabilities_user_id ON platform_capabilities (user_id)")
    op.execute(
        "CREATE TABLE source_evidence (\n\tplatform VARCHAR(30) NOT NULL, \n\tlane VARCHAR(30) NOT NULL, \n\texternal_id VARCHAR(160) NOT NULL, \n\tformat VARCHAR(30) NOT NULL, \n\tdata JSONB NOT NULL, \n\tobserved_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE, \n\teligible BOOLEAN NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, platform, lane, external_id), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_source_evidence_user_id ON source_evidence (user_id)")
    op.execute(
        "CREATE TABLE user_roles (\n\trole VARCHAR(30) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, role), \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_user_roles_user_id ON user_roles (user_id)")
    op.execute(
        "CREATE TABLE campaigns (\n\tlead_id VARCHAR(36) NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(lead_id) REFERENCES brand_leads (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_campaigns_user_id ON campaigns (user_id)")
    op.execute(
        "CREATE TABLE intelligence_briefs (\n\taccount_id VARCHAR(36) NOT NULL, \n\tdata JSONB NOT NULL, \n\tfingerprint VARCHAR(64) NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(account_id) REFERENCES instagram_accounts (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_intelligence_briefs_user_id ON intelligence_briefs (user_id)")
    op.execute(
        "CREATE TABLE invoices (\n\tlead_id VARCHAR(36), \n\tnumber INTEGER NOT NULL, \n\tcurrency VARCHAR(3) NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\ttotal_minor INTEGER NOT NULL, \n\tdue_date DATE NOT NULL, \n\tissued_at TIMESTAMP WITH TIME ZONE, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, number), \n\tFOREIGN KEY(lead_id) REFERENCES brand_leads (id) ON DELETE SET NULL, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_invoices_user_id ON invoices (user_id)")
    op.execute(
        "CREATE TABLE daily_sets (\n\taccount_id VARCHAR(36) NOT NULL, \n\tday DATE NOT NULL, \n\tbrief_id VARCHAR(36) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, account_id, day), \n\tFOREIGN KEY(account_id) REFERENCES instagram_accounts (id) ON DELETE CASCADE, \n\tFOREIGN KEY(brief_id) REFERENCES intelligence_briefs (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_daily_sets_user_id ON daily_sets (user_id)")
    op.execute(
        "CREATE TABLE draft_reviews (\n\tidea_id VARCHAR(36) NOT NULL, \n\tversion INTEGER NOT NULL, \n\ttranscript TEXT NOT NULL, \n\tdata JSONB NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tsaved BOOLEAN NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(idea_id) REFERENCES content_ideas (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_draft_reviews_user_id ON draft_reviews (user_id)")
    op.execute(
        "CREATE TABLE idea_states (\n\tidea_id VARCHAR(36) NOT NULL, \n\tcurrent_version INTEGER NOT NULL, \n\tregenerations INTEGER NOT NULL, \n\tstatus VARCHAR(40) NOT NULL, \n\tlocks JSONB NOT NULL, \n\tsource VARCHAR(30) NOT NULL, \n\tformat VARCHAR(30) NOT NULL, \n\tobjective VARCHAR(40) NOT NULL, \n\tscheduled_at TIMESTAMP WITH TIME ZONE, \n\tmetadata_json JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (idea_id), \n\tFOREIGN KEY(idea_id) REFERENCES content_ideas (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_idea_states_user_id ON idea_states (user_id)")
    op.execute(
        "CREATE TABLE idea_versions (\n\tidea_id VARCHAR(36) NOT NULL, \n\tnumber INTEGER NOT NULL, \n\tparent_number INTEGER, \n\tkind VARCHAR(40) NOT NULL, \n\tdata JSONB NOT NULL, \n\tlocks JSONB NOT NULL, \n\tinstruction TEXT NOT NULL, \n\tchanges JSONB NOT NULL, \n\tevidence_snapshot JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (idea_id, number), \n\tFOREIGN KEY(idea_id) REFERENCES content_ideas (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_idea_versions_user_id ON idea_versions (user_id)")
    op.execute(
        "CREATE TABLE payment_events (\n\tinvoice_id VARCHAR(36) NOT NULL, \n\tevent_key VARCHAR(160) NOT NULL, \n\tkind VARCHAR(30) NOT NULL, \n\tamount_minor INTEGER NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, event_key), \n\tFOREIGN KEY(invoice_id) REFERENCES invoices (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_payment_events_user_id ON payment_events (user_id)")
    op.execute(
        "CREATE TABLE plan_slots (\n\tplan_id VARCHAR(36) NOT NULL, \n\tpublish_date DATE NOT NULL, \n\tformat VARCHAR(30) NOT NULL, \n\tplatforms JSONB NOT NULL, \n\tis_trend BOOLEAN NOT NULL, \n\tgeneration_state VARCHAR(30) NOT NULL, \n\tproduction_status VARCHAR(40) NOT NULL, \n\tidea_id VARCHAR(36), \n\terror VARCHAR(100), \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(plan_id) REFERENCES content_plans (id) ON DELETE CASCADE, \n\tFOREIGN KEY(idea_id) REFERENCES content_ideas (id) ON DELETE SET NULL, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_plan_slots_plan_id ON plan_slots (plan_id)")
    op.execute("CREATE INDEX ix_plan_slots_user_id ON plan_slots (user_id)")
    op.execute(
        "CREATE TABLE publications (\n\tplatform_post_id VARCHAR(160) NOT NULL, \n\tidea_id VARCHAR(36), \n\tversion INTEGER, \n\torigin VARCHAR(50) NOT NULL, \n\tverified BOOLEAN NOT NULL, \n\tpublished_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tbaseline JSONB NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, platform_post_id), \n\tFOREIGN KEY(idea_id) REFERENCES content_ideas (id) ON DELETE SET NULL, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_publications_user_id ON publications (user_id)")
    op.execute(
        "CREATE TABLE publishing_jobs (\n\tidea_id VARCHAR(36) NOT NULL, \n\taccount_id VARCHAR(36), \n\tversion INTEGER NOT NULL, \n\tapproved_hash VARCHAR(64) NOT NULL, \n\tscheduled_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(idea_id) REFERENCES content_ideas (id) ON DELETE CASCADE, \n\tFOREIGN KEY(account_id) REFERENCES instagram_accounts (id) ON DELETE SET NULL, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_publishing_jobs_scheduled_at ON publishing_jobs (scheduled_at)")
    op.execute("CREATE INDEX ix_publishing_jobs_user_id ON publishing_jobs (user_id)")
    op.execute(
        "CREATE TABLE series_episodes (\n\tseries_id VARCHAR(36) NOT NULL, \n\tnumber INTEGER NOT NULL, \n\tidea_id VARCHAR(36), \n\tstatus VARCHAR(30) NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (series_id, number), \n\tFOREIGN KEY(series_id) REFERENCES content_series (id) ON DELETE CASCADE, \n\tFOREIGN KEY(idea_id) REFERENCES content_ideas (id) ON DELETE SET NULL, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_series_episodes_user_id ON series_episodes (user_id)")
    op.execute(
        "CREATE TABLE allowance_transactions (\n\ttransaction_key VARCHAR(160) NOT NULL, \n\tmonth VARCHAR(7) NOT NULL, \n\tkind VARCHAR(30) NOT NULL, \n\tstatus VARCHAR(30) NOT NULL, \n\tslot_id VARCHAR(36) NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (user_id, transaction_key), \n\tFOREIGN KEY(slot_id) REFERENCES plan_slots (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_allowance_transactions_user_id ON allowance_transactions (user_id)")
    op.execute(
        "CREATE TABLE post_outcomes (\n\tpublication_id VARCHAR(36) NOT NULL, \n\tcheckpoint VARCHAR(20) NOT NULL, \n\tobserved_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tdata JSONB NOT NULL, \n\tuser_id VARCHAR(36) NOT NULL, \n\tid VARCHAR(36) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (publication_id, checkpoint), \n\tFOREIGN KEY(publication_id) REFERENCES publications (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE\n)"
    )
    op.execute("CREATE INDEX ix_post_outcomes_user_id ON post_outcomes (user_id)")


def downgrade():
    op.drop_table("post_outcomes")
    op.drop_table("allowance_transactions")
    op.drop_table("series_episodes")
    op.drop_table("publishing_jobs")
    op.drop_table("publications")
    op.drop_table("plan_slots")
    op.drop_table("payment_events")
    op.drop_table("idea_versions")
    op.drop_table("idea_states")
    op.drop_table("draft_reviews")
    op.drop_table("daily_sets")
    op.drop_table("invoices")
    op.drop_table("intelligence_briefs")
    op.drop_table("campaigns")
    op.drop_table("user_roles")
    op.drop_table("source_evidence")
    op.drop_table("platform_capabilities")
    op.drop_table("planner_allowances")
    op.drop_table("media_uploads")
    op.drop_table("issued_reports")
    op.drop_table("entitlements")
    op.drop_table("engine_requests")
    op.drop_table("engine_events")
    op.drop_table("creator_profiles")
    op.drop_table("content_series")
    op.drop_table("content_plans")
    op.drop_table("comment_records")
    op.drop_table("brand_leads")
    op.drop_table("audience_requests")
    op.drop_table("occasions")
    op.drop_table("feature_definitions")
    op.drop_table("admin_configurations")
