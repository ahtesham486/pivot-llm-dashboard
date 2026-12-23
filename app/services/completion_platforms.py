"""Slice H completion: multi-platform ingestion, per-platform DNA/evidence/
Daily 3 scoping, voice steering/interaction and generated social graphics.

Features: F048 (six-plus platform integrations), F049 (per-platform Creator
DNA / evidence / Daily 3), F004 (voice steering completion), F047 (platform
add-on capability gating, registry side only -- the purchasable SKU/checkout
is Slice G), F142 (voice interaction + optional generated social graphics).

Honesty rules, same as the rest of the codebase:
* Every external dependency is env-gated. Unconfigured -> an explicit
  ``unavailable`` envelope (HTTP 503 at the API layer); nothing is fabricated.
* Metrics the provider did not return stay ``None``; they are never estimated.
* The Apify route never scrapes directly here: execution is delegated to the
  existing ``ApifyService`` (cache, checkpoints, cost caps) through an
  injected runner, and only when ``APIFY_ENABLED`` + ``APIFY_TOKEN`` + a
  per-platform actor id are all set.
* Generated graphics are deterministic SVG templates built only from recorded
  brand/DNA data supplied by the caller, labelled as generated. No imagery,
  no invented numbers.

New env vars are read via ``os.environ`` (this slice does not edit
``app/core/config.py``); the parent should mirror them into ``.env.example``.
Existing settings fields (GOOGLE_*, APIFY_*, TRANSCRIPTION_*) are honoured as
fallbacks when the process env does not carry them.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
import textwrap
from collections import Counter
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx
from sqlalchemy import select

from app.core.errors import AppError
from app.models.completion import CompletionRecord
from app.models.entities import now as _now
from app.models.platform import PlatformAccount, PlatformContent

# --------------------------------------------------------------------------
# Env access (os.environ first, existing Settings fields as fallback)
# --------------------------------------------------------------------------

_SETTINGS_FALLBACK = {
    "GOOGLE_YOUTUBE_API_KEY": "google_youtube_api_key",
    "GOOGLE_API_KEY": "google_api_key",
    "APIFY_TOKEN": "apify_token",
    "TRANSCRIPTION_API_URL": "transcription_api_url",
    "TRANSCRIPTION_API_KEY": "transcription_api_key",
    "TRANSCRIPTION_MODEL": "transcription_model",
    "OPENAI_API_KEY": "openai_api_key",
    "OPENAI_BASE_URL": "openai_base_url",
}


def _env(name: str, env: dict | None = None) -> str:
    source = os.environ if env is None else env
    value = str(source.get(name, "") or "").strip()
    if value:
        return value
    if env is not None:
        return ""  # explicit env mapping in tests: no settings leakage
    field = _SETTINGS_FALLBACK.get(name)
    if field:
        try:
            from app.core.config import get_settings

            raw = getattr(get_settings(), field, "")
            return str(raw.get_secret_value() if hasattr(raw, "get_secret_value") else raw).strip()
        except Exception:
            return ""
    return ""


def _env_first(names: tuple[str, ...], env: dict | None = None) -> tuple[str, str]:
    """Return (value, env_var_name_that_supplied_it)."""
    for name in names:
        value = _env(name, env)
        if value:
            return value, name
    return "", names[0] if names else ""


def _env_bool(name: str, default: bool, env: dict | None = None) -> bool:
    raw = _env(name, env).lower()
    if not raw:
        if env is None and name == "APIFY_ENABLED":
            try:
                from app.core.config import get_settings

                return bool(get_settings().apify_enabled)
            except Exception:
                return default
        return default
    return raw in {"1", "true", "yes", "on"}


def _timeout(env: dict | None = None) -> float:
    try:
        return max(1.0, min(float(_env("PLATFORM_HTTP_TIMEOUT_SECONDS", env) or 20), 60.0))
    except ValueError:
        return 20.0


# --------------------------------------------------------------------------
# Platform registry (F048) + add-on gating support (F047, registry side)
# --------------------------------------------------------------------------

ADDON_FEATURE_CODE = "multi_platform"  # existing feature_catalogue code
MAX_LIMIT = 50
MAX_PAGES = 3

# token_envs: first set wins. capabilities describe what this adapter can do
# once configured; ``metrics`` means provider-reported metrics are normalized
# when the provider returns them (still nullable per item).
PLATFORMS: dict[str, dict[str, Any]] = {
    "instagram": {
        "name": "Instagram",
        "adapter": "existing",
        "token_envs": (),
        "auth": "existing_official_graph_plus_apify",
        "formats": ["reel", "post", "carousel", "story"],
        "capabilities": {
            "own_content": True,
            "leader_evidence": True,
            "trend_evidence": True,
            "metrics": True,
            "comments": "flag_gated",
            "publishing": "flag_gated",
        },
        "addon_required": False,
        "note": "Implemented by existing ingestion (official Graph + gated Apify); "
        "this slice only adds its Apify actor-route config + scoping.",
    },
    "youtube": {
        "name": "YouTube / Shorts",
        "adapter": "official_api",
        "token_envs": ("GOOGLE_YOUTUBE_API_KEY", "GOOGLE_API_KEY"),
        "auth": "api_key",
        "formats": ["video", "short"],
        "capabilities": {
            "own_content": True,
            "leader_evidence": True,
            "trend_evidence": True,
            "metrics": True,
            "comments": False,
            "publishing": False,
        },
        "addon_required": True,
        "note": "YouTube Data API v3: channels -> uploads playlist -> videos "
        "statistics. Public channel data only with an API key; private "
        "analytics need OAuth (not in this slice).",
    },
    "tiktok": {
        "name": "TikTok",
        "adapter": "official_api",
        "token_envs": ("TIKTOK_API_BEARER_TOKEN", "TIKTOK_ACCESS_TOKEN"),
        "auth": "bearer",
        "formats": ["video"],
        "capabilities": {
            "own_content": True,
            "leader_evidence": False,
            "trend_evidence": False,
            "metrics": True,
            "comments": False,
            "publishing": False,
        },
        "addon_required": True,
        "note": "TikTok Display API (user/info + video/list) for the token "
        "owner's own account; arbitrary-account research needs the "
        "separately approved Research API.",
    },
    "x": {
        "name": "X (Twitter)",
        "adapter": "official_api",
        "token_envs": ("X_API_BEARER_TOKEN", "TWITTER_API_BEARER_TOKEN"),
        "auth": "bearer",
        "formats": ["post"],
        "capabilities": {
            "own_content": True,
            "leader_evidence": True,
            "trend_evidence": False,
            "metrics": True,
            "comments": False,
            "publishing": False,
        },
        "addon_required": True,
        "note": "X API v2 users + users/:id/tweets with public_metrics. "
        "Read access depends on the app's X API tier.",
    },
    "facebook": {
        "name": "Facebook",
        "adapter": "official_api",
        "token_envs": ("FACEBOOK_GRAPH_ACCESS_TOKEN", "META_GRAPH_ACCESS_TOKEN"),
        "auth": "bearer",
        "formats": ["post", "video", "photo"],
        "capabilities": {
            "own_content": True,
            "leader_evidence": False,
            "trend_evidence": False,
            "metrics": True,
            "comments": False,
            "publishing": False,
        },
        "addon_required": True,
        "note": "Meta Graph API page posts; token must hold pages_read_engagement "
        "for the page. Reaction/comment totals only when Graph returns them.",
    },
    "threads": {
        "name": "Threads",
        "adapter": "official_api",
        "token_envs": ("THREADS_ACCESS_TOKEN", "META_GRAPH_ACCESS_TOKEN"),
        "auth": "bearer",
        "formats": ["text", "image", "video", "carousel"],
        "capabilities": {
            "own_content": True,
            "leader_evidence": False,
            "trend_evidence": False,
            "metrics": "scope_gated_insights",
            "comments": False,
            "publishing": False,
        },
        "addon_required": True,
        "note": "Threads API (graph.threads.net) own profile + threads, plus "
        "per-media insights (/{media-id}/insights) and user insights when "
        "the threads_manage_insights scope is declared granted "
        "(THREADS_GRANTED_SCOPES / THREADS_INSIGHTS_ENABLED); otherwise "
        "metrics stay null with an explicit reason.",
    },
    "linkedin": {
        "name": "LinkedIn",
        "adapter": "official_api",
        "token_envs": ("LINKEDIN_API_ACCESS_TOKEN",),
        "auth": "bearer",
        "formats": ["post"],
        "capabilities": {
            "own_content": True,
            "leader_evidence": False,
            "trend_evidence": False,
            "metrics": "scope_gated_insights",
            "comments": False,
            "publishing": False,
        },
        "addon_required": True,
        "note": "LinkedIn userinfo + /rest/posts by author. Reading own posts "
        "needs the restricted r_member_social permission; like/comment "
        "totals come from /v2/socialActions/{urn} summaries when that "
        "permission is declared granted (LINKEDIN_GRANTED_SCOPES / "
        "LINKEDIN_INSIGHTS_ENABLED), otherwise metrics stay null with an "
        "explicit reason. Impressions/shares for member posts are not "
        "exposed by that endpoint and stay null.",
    },
    "pinterest": {
        "name": "Pinterest",
        "adapter": "official_api",
        "token_envs": ("PINTEREST_API_ACCESS_TOKEN",),
        "auth": "bearer",
        "formats": ["pin", "image", "video"],
        "capabilities": {
            "own_content": True,
            "leader_evidence": False,
            "trend_evidence": False,
            "metrics": "scope_gated_insights",
            "comments": False,
            "publishing": False,
        },
        "addon_required": True,
        "note": "Pinterest API v5 user_account + pins, plus per-pin analytics "
        "(/v5/pins/{pin_id}/analytics) and user_account analytics when "
        "analytics access is declared granted (PINTEREST_GRANTED_SCOPES / "
        "PINTEREST_INSIGHTS_ENABLED); otherwise metrics stay null with an "
        "explicit reason unless the pin payload itself carries them.",
    },
    "snapchat": {
        "name": "Snapchat",
        "adapter": "official_api_configurable_path",
        "token_envs": ("SNAPCHAT_API_ACCESS_TOKEN",),
        "auth": "bearer",
        "formats": ["story", "spotlight"],
        "capabilities": {
            "own_content": "env_configured_path_unverified",
            "leader_evidence": False,
            "trend_evidence": False,
            "metrics": "env_configured_path_unverified",
            "insights": "env_configured_path_unverified",
            "comments": False,
            "publishing": False,
        },
        "addon_required": True,
        "note": "Snapchat has no general creator-content API; access is via "
        "Business/Public-Profile APIs tied to an organization. Base URL "
        "and account/content paths are env-configurable "
        "(SNAPCHAT_API_BASE_URL, SNAPCHAT_ACCOUNT_PATH, "
        "SNAPCHAT_CONTENT_PATH) and must be confirmed against the "
        "granted Snapchat product before live use. PRODUCT CONFIRMATION "
        "REQUIRED: there is no general Snapchat creator API, so profile/"
        "content/insights paths (SNAPCHAT_ACCOUNT_PATH, "
        "SNAPCHAT_CONTENT_PATH, SNAPCHAT_INSIGHTS_PATH + "
        "SNAPCHAT_INSIGHTS_ENABLED) are code-complete but unverified "
        "until the client confirms which Snap product/access was granted "
        "(Business/Public Profile, Marketing API, or none) and supplies "
        "a token for it; the optional Apify actor route "
        "(APIFY_SNAPCHAT_ACTOR_ID) is the only other sanctioned path. "
        "No direct scraping.",
    },
}

LANES = ("own", "leader", "trend")

# Official insights endpoints per platform (F048 v4). ``required_scopes`` are
# the provider permissions the insights call needs; the operator declares
# granted scopes via {PLATFORM}_GRANTED_SCOPES (comma/space separated) or
# flips {PLATFORM}_INSIGHTS_ENABLED=true once the provider approved them.
# Without that declaration we do not call insights at all: metrics stay null
# with ``metrics_unavailable_reason`` set, never estimated.
INSIGHTS: dict[str, dict[str, Any]] = {
    "instagram": {
        "mode": "existing_pipeline",
        "endpoint": "existing official Graph pipeline",
        "required_scopes": [],
    },
    "youtube": {
        "mode": "in_payload",
        "endpoint": "videos.list statistics",
        "required_scopes": [],
    },
    "tiktok": {
        "mode": "in_payload",
        "endpoint": "video/list statistics fields",
        "required_scopes": ["video.list"],
    },
    "x": {
        "mode": "in_payload",
        "endpoint": "tweets public_metrics",
        "required_scopes": [],
    },
    "facebook": {
        "mode": "in_payload",
        "endpoint": "page posts reactions/comments summary",
        "required_scopes": ["pages_read_engagement"],
    },
    "threads": {
        "mode": "scope_gated_endpoint",
        "endpoint": "GET graph.threads.net/v1.0/{media-id}/insights "
        "+ /{user-id}/threads_insights",
        "required_scopes": ["threads_manage_insights"],
    },
    "linkedin": {
        "mode": "scope_gated_endpoint",
        "endpoint": "GET api.linkedin.com/v2/socialActions/{post-urn} "
        "(likesSummary/commentsSummary)",
        "required_scopes": ["r_member_social"],
    },
    "pinterest": {
        "mode": "scope_gated_endpoint",
        "endpoint": "GET api.pinterest.com/v5/pins/{pin_id}/analytics "
        "+ /v5/user_account/analytics",
        "required_scopes": ["pins:read", "user_accounts:read"],
    },
    "snapchat": {
        "mode": "env_configured_path_unverified",
        "endpoint": "SNAPCHAT_INSIGHTS_PATH on SNAPCHAT_API_BASE_URL "
        "(product confirmation required; no general creator API)",
        "required_scopes": [],
    },
}


def _granted_scopes(platform: str, env: dict | None = None) -> set[str]:
    raw = _env(f"{platform.upper()}_GRANTED_SCOPES", env)
    return {part.strip() for part in re.split(r"[,\s]+", raw) if part.strip()}


def insights_gate(platform: str, env: dict | None = None) -> dict:
    """Whether official insights may be called for this platform.

    Truthful by construction: scope-gated platforms need an explicit
    operator declaration that the provider granted the scope; Snapchat
    needs SNAPCHAT_INSIGHTS_ENABLED because its path is unverified.
    """
    platform = (platform or "").lower()
    cfg = INSIGHTS.get(platform, {"mode": "none", "endpoint": None, "required_scopes": []})
    mode = cfg["mode"]
    granted = _granted_scopes(platform, env)
    enabled_flag = _env_bool(f"{platform.upper()}_INSIGHTS_ENABLED", False, env)
    if mode in {"existing_pipeline", "in_payload"}:
        allowed, reason = True, None
    elif mode == "scope_gated_endpoint":
        missing = [sc for sc in cfg["required_scopes"] if sc not in granted]
        # Pinterest analytics rides on the same read scopes as the pins
        # list; the explicit flag is the operator's analytics approval.
        allowed = enabled_flag or not missing
        reason = None if allowed else (
            "insights_scope_not_declared_granted: set "
            f"{platform.upper()}_GRANTED_SCOPES to include "
            f"{', '.join(cfg['required_scopes'])} (provider-approved) or "
            f"{platform.upper()}_INSIGHTS_ENABLED=true"
        )
    elif mode == "env_configured_path_unverified":
        allowed = enabled_flag
        reason = None if allowed else (
            "snapchat_insights_unverified: no general Snapchat creator API; "
            "confirm the granted Snap product, set SNAPCHAT_INSIGHTS_PATH "
            "to its real insights path and SNAPCHAT_INSIGHTS_ENABLED=true"
        )
    else:
        allowed, reason = False, "no_official_insights_endpoint"
    return {
        "platform": platform,
        "mode": mode,
        "endpoint": cfg.get("endpoint"),
        "required_scopes": list(cfg.get("required_scopes") or []),
        "granted_scopes_declared": sorted(granted),
        "insights_enabled_flag": enabled_flag,
        "allowed": allowed,
        "null_reason": reason,
    }


def _insights_max_items(env: dict | None = None) -> int:
    try:
        return max(0, min(int(_env("PLATFORM_INSIGHTS_MAX_ITEMS", env) or 25), MAX_LIMIT))
    except ValueError:
        return 25


def _spec(platform: str) -> dict:
    spec = PLATFORMS.get((platform or "").lower())
    if spec is None:
        raise AppError(
            "PLATFORM_UNKNOWN", f"Unknown platform: {platform}", 422, known=sorted(PLATFORMS)
        )
    return spec


def apify_actor_env(platform: str) -> str:
    return f"APIFY_{platform.upper()}_ACTOR_ID"


def apify_route(platform: str, env: dict | None = None) -> dict:
    """Apify-actor route config for a platform (config only, no scraping)."""
    platform = (platform or "").lower()
    _spec(platform)
    actor_id = _env(apify_actor_env(platform), env)
    enabled = _env_bool("APIFY_ENABLED", True, env)
    token_present = bool(_env("APIFY_TOKEN", env))
    return {
        "platform": platform,
        "route": "apify_actor",
        "actor_env": apify_actor_env(platform),
        "actor_id": actor_id or None,
        "apify_enabled": enabled,
        "token_present": token_present,
        "configured": bool(enabled and token_present and actor_id),
        "execution": "delegated_to_existing_apify_service",
        "direct_scraping": False,
        "note": "Runs only through ApifyService (per-user cache, checkpoints, "
        "charge caps); this module never calls Apify directly.",
    }


def apify_actor_input(platform: str, account_ref: str, limit: int) -> dict:
    """Generic actor input template; actor-specific fields stay admin-tuned."""
    limit = max(1, min(int(limit or 10), MAX_LIMIT))
    return {
        "platform": platform,
        "usernames": [account_ref] if account_ref else [],
        "directUrls": [account_ref] if account_ref.startswith("http") else [],
        "resultsLimit": limit,
        "maxItems": limit,
    }


def platform_status(platform: str, env: dict | None = None) -> dict:
    platform = (platform or "").lower()
    spec = _spec(platform)
    token, token_env = _env_first(spec["token_envs"], env) if spec["token_envs"] else ("", "")
    route = apify_route(platform, env)
    if spec["adapter"] == "existing":
        status = "implemented_existing"
        configured = True
    elif token:
        status = "code_complete_env_gated_configured"
        configured = True
    elif route["configured"]:
        status = "code_complete_apify_route_only"
        configured = True
    else:
        status = "code_complete_env_gated_unconfigured"
        configured = False
    return {
        "platform": platform,
        "name": spec["name"],
        "adapter": spec["adapter"],
        "status": status,
        "configured": configured,
        "official_configured": bool(token) or spec["adapter"] == "existing",
        "token_envs": list(spec["token_envs"]),
        "token_env_used": token_env if token else None,
        "auth": spec["auth"],
        "formats": spec["formats"],
        "capabilities": spec["capabilities"],
        "addon_required": spec["addon_required"],
        "addon_feature_code": ADDON_FEATURE_CODE if spec["addon_required"] else None,
        "apify_route": route,
        "insights": insights_gate(platform, env),
        "product_confirmation_required": platform == "snapchat",
        "verification": (
            "unverified_no_general_creator_api"
            if platform == "snapchat"
            else "code_complete_mock_tested_live_untested_without_keys"
            if spec["adapter"] != "existing"
            else "implemented_existing_pipeline"
        ),
        "normalized_model": "platform_accounts + platform_content",
        "note": spec["note"],
    }


def registry(env: dict | None = None) -> dict:
    return {
        "platforms": [platform_status(p, env) for p in PLATFORMS],
        "addon_feature_code": ADDON_FEATURE_CODE,
        "addon_sku_owner": "slice_g",
        "note": "Registry/capability side of F047 only; purchasable add-on SKU "
        "and checkout are Slice G. No platform data is fabricated when "
        "a platform is unconfigured.",
    }


def completeness_matrix(env: dict | None = None) -> dict:
    """Per-platform completeness matrix (F048): what is code-complete, what
    is configured, what metrics can honestly be filled, and exactly which
    external input (key/scope/product confirmation) is still missing.
    ``live_tested`` is never claimed without provider keys."""
    rows = []
    for platform in PLATFORMS:
        status = platform_status(platform, env)
        gate = status["insights"]
        missing: list[str] = []
        if platform == "snapchat":
            missing.append(
                "PRODUCT CONFIRMATION: confirm granted Snap product/access "
                "(no general creator API exists); then SNAPCHAT_API_ACCESS_TOKEN "
                "+ verified SNAPCHAT_ACCOUNT_PATH/SNAPCHAT_CONTENT_PATH/"
                "SNAPCHAT_INSIGHTS_PATH, or APIFY_SNAPCHAT_ACTOR_ID"
            )
        elif status["adapter"] != "existing" and not status["official_configured"]:
            missing.append(f"one of {', '.join(status['token_envs'])}")
        if gate["mode"] == "scope_gated_endpoint" and not gate["allowed"]:
            missing.append(
                f"provider-approved scope(s) {', '.join(gate['required_scopes'])} "
                f"declared via {platform.upper()}_GRANTED_SCOPES"
            )
        if not status["apify_route"]["configured"] and platform != "instagram":
            missing.append(
                f"optional Apify route: APIFY_ENABLED + APIFY_TOKEN + "
                f"{status['apify_route']['actor_env']}"
            )
        rows.append(
            {
                "platform": platform,
                "name": status["name"],
                "adapter": status["adapter"],
                "status": status["status"],
                "configured": status["configured"],
                "official_configured": status["official_configured"],
                "apify_route_configured": status["apify_route"]["configured"],
                "capabilities": status["capabilities"],
                "metrics": {
                    "mode": gate["mode"],
                    "endpoint": gate["endpoint"],
                    "required_scopes": gate["required_scopes"],
                    "insights_allowed": gate["allowed"],
                    "null_reason_when_unavailable": gate["null_reason"],
                },
                "product_confirmation_required": status["product_confirmation_required"],
                "verification": status["verification"],
                "live_tested": platform == "instagram",
                "missing_external_inputs": missing,
                "addon_required": status["addon_required"],
            }
        )
    return {
        "platforms": rows,
        "fabricated": False,
        "note": "Code-complete != live-verified: non-Instagram adapters are "
        "mock-tested and env/scope-gated; live verification needs provider "
        "keys/scopes (and, for Snapchat, product confirmation). Metrics "
        "the provider does not return stay null with a reason.",
    }


def platform_addon_capability(
    platform: str,
    entitlement_features: list | set | None = None,
    env: dict | None = None,
) -> dict:
    """F047 registry-side gating decision for one platform.

    ``entitlement_features=None`` means entitlement was not checked here, so
    the gate is reported as ``unknown_check_entitlement`` rather than guessed.
    """
    status = platform_status(platform, env)
    if not status["addon_required"]:
        gate, entitled = "allow_included", True
    elif entitlement_features is None:
        gate, entitled = "unknown_check_entitlement", None
    elif ADDON_FEATURE_CODE in set(entitlement_features):
        gate, entitled = "allow_addon_entitled", True
    else:
        gate, entitled = "deny_addon_not_entitled", False
    return {
        "platform": status["platform"],
        "addon_required": status["addon_required"],
        "feature_code": ADDON_FEATURE_CODE if status["addon_required"] else None,
        "entitled": entitled,
        "gate": gate,
        "sku": None,
        "sku_owner": "slice_g",
        "configured": status["configured"],
        "status": status["status"],
    }


def require_platform_addon(platform: str, entitlement_features) -> dict:
    decision = platform_addon_capability(platform, entitlement_features)
    if decision["gate"] == "deny_addon_not_entitled":
        raise AppError(
            "PLATFORM_ADDON_REQUIRED",
            f"{platform} requires the '{ADDON_FEATURE_CODE}' platform add-on",
            403,
            platform=platform,
            feature=ADDON_FEATURE_CODE,
        )
    return decision


# --------------------------------------------------------------------------
# Normalization helpers
# --------------------------------------------------------------------------


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _iso(value: Any) -> str | None:
    """Normalize provider timestamps to ISO-8601 UTC; None when unknown."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 10_000_000_000 else value
        try:
            return datetime.fromtimestamp(seconds, tz=UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text or None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _metrics(views=None, likes=None, comments=None, shares=None, saves=None) -> dict:
    return {
        "views": _int_or_none(views),
        "likes": _int_or_none(likes),
        "comments": _int_or_none(comments),
        "shares": _int_or_none(shares),
        "saves": _int_or_none(saves),
    }


def _content(
    platform,
    external_id,
    fmt,
    *,
    title=None,
    text=None,
    url=None,
    published_at=None,
    metrics=None,
    lane="own",
    source_path="official",
    coverage="metadata_only",
    origin=None,
    metrics_unavailable_reason=None,
) -> dict:
    return {
        "id": str(external_id) if external_id is not None else None,
        "external_id": str(external_id) if external_id is not None else None,
        "platform": platform,
        "format": fmt or "post",
        "title": title,
        "text": text,
        "url": url,
        "published_at": _iso(published_at),
        "metrics": metrics or _metrics(),
        "lane": lane if lane in LANES else "own",
        "source_path": source_path,
        "coverage": coverage,
        "origin": origin or f"{platform}_{source_path}",
        # Null metrics always carry why (scope absent, provider denied,
        # endpoint does not expose them); None once metrics are reported.
        "metrics_unavailable_reason": metrics_unavailable_reason,
    }


def _account(
    platform,
    external_id,
    *,
    username="",
    display_name="",
    followers=None,
    following=None,
    content_count=None,
    url=None,
    source_path="official",
    coverage="metadata_only",
    insights=None,
    insights_unavailable_reason=None,
) -> dict:
    return {
        "external_id": str(external_id) if external_id is not None else None,
        "platform": platform,
        "username": username or "",
        "display_name": display_name or "",
        "followers": _int_or_none(followers),
        "following": _int_or_none(following),
        "content_count": _int_or_none(content_count),
        "url": url,
        "source_path": source_path,
        "coverage": coverage,
        "origin": f"{platform}_{source_path}",
        "insights": insights,
        "insights_unavailable_reason": insights_unavailable_reason,
    }


def _envelope(
    platform,
    *,
    status,
    http_status,
    account=None,
    content=None,
    source_path="official",
    lane="own",
    message="",
    detail=None,
    pages_fetched=0,
    next_cursor=None,
) -> dict:
    return {
        "platform": platform,
        "status": status,  # ok | unavailable | provider_error | invalid_request | delegated
        "available": status == "ok",
        "http_status": http_status,
        "source_path": source_path,
        "lane": lane,
        "account": account,
        "content": content or [],
        "content_count": len(content or []),
        "pages_fetched": pages_fetched,
        "next_cursor": next_cursor,
        "message": message,
        "detail": detail or {},
        "fabricated": False,
    }


def _unavailable(platform, spec, env, source_path="official", lane="own") -> dict:
    if source_path == "apify":
        route = apify_route(platform, env)
        missing = []
        if not route["apify_enabled"]:
            missing.append("APIFY_ENABLED")
        if not route["token_present"]:
            missing.append("APIFY_TOKEN")
        if not route["actor_id"]:
            missing.append(route["actor_env"])
        message = (
            f"{spec['name']} Apify route is not configured "
            f"(missing: {', '.join(missing)}); no data has been fabricated"
        )
        detail = {"missing_env": missing, "apify_route": route}
    else:
        missing = list(spec["token_envs"])
        message = (
            f"{spec['name']} official API is not configured "
            f"(set one of: {', '.join(missing)}); no data has been fabricated"
        )
        detail = {"missing_env_any_of": missing}
    return _envelope(
        platform,
        status="unavailable",
        http_status=503,
        source_path=source_path,
        lane=lane,
        message=message,
        detail=detail,
    )


def _provider_error(platform, provider_status, body, source_path="official", lane="own") -> dict:
    mapped = 429 if provider_status == 429 else 502
    snippet = ""
    if isinstance(body, dict):
        err = body.get("error") or body.get("errors") or body.get("message") or ""
        snippet = str(err)[:300]
    return _envelope(
        platform,
        status="provider_error",
        http_status=mapped,
        source_path=source_path,
        lane=lane,
        message=f"{platform} provider request failed (HTTP {provider_status})",
        detail={
            "provider_status": provider_status,
            "provider_error": snippet,
            "retryable": provider_status in {408, 429, 500, 502, 503, 504},
        },
    )


class _ProviderFailure(Exception):
    def __init__(self, envelope: dict):
        self.envelope = envelope


async def _request(
    client: httpx.AsyncClient,
    platform: str,
    method: str,
    url: str,
    *,
    lane: str,
    source_path: str = "official",
    **kwargs,
) -> dict:
    try:
        response = await client.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise _ProviderFailure(
            _envelope(
                platform,
                status="provider_error",
                http_status=502,
                source_path=source_path,
                lane=lane,
                message=f"{platform} provider unreachable: {type(exc).__name__}",
                detail={"provider_status": None, "retryable": True},
            )
        ) from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 400:
        raise _ProviderFailure(
            _provider_error(platform, response.status_code, body, source_path, lane)
        )
    if not isinstance(body, dict):
        body = {"items": body}
    # TikTok wraps errors in a 200 body: {"error": {"code": "...", ...}}
    err = body.get("error")
    if isinstance(err, dict) and err.get("code") not in (None, "ok", 0):
        raise _ProviderFailure(
            _provider_error(platform, _int_or_none(err.get("code")) or 502, body, source_path, lane)
        )
    return body


async def _try_request(client, platform, method, url, *, lane, **kwargs):
    """Best-effort insights call: (body, None) or (None, reason).

    A denied/missing insights scope must not fail the whole fetch or invent
    numbers: callers keep metrics null and attach the reason.
    """
    try:
        return await _request(client, platform, method, url, lane=lane, **kwargs), None
    except _ProviderFailure as failure:
        env_ = failure.envelope
        status = (env_.get("detail") or {}).get("provider_status")
        if status in {401, 403}:
            return None, f"insights_provider_denied_http_{status}_scope_or_permission"
        return None, f"insights_unavailable_http_{status or env_.get('http_status')}"


def _mark_metrics_null(content: list[dict], reason: str | None) -> None:
    for item in content:
        if all(v is None for v in (item.get("metrics") or {}).values()) and not item.get(
            "metrics_unavailable_reason"
        ):
            item["metrics_unavailable_reason"] = reason


# --------------------------------------------------------------------------
# Official-API adapters (F048). Each returns
# (account, content, pages_fetched, next_cursor) or raises _ProviderFailure.
# --------------------------------------------------------------------------


async def _fetch_youtube(client, token, account_ref, limit, lane, env):
    if not account_ref:
        raise _ProviderFailure(
            _envelope(
                "youtube",
                status="invalid_request",
                http_status=422,
                lane=lane,
                message="account_ref (channel id UC... or @handle) is required for YouTube",
            )
        )
    params = {"part": "snippet,statistics,contentDetails", "key": token}
    if account_ref.startswith("@"):
        params["forHandle"] = account_ref
    else:
        params["id"] = account_ref
    body = await _request(
        client,
        "youtube",
        "GET",
        "https://www.googleapis.com/youtube/v3/channels",
        lane=lane,
        params=params,
    )
    items = body.get("items") or []
    if not items:
        raise _ProviderFailure(
            _envelope(
                "youtube",
                status="provider_error",
                http_status=404,
                lane=lane,
                message="YouTube channel not found for account_ref",
                detail={"provider_status": 404},
            )
        )
    channel = items[0]
    snip, stats = channel.get("snippet") or {}, channel.get("statistics") or {}
    account = _account(
        "youtube",
        channel.get("id"),
        username=snip.get("customUrl", ""),
        display_name=snip.get("title", ""),
        followers=stats.get("subscriberCount"),
        content_count=stats.get("videoCount"),
        url=f"https://www.youtube.com/channel/{channel.get('id')}",
    )
    uploads = ((channel.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
    content, pages, cursor = [], 0, None
    if uploads:
        page_token = None
        while len(content) < limit and pages < MAX_PAGES:
            q = {
                "part": "snippet,contentDetails",
                "playlistId": uploads,
                "maxResults": min(50, limit - len(content)),
                "key": token,
            }
            if page_token:
                q["pageToken"] = page_token
            page = await _request(
                client,
                "youtube",
                "GET",
                "https://www.googleapis.com/youtube/v3/playlistItems",
                lane=lane,
                params=q,
            )
            pages += 1
            video_ids = []
            rows = []
            for item in page.get("items") or []:
                s = item.get("snippet") or {}
                vid = (s.get("resourceId") or {}).get("videoId") or (
                    item.get("contentDetails") or {}
                ).get("videoId")
                if not vid:
                    continue
                video_ids.append(vid)
                rows.append((vid, s))
            stats_by_id = {}
            if video_ids:
                vids = await _request(
                    client,
                    "youtube",
                    "GET",
                    "https://www.googleapis.com/youtube/v3/videos",
                    lane=lane,
                    params={"part": "statistics", "id": ",".join(video_ids), "key": token},
                )
                for v in vids.get("items") or []:
                    stats_by_id[v.get("id")] = v.get("statistics") or {}
            for vid, s in rows:
                st = stats_by_id.get(vid, {})
                content.append(
                    _content(
                        "youtube",
                        vid,
                        "video",
                        title=s.get("title"),
                        text=s.get("description"),
                        url=f"https://www.youtube.com/watch?v={vid}",
                        published_at=s.get("publishedAt"),
                        metrics=_metrics(
                            views=st.get("viewCount"),
                            likes=st.get("likeCount"),
                            comments=st.get("commentCount"),
                        ),
                        lane=lane,
                    )
                )
            page_token = page.get("nextPageToken")
            cursor = page_token
            if not page_token:
                break
    return account, content[:limit], pages, cursor


async def _fetch_tiktok(client, token, account_ref, limit, lane, env):
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    body = await _request(
        client,
        "tiktok",
        "POST",
        "https://open.tiktokapis.com/v2/user/info/",
        lane=lane,
        headers=headers,
        params={
            "fields": "open_id,union_id,display_name,follower_count,"
            "following_count,likes_count,video_count"
        },
        json={},
    )
    user = (body.get("data") or {}).get("user") or {}
    account = _account(
        "tiktok",
        user.get("open_id"),
        display_name=user.get("display_name", ""),
        followers=user.get("follower_count"),
        following=user.get("following_count"),
        content_count=user.get("video_count"),
    )
    content, pages, cursor = [], 0, None
    while len(content) < limit and pages < MAX_PAGES:
        payload: dict[str, Any] = {"max_count": min(20, limit - len(content))}
        if cursor:
            payload["cursor"] = cursor
        page = await _request(
            client,
            "tiktok",
            "POST",
            "https://open.tiktokapis.com/v2/video/list/",
            lane=lane,
            headers=headers,
            params={
                "fields": "id,title,video_description,create_time,share_url,"
                "view_count,like_count,comment_count,share_count"
            },
            json=payload,
        )
        pages += 1
        data = page.get("data") or {}
        for v in data.get("videos") or []:
            content.append(
                _content(
                    "tiktok",
                    v.get("id"),
                    "video",
                    title=v.get("title"),
                    text=v.get("video_description"),
                    url=v.get("share_url"),
                    published_at=v.get("create_time"),
                    metrics=_metrics(
                        views=v.get("view_count"),
                        likes=v.get("like_count"),
                        comments=v.get("comment_count"),
                        shares=v.get("share_count"),
                    ),
                    lane=lane,
                )
            )
        cursor = data.get("cursor") if data.get("has_more") else None
        if not cursor:
            break
    return account, content[:limit], pages, cursor


async def _fetch_x(client, token, account_ref, limit, lane, env):
    if not account_ref:
        raise _ProviderFailure(
            _envelope(
                "x",
                status="invalid_request",
                http_status=422,
                lane=lane,
                message="account_ref (X username or numeric user id) is required",
            )
        )
    headers = {"Authorization": f"Bearer {token}"}
    ref = account_ref.lstrip("@")
    path = (
        f"https://api.twitter.com/2/users/{quote(ref, safe='')}"
        if ref.isdigit()
        else f"https://api.twitter.com/2/users/by/username/{quote(ref, safe='')}"
    )
    body = await _request(
        client,
        "x",
        "GET",
        path,
        lane=lane,
        headers=headers,
        params={"user.fields": "public_metrics,description"},
    )
    user = body.get("data") or {}
    pm = user.get("public_metrics") or {}
    account = _account(
        "x",
        user.get("id"),
        username=user.get("username", ""),
        display_name=user.get("name", ""),
        followers=pm.get("followers_count"),
        following=pm.get("following_count"),
        content_count=pm.get("tweet_count"),
        url=f"https://x.com/{user.get('username')}" if user.get("username") else None,
    )
    content, pages, cursor = [], 0, None
    if user.get("id"):
        while len(content) < limit and pages < MAX_PAGES:
            q = {
                "max_results": max(5, min(100, limit - len(content))),
                "tweet.fields": "created_at,public_metrics",
            }
            if cursor:
                q["pagination_token"] = cursor
            page = await _request(
                client,
                "x",
                "GET",
                f"https://api.twitter.com/2/users/{quote(str(user['id']), safe='')}/tweets",
                lane=lane,
                headers=headers,
                params=q,
            )
            pages += 1
            for t in page.get("data") or []:
                m = t.get("public_metrics") or {}
                content.append(
                    _content(
                        "x",
                        t.get("id"),
                        "post",
                        text=t.get("text"),
                        url=(
                            f"https://x.com/{user.get('username')}/status/{t.get('id')}"
                            if user.get("username")
                            else None
                        ),
                        published_at=t.get("created_at"),
                        metrics=_metrics(
                            views=m.get("impression_count"),
                            likes=m.get("like_count"),
                            comments=m.get("reply_count"),
                            shares=m.get("retweet_count"),
                        ),
                        lane=lane,
                    )
                )
            cursor = (page.get("meta") or {}).get("next_token")
            if not cursor:
                break
    return account, content[:limit], pages, cursor


async def _fetch_facebook(client, token, account_ref, limit, lane, env):
    headers = {"Authorization": f"Bearer {token}"}
    page_ref = quote(account_ref or "me", safe="")
    body = await _request(
        client,
        "facebook",
        "GET",
        f"https://graph.facebook.com/v21.0/{page_ref}",
        lane=lane,
        headers=headers,
        params={"fields": "id,name,username,followers_count,fan_count,link"},
    )
    account = _account(
        "facebook",
        body.get("id"),
        username=body.get("username", ""),
        display_name=body.get("name", ""),
        followers=body.get("followers_count", body.get("fan_count")),
        url=body.get("link"),
    )
    content, pages, cursor = [], 0, None
    target = quote(str(body.get("id") or account_ref or "me"), safe="")
    while len(content) < limit and pages < MAX_PAGES:
        q = {
            "fields": "id,message,story,created_time,permalink_url,shares,"
            "reactions.summary(true),comments.summary(true)",
            "limit": min(100, limit - len(content)),
        }
        if cursor:
            q["after"] = cursor
        page = await _request(
            client,
            "facebook",
            "GET",
            f"https://graph.facebook.com/v21.0/{target}/posts",
            lane=lane,
            headers=headers,
            params=q,
        )
        pages += 1
        for p in page.get("data") or []:
            reactions = ((p.get("reactions") or {}).get("summary") or {}).get("total_count")
            comments = ((p.get("comments") or {}).get("summary") or {}).get("total_count")
            content.append(
                _content(
                    "facebook",
                    p.get("id"),
                    "post",
                    text=p.get("message") or p.get("story"),
                    url=p.get("permalink_url"),
                    published_at=p.get("created_time"),
                    metrics=_metrics(
                        likes=reactions,
                        comments=comments,
                        shares=(p.get("shares") or {}).get("count"),
                    ),
                    lane=lane,
                )
            )
        cursor = (
            ((page.get("paging") or {}).get("cursors") or {}).get("after")
            if (page.get("paging") or {}).get("next")
            else None
        )
        if not cursor:
            break
    return account, content[:limit], pages, cursor


_THREADS_FORMATS = {
    "TEXT_POST": "text",
    "IMAGE": "image",
    "VIDEO": "video",
    "CAROUSEL_ALBUM": "carousel",
}


async def _fetch_threads(client, token, account_ref, limit, lane, env):
    headers = {"Authorization": f"Bearer {token}"}
    ref = quote(account_ref or "me", safe="")
    body = await _request(
        client,
        "threads",
        "GET",
        f"https://graph.threads.net/v1.0/{ref}",
        lane=lane,
        headers=headers,
        params={"fields": "id,username,name"},
    )
    account = _account(
        "threads",
        body.get("id"),
        username=body.get("username", ""),
        display_name=body.get("name", ""),
        url=f"https://www.threads.net/@{body.get('username')}" if body.get("username") else None,
    )
    content, pages, cursor = [], 0, None
    target = quote(str(body.get("id") or account_ref or "me"), safe="")
    while len(content) < limit and pages < MAX_PAGES:
        q = {
            "fields": "id,media_type,text,permalink,timestamp,username",
            "limit": min(100, limit - len(content)),
        }
        if cursor:
            q["after"] = cursor
        page = await _request(
            client,
            "threads",
            "GET",
            f"https://graph.threads.net/v1.0/{target}/threads",
            lane=lane,
            headers=headers,
            params=q,
        )
        pages += 1
        for p in page.get("data") or []:
            content.append(
                _content(
                    "threads",
                    p.get("id"),
                    _THREADS_FORMATS.get(p.get("media_type"), "text"),
                    text=p.get("text"),
                    url=p.get("permalink"),
                    published_at=p.get("timestamp"),
                    lane=lane,
                )
            )
        cursor = (
            ((page.get("paging") or {}).get("cursors") or {}).get("after")
            if (page.get("paging") or {}).get("next")
            else None
        )
        if not cursor:
            break
    content = content[:limit]
    gate = insights_gate("threads", env)
    if not gate["allowed"]:
        _mark_metrics_null(content, gate["null_reason"])
        account["insights_unavailable_reason"] = gate["null_reason"]
        return account, content, pages, cursor
    # Per-media insights: views/likes/replies/reposts/quotes/shares.
    for item in content[: _insights_max_items(env)]:
        if not item.get("external_id"):
            continue
        body_i, reason = await _try_request(
            client,
            "threads",
            "GET",
            f"https://graph.threads.net/v1.0/{quote(str(item['external_id']), safe='')}/insights",
            lane=lane,
            headers=headers,
            params={"metric": "views,likes,replies,reposts,quotes,shares"},
        )
        if body_i is None:
            item["metrics_unavailable_reason"] = reason
            continue
        values = {}
        for row in body_i.get("data") or []:
            vals = row.get("values") or []
            values[row.get("name")] = vals[0].get("value") if vals else row.get("value")
        item["metrics"] = _metrics(
            views=values.get("views"),
            likes=values.get("likes"),
            comments=values.get("replies"),
            shares=values.get("shares") or values.get("reposts"),
        )
        item["metrics_detail"] = {
            k: _int_or_none(values.get(k)) for k in ("replies", "reposts", "quotes")
        }
        item["metrics_unavailable_reason"] = (
            None
            if any(v is not None for v in item["metrics"].values())
            else "insights_returned_no_values"
        )
    _mark_metrics_null(content, "insights_not_fetched_item_cap_or_missing_id")
    # User-level insights (followers_count etc.) when the scope allows.
    body_u, reason_u = await _try_request(
        client,
        "threads",
        "GET",
        f"https://graph.threads.net/v1.0/{target}/threads_insights",
        lane=lane,
        headers=headers,
        params={"metric": "views,likes,replies,reposts,quotes,followers_count"},
    )
    if body_u is None:
        account["insights_unavailable_reason"] = reason_u
    else:
        account["insights"] = {
            row.get("name"): _int_or_none(
                ((row.get("values") or [{}])[0] or {}).get("value", row.get("value"))
            )
            for row in body_u.get("data") or []
        }
        if account["insights"].get("followers_count") is not None:
            account["followers"] = account["insights"]["followers_count"]
    return account, content, pages, cursor


async def _fetch_linkedin(client, token, account_ref, limit, lane, env):
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Restli-Protocol-Version": "2.0.0",
        "LinkedIn-Version": _env("LINKEDIN_API_VERSION", env) or "202401",
    }
    body = await _request(
        client,
        "linkedin",
        "GET",
        "https://api.linkedin.com/v2/userinfo",
        lane=lane,
        headers=headers,
    )
    person_id = account_ref or body.get("sub")
    account = _account(
        "linkedin",
        body.get("sub"),
        display_name=body.get("name", ""),
        username=body.get("email", ""),
    )
    content, pages, cursor = [], 0, None
    if person_id:
        start = 0
        while len(content) < limit and pages < MAX_PAGES:
            page = await _request(
                client,
                "linkedin",
                "GET",
                "https://api.linkedin.com/rest/posts",
                lane=lane,
                headers=headers,
                params={
                    "q": "author",
                    "author": f"urn:li:person:{person_id}",
                    "count": min(100, limit - len(content)),
                    "start": start,
                    "sortBy": "LAST_MODIFIED",
                },
            )
            pages += 1
            elements = page.get("elements") or []
            for p in elements:
                content.append(
                    _content(
                        "linkedin",
                        p.get("id"),
                        "post",
                        text=p.get("commentary"),
                        published_at=p.get("createdAt") or p.get("lastModifiedAt"),
                        lane=lane,
                    )
                )
            start += len(elements)
            total = (page.get("paging") or {}).get("total")
            cursor = str(start) if elements and (total is None or start < total) else None
            if not elements or (total is not None and start >= total):
                cursor = None
                break
    content = content[:limit]
    gate = insights_gate("linkedin", env)
    if not gate["allowed"]:
        _mark_metrics_null(content, gate["null_reason"])
        account["insights_unavailable_reason"] = gate["null_reason"]
        return account, content, pages, cursor
    # socialActions summary exposes like/comment totals only; views/shares
    # for member posts are not exposed there and stay null.
    for item in content[: _insights_max_items(env)]:
        urn = item.get("external_id")
        if not urn:
            continue
        body_i, reason = await _try_request(
            client,
            "linkedin",
            "GET",
            f"https://api.linkedin.com/v2/socialActions/{quote(str(urn), safe='')}",
            lane=lane,
            headers=headers,
        )
        if body_i is None:
            item["metrics_unavailable_reason"] = reason
            continue
        likes = (body_i.get("likesSummary") or {}).get("totalLikes")
        comments = (body_i.get("commentsSummary") or {}).get(
            "totalFirstLevelComments"
        )
        item["metrics"] = _metrics(likes=likes, comments=comments)
        item["metrics_unavailable_reason"] = (
            "views_shares_not_exposed_by_socialactions_endpoint"
            if likes is not None or comments is not None
            else "insights_returned_no_values"
        )
    _mark_metrics_null(content, "insights_not_fetched_item_cap_or_missing_id")
    account["insights_unavailable_reason"] = (
        "no_member_account_insights_endpoint_used; per-post socialActions only"
    )
    return account, content, pages, cursor


def _pinterest_metric_totals(body: dict) -> dict:
    """Sum Pinterest analytics daily_metrics / summary_metrics, as reported.

    Shapes vary by endpoint version; only numeric provider values are
    summed, nothing is estimated. Empty dict when no values present.
    """
    totals: dict[str, int] = {}
    summary_keys: set[str] = set()
    summary = body.get("summary_metrics") or {}
    if isinstance(summary, dict):
        for key, value in summary.items():
            num = _int_or_none(value)
            if num is not None:
                totals[str(key).upper()] = num
                summary_keys.add(str(key).upper())
    for day in body.get("daily_metrics") or []:
        if not isinstance(day, dict):
            continue
        for key, value in (day.get("metrics") or {}).items():
            num = _int_or_none(value)
            if num is not None and str(key).upper() not in summary_keys:
                totals[str(key).upper()] = totals.get(str(key).upper(), 0) + num
    # all_time / lifetime buckets some responses carry
    for bucket in ("all_time_metrics", "lifetime_metrics"):
        data = body.get(bucket) or {}
        if isinstance(data, dict):
            for key, value in data.items():
                num = _int_or_none(value)
                if num is not None:
                    totals.setdefault(str(key).upper(), num)
    return totals


async def _fetch_pinterest(client, token, account_ref, limit, lane, env):
    headers = {"Authorization": f"Bearer {token}"}
    body = await _request(
        client,
        "pinterest",
        "GET",
        "https://api.pinterest.com/v5/user_account",
        lane=lane,
        headers=headers,
    )
    account = _account(
        "pinterest",
        body.get("username"),
        username=body.get("username", ""),
        display_name=body.get("business_name") or body.get("username", ""),
        followers=body.get("follower_count"),
        following=body.get("following_count"),
        content_count=body.get("pin_count"),
        url=f"https://www.pinterest.com/{body.get('username')}/" if body.get("username") else None,
    )
    content, pages, cursor = [], 0, None
    while len(content) < limit and pages < MAX_PAGES:
        q: dict[str, Any] = {"page_size": min(100, limit - len(content))}
        if cursor:
            q["bookmark"] = cursor
        page = await _request(
            client,
            "pinterest",
            "GET",
            "https://api.pinterest.com/v5/pins",
            lane=lane,
            headers=headers,
            params=q,
        )
        pages += 1
        for pin in page.get("items") or []:
            media_type = ((pin.get("media") or {}).get("media_type") or "").lower()
            fmt = "video" if media_type == "video" else "image" if media_type == "image" else "pin"
            pm = pin.get("pin_metrics") or {}
            content.append(
                _content(
                    "pinterest",
                    pin.get("id"),
                    fmt,
                    title=pin.get("title"),
                    text=pin.get("description"),
                    url=pin.get("link"),
                    published_at=pin.get("created_at"),
                    metrics=_metrics(
                        views=pm.get("impression"),
                        likes=pm.get("reaction"),
                        comments=pm.get("comment"),
                        saves=pm.get("save"),
                    ),
                    lane=lane,
                )
            )
        cursor = page.get("bookmark")
        if not cursor:
            break
    content = content[:limit]
    gate = insights_gate("pinterest", env)
    if not gate["allowed"]:
        _mark_metrics_null(content, gate["null_reason"])
        account["insights_unavailable_reason"] = gate["null_reason"]
        return account, content, pages, cursor
    from datetime import date, timedelta

    end = date.today()
    start_d = end - timedelta(days=90)
    for item in content[: _insights_max_items(env)]:
        if not item.get("external_id"):
            continue
        body_i, reason = await _try_request(
            client,
            "pinterest",
            "GET",
            "https://api.pinterest.com/v5/pins/"
            f"{quote(str(item['external_id']), safe='')}/analytics",
            lane=lane,
            headers=headers,
            params={
                "start_date": start_d.isoformat(),
                "end_date": end.isoformat(),
                "metric_types": "IMPRESSION,SAVE,PIN_CLICK,OUTBOUND_CLICK,REACTION,COMMENT",
            },
        )
        if body_i is None:
            if all(v is None for v in item["metrics"].values()):
                item["metrics_unavailable_reason"] = reason
            continue
        totals = _pinterest_metric_totals(body_i)
        if totals:
            item["metrics"] = _metrics(
                views=totals.get("IMPRESSION"),
                likes=totals.get("REACTION"),
                comments=totals.get("COMMENT"),
                shares=totals.get("OUTBOUND_CLICK"),
                saves=totals.get("SAVE"),
            )
            item["metrics_detail"] = {
                "pin_click": _int_or_none(totals.get("PIN_CLICK")),
                "outbound_click": _int_or_none(totals.get("OUTBOUND_CLICK")),
                "window_days": 90,
            }
            item["metrics_unavailable_reason"] = None
        elif all(v is None for v in item["metrics"].values()):
            item["metrics_unavailable_reason"] = "insights_returned_no_values"
    _mark_metrics_null(content, "insights_not_fetched_item_cap_or_missing_id")
    body_u, reason_u = await _try_request(
        client,
        "pinterest",
        "GET",
        "https://api.pinterest.com/v5/user_account/analytics",
        lane=lane,
        headers=headers,
        params={
            "start_date": start_d.isoformat(),
            "end_date": end.isoformat(),
            "metric_types": "IMPRESSION,SAVE,PIN_CLICK,OUTBOUND_CLICK",
        },
    )
    if body_u is None:
        account["insights_unavailable_reason"] = reason_u
    else:
        account["insights"] = {
            k.lower(): _int_or_none(v) for k, v in _pinterest_metric_totals(body_u).items()
        } or None
        if account["insights"] is None:
            account["insights_unavailable_reason"] = "insights_returned_no_values"
    return account, content, pages, cursor


async def _fetch_snapchat(client, token, account_ref, limit, lane, env):
    if not account_ref:
        raise _ProviderFailure(
            _envelope(
                "snapchat",
                status="invalid_request",
                http_status=422,
                lane=lane,
                message="account_ref (Snapchat public profile / organization-scoped "
                "id) is required; Snapchat has no general creator API",
            )
        )
    base = (_env("SNAPCHAT_API_BASE_URL", env) or "https://businessapi.snapchat.com/v1").rstrip("/")
    account_path = _env("SNAPCHAT_ACCOUNT_PATH", env) or "/public_profiles/{account_ref}"
    content_path = _env("SNAPCHAT_CONTENT_PATH", env) or "/public_profiles/{account_ref}/stories"
    headers = {"Authorization": f"Bearer {token}"}
    ref = quote(account_ref, safe="")
    body = await _request(
        client,
        "snapchat",
        "GET",
        base + account_path.format(account_ref=ref),
        lane=lane,
        headers=headers,
    )
    profile = body.get("public_profile") or body.get("profile") or body
    if isinstance(profile, list):
        profile = profile[0] if profile else {}
    account = _account(
        "snapchat",
        profile.get("id") or account_ref,
        username=profile.get("username", ""),
        display_name=profile.get("display_name") or profile.get("name", ""),
        followers=profile.get("subscriber_count") or profile.get("follower_count"),
    )
    page = await _request(
        client,
        "snapchat",
        "GET",
        base + content_path.format(account_ref=ref),
        lane=lane,
        headers=headers,
        params={"limit": limit},
    )
    rows = (
        page.get("stories") or page.get("spotlights") or page.get("items") or page.get("data") or []
    )
    content = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        metrics = _metrics(
            views=row.get("view_count") or row.get("views"),
            likes=row.get("like_count") or row.get("likes"),
            comments=row.get("comment_count"),
            shares=row.get("share_count") or row.get("shares"),
            saves=row.get("save_count"),
        )
        content.append(
            _content(
                "snapchat",
                row.get("id"),
                row.get("format") or "story",
                title=row.get("title"),
                text=row.get("caption") or row.get("text"),
                url=row.get("url") or row.get("share_url"),
                published_at=row.get("created_at") or row.get("timestamp"),
                metrics=metrics,
                lane=lane,
                metrics_unavailable_reason=(
                    None
                    if any(v is not None for v in metrics.values())
                    else "snapchat_metrics_not_in_payload_and_insights_unverified"
                ),
            )
        )
    # Insights: only when the operator confirmed the granted Snap product
    # and enabled the (env-configured, unverified) insights path. Failure
    # degrades to null+reason; it never fabricates numbers.
    gate = insights_gate("snapchat", env)
    if not gate["allowed"]:
        account["insights_unavailable_reason"] = gate["null_reason"]
    else:
        insights_path = (
            _env("SNAPCHAT_INSIGHTS_PATH", env) or "/public_profiles/{account_ref}/insights"
        )
        body_i, reason = await _try_request(
            client,
            "snapchat",
            "GET",
            base + insights_path.format(account_ref=ref),
            lane=lane,
            headers=headers,
        )
        if body_i is None:
            account["insights_unavailable_reason"] = reason
        else:
            raw = body_i.get("insights") or body_i.get("metrics") or body_i
            if isinstance(raw, dict):
                account["insights"] = {
                    k: _int_or_none(v)
                    for k, v in raw.items()
                    if _int_or_none(v) is not None
                } or None
            if not account.get("insights"):
                account["insights_unavailable_reason"] = "insights_returned_no_values"
            # Per-content insights rows, matched by id when the product
            # returns them; unmatched content keeps its null+reason.
            by_id = {}
            for row in body_i.get("content_insights") or body_i.get("stories") or []:
                if isinstance(row, dict) and row.get("id") is not None:
                    by_id[str(row["id"])] = row
            for item in content:
                row = by_id.get(str(item.get("external_id")))
                if row:
                    item["metrics"] = _metrics(
                        views=row.get("view_count") or row.get("views"),
                        likes=row.get("like_count") or row.get("likes"),
                        comments=row.get("comment_count"),
                        shares=row.get("share_count") or row.get("shares"),
                        saves=row.get("save_count"),
                    )
                    if any(v is not None for v in item["metrics"].values()):
                        item["metrics_unavailable_reason"] = None
    account["product_confirmation_required"] = True
    account["verification"] = "unverified_no_general_creator_api"
    return account, content, 1, page.get("next_cursor")


_ADAPTERS = {
    "youtube": _fetch_youtube,
    "tiktok": _fetch_tiktok,
    "x": _fetch_x,
    "facebook": _fetch_facebook,
    "threads": _fetch_threads,
    "linkedin": _fetch_linkedin,
    "pinterest": _fetch_pinterest,
    "snapchat": _fetch_snapchat,
}


def _normalize_apify_items(platform: str, items: Any, lane: str, limit: int) -> list[dict]:
    """Tolerant normalization of actor dataset items (keys vary by actor)."""
    if isinstance(items, dict):
        items = items.get("items") or items.get("data") or []
    out = []
    for row in (items or [])[:limit]:
        if not isinstance(row, dict):
            continue
        external_id = (
            row.get("id")
            or row.get("shortCode")
            or row.get("videoId")
            or row.get("postId")
            or row.get("url")
        )
        out.append(
            _content(
                platform,
                external_id,
                row.get("format") or row.get("type") or "post",
                title=row.get("title"),
                text=row.get("caption") or row.get("text") or row.get("description"),
                url=row.get("url") or row.get("postUrl") or row.get("shareUrl"),
                published_at=(
                    row.get("timestamp")
                    or row.get("publishedAt")
                    or row.get("createTime")
                    or row.get("createdAt")
                ),
                metrics=_metrics(
                    views=row.get("viewsCount")
                    or row.get("viewCount")
                    or row.get("view_count")
                    or row.get("views"),
                    likes=row.get("likesCount")
                    or row.get("likeCount")
                    or row.get("like_count")
                    or row.get("likes"),
                    comments=row.get("commentsCount")
                    or row.get("commentCount")
                    or row.get("comment_count")
                    or row.get("comments"),
                    shares=row.get("sharesCount")
                    or row.get("shareCount")
                    or row.get("share_count")
                    or row.get("shares"),
                    saves=row.get("savesCount")
                    or row.get("saveCount")
                    or row.get("save_count")
                    or row.get("saves"),
                ),
                lane=lane,
                source_path="apify",
                origin=f"{platform}_apify_actor",
            )
        )
    return out


ApifyRunner = Callable[[str, dict, str, int], Awaitable[Any]]


async def fetch_platform(
    platform: str,
    *,
    account_ref: str = "",
    limit: int = 10,
    lane: str = "own",
    source_path: str = "official",
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
    env: dict | None = None,
    apify_runner: ApifyRunner | None = None,
) -> dict:
    """Fetch account + recent content, normalized. Never raises for provider
    or configuration problems: returns an honest envelope instead."""
    platform = (platform or "").lower()
    spec = _spec(platform)
    lane = lane if lane in LANES else "own"
    limit = max(1, min(int(limit or 10), MAX_LIMIT))

    if source_path == "apify":
        route = apify_route(platform, env)
        if not route["configured"]:
            return _unavailable(platform, spec, env, "apify", lane)
        payload = apify_actor_input(platform, account_ref, limit)
        if apify_runner is None:
            return _envelope(
                platform,
                status="delegated",
                http_status=501,
                source_path="apify",
                lane=lane,
                message="Apify route is configured but execution is delegated to "
                "the existing ApifyService; pass apify_runner bound to "
                "ApifyService.scrape to execute with cache/cost controls",
                detail={"apify_route": route, "actor_input": payload},
            )
        try:
            items = await apify_runner(route["actor_id"], payload, f"{platform}_content", limit)
        except AppError as exc:
            return _envelope(
                platform,
                status="provider_error",
                http_status=exc.status,
                source_path="apify",
                lane=lane,
                message=exc.message,
                detail={"code": exc.code, **exc.details},
            )
        content = _normalize_apify_items(platform, items, lane, limit)
        return _envelope(
            platform,
            status="ok",
            http_status=200,
            source_path="apify",
            lane=lane,
            content=content,
            pages_fetched=1,
            detail={"apify_route": route},
        )

    if spec["adapter"] == "existing":
        return _envelope(
            platform,
            status="delegated",
            http_status=501,
            lane=lane,
            message="Instagram ingestion is implemented by the existing "
            "official Graph / Apify pipeline, not this adapter module",
            detail={"existing_paths": ["official_graph", "apify_public", "manual_upload"]},
        )

    token, _used = _env_first(spec["token_envs"], env)
    if not token:
        return _unavailable(platform, spec, env, "official", lane)

    own_client = client is None
    http = client or httpx.AsyncClient(transport=transport, timeout=_timeout(env))
    try:
        account, content, pages, cursor = await _ADAPTERS[platform](
            http, token, (account_ref or "").strip(), limit, lane, env
        )
    except _ProviderFailure as failure:
        return failure.envelope
    finally:
        if own_client:
            await http.aclose()
    return _envelope(
        platform,
        status="ok",
        http_status=200,
        lane=lane,
        account=account,
        content=content,
        pages_fetched=pages,
        next_cursor=cursor,
        detail={
            "capabilities": spec["capabilities"],
            "metrics_nullable": True,
            "insights": insights_gate(platform, env),
            "product_confirmation_required": platform == "snapchat",
        },
    )


async def persist_fetch(db, user_id: str, envelope: dict) -> dict:
    """Upsert a successful fetch into PlatformAccount/PlatformContent.

    Tenant-scoped by user_id; identity is (user, platform, external_id).
    Unavailable/error envelopes persist nothing.
    """
    if envelope.get("status") != "ok":
        return {"persisted": False, "reason": envelope.get("status"), "accounts": 0, "content": 0}
    platform = envelope["platform"]
    accounts = content_count = 0
    account = envelope.get("account") or {}
    if account.get("external_id"):
        row = await db.scalar(
            select(PlatformAccount).where(
                PlatformAccount.user_id == user_id,
                PlatformAccount.platform == platform,
                PlatformAccount.external_id == str(account["external_id"]),
            )
        )
        if row is None:
            row = PlatformAccount(
                user_id=user_id, platform=platform, external_id=str(account["external_id"])
            )
            db.add(row)
        row.username = account.get("username") or row.username or ""
        row.status = "connected"
        row.source_path = account.get("source_path") or envelope["source_path"]
        row.coverage = account.get("coverage") or "metadata_only"
        row.data = {**(row.data or {}), **account, "slice": "H"}
        row.updated_at = _now()
        accounts = 1
    for item in envelope.get("content") or []:
        if not item.get("external_id"):
            continue
        row = await db.scalar(
            select(PlatformContent).where(
                PlatformContent.user_id == user_id,
                PlatformContent.platform == platform,
                PlatformContent.external_id == str(item["external_id"]),
            )
        )
        if row is None:
            row = PlatformContent(
                user_id=user_id, platform=platform, external_id=str(item["external_id"])
            )
            db.add(row)
        row.lane = item.get("lane") or envelope.get("lane") or "own"
        row.format = item.get("format") or "post"
        row.source_path = item.get("source_path") or envelope["source_path"]
        row.coverage = item.get("coverage") or "metadata_only"
        published = item.get("published_at")
        if published:
            try:
                row.published_at = datetime.fromisoformat(str(published).replace("Z", "+00:00"))
            except ValueError:
                row.published_at = None
        row.data = {**(row.data or {}), **item, "slice": "H"}
        row.updated_at = _now()
        content_count += 1
    await db.flush()
    return {"persisted": True, "accounts": accounts, "content": content_count}


# --------------------------------------------------------------------------
# F049: per-platform Creator DNA, evidence lanes and Daily 3 scoping.
# Every query is keyed by (user_id, platform); one platform's rows can never
# leak into another platform's DNA, evidence or Daily 3 lane.
# --------------------------------------------------------------------------

DNA_KIND = "platform_dna_snapshot"
DAILY3_KIND = "platform_daily3_package"


def _median(values: list[int]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2


async def _platform_rows(db, user_id: str, platform: str, lane: str | None = None):
    query = select(PlatformContent).where(
        PlatformContent.user_id == user_id, PlatformContent.platform == platform
    )
    if lane:
        query = query.where(PlatformContent.lane == lane)
    rows = (
        await db.scalars(
            query.order_by(
                PlatformContent.published_at.desc().nullslast(), PlatformContent.created_at.desc()
            )
        )
    ).all()
    return list(rows)


def _row_item(row: PlatformContent) -> dict:
    data = dict(row.data or {})
    return {
        "id": row.id,
        "external_id": row.external_id,
        "platform": row.platform,
        "lane": row.lane,
        "format": row.format,
        "source_path": row.source_path,
        "coverage": row.coverage,
        "published_at": row.published_at.isoformat()
        if row.published_at
        else data.get("published_at"),
        "title": data.get("title"),
        "text": data.get("text"),
        "url": data.get("url"),
        "metrics": data.get("metrics") or _metrics(),
        "origin": data.get("origin") or f"{row.platform}_{row.source_path}",
    }


async def build_platform_dna(db, user_id: str, platform: str, *, persist: bool = True) -> dict:
    """Deterministic per-platform DNA snapshot from recorded rows only."""
    platform = (platform or "").lower()
    _spec(platform)
    accounts = list(
        (
            await db.scalars(
                select(PlatformAccount).where(
                    PlatformAccount.user_id == user_id, PlatformAccount.platform == platform
                )
            )
        ).all()
    )
    rows = await _platform_rows(db, user_id, platform)
    formats = Counter(r.format for r in rows)
    lanes = Counter(r.lane for r in rows)
    metric_summary = {}
    for name in ("views", "likes", "comments", "shares", "saves"):
        values = [
            v
            for r in rows
            if isinstance((v := ((r.data or {}).get("metrics") or {}).get(name)), int)
        ]
        metric_summary[name] = {
            "n": len(values),
            "median": _median(values),
            "max": max(values) if values else None,
        }
    published = [r.published_at for r in rows if r.published_at]
    fingerprint = hashlib.sha256(
        "|".join(sorted(r.external_id for r in rows)).encode()
    ).hexdigest()[:32]
    snapshot = {
        "platform": platform,
        "scope_key": f"platform:{platform}",
        "accounts": [
            {
                "external_id": a.external_id,
                "username": a.username,
                "status": a.status,
                "source_path": a.source_path,
                "coverage": a.coverage,
                "followers": (a.data or {}).get("followers"),
            }
            for a in accounts
        ],
        "content_count": len(rows),
        "formats": dict(formats.most_common()),
        "lanes": {lane: lanes.get(lane, 0) for lane in LANES},
        "metrics": metric_summary,
        "latest_published_at": max(published).isoformat() if published else None,
        "earliest_published_at": min(published).isoformat() if published else None,
        "fingerprint": fingerprint,
        "evidence_basis": "recorded platform_content rows for this platform only",
        "cross_platform_data_used": False,
        "generated_at": _now().isoformat(),
    }
    if persist:
        existing = list(
            (
                await db.scalars(
                    select(CompletionRecord).where(
                        CompletionRecord.user_id == user_id,
                        CompletionRecord.kind == DNA_KIND,
                        CompletionRecord.key == platform,
                    )
                )
            ).all()
        )
        snapshot["version"] = len(existing) + 1
        db.add(
            CompletionRecord(
                user_id=user_id,
                kind=DNA_KIND,
                key=platform,
                status="active",
                origin="platform",
                numeric_value=float(len(rows)),
                payload=snapshot,
            )
        )
        await db.flush()
    return snapshot


async def latest_platform_dna(db, user_id: str, platform: str) -> dict | None:
    platform = (platform or "").lower()
    _spec(platform)
    row = await db.scalar(
        select(CompletionRecord)
        .where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == DNA_KIND,
            CompletionRecord.key == platform,
        )
        .order_by(CompletionRecord.created_at.desc())
    )
    return dict(row.payload or {}) if row else None


async def evidence_lane(
    db, user_id: str, platform: str, lane: str = "own", limit: int = 25
) -> dict:
    platform = (platform or "").lower()
    _spec(platform)
    lane = lane if lane in LANES else "own"
    rows = await _platform_rows(db, user_id, platform, lane)
    items = [_row_item(r) for r in rows[: max(1, min(limit, 100))]]
    return {
        "platform": platform,
        "lane": lane,
        "scope_key": f"evidence:{platform}:{lane}",
        "count": len(rows),
        "items": items,
        "cross_platform_data_used": False,
        "truthful_empty": len(rows) == 0,
        "note": (
            "No recorded evidence for this platform/lane; lanes are never "
            "filled from another platform."
            if not rows
            else "Recorded rows for this platform/lane only."
        ),
    }


def daily3_lane_scope(platform: str) -> dict:
    """Pure scoping contract a Daily 3 run for one platform must obey."""
    platform = (platform or "").lower()
    _spec(platform)
    return {
        "platform": platform,
        "account_key": f"{platform}:default",
        "dna_scope_key": f"platform:{platform}",
        "lanes": {lane: f"daily3:{platform}:{lane}" for lane in LANES},
        "evidence_scope_keys": {lane: f"evidence:{platform}:{lane}" for lane in LANES},
        "isolation": [
            "DNA snapshot, evidence and package cache are keyed by platform",
            "own/leader/trend lanes never substitute another platform's rows",
            "empty lane stays empty/blocked, never backfilled cross-platform",
        ],
        "cross_platform_data_used": False,
    }


async def daily3_lane_evidence(db, user_id: str, platform: str, limit_per_lane: int = 25) -> dict:
    scope = daily3_lane_scope(platform)
    lanes = {
        lane: await evidence_lane(db, user_id, platform, lane, limit_per_lane) for lane in LANES
    }
    return {
        **scope,
        "dna": await latest_platform_dna(db, user_id, platform),
        "evidence": lanes,
        "blocked_lanes": [lane for lane, bundle in lanes.items() if bundle["count"] == 0],
    }


async def record_daily3_package(db, user_id: str, platform: str, day: str, package: dict) -> dict:
    platform = (platform or "").lower()
    _spec(platform)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""):
        raise AppError("INVALID_DAY", "day must be YYYY-MM-DD", 422)
    key = f"{platform}:{day}"
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == DAILY3_KIND,
            CompletionRecord.key == key,
        )
    )
    payload = {
        "platform": platform,
        "day": day,
        "scope": daily3_lane_scope(platform),
        "package": package,
        "recorded_at": _now().isoformat(),
    }
    if row is None:
        row = CompletionRecord(
            user_id=user_id,
            kind=DAILY3_KIND,
            key=key,
            status="active",
            origin="platform",
            payload=payload,
        )
        db.add(row)
    else:
        row.payload = payload
    await db.flush()
    return payload


async def get_daily3_package(db, user_id: str, platform: str, day: str) -> dict | None:
    platform = (platform or "").lower()
    _spec(platform)
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == DAILY3_KIND,
            CompletionRecord.key == f"{platform}:{day}",
        )
    )
    return dict(row.payload or {}) if row else None


async def platform_isolation_summary(db, user_id: str) -> dict:
    summary = {}
    for platform in PLATFORMS:
        rows = await _platform_rows(db, user_id, platform)
        accounts = list(
            (
                await db.scalars(
                    select(PlatformAccount).where(
                        PlatformAccount.user_id == user_id, PlatformAccount.platform == platform
                    )
                )
            ).all()
        )
        summary[platform] = {
            "accounts": len(accounts),
            "content": len(rows),
            "lanes": {lane: sum(1 for r in rows if r.lane == lane) for lane in LANES},
        }
    return {"platforms": summary, "cross_platform_data_used": False}


# --------------------------------------------------------------------------
# F004 voice steering completion + F142 voice interaction (env-gated)
# --------------------------------------------------------------------------


def _transcription_route(env: dict | None = None) -> tuple[str, str, str]:
    url = _env("VOICE_TRANSCRIPTION_API_URL", env) or _env("TRANSCRIPTION_API_URL", env)
    key = _env("VOICE_TRANSCRIPTION_API_KEY", env) or _env("TRANSCRIPTION_API_KEY", env)
    model = _env("VOICE_TRANSCRIPTION_MODEL", env) or _env("TRANSCRIPTION_MODEL", env)
    if not url and _env("OPENAI_API_KEY", env):
        base = (_env("OPENAI_BASE_URL", env) or "https://api.openai.com/v1").rstrip("/")
        url, key = f"{base}/audio/transcriptions", key or _env("OPENAI_API_KEY", env)
        model = model or "whisper-1"
    return url, key, model


def _tts_route(env: dict | None = None) -> tuple[str, str, str, str]:
    url = _env("VOICE_TTS_API_URL", env)
    key = _env("VOICE_TTS_API_KEY", env)
    model = _env("VOICE_TTS_MODEL", env)
    voice = _env("VOICE_TTS_VOICE", env) or "alloy"
    if not url and _env("OPENAI_API_KEY", env):
        base = (_env("OPENAI_BASE_URL", env) or "https://api.openai.com/v1").rstrip("/")
        url, key = f"{base}/audio/speech", key or _env("OPENAI_API_KEY", env)
        model = model or "tts-1"
    return url, key, model, voice


def voice_status(env: dict | None = None) -> dict:
    t_url, _t_key, t_model = _transcription_route(env)
    s_url, _s_key, s_model, voice = _tts_route(env)
    return {
        "transcription": {
            "configured": bool(t_url),
            "model": t_model or None,
            "env": [
                "VOICE_TRANSCRIPTION_API_URL",
                "VOICE_TRANSCRIPTION_API_KEY",
                "VOICE_TRANSCRIPTION_MODEL",
                "(fallbacks: TRANSCRIPTION_API_URL/KEY/MODEL, OPENAI_API_KEY)",
            ],
            "local_path": "existing local Whisper upload transcription remains available",
        },
        "tts": {
            "configured": bool(s_url),
            "model": s_model or None,
            "voice": voice,
            "env": [
                "VOICE_TTS_API_URL",
                "VOICE_TTS_API_KEY",
                "VOICE_TTS_MODEL",
                "VOICE_TTS_VOICE",
                "(fallback: OPENAI_API_KEY)",
            ],
        },
        "steering_merge": True,
        "intent_parsing": "deterministic_keyword",
        "note": "Unconfigured voice providers return honest 503 envelopes; "
        "no transcript or audio is fabricated.",
    }


def merge_voice_steering(
    instruction: str = "",
    voice_transcript: str = "",
    chips: list | None = None,
    elements: list | None = None,
) -> dict:
    """Merge free text + voice transcript + chips into one steering request.

    Combined-instruction format matches app/services/versions.py iterate():
    ``instruction + "\\nVoice steering: " + transcript``.
    """
    instruction = (instruction or "").strip()
    transcript = " ".join((voice_transcript or "").split())
    seen: list[str] = []
    for chip in chips or []:
        chip = str(chip).strip()
        if chip and chip not in seen:
            seen.append(chip)
    valid_chips, rejected = seen, []
    if elements:
        try:
            from app.services.engine_policy import CHIPS

            allowed = {c for element in elements for c in CHIPS.get(element, [])}
            if allowed:
                valid_chips = [c for c in seen if c in allowed]
                rejected = [c for c in seen if c not in allowed]
        except Exception:
            pass
    if instruction and transcript:
        combined = instruction + "\nVoice steering: " + transcript
    else:
        combined = instruction or transcript
    suggested: dict = {}
    if transcript and elements:
        try:
            from app.services.steering import canonical_directions

            suggested = canonical_directions(transcript, list(elements))
        except Exception:
            suggested = {}
    return {
        "instruction": instruction,
        "voice_transcript": transcript,
        "combined_instruction": combined,
        "chips": valid_chips,
        "rejected_chips": rejected,
        "elements": list(elements or []),
        "suggested_chips_from_voice": suggested,
        "sources": [
            s
            for s, present in (
                ("text", bool(instruction)),
                ("voice", bool(transcript)),
                ("chips", bool(valid_chips)),
            )
            if present
        ],
        "empty": not combined and not valid_chips,
    }


_INTENT_PATTERNS = [
    ("generate_daily3", r"\b(daily\s*3|daily three|aaj ke ideas|today'?s ideas)\b"),
    ("explain", r"\b(why|explain|kyun|kiun|reason)\b"),
    ("save", r"\b(save|bookmark|pasand|keep this)\b"),
    ("schedule", r"\b(schedule|kal|tomorrow|post (it|this) (on|at))\b"),
    ("iterate", r"\b(make|change|shorter|simpler|rewrite|redo|badlo|chota|asaan)\b"),
]
_AMBIGUOUS = re.compile(
    r"\b(maybe|whatever|something|anything|kuch bhi|jo bhi|pata nahi|not sure)\b", re.IGNORECASE
)


def parse_voice_intent(transcript: str, elements: list | None = None) -> dict:
    text = " ".join((transcript or "").split())
    lowered = text.lower()
    intent, matched = "steer", None
    for name, pattern in _INTENT_PATTERNS:
        if re.search(pattern, lowered):
            intent, matched = name, pattern
            break
    ambiguous = bool(_AMBIGUOUS.search(lowered)) or len(text.split()) < 2
    merged = merge_voice_steering("", text, [], elements)
    return {
        "transcript": text,
        "intent": "clarify" if ambiguous and intent == "steer" else intent,
        "requires_clarification": ambiguous,
        "clarification_question": (
            "What should I change or create from that?" if ambiguous else None
        ),
        "matched_pattern": matched,
        "suggested_chips_from_voice": merged["suggested_chips_from_voice"],
        "method": "deterministic_keyword",
        "confidence_calibrated": False,
    }


async def transcribe_voice(
    audio: bytes,
    *,
    filename: str = "voice.webm",
    content_type: str = "audio/webm",
    env: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict:
    url, key, model = _transcription_route(env)
    if not url:
        return {
            "available": False,
            "status": "unavailable",
            "http_status": 503,
            "transcript": None,
            "message": "Voice transcription is not configured (set "
            "VOICE_TRANSCRIPTION_API_URL or OPENAI_API_KEY); "
            "use the existing local upload transcription or "
            "send a transcript. Nothing was fabricated.",
            "fabricated": False,
        }
    if not audio:
        return {
            "available": False,
            "status": "invalid_request",
            "http_status": 422,
            "transcript": None,
            "message": "audio payload is empty",
            "fabricated": False,
        }
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    data = {"model": model} if model else {}
    own_client = client is None
    http = client or httpx.AsyncClient(transport=transport, timeout=_timeout(env))
    try:
        response = await http.post(
            url, headers=headers, data=data, files={"file": (filename, audio, content_type)}
        )
    except httpx.HTTPError as exc:
        return {
            "available": False,
            "status": "provider_error",
            "http_status": 502,
            "transcript": None,
            "message": f"Transcription provider unreachable: {type(exc).__name__}",
            "fabricated": False,
        }
    finally:
        if own_client:
            await http.aclose()
    if response.status_code >= 400:
        return {
            "available": False,
            "status": "provider_error",
            "http_status": 429 if response.status_code == 429 else 502,
            "transcript": None,
            "message": f"Transcription provider failed (HTTP {response.status_code})",
            "detail": {"provider_status": response.status_code},
            "fabricated": False,
        }
    try:
        body = response.json()
    except ValueError:
        body = {}
    text = str(body.get("text") or "").strip()
    if not text:
        return {
            "available": False,
            "status": "provider_error",
            "http_status": 502,
            "transcript": None,
            "message": "Transcription provider returned no text",
            "fabricated": False,
        }
    return {
        "available": True,
        "status": "ok",
        "http_status": 200,
        "transcript": text,
        "model": model or None,
        "language": body.get("language"),
        "fabricated": False,
    }


async def synthesize_voice(
    text: str,
    *,
    env: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict:
    """Env-gated TTS. Returns base64 audio; honest 503 when unconfigured."""
    import base64

    text = " ".join((text or "").split())[:1000]
    url, key, model, voice = _tts_route(env)
    if not text:
        return {
            "available": False,
            "status": "invalid_request",
            "http_status": 422,
            "message": "text is required",
            "fabricated": False,
        }
    if not url:
        return {
            "available": False,
            "status": "unavailable",
            "http_status": 503,
            "message": "Text-to-speech is not configured (set VOICE_TTS_API_URL "
            "or OPENAI_API_KEY); no audio was fabricated.",
            "fabricated": False,
        }
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    own_client = client is None
    http = client or httpx.AsyncClient(transport=transport, timeout=_timeout(env))
    try:
        response = await http.post(
            url, headers=headers, json={"model": model or "tts-1", "voice": voice, "input": text}
        )
    except httpx.HTTPError as exc:
        return {
            "available": False,
            "status": "provider_error",
            "http_status": 502,
            "message": f"TTS provider unreachable: {type(exc).__name__}",
            "fabricated": False,
        }
    finally:
        if own_client:
            await http.aclose()
    if response.status_code >= 400:
        return {
            "available": False,
            "status": "provider_error",
            "http_status": 429 if response.status_code == 429 else 502,
            "message": f"TTS provider failed (HTTP {response.status_code})",
            "detail": {"provider_status": response.status_code},
            "fabricated": False,
        }
    content_type = response.headers.get("content-type", "audio/mpeg")
    if "json" in content_type:
        try:
            body = response.json()
        except ValueError:
            body = {}
        if body.get("audio_url"):
            return {
                "available": True,
                "status": "ok",
                "http_status": 200,
                "audio_url": body["audio_url"],
                "model": model or None,
                "voice": voice,
                "fabricated": False,
            }
        return {
            "available": False,
            "status": "provider_error",
            "http_status": 502,
            "message": "TTS provider returned JSON without audio_url",
            "fabricated": False,
        }
    return {
        "available": True,
        "status": "ok",
        "http_status": 200,
        "audio_base64": base64.b64encode(response.content).decode(),
        "content_type": content_type,
        "bytes": len(response.content),
        "model": model or None,
        "voice": voice,
        "fabricated": False,
    }


# --------------------------------------------------------------------------
# F142 generated social graphics: deterministic SVG templates from recorded
# brand/DNA data only. No raster imagery, no invented numbers, always
# labelled as generated.
# --------------------------------------------------------------------------

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
GRAPHIC_TEMPLATES = ("quote_card", "stat_card", "dna_card")


def _color(value: Any, default: str) -> str:
    return value if isinstance(value, str) and _HEX.match(value.strip()) else default


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _wrapped_lines(text: str, width_chars: int, max_lines: int) -> list[str]:
    lines = textwrap.wrap(" ".join(str(text or "").split()), width=max(8, width_chars)) or [""]
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(" .") + "…"
    return lines


def render_social_graphic(
    *,
    template: str = "quote_card",
    headline: str = "",
    subtext: str = "",
    brand_name: str = "",
    handle: str = "",
    platform: str = "",
    stats: list[dict] | None = None,
    colors: dict | None = None,
    width: int = 1080,
    height: int = 1080,
    env: dict | None = None,
) -> dict:
    if not _env_bool("GRAPHICS_GENERATION_ENABLED", True, env):
        raise AppError(
            "GRAPHICS_DISABLED",
            "Generated graphics are disabled (GRAPHICS_GENERATION_ENABLED)",
            503,
        )
    if template not in GRAPHIC_TEMPLATES:
        raise AppError(
            "GRAPHIC_TEMPLATE_UNKNOWN", f"template must be one of {GRAPHIC_TEMPLATES}", 422
        )
    width = max(320, min(int(width or 1080), 2160))
    height = max(320, min(int(height or 1080), 2160))
    stats = [
        s
        for s in (stats or [])
        if isinstance(s, dict) and str(s.get("label", "")).strip() and s.get("value") is not None
    ][:4]
    if template == "stat_card" and not stats:
        raise AppError(
            "GRAPHIC_STATS_REQUIRED",
            "stat_card needs recorded stats; numbers are never invented",
            422,
        )
    if not str(headline or "").strip() and not stats:
        raise AppError("GRAPHIC_HEADLINE_REQUIRED", "headline (or recorded stats) is required", 422)
    colors = colors or {}
    bg = _color(colors.get("background"), "#111827")
    fg = _color(colors.get("foreground"), "#F9FAFB")
    accent = _color(colors.get("accent"), "#F59E0B")
    muted = _color(colors.get("muted"), "#9CA3AF")

    margin = round(width * 0.08)
    headline_size = max(28, round(width * 0.062))
    sub_size = max(18, round(width * 0.032))
    small_size = max(14, round(width * 0.024))
    chars = max(12, int((width - 2 * margin) / (headline_size * 0.52)))
    headline_lines = _wrapped_lines(headline, chars, 5)
    sub_lines = _wrapped_lines(subtext, chars * 2, 3) if subtext else []

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img">',
        f"<title>{_esc(headline or brand_name or 'Generated graphic')}</title>",
        f'<rect width="{width}" height="{height}" fill="{bg}"/>',
        f'<rect x="{margin}" y="{margin}" width="{round(width * 0.12)}" '
        f'height="{max(6, round(height * 0.008))}" fill="{accent}"/>',
    ]
    y = margin + round(height * 0.14)
    if brand_name or handle:
        brand_line = " · ".join(x for x in [brand_name, handle] if x)
        parts.append(
            f'<text x="{margin}" y="{y}" font-family="Arial, sans-serif" '
            f'font-size="{small_size}" fill="{muted}">{_esc(brand_line)}</text>'
        )
        y += round(height * 0.05)
    for line in headline_lines:
        parts.append(
            f'<text x="{margin}" y="{y}" font-family="Arial, sans-serif" '
            f'font-weight="bold" font-size="{headline_size}" fill="{fg}">'
            f"{_esc(line)}</text>"
        )
        y += round(headline_size * 1.18)
    y += round(height * 0.02)
    for line in sub_lines:
        parts.append(
            f'<text x="{margin}" y="{y}" font-family="Arial, sans-serif" '
            f'font-size="{sub_size}" fill="{muted}">{_esc(line)}</text>'
        )
        y += round(sub_size * 1.35)
    if stats:
        y += round(height * 0.04)
        col_w = (width - 2 * margin) / max(1, len(stats))
        value_size = max(24, round(width * 0.05))
        for index, stat in enumerate(stats):
            x = margin + index * col_w
            parts.append(
                f'<text x="{round(x)}" y="{y}" font-family="Arial, sans-serif" '
                f'font-weight="bold" font-size="{value_size}" fill="{accent}">'
                f"{_esc(stat['value'])}</text>"
            )
            parts.append(
                f'<text x="{round(x)}" y="{y + round(value_size * 0.9)}" '
                f'font-family="Arial, sans-serif" font-size="{small_size}" '
                f'fill="{muted}">{_esc(stat["label"])}</text>'
            )
    footer_bits = [b for b in [platform, "Generated graphic"] if b]
    parts.append(
        f'<text x="{margin}" y="{height - margin}" font-family="Arial, sans-serif" '
        f'font-size="{small_size}" fill="{muted}">'
        f"{_esc(' · '.join(footer_bits))}</text>"
    )
    parts.append("</svg>")
    svg = "".join(parts)
    return {
        "svg": svg,
        "mime_type": "image/svg+xml",
        "template": template,
        "width": width,
        "height": height,
        "generated": True,
        "label": "Generated graphic",
        "deterministic": True,
        "data_used": [
            k
            for k, v in (
                ("headline", headline),
                ("subtext", subtext),
                ("brand_name", brand_name),
                ("handle", handle),
                ("platform", platform),
                ("stats", stats),
            )
            if v
        ],
        "sha256": hashlib.sha256(svg.encode()).hexdigest(),
        "note": "Deterministic template from supplied recorded data only; "
        "no photographic or AI imagery, no invented metrics.",
    }


def graphic_from_dna(
    snapshot: dict,
    *,
    brand_name: str = "",
    handle: str = "",
    headline: str = "",
    colors: dict | None = None,
) -> dict:
    """DNA card built only from values present in a recorded DNA snapshot."""
    stats: list[dict] = []
    if snapshot.get("content_count") is not None:
        stats.append({"label": "recorded posts", "value": snapshot["content_count"]})
    formats = snapshot.get("formats") or {}
    if formats:
        top = max(formats.items(), key=lambda kv: kv[1])
        stats.append({"label": "top format", "value": top[0]})
    followers = next(
        (
            a.get("followers")
            for a in snapshot.get("accounts") or []
            if a.get("followers") is not None
        ),
        None,
    )
    if followers is not None:
        stats.append({"label": "followers (recorded)", "value": followers})
    views = (snapshot.get("metrics") or {}).get("views") or {}
    if views.get("median") is not None:
        stats.append({"label": "median views (recorded)", "value": int(views["median"])})
    platform = snapshot.get("platform", "")
    return render_social_graphic(
        template="dna_card",
        headline=headline or (f"{platform.title()} Creator DNA" if platform else "Creator DNA"),
        subtext="From recorded platform data only.",
        brand_name=brand_name,
        handle=handle,
        platform=platform,
        stats=stats,
        colors=colors,
    )
