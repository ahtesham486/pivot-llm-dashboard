"""Temporary, opt-in diagnostics for the initial creator integration flow."""

import json
import re
from time import perf_counter
from urllib.parse import parse_qsl
from uuid import uuid4

import structlog

from app.core.config import get_settings

PREFIXES = (
    "auth", "me", "users/me", "questionnaire", "onboarding", "creator",
    "instagram", "platforms", "influencers", "analysis", "jobs", "recommendations",
    "content-ideas", "steering-chips", "steering-preferences", "workspace",
    "reels", "deep-dive", "memory", "daily3", "sources",
)
_MISSING = object()
SENSITIVE = {
    "password", "pass", "old_password", "new_password", "current_password",
    "password_confirmation", "access_token", "refresh_token", "token", "id_token",
    "authorization", "cookie", "cookies", "set_cookie", "api_key", "admin_key",
    "client_secret", "app_secret", "secret", "encrypted_token", "state", "code",
    "authorization_url", "signed_request", "session_id", "session_token",
}


def enabled():
    return get_settings().api_debug_logging


def initial_path(path):
    if not path.startswith("/api/v1/"):
        return False
    route = path[len("/api/v1/"):]
    return any(route == p or route.startswith(p + "/") for p in PREFIXES)


def initial_job(run):
    if run.kind == "engine":
        return run.context.get("action") in {
            "daily3", "ingest_content", "caption_extract", "content_understanding",
            "identity_refresh", "metrics_sync", "metrics_refresh", "bootstrap",
            "instagram_sync", "source_refresh", "metadata_discovery", "content_contrasting",
        }
    return run.kind in {
        "profile", "reels", "influencer", "influencer_add", "influencer_select",
        "suggest", "recommendations", "memory", "regenerate", "deep_dive",
    }


def redact(value, *, error_object=False):
    if isinstance(value, dict):
        return {
            str(k): (
                redact(v) if str(k) == "code" and error_object
                else "[REDACTED]" if secret_key(str(k))
                else redact(v, error_object=str(k) == "error")
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}", "[REDACTED]", value)
        value = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~-]+", "Bearer [REDACTED]", value)
        value = re.sub(
            r"(?i)([?&](?:access_token|refresh_token|token|code|state|api_key|session_id)=)[^&#\s]+",
            r"\1[REDACTED]", value,
        )
        value = re.sub(
            r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b",
            "[REDACTED JWT]", value,
        )
        return value
    return value


def secret_key(key):
    key = key.lower().replace("-", "_")
    return key in SENSITIVE or key.endswith(("_token", "_secret", "_password", "_api_key", "_cookies"))


def emit(event, body=_MISSING, *, force=False, **fields):
    """Full JSON in numbered chunks: no silent response truncation in Docker logs."""
    if not force and not enabled():
        return
    try:
        logger = structlog.get_logger()
        fields = redact(fields)
        logger.info(event, **fields)
        if body is not _MISSING:
            encoded = json.dumps(redact(body), ensure_ascii=False, default=str)
            size = get_settings().api_debug_log_chunk_chars
            chunks = [encoded[i:i + size] for i in range(0, len(encoded), size)]
            for index, chunk in enumerate(chunks, 1):
                logger.info(
                    event + "_body", **fields, part=index, parts=len(chunks), data=chunk,
                )
    except Exception:
        # Diagnostics must never change an API response or a durable job outcome.
        pass


def log_path(path):
    return re.sub(r"(/(?:auth/session|instagram/data-deletion/status)/)[^/]+", r"\1[REDACTED]", path)


class APIAccessLogging:
    """Metadata-only access log for every API request.

    This is deliberately separate from ``APIDebugLogging``.  Access logs are
    safe to keep enabled in production (method/path/status/duration/request
    id only), while debug payload capture remains explicit and opt-in.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or not get_settings().api_access_logging
            or not scope.get("path", "").startswith("/api/v1/")
        ):
            return await self.app(scope, receive, send)

        state = scope.setdefault("state", {})
        request_id = state.setdefault("request_id", str(uuid4()))
        path = log_path(scope["path"])
        started = perf_counter()
        status = None
        response_bytes = 0

        async def send_logged(message):
            nonlocal status, response_bytes
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                response_bytes += len(message.get("body", b""))
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                emit(
                    "api_access_completed",
                    force=True,
                    request_id=request_id,
                    method=scope["method"],
                    path=path,
                    status_code=status,
                    duration_ms=round((perf_counter() - started) * 1000, 2),
                    response_bytes=response_bytes,
                )

        try:
            await self.app(scope, receive, send_logged)
        except Exception as exc:
            emit(
                "api_access_exception",
                force=True,
                request_id=request_id,
                method=scope["method"],
                path=path,
                status_code=status or 500,
                duration_ms=round((perf_counter() - started) * 1000, 2),
                error_type=type(exc).__name__,
            )
            raise


class APIDebugLogging:
    """ASGI tee: forward original messages unchanged, never consume response iterators."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not enabled() or not initial_path(scope["path"]):
            return await self.app(scope, receive, send)
        state = scope.setdefault("state", {})
        request_id = state.setdefault("request_id", str(uuid4()))
        path = log_path(scope["path"])
        headers = dict(scope.get("headers", []))
        fields = {"request_id": request_id, "method": scope["method"], "path": path}
        emit(
            "api_debug_request", body=dict(parse_qsl(scope.get("query_string", b"").decode("utf-8", "replace"))),
            **fields, origin=headers.get(b"origin", b"").decode("utf-8", "replace"),
        )
        request_json = b"json" in headers.get(b"content-type", b"").lower()
        request_body = bytearray()
        response_body = bytearray()
        response_json = False
        status = None
        response_bytes = 0
        started = perf_counter()

        async def receive_logged():
            message = await receive()
            if message["type"] == "http.request" and request_json:
                request_body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    try:
                        body = json.loads(request_body)
                    except (ValueError, UnicodeDecodeError):
                        body = {"omitted": "invalid JSON", "bytes": len(request_body)}
                    emit("api_debug_request_payload", body=body, **fields)
            return message

        async def send_logged(message):
            nonlocal response_json, status, response_bytes
            if message["type"] == "http.response.start":
                status = message["status"]
                response_headers = dict(message.get("headers", []))
                content_type = response_headers.get(b"content-type", b"").decode("latin-1")
                response_json = "json" in content_type.lower()
                emit("api_debug_response_started", **fields, status_code=status, content_type=content_type)
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                response_bytes += len(chunk)
                if response_json:
                    response_body.extend(chunk)
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                body = _MISSING
                if response_json:
                    try:
                        body = json.loads(response_body)
                    except (ValueError, UnicodeDecodeError):
                        body = {"omitted": "invalid JSON", "bytes": len(response_body)}
                emit(
                    "api_debug_response", body=body, **fields, status_code=status,
                    duration_ms=round((perf_counter() - started) * 1000, 2),
                    response_bytes=response_bytes, has_body=response_bytes > 0,
                    body_logged=response_json, body_omission=None if response_json else "non-JSON/stream/file",
                )

        try:
            await self.app(scope, receive_logged, send_logged)
        except Exception as exc:
            emit("api_debug_exception", **fields, status_code=status, error_type=type(exc).__name__)
            raise
