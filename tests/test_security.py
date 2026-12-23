import base64
import hashlib
import hmac
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.entities import AuditRun, InstagramAccount, User, UserMemory
from app.services.instagram import InstagramService
from app.services.memory import MemoryService
from tests.conftest import register
from tests.test_pipeline import seed


async def test_oauth_callback_without_frontend(harness, monkeypatch):
    client, factory, redis = harness
    monkeypatch.setenv("FRONTEND_URL", "")
    monkeypatch.setenv("META_APP_ID", "123")
    get_settings.cache_clear()
    from urllib.parse import parse_qs, urlparse

    from app.models.entities import User

    started = await client.post("/api/v1/auth/connect", json={"username": "earnovalab"})
    session_id = started.json()["session_id"]
    state = parse_qs(urlparse(started.json()["authorization_url"]).query)["state"][0]

    async def fake_login(db, code, claimed=None, claimed_username=None):
        user = User(username=claimed or claimed_username or "earnovalab")
        db.add(user)
        await db.flush()
        account = InstagramAccount(user_id=user.id)
        InstagramService()._store_account(
            account,
            {"user_id": "ig-callback", "username": user.username, "account_type": "BUSINESS"},
            "test-token",
            3600,
        )
        db.add(account)
        await db.commit()
        await db.refresh(user)
        return user

    monkeypatch.setattr(
        "app.api.instagram.InstagramService.login_or_register", AsyncMock(side_effect=fake_login)
    )
    response = await client.get(
        "/api/v1/instagram/callback", params={"code": "test", "state": state}
    )
    assert response.status_code == 200
    assert "Instagram connected" in response.text
    assert session_id in response.text
    claimed = await client.get(f"/api/v1/auth/session/{session_id}")
    assert claimed.status_code == 200
    assert claimed.json()["access_token"]
    assert (await client.get(f"/api/v1/auth/session/{session_id}")).status_code == 404
    replay = await client.get("/api/v1/instagram/callback", params={"code": "test", "state": state})
    assert replay.status_code == 400


async def test_meta_embed_callback_without_state(harness, monkeypatch):
    client, _, _ = harness
    monkeypatch.setenv("FRONTEND_URL", "")
    monkeypatch.setenv("ALLOW_CODE_ONLY_OAUTH", "true")
    get_settings.cache_clear()

    async def fake_login(db, code, claimed=None, claimed_username=None):
        user = User(username="earnovalab")
        db.add(user)
        await db.flush()
        account = InstagramAccount(user_id=user.id)
        InstagramService()._store_account(
            account,
            {"user_id": "ig-embed", "username": user.username, "account_type": "BUSINESS"},
            "test-token",
            3600,
        )
        db.add(account)
        await db.commit()
        await db.refresh(user)
        return user

    monkeypatch.setattr(
        "app.api.instagram.InstagramService.login_or_register", AsyncMock(side_effect=fake_login)
    )
    response = await client.get("/api/v1/instagram/callback", params={"code": "embed-code"})
    assert response.status_code == 200
    assert "Instagram connected" in response.text
    assert "Session ID" in response.text


async def test_oauth_state_single_use_and_wrong_token_type(harness, monkeypatch):
    _, _, redis = harness
    monkeypatch.setenv("META_APP_ID", "123")
    get_settings.cache_clear()
    from urllib.parse import parse_qs, urlparse

    service = InstagramService()
    url = await service.authorization_url("user", redis)
    state = parse_qs(urlparse(url).query)["state"][0]
    assert await service.consume_state(state, redis) == "user"
    with pytest.raises(AppError):
        await service.consume_state(state, redis)
    from app.core.security import token

    with pytest.raises(AppError):
        await service.consume_state(token("user", "access", 600), redis)


@pytest.mark.parametrize("multipart", [False, True])
async def test_meta_deletion_clears_derived_data(harness, monkeypatch, multipart):
    client, factory, _ = harness
    headers, _ = await register(client)
    await seed(factory)
    monkeypatch.setenv("META_APP_SECRET", "meta-test-secret")
    get_settings.cache_clear()
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        db.add(
            UserMemory(
                user_id=user_id,
                fact_key="profile.bio",
                kind="profile_fact",
                content="Cooking",
                source="audit",
                importance=3,
            )
        )
        db.add(AuditRun(user_id=user_id, kind="audit", context={"profile": "private derived data"}))
        await db.commit()
    payload = (
        base64.urlsafe_b64encode(
            json.dumps({"algorithm": "HMAC-SHA256", "user_id": "123"}).encode()
        )
        .decode()
        .rstrip("=")
    )
    signature = (
        base64.urlsafe_b64encode(
            hmac.new(b"meta-test-secret", payload.encode(), hashlib.sha256).digest()
        )
        .decode()
        .rstrip("=")
    )
    response = await client.post(
        "/api/v1/instagram/data-deletion",
        data={"signed_request": signature + "." + payload} if not multipart else None,
        files={"signed_request": (None, signature + "." + payload)} if multipart else None,
    )
    assert response.status_code == 200
    code = response.json()["confirmation_code"]
    assert (await client.get(f"/api/v1/instagram/data-deletion/status/{code}")).json()[
        "status"
    ] == "completed"
    async with factory() as db:
        assert await db.scalar(select(InstagramAccount)) is None
        assert await db.scalar(select(UserMemory)) is None
        assert await db.scalar(select(AuditRun)) is None
    assert (await client.get("/api/v1/me", headers=headers)).status_code == 200


async def test_explicit_memory_edits_win_and_rate_limit_is_enforced(harness):
    from app.api.deps import quota
    from app.schemas.audit import MemoryExtraction

    client, factory, redis = harness
    headers, _ = await register(client)
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        item = UserMemory(
            user_id=user_id,
            fact_key="camera",
            kind="preference",
            content="Hands only",
            source="audit",
            importance=3,
        )
        db.add(item)
        await db.commit()
        memory_id = item.id
    response = await client.patch(
        f"/api/v1/memory/{memory_id}",
        headers=headers,
        json={"content": "Face is okay", "importance": 5},
    )
    assert response.status_code == 200
    llm = AsyncMock()
    llm.generate.return_value = MemoryExtraction(
        facts=[
            {"fact_key": "camera", "kind": "preference", "content": "Hands only", "importance": 3}
        ],
        summary="Old summary",
    )
    async with factory() as db:
        await MemoryService(db, user_id, llm).update({}, "audit")
        assert (await db.get(UserMemory, memory_id)).content == "Face is okay"
    assert (await client.get("/api/v1/memory/summary", headers=headers)).json()[
        "summary"
    ] == "Face is okay"
    await quota(redis, "limit-test", 1, 60)
    with pytest.raises(AppError) as exc:
        await quota(redis, "limit-test", 1, 60)
    assert exc.value.status == 429
