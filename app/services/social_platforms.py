"""Social-platform abstraction: architecture set for all social apps.

Instagram is the platform with full ingestion wired into account-connect
(official Graph API for the creator's own account + Apify for public
leader/trend evidence when enabled). The other platforms have
code-complete, env/scope-gated official adapters in
``app.services.completion_platforms`` (fetch + normalized model +
completeness matrix), but account-connect/DNA ingestion through *this*
registry path is still Instagram-only, so ``implemented`` stays False for
them here and ``require_platform_ingestion`` keeps its honest 503.
Snapchat additionally needs product confirmation: it has no general
creator API. Nothing here fabricates platform data.
"""

from app.core.config import get_settings
from app.core.errors import AppError

PLATFORMS = {
    "instagram": {
        "name": "Instagram",
        "ingestion": "implemented",
        "source_paths": ["official_graph", "apify_public", "manual_upload"],
        "capabilities": {
            "own_content": True,
            "leader_evidence": True,
            "trend_evidence": True,
            "publishing": "flag_gated",
            "comments": "flag_gated",
            "metrics": True,
        },
    },
    "tiktok": {"name": "TikTok", "ingestion": "adapter_code_complete_env_gated"},
    "youtube": {"name": "YouTube / Shorts", "ingestion": "adapter_code_complete_env_gated"},
    "facebook": {"name": "Facebook", "ingestion": "adapter_code_complete_env_gated"},
    "x": {"name": "X (Twitter)", "ingestion": "adapter_code_complete_env_gated"},
    "linkedin": {"name": "LinkedIn", "ingestion": "adapter_code_complete_env_gated"},
    "pinterest": {"name": "Pinterest", "ingestion": "adapter_code_complete_env_gated"},
    "threads": {"name": "Threads", "ingestion": "adapter_code_complete_env_gated"},
    "snapchat": {
        "name": "Snapchat",
        "ingestion": "adapter_code_complete_env_gated_unverified",
    },
}


def _completion_row(code: str) -> dict:
    """Merge truthful adapter status from completion_platforms (lazy import
    to keep this registry importable on its own)."""
    try:
        from app.services.completion_platforms import platform_status

        status = platform_status(code)
    except Exception:
        return {}
    return {
        "adapter_status": status["status"],
        "configured": status["configured"],
        "official_configured": status["official_configured"],
        "apify_route_configured": status["apify_route"]["configured"],
        "metrics_mode": status["insights"]["mode"],
        "insights_allowed": status["insights"]["allowed"],
        "product_confirmation_required": status["product_confirmation_required"],
        "verification": status["verification"],
        "fetch_path": "/api/v1/platforms-completion/{platform}/fetch",
        "completeness_matrix_path": "/api/v1/platforms-completion/completeness-matrix",
    }


def platform_registry() -> list[dict]:
    s = get_settings()
    rows = []
    for code, info in PLATFORMS.items():
        row = {
            "platform": code,
            "name": info["name"],
            "ingestion": info["ingestion"],
            "implemented": info["ingestion"] == "implemented",
            "source_paths": info.get(
                "source_paths", ["official_api_env_gated", "apify_actor_if_configured"]
            ),
            "capabilities": info.get(
                "capabilities",
                {
                    "own_content": "env_gated_adapter",
                    "leader_evidence": False,
                    "trend_evidence": False,
                    "publishing": False,
                    "comments": False,
                    "metrics": "see_metrics_mode",
                },
            ),
            "normalized_model": "platform_accounts + platform_content (lane/source_path/coverage)",
            **_completion_row(code),
        }
        if code == "instagram":
            row["apify_enabled"] = s.apify_effective
            row["fallback_when_apify_off"] = (
                "official Graph API (own account) + metadata-only/manual upload; "
                "leader/trend lanes label coverage honestly, no direct scraping"
            )
        if code == "youtube":
            row["google_youtube_configured"] = bool(
                s.google_youtube_api_key.get_secret_value() or s.google_api_key.get_secret_value()
            )
            row["note"] = (
                "YouTube Data API v3 adapter in completion_platforms when key set; "
                "account-connect ingestion here remains Instagram-only"
            )
        if code == "snapchat":
            row["note"] = (
                "No general Snapchat creator API: adapter paths are "
                "env-configured and unverified until the client confirms the "
                "granted Snap product/access; optional Apify actor route only "
                "if APIFY_SNAPCHAT_ACTOR_ID is configured. No direct scraping."
            )
        rows.append(row)
    return rows


def require_platform_ingestion(platform: str) -> dict:
    info = PLATFORMS.get(platform)
    if info is None:
        raise AppError("PLATFORM_UNKNOWN", f"Unknown platform: {platform}", 422)
    if info["ingestion"] != "implemented":
        raise AppError(
            "PLATFORM_NOT_CONFIGURED",
            f"{info['name']} account-connect ingestion is not wired here yet "
            "(Instagram-only path); its env/scope-gated fetch adapter lives at "
            "/api/v1/platforms-completion/{platform}/fetch and no data has "
            "been fabricated",
            503,
            platform=platform,
            ingestion=info["ingestion"],
        )
    return info
