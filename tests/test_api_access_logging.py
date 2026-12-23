import json

import httpx
from fastapi import FastAPI

from app.core import debug_logging
from app.core.config import get_settings
from app.core.debug_logging import APIAccessLogging


async def test_access_logging_records_safe_request_summary(monkeypatch):
    monkeypatch.setenv("API_ACCESS_LOGGING", "true")
    get_settings.cache_clear()
    events = []

    class Logger:
        def info(self, event, **fields):
            events.append({"event": event, **fields})

    monkeypatch.setattr(debug_logging.structlog, "get_logger", lambda: Logger())
    app = FastAPI()
    app.add_middleware(APIAccessLogging)

    @app.post("/api/v1/test")
    async def test_route():
        return {"ok": True, "secret": "must-not-be-logged"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/test?access_token=query-secret",
            json={"password": "body-secret"},
            headers={"Authorization": "Bearer header-secret"},
        )

    access = next(event for event in events if event["event"] == "api_access_completed")
    assert response.status_code == 200
    assert access["method"] == "POST"
    assert access["path"] == "/api/v1/test"
    assert access["status_code"] == 200
    assert access["duration_ms"] >= 0
    assert access["response_bytes"] > 0
    assert len(access["request_id"]) > 10
    assert all(secret not in json.dumps(events) for secret in ("query-secret", "body-secret", "header-secret", "must-not-be-logged"))
    get_settings.cache_clear()


async def test_access_logging_can_be_disabled(monkeypatch):
    monkeypatch.setenv("API_ACCESS_LOGGING", "false")
    get_settings.cache_clear()
    events = []

    class Logger:
        def info(self, event, **fields):
            events.append({"event": event, **fields})

    monkeypatch.setattr(debug_logging.structlog, "get_logger", lambda: Logger())
    app = FastAPI()
    app.add_middleware(APIAccessLogging)

    @app.get("/api/v1/test")
    async def test_route():
        return {"ok": True}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/test")

    assert response.status_code == 200
    assert events == []
    get_settings.cache_clear()
