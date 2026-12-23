import json

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.core import debug_logging
from app.core.config import get_settings
from app.core.debug_logging import APIDebugLogging, redact


@pytest.fixture
def debug_app(monkeypatch):
    monkeypatch.setenv("API_DEBUG_LOGGING", "true")
    monkeypatch.setenv("API_DEBUG_LOG_CHUNK_CHARS", "500")
    get_settings.cache_clear()
    events = []

    class Logger:
        def info(self, event, **fields):
            events.append({"event": event, **fields})

    monkeypatch.setattr(debug_logging.structlog, "get_logger", lambda: Logger())
    app = FastAPI()
    app.add_middleware(APIDebugLogging)

    @app.post("/api/v1/influencers/suggest")
    async def suggest(request: Request):
        body = await request.json()
        return JSONResponse({"job_id": "job-test", "status": "queued", **body}, status_code=202)

    @app.get("/api/v1/jobs/job-test")
    async def result():
        return {"status": "completed", "result": {"candidates": [{"username": "coach"}], "text": "z" * 1800}}

    @app.get("/api/v1/creator/failure")
    async def failure():
        return JSONResponse({"error": {"code": "FEATURE_DISABLED", "message": "Disabled"}}, status_code=409)

    @app.get("/api/v1/workspace/stream")
    async def stream():
        async def chunks():
            yield b"data: first\n\n"
            yield b"data: second\n\n"
        return StreamingResponse(chunks(), media_type="text/event-stream")

    @app.get("/api/v1/plans")
    async def excluded():
        return {"plans": []}

    yield app, events
    get_settings.cache_clear()


async def test_logs_full_chunked_response_and_never_changes_payload(debug_app):
    app, events = debug_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/jobs/job-test")
    parts = [x for x in events if x["event"] == "api_debug_response_body"]
    assert len(parts) > 1
    assert [p["part"] for p in parts] == list(range(1, len(parts) + 1))
    assert json.loads("".join(p["data"] for p in parts)) == response.json()
    assert len({x["request_id"] for x in events}) == 1
    assert next(x for x in events if x["event"] == "api_debug_response")["status_code"] == 200


async def test_redacts_credentials_but_preserves_real_response_and_error_code(debug_app):
    app, events = debug_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/influencers/suggest?code=oauth-secret",
            json={"password": "private-pass", "access_token": "private-token", "nested": {"refresh_token": "refresh-secret"}},
            headers={"Authorization": "Bearer header-secret", "Cookie": "cookie-secret"},
        )
        await client.get("/api/v1/creator/failure")
    logged = json.dumps(events)
    for secret in ("oauth-secret", "private-pass", "private-token", "refresh-secret", "header-secret", "cookie-secret"):
        assert secret not in logged
    assert "FEATURE_DISABLED" in logged
    assert response.status_code == 202 and response.json()["password"] == "private-pass"


async def test_excludes_later_routes_and_can_disable_without_restarting_app(debug_app, monkeypatch):
    app, events = debug_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        await client.get("/api/v1/plans")
        assert not events
        monkeypatch.setenv("API_DEBUG_LOGGING", "false")
        get_settings.cache_clear()
        response = await client.get("/api/v1/jobs/job-test")
    assert response.status_code == 200 and not events


async def test_stream_is_forwarded_without_buffering_its_body(debug_app):
    app, events = debug_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/workspace/stream")
    assert response.content == b"data: first\n\ndata: second\n\n"
    assert not any(x["event"] == "api_debug_response_body" for x in events)
    assert next(x for x in events if x["event"] == "api_debug_response")["body_logged"] is False


def test_nested_secret_and_url_redaction():
    value = redact({"authorization_url": "https://example.test?code=secret", "text": "Bearer abc123", "error": {"code": "AUTH_REQUIRED"}})
    assert value["authorization_url"] == "[REDACTED]"
    assert value["text"] == "Bearer [REDACTED]"
    assert value["error"]["code"] == "AUTH_REQUIRED"
