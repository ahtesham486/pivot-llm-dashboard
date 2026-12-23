from urllib.parse import parse_qs, urlparse

from sqlalchemy import select

from app.core.config import get_settings
from app.models.entities import AuditRun, InstagramAccount, User
from app.services.instagram import InstagramService
from tests.conftest import register


async def test_requested_oauth_parameters_keep_signed_single_use_state(harness, monkeypatch):
    client, _, redis = harness
    headers, _ = await register(client)
    for key, value in {
        "META_APP_ID": "2207167003507449",
        "META_REDIRECT_URI": "https://callback.example.com/api/v1/instagram/callback",
        "META_FORCE_REAUTH": "true",
        "META_MESSAGES_ENABLED": "true",
        "META_COMMENTS_ENABLED": "true",
        "META_PUBLISH_ENABLED": "true",
        "META_INSIGHTS_ENABLED": "true",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    r = await client.get("/api/v1/instagram/connect", headers=headers)
    assert r.status_code == 200
    u = urlparse(r.json()["authorization_url"])
    q = parse_qs(u.query)
    assert u.netloc == "www.instagram.com" and u.path == "/oauth/authorize"
    assert q["force_reauth"] == ["true"] and q["response_type"] == ["code"]
    assert q["client_id"] == ["2207167003507449"]
    assert q["redirect_uri"] == ["https://callback.example.com/api/v1/instagram/callback"]
    assert q["scope"][0].split(",") == [
        "instagram_business_basic",
        "instagram_business_manage_messages",
        "instagram_business_manage_comments",
        "instagram_business_content_publish",
        "instagram_business_manage_insights",
    ]
    assert await InstagramService().consume_state(q["state"][0], redis)


async def test_account_callback_returns_to_setup_and_queues_import(harness, monkeypatch):
    client, factory, _ = harness
    headers, _ = await register(client)
    monkeypatch.setenv("META_APP_ID", "test-app")
    monkeypatch.setenv("FRONTEND_URL", "http://127.0.0.1:3000")
    get_settings.cache_clear()

    async def connected(self, db, user_id, code):
        assert code == "synthetic-code"
        return await db.get(User, user_id), "bootstrap"

    monkeypatch.setattr("app.api.instagram.InstagramService.connect", connected)
    r = await client.get("/api/v1/instagram/connect", headers=headers)
    state = parse_qs(urlparse(r.json()["authorization_url"]).query)["state"][0]
    callback = await client.get(
        "/api/v1/instagram/callback", params={"state": state, "code": "synthetic-code"}
    )
    assert callback.status_code == 303
    location = callback.headers["location"]
    assert location.startswith("http://127.0.0.1:3000/connect/success")
    assert "session_id=" in location
    async with factory() as db:
        jobs = (await db.scalars(select(AuditRun).where(AuditRun.kind == "engine"))).all()
        assert len(jobs) == 1 and jobs[0].context["action"] == "instagram_sync"
    setup = (await client.get("/api/v1/onboarding", headers=headers)).json()
    assert setup["steps"][0]["complete"] is True
    assert setup["steps"][1]["complete"] is False


async def test_oauth_callback_returns_to_origin_from_multi_frontend_url(harness, monkeypatch):
    client, _, _ = harness
    headers, _ = await register(client)
    monkeypatch.setenv("META_APP_ID", "test-app")
    monkeypatch.setenv(
        "FRONTEND_URL",
        "http://localhost:5000,https://pivot-9f562.web.app",
    )
    get_settings.cache_clear()

    async def connected(self, db, user_id, code):
        return await db.get(User, user_id), "skip"

    monkeypatch.setattr("app.api.instagram.InstagramService.connect", connected)
    r = await client.get(
        "/api/v1/instagram/connect",
        headers={**headers, "Origin": "https://pivot-9f562.web.app"},
    )
    state = parse_qs(urlparse(r.json()["authorization_url"]).query)["state"][0]
    callback = await client.get(
        "/api/v1/instagram/callback", params={"state": state, "code": "synthetic-code"}
    )
    assert callback.status_code == 303
    assert callback.headers["location"].startswith(
        "https://pivot-9f562.web.app/connect/success"
    )


async def test_new_user_takes_instagram_and_keeps_own_session(harness, monkeypatch):
    client, factory, _ = harness
    await register(client, "owner")
    await register(client, "other")
    async with factory() as db:
        owner = await db.scalar(select(User).where(User.username == "owner"))
        other_user = await db.scalar(select(User).where(User.username == "other"))
        owner_ig = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == owner.id)
        )
        other_ig = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == other_user.id)
        )
        owner_id, other_id, owner_ig_id = owner.id, other_user.id, owner_ig.ig_user_id
        other_ig.ig_user_id = "ig-other-distinct"
        other_ig.username = "other"
        await db.commit()

    async def fake_exchange(self, code):
        return {"access_token": "short", "expires_in": 3600}

    async def fake_profile(self, access_token):
        return {"user_id": owner_ig_id, "username": "owner", "account_type": "BUSINESS"}

    monkeypatch.setattr(InstagramService, "exchange", fake_exchange)
    monkeypatch.setattr(InstagramService, "profile", fake_profile)

    async with factory() as db:
        signed_in_as, sync_mode = await InstagramService().connect(db, other_id, "code")
        assert signed_in_as.id == other_id
        assert sync_mode == "bootstrap"
        moved = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.ig_user_id == owner_ig_id)
        )
        assert moved is not None and moved.user_id == other_id
        assert await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == owner_id)
        ) is None


async def test_same_user_reconnect_skips_scrape(harness, monkeypatch):
    client, factory, _ = harness
    await register(client, "creator")
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "creator"))
        account = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user.id)
        )
        user_id, ig_user_id = user.id, account.ig_user_id

    async def fake_exchange(self, code):
        return {"access_token": "short", "expires_in": 3600}

    async def fake_profile(self, access_token):
        return {"user_id": ig_user_id, "username": "creator", "account_type": "BUSINESS"}

    monkeypatch.setattr(InstagramService, "exchange", fake_exchange)
    monkeypatch.setattr(InstagramService, "profile", fake_profile)

    async with factory() as db:
        first_user, first_mode = await InstagramService().connect(db, user_id, "code-1")
        assert first_user.id == user_id and first_mode == "skip"
        first = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user_id)
        )
        first_revision = first.profile.get("_connection_revision")
        second_user, second_mode = await InstagramService().connect(db, user_id, "code-2")
        assert second_user.id == user_id and second_mode == "skip"
        second = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user_id)
        )
        assert second.profile.get("_connection_revision") == first_revision
