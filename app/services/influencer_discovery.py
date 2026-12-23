"""OpenAI web-search backed Instagram leader discovery helpers."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlparse

RESERVED_HANDLES = {
    "explore",
    "reels",
    "reel",
    "stories",
    "accounts",
    "direct",
    "p",
    "tv",
    "tags",
    "tag",
    "about",
    "developer",
    "legal",
    "privacy",
    "safety",
    "nametag",
    "popular",
    "directory",
    "web",
    "graphql",
    "api",
    "share",
    "s",
}

# Exact public profile path: /username or /username/
_PROFILE_PATH = re.compile(r"^/([A-Za-z0-9._]{1,30})/?$")
_HANDLE_IN_TEXT = re.compile(
    r"(?:https?://(?:www\.)?instagram\.com/|@)([A-Za-z0-9._]{1,30})",
    re.IGNORECASE,
)


def normalize_handle(value: str | None) -> str | None:
    if not value:
        return None
    handle = unquote(str(value)).strip().lstrip("@").strip("/")
    handle = handle.split("?")[0].split("#")[0]
    if not handle or not re.fullmatch(r"[A-Za-z0-9._]{1,30}", handle):
        return None
    lowered = handle.lower()
    if lowered in RESERVED_HANDLES or lowered.endswith(".php"):
        return None
    return handle


def handle_from_instagram_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parsed = urlparse(str(url).strip())
    except ValueError:
        return None
    host = (parsed.netloc or "").lower()
    if host not in {"instagram.com", "www.instagram.com"}:
        return None
    match = _PROFILE_PATH.match(parsed.path or "")
    if not match:
        return None
    return normalize_handle(match.group(1))


def extract_instagram_handles(*chunks: str) -> list[str]:
    """Deduped handles from citation URLs and free text, preserving order."""
    found: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        if not chunk:
            continue
        text = str(chunk)
        for match in _HANDLE_IN_TEXT.finditer(text):
            handle = normalize_handle(match.group(1))
            if not handle:
                continue
            key = handle.lower()
            if key in seen:
                continue
            seen.add(key)
            found.append(handle)
        # Also accept bare URLs that the regex above already covers; keep path-only scan.
        for raw in re.findall(r"https?://(?:www\.)?instagram\.com/[^\s)\"']+", text, flags=re.I):
            handle = handle_from_instagram_url(raw.rstrip(".,);]"))
            if not handle:
                continue
            key = handle.lower()
            if key in seen:
                continue
            seen.add(key)
            found.append(handle)
    return found


def discovery_search_prompt(questionnaire: dict, *, current_year: int) -> str:
    audience = questionnaire.get("target_audience") or {}
    niche = str(questionnaire.get("niche") or "").strip()
    sub = str(questionnaire.get("sub_niche") or "").strip()
    category = str(questionnaire.get("category") or "").strip()
    location = str(audience.get("location") or "").strip()
    language = str(audience.get("language") or "").strip()
    topics = ", ".join(x for x in (niche, sub, category) if x) or "creator education"
    locale = " ".join(x for x in (location, language) if x) or "English"
    # Instagram.com itself is poorly indexed; ranking directories / public lists are the
    # reliable web_search sources. The model must copy handles that appear in those sources.
    return (
        f"Using web search, find real public Instagram creators for {topics} "
        f"aimed at {locale} audiences (year {current_year}). "
        "Search influencer ranking sites and public lists "
        "(StarNgage, HypeAuditor, Modash, Heepsy, CollabIn, Afluencer, etc.). "
        "For each creator that appears in those sources, output one line exactly like:\n"
        "https://www.instagram.com/USERNAME/\n"
        "Give 8 lines. Only use usernames that appear in the sources — never invent handles. "
        "Prefer individual creators over brands or celebrity gossip pages when the niche fits. "
        "Exclude /reel/, /p/, /tags/, /explore/, and non-Instagram links."
    )
