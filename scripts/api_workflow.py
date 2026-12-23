"""Deterministic delivery metadata; no requests are sent by these helpers."""

from uuid import NAMESPACE_URL, uuid5

FOLDERS = [
    "01 — Authentication and User Management",
    "02 — Creator Onboarding",
    "03 — Social Account Integration",
    "04 — Content Acquisition",
    "05 — Content Analysis",
    "06 — Creator Intelligence",
    "07 — Influencer and Trend Intelligence",
    "08 — Recommendation Engine",
    "09 — Idea Development and Iteration",
    "10 — Content Planning",
    "11 — Publishing and Performance",
    "12 — Learning and Reporting",
    "13 — Brand and Commercial Workflows",
    "14 — Administration",
]


def request_id(method, path):
    return str(uuid5(NAMESPACE_URL, f"pivot-api:{method.upper()}:{path}"))


def workflow(path, method):
    p = path.removeprefix("/api/v1/")
    if p.startswith("admin/") or path in {"/health", "/ready"}:
        return FOLDERS[13]
    if p.startswith("performance/"):
        return FOLDERS[10] if "/publications/" in p else FOLDERS[5]
    if p.startswith("auth/") or p == "me":
        return FOLDERS[0]
    if p.startswith("privacy/"):
        return FOLDERS[0]
    if p.startswith(("operations/", "engine/platform-policy")):
        return FOLDERS[13]
    if p.startswith("learning/"):
        return FOLDERS[11]
    if p.startswith("jobs"):
        return FOLDERS[4]
    if p.startswith(("questionnaire", "onboarding", "creator/profile", "creator/constraints")):
        return FOLDERS[1]
    if p.startswith("instagram/") or p == "platforms":
        return FOLDERS[2]
    if p.startswith("sources/") or p == "metrics/sync":
        return FOLDERS[3]
    if (
        p.startswith(("analysis/", "deep-dive", "uploads", "visual-reviews", "pre-post/"))
        or "/pre-post" in p
        or "/media-assets" in p
        or "/visual-review" in p
    ):
        return FOLDERS[4]
    if p.startswith("audience/"):
        return FOLDERS[5]
    if p.startswith(("influencers", "trends", "reignite")):
        return FOLDERS[6]
    if p.startswith(("creator/", "metrics/definitions", "dashboard")):
        return FOLDERS[5]
    if p.startswith(
        (
            "daily3",
            "recommendations",
            "stories/",
            "story-boosts/",
            "distribution-support/",
            "content-discovery/",
            "audits",
        )
    ) or p.endswith(("/story-boosts", "/story-support", "/distribution-support", "/discovery")):
        return FOLDERS[7]
    if p.startswith(
        ("plans", "planner", "calendar", "strategy/", "content-bank", "series", "occasions")
    ) or p.endswith(("/schedule", "/export")):
        return FOLDERS[9]
    if p.startswith(("publications", "publishing/")):
        return FOLDERS[10]
    if p.startswith(("memory", "reports")) or p.endswith("/feedback"):
        return FOLDERS[11]
    if p.startswith("commercial/"):
        return FOLDERS[12]
    return FOLDERS[8]


# Within each workflow, initiation precedes retrieval, then editing and lifecycle actions.
STEPS = [
    "auth/register",
    "auth/login",
    "auth/refresh",
    "privacy/consent",
    "privacy/consent/history",
    "auth/connect",
    "auth/session/",
    "me",
    "creator/profile",
    "questionnaire/schema",
    "questionnaire",
    "creator/constraints",
    "creator/day-preference",
    "creator/day-preference/feedback",
    "onboarding",
    "instagram/connect",
    "instagram/callback",
    "instagram/account",
    "platforms",
    "instagram/sync-preferences",
    "instagram/sync",
    "instagram/posts",
    "instagram/baselines",
    "publishing/capabilities",
    "sources/discover",
    "metrics/sync",
    "analysis/profile",
    "analysis/reels",
    "analysis/speech-capability",
    "analysis/admission",
    "analysis/content",
    "analysis/contrasting",
    "uploads",
    "visual-reviews",
    "creator/niche-mix/refresh",
    "creator/niche-mix",
    "creator/niche-mix/corrections",
    "creator/identity/refresh",
    "creator/identity",
    "creator/protected-subjects",
    "creator/identity-policy",
    "creator/niche-fingerprint",
    "creator/leader-relevance",
    "creator/dna",
    "influencers",
    "influencers/selection",
    "trends/refresh",
    "trends",
    "daily3/generate",
    "daily3",
    "stories/daily/generate",
    "stories/daily",
    "creation",
    "ideas/refine-original",
    "strategy/weekly/generate",
    "strategy/weekly",
    "strategy/daily",
    "planner/allowance",
    "plans",
    "calendar",
    "publications/match-intents",
    "publications",
    "jobs",
    "learning/displays",
    "learning/events",
    "operations/usage",
    "admin/foundations/consent-policy",
    "admin/foundations/platform-policies",
    "admin/foundations/adapters",
    "admin/foundations/benchmarks",
    "admin/foundations/routes",
    "admin/foundations/cost-allocations",
    "admin/foundations/usage",
    "admin/analysis/speech-policy",
    "admin/analysis/gold-sets",
    "admin/analysis/evaluations",
    "admin/identity/risk-policy",
]


def step_order(method, path):
    p = path.removeprefix("/api/v1/")
    matches = [
        (len(prefix.rstrip("/")), i)
        for i, prefix in enumerate(STEPS)
        if p == prefix.rstrip("/") or p.startswith(prefix.rstrip("/") + "/")
    ]
    rank = max(matches)[1] if matches else len(STEPS)
    # Stable sequence, not an assertion that branches should all be run together.
    return (
        rank,
        path.count("{"),
        path,
        {"post": 0, "put": 1, "get": 2, "patch": 3, "delete": 4}[method],
    )


def dependencies(path, method):
    folder = workflow(path, method)
    text = "Send manually; review placeholders. "
    if folder != FOLDERS[0]:
        text += "Complete authentication first. "
    if folder in FOLDERS[3:11]:
        text += "Complete creator onboarding and connect the intended Instagram account. "
    if "{idea_id}" in path:
        text += (
            "Select an owned saved idea and its exact version; fetch version history before edits. "
        )
    if path.endswith("/subject-derivative"):
        text += "Explicitly confirm typed new subjects against the current version; authorization does not edit content. Then run scoped iteration and inspect the immutable derivative version. "
    if "/creator/identity" in path or "/creator/niche-" in path:
        text += "After ingestion/analysis, queue identity refresh and inspect its completed job before reading DNA/fingerprint. Correct only observed source IDs; use current optimistic versions/fingerprint. Inferred constraints never become permanent without confirmation. "
    if "/creator/day-preference" in path:
        text += "Preferences apply only to the creator-local day. Effort feedback is explicitly creator-reported and requires an owned idea. "
    if "{post_id}" in path:
        text += (
            "Use an ingested post ID from GET instagram/posts for the current provider identity. "
        )
    if "/publications/" in path and ("/match" in path or "/attribution" in path):
        text += "Use a verified current-account publication. Matching proposes ambiguous candidates without attribution; confirm only an intended exact saved version. "
    if "/instagram/sync" in path:
        text += "OAuth queues initial acquisition automatically. Manual sync returns a durable job; inspect sync state and posts after completion. Automatic discovery can be paused independently. "
    if "{job_id}" in path or "{audit_id}" in path:
        text += "Use the job ID returned by initiation; poll its status before reading results. "
    if folder == FOLDERS[13]:
        text += "Administrator role or configured X-Admin-Key is required for admin routes. "
    if "/callback" in path or "/deauthorize" in path or "/data-deletion" in path:
        text += "Provider callback branch: use legitimate OAuth state or signed provider payload, never a fabricated signature. "
    if "/foundations/" in path:
        text += "Stage 0 branch: publish approved policies, record measured benchmark evidence, then configure routes. Replace all example thresholds and references; no calibration is implied. "
    if "/privacy/" in path:
        text += "Read the current consent policy before granting or withdrawing a purpose. Collective learning is separate and optional. "
    if "/learning/displays" in path:
        text += "Send only after actual card display, using daily_set_id returned by GET daily3; generation is not display. "
    return text


def environment(name, base_url, variables):
    values = {
        **variables,
        "base_url": base_url,
        "access_token": "",
        "refresh_token": "",
        "admin_key": "",
        "email": "creator@example.test",
        "password": "REPLACE_WITH_YOUR_TEST_PASSWORD",
    }
    return {
        "name": f"Pivot — {name}",
        "_postman_variable_scope": "environment",
        "values": [
            {
                "key": key,
                "value": value,
                "enabled": True,
                "type": "secret"
                if key in {"access_token", "refresh_token", "admin_key", "password"}
                else "default",
            }
            for key, value in values.items()
        ],
    }
