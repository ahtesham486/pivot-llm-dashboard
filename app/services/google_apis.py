"""Google API access for brand discovery (env-gated, honest failures).

When keys are absent every call raises 503 GOOGLE_NOT_CONFIGURED — the system
never invents brand/trend results. Uses the shared pooled HTTP client.
"""

from app.core.config import get_settings
from app.core.errors import AppError
from app.services.http_pool import get_http_client


def google_status() -> dict:
    s = get_settings()
    return {
        "custom_search": bool(s.google_api_key.get_secret_value() and s.google_custom_search_cx),
        "youtube": bool(
            s.google_youtube_api_key.get_secret_value() or s.google_api_key.get_secret_value()
        ),
        "places": bool(
            s.google_places_api_key.get_secret_value() or s.google_api_key.get_secret_value()
        ),
        "oauth_configured": bool(s.google_oauth_client_id),
    }


def _require(ok: bool, what: str):
    if not ok:
        raise AppError(
            "GOOGLE_NOT_CONFIGURED",
            f"Google {what} is not configured (set the GOOGLE_* env vars); "
            "no results have been fabricated",
            503,
        )


async def custom_search(query: str, limit: int = 10) -> list[dict]:
    s = get_settings()
    _require(google_status()["custom_search"], "Custom Search")
    client = await get_http_client()
    r = await client.get(
        "https://www.googleapis.com/customsearch/v1",
        params={
            "key": s.google_api_key.get_secret_value(),
            "cx": s.google_custom_search_cx,
            "q": query,
            "num": max(1, min(limit, 10)),
        },
        timeout=30,
    )
    if r.status_code >= 400:
        raise AppError("GOOGLE_API_ERROR", f"Custom Search failed (HTTP {r.status_code})", 502)
    return [
        {"title": i.get("title"), "link": i.get("link"), "snippet": i.get("snippet"),
         "source": "google_custom_search"}
        for i in (r.json().get("items") or [])
    ]


async def youtube_search(query: str, limit: int = 10) -> list[dict]:
    s = get_settings()
    _require(google_status()["youtube"], "YouTube Data API")
    key = s.google_youtube_api_key.get_secret_value() or s.google_api_key.get_secret_value()
    client = await get_http_client()
    r = await client.get(
        "https://www.googleapis.com/youtube/v3/search",
        params={"key": key, "q": query, "part": "snippet", "type": "video",
                "maxResults": max(1, min(limit, 25)), "order": "viewCount"},
        timeout=30,
    )
    if r.status_code >= 400:
        raise AppError("GOOGLE_API_ERROR", f"YouTube search failed (HTTP {r.status_code})", 502)
    out = []
    for i in r.json().get("items") or []:
        vid = (i.get("id") or {}).get("videoId")
        sn = i.get("snippet") or {}
        out.append(
            {"video_id": vid, "title": sn.get("title"), "channel": sn.get("channelTitle"),
             "published_at": sn.get("publishedAt"),
             "url": f"https://www.youtube.com/watch?v={vid}" if vid else None,
             "source": "youtube_data_api", "lane": "trend", "platform": "youtube"}
        )
    return out


async def places_search(query: str, limit: int = 10) -> list[dict]:
    s = get_settings()
    _require(google_status()["places"], "Places API")
    key = s.google_places_api_key.get_secret_value() or s.google_api_key.get_secret_value()
    client = await get_http_client()
    r = await client.get(
        "https://maps.googleapis.com/maps/api/place/textsearch/json",
        params={"key": key, "query": query},
        timeout=30,
    )
    if r.status_code >= 400:
        raise AppError("GOOGLE_API_ERROR", f"Places search failed (HTTP {r.status_code})", 502)
    return [
        {"name": i.get("name"), "address": i.get("formatted_address"),
         "place_id": i.get("place_id"), "rating": i.get("rating"),
         "source": "google_places"}
        for i in (r.json().get("results") or [])[:limit]
    ]
