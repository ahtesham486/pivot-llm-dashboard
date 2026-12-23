import pytest
from sqlalchemy import select

from app.api.auth import issue
from app.core.security import token
from app.models.entities import InstagramAccount, RefreshToken, User
from tests.conftest import register


async def test_logout_is_documented_in_swagger(harness):
    client, _, _ = harness
    assert (await client.get("/docs")).status_code == 200
    schema = (await client.get("/openapi.json")).json()
    operation = schema["paths"]["/api/v1/auth/logout"]["post"]
    assert operation["tags"] == ["Auth"]
    assert not operation.get("security")
    assert {"204", "401", "422", "429"} <= operation["responses"].keys()
    assert "content" not in operation["responses"]["204"]
    body = operation["requestBody"]["content"]["application/json"]["schema"]
    assert body["$ref"].endswith("/LogoutInput")
    assert schema["components"]["schemas"]["LogoutInput"]["required"] == ["refresh_token"]


async def test_logout_revokes_only_current_refresh_and_preserves_instagram(harness):
    client, factory, _ = harness
    headers, tokens = await register(client)
    _, other = await register(client, "other")
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "creator"))
        second = await issue(db, user.id)
    response = await client.post(
        "/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 204
    assert response.content == b""
    # Idempotent logout, even when this refresh credential has already gone.
    assert (await client.post(
        "/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]}
    )).status_code == 204
    assert (await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )).status_code == 401
    for refresh in (second.refresh_token, other["refresh_token"]):
        assert (await client.post(
            "/api/v1/auth/refresh", json={"refresh_token": refresh}
        )).status_code == 200
    assert (await client.get("/api/v1/me", headers=headers)).status_code == 200
    async with factory() as db:
        assert len((await db.scalars(select(InstagramAccount))).all()) == 2


@pytest.mark.parametrize("credential", ["malformed", "access", "expired", "missing"])
async def test_logout_rejects_invalid_credentials_without_revoking_sessions(harness, credential):
    client, factory, _ = harness
    _, tokens = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        user_id = user.id
    value = {
        "malformed": "not-a-token",
        "access": tokens["access_token"],
        "expired": token(user_id, "refresh", -60),
    }.get(credential)
    response = await client.post(
        "/api/v1/auth/logout", json={} if credential == "missing" else {"refresh_token": value}
    )
    assert response.status_code == (422 if credential == "missing" else 401)
    async with factory() as db:
        assert len((await db.scalars(select(RefreshToken))).all()) == 1
