"""Canonical feature + quota catalogue assignable to dynamic plans.

Admin picks from this list when building a plan; entitlement checks validate
against these codes. Keep in sync with require_feature call sites.
"""

FEATURES = [
    {"code": "creator", "name": "Creator audit & analysis", "category": "core",
     "description": "Profile/reels analysis, audit, deep dive"},
    {"code": "daily3", "name": "Daily 3", "category": "core",
     "description": "Three-lane daily recommendations (own/leader/trend)"},
    {"code": "planner", "name": "30-day planner", "category": "planning",
     "description": "Content plans, slots, weekly strategy"},
    {"code": "pre_post", "name": "Pre-post checks", "category": "planning",
     "description": "Draft critique, reel checks, improve idea"},
    {"code": "brand_outreach", "name": "Brand outreach", "category": "brands",
     "description": "Brand leads, missions, pitches, invoices"},
    {"code": "brand_discovery", "name": "Brand discovery (Google)", "category": "brands",
     "description": "Google-powered brand/programme discovery and fit scoring"},
    {"code": "influencer_discovery", "name": "Influencer discovery", "category": "discovery",
     "description": "Leader/influencer suggestions beyond curated corpus"},
    {"code": "content_intelligence", "name": "Content Intelligence", "category": "core",
     "description": "Overview, scanned posts, patterns, activity"},
    {"code": "creator_dna", "name": "Creator DNA snapshots", "category": "core",
     "description": "Versioned, correctable Creator DNA"},
    {"code": "publishing", "name": "Publishing", "category": "publishing",
     "description": "Schedule/publish where platform capability is proven"},
    {"code": "audience", "name": "Audience insights", "category": "core",
     "description": "Comments/audience requests and insights"},
    {"code": "multi_platform", "name": "Multi-platform accounts", "category": "platforms",
     "description": "Connect additional social platforms as adapters activate"},
    {"code": "reports", "name": "Reports & exports", "category": "core",
     "description": "Issued reports and PDF exports"},
    {"code": "priority_jobs", "name": "Priority jobs", "category": "ops",
     "description": "Higher job concurrency allowance"},
    {"code": "tracked_accounts", "name": "Premium tracked accounts", "category": "discovery",
     "description": "Premium tracked-accounts lane with swap limits (F046)"},
    {"code": "human_review", "name": "Human review marketplace", "category": "core",
     "description": "Optional human review requests (F036)"},
]

FEATURE_CODES = {f["code"] for f in FEATURES}

QUOTA_METRICS = [
    {"code": "daily3_per_day", "name": "Daily 3 generations per day", "period": "day"},
    {"code": "audits_per_day", "name": "Audits per day", "period": "day"},
    {"code": "jobs_per_day", "name": "Engine jobs per day", "period": "day"},
    {"code": "regenerations_per_day", "name": "Regenerations per day", "period": "day"},
    {"code": "brand_pitches_per_month", "name": "Brand pitches per month", "period": "month"},
    {"code": "leader_analyses_per_month", "name": "Leader analyses per month", "period": "month"},
    {"code": "uploads_per_month", "name": "Uploads per month", "period": "month"},
    {"code": "tracked_accounts_max", "name": "Tracked accounts (max)", "period": "month"},
    {"code": "tracked_accounts_swaps_per_month", "name": "Tracked swaps per month",
     "period": "month"},
    {"code": "tracked_refresh_cadence_hours", "name": "Tracked refresh cadence (hours)",
     "period": "month"},
]
QUOTA_CODES = {q["code"] for q in QUOTA_METRICS}

DEFAULT_PLANS = [
    {
        "key": "free", "name": "Free", "monthly_price_minor": 0, "yearly_price_minor": 0,
        "currency": "GBP", "trial_days": 0,
        "features": ["creator", "daily3", "content_intelligence"],
        "quotas": {"daily3_per_day": 1, "audits_per_day": 1, "jobs_per_day": 20},
    },
    {
        "key": "creator", "name": "Creator", "monthly_price_minor": 2900,
        "yearly_price_minor": 29000, "currency": "GBP", "trial_days": 7,
        "features": ["creator", "daily3", "planner", "pre_post", "content_intelligence",
                     "creator_dna", "audience", "reports", "influencer_discovery"],
        "quotas": {"daily3_per_day": 3, "audits_per_day": 3, "jobs_per_day": 200,
                   "regenerations_per_day": 50, "leader_analyses_per_month": 30},
    },
    {
        "key": "brand_outreach", "name": "Creator + Brands", "monthly_price_minor": 3900,
        "yearly_price_minor": 39000, "currency": "GBP", "trial_days": 7,
        "features": ["creator", "daily3", "planner", "pre_post", "content_intelligence",
                     "creator_dna", "audience", "reports", "influencer_discovery",
                     "brand_outreach", "brand_discovery", "publishing", "multi_platform"],
        "quotas": {"daily3_per_day": 5, "audits_per_day": 5, "jobs_per_day": 400,
                   "regenerations_per_day": 100, "brand_pitches_per_month": 60,
                   "leader_analyses_per_month": 60},
    },
]


def api_catalogue(app) -> list[dict]:
    """Live API catalogue from the running app's OpenAPI (always up to date)."""
    rows = []
    for path, operations in (app.openapi().get("paths") or {}).items():
        for method, operation in operations.items():
            if method.lower() in {"head", "options", "parameters"}:
                continue
            rows.append(
                {
                    "path": path,
                    "methods": [method.upper()],
                    "name": operation.get("operationId", ""),
                    "tags": operation.get("tags", []),
                    "summary": operation.get("summary", ""),
                }
            )
    return sorted(rows, key=lambda r: (r["path"], r["methods"]))
