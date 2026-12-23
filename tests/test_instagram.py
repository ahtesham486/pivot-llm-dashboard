import base64
import hashlib
import hmac
import json

import httpx
import pytest
import respx

from app.core.config import get_settings
from app.core.errors import AppError
from app.services.instagram import InstagramService


@respx.mock
async def test_exchange_and_professional_profile(monkeypatch):
    # respx mocks the transport, so proxy env is irrelevant here — but a
    # NO_PROXY containing bare IPv6 entries (this VM: "::1", "fd8b:...::1")
    # makes httpx 0.29 raise InvalidURL while *constructing* AsyncClient,
    # before any mock is reached. Isolate the test from host proxy config.
    for name in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    respx.post("https://api.instagram.com/oauth/access_token").mock(
        return_value=httpx.Response(200, json={"access_token": "short"})
    )
    respx.get("https://graph.instagram.com/access_token").mock(
        return_value=httpx.Response(200, json={"access_token": "long", "expires_in": 5184000})
    )
    route = respx.get("https://graph.instagram.com/me").mock(
        return_value=httpx.Response(
            200,
            json={
                "user_id": "42",
                "username": "creator",
                "account_type": "BUSINESS",
                "profile_picture_url": "https://cdn/expired",
            },
        )
    )
    service = InstagramService()
    assert (await service.exchange("code"))["access_token"] == "long"
    assert "profile_picture_url" not in await service.profile("long")
    route.mock(return_value=httpx.Response(200, json={"account_type": "PERSONAL"}))
    with pytest.raises(AppError, match="Business or Creator"):
        await service.profile("long")


def test_signed_request(monkeypatch):
    monkeypatch.setenv("META_APP_SECRET", "test-secret")
    get_settings.cache_clear()

    def encode(b):
        return base64.urlsafe_b64encode(b).decode().rstrip("=")

    payload = encode(json.dumps({"algorithm": "HMAC-SHA256", "user_id": "42"}).encode())
    signature = encode(hmac.new(b"test-secret", payload.encode(), hashlib.sha256).digest())
    assert InstagramService().signed_request(signature + "." + payload) == "42"
    with pytest.raises(AppError):
        InstagramService().signed_request("bad." + payload)
    get_settings.cache_clear()
