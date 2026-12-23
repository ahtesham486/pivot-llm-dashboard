from unittest.mock import AsyncMock

import pytest

from app.core.body_limits import RequestBodyLimits
from app.core.config import get_settings


@pytest.mark.parametrize("declared", ["5000", "1", None])
async def test_oversized_json_is_rejected_even_with_false_or_missing_length(
    harness, monkeypatch, declared
):
    client, _, _ = harness
    monkeypatch.setenv("MAX_JSON_BODY_BYTES", "1024")
    get_settings.cache_clear()
    headers = {"Content-Type": "application/json"}
    if declared:
        headers["Content-Length"] = declared

    async def chunks():
        yield b'{"email":"'
        yield b"x" * 5000
        yield b'","password":"x"}'

    response = await client.post("/api/v1/auth/login", headers=headers, content=chunks())
    assert response.status_code == 413, response.text


async def test_invalid_upload_auth_is_rejected_before_body_is_read():
    application = AsyncMock()
    receive = AsyncMock(side_effect=AssertionError("Unauthenticated upload body was read"))
    send = AsyncMock()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/uploads",
        "headers": [
            (b"content-type", b"multipart/form-data; boundary=x"),
            (b"authorization", b"Bearer invalid"),
        ],
    }
    await RequestBodyLimits(application)(scope, receive, send)
    assert application.await_count == 0 and receive.await_count == 0
    assert send.call_args_list[0].args[0]["status"] == 401
