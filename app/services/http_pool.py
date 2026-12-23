"""Process-wide shared outbound HTTP client.

Root-cause fix for multi-day slowdown: previously every LLM attempt created a
brand-new ``httpx.AsyncClient`` (new connection pool + TLS handshake per call,
no keepalive reuse). One bounded client per process is reused everywhere and
closed on shutdown. Tests may still inject their own client/transport.
"""

import asyncio

import httpx

from app.core.config import get_settings

_client: httpx.AsyncClient | None = None
_lock = asyncio.Lock()
_llm_semaphore: asyncio.Semaphore | None = None
_semaphore_limit: int | None = None


def _build() -> httpx.AsyncClient:
    s = get_settings()
    return httpx.AsyncClient(
        limits=httpx.Limits(
            max_connections=s.http_max_connections,
            max_keepalive_connections=s.http_max_keepalive,
            keepalive_expiry=s.http_keepalive_expiry_seconds,
        ),
        timeout=httpx.Timeout(s.llm_timeout_seconds, connect=30.0),
        follow_redirects=False,
    )


async def get_http_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        async with _lock:
            if _client is None or _client.is_closed:
                _client = _build()
    return _client


async def close_http_client() -> None:
    global _client
    client, _client = _client, None
    if client is not None and not client.is_closed:
        try:
            await client.aclose()
        except RuntimeError as exc:
            # A test runner or host shutdown can close the event loop that
            # created the pooled transport before the finalizer runs. The
            # process-wide reference is already cleared above, so do not let
            # stale transport cleanup fail the shutdown path.
            if "Event loop is closed" not in str(exc):
                raise


def llm_semaphore() -> asyncio.Semaphore:
    """Bound concurrent provider calls so a burst cannot exhaust sockets/DB."""
    global _llm_semaphore, _semaphore_limit
    limit = get_settings().llm_max_concurrency
    if _llm_semaphore is None or _semaphore_limit != limit:
        _llm_semaphore = asyncio.Semaphore(limit)
        _semaphore_limit = limit
    return _llm_semaphore
