from datetime import timedelta

from sqlalchemy import select

from app.models.entities import AuditRun, User, UserMemory, UserSummary, now
from tests.conftest import register


async def test_auth_refresh_rotation_validation_and_error_envelopes(harness, monkeypatch):
    client, _, redis = harness
    headers, tokens = await register(client)
    me = await client.get("/api/v1/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["username"] == "creator"
    assert me.json()["instagram_connected"] is True
    response = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 200
    assert (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    ).status_code == 401
    invalid = await client.post("/api/v1/auth/connect", json={"username": "bad name!"})
    assert invalid.status_code == 422
    assert "error" in invalid.json() or "detail" in invalid.json()
    assert (await client.get("/api/v1/me")).status_code == 401
    monkeypatch.setenv("META_APP_ID", "123")
    from app.core.config import get_settings

    get_settings.cache_clear()
    started = await client.post("/api/v1/auth/connect", json={"username": "earnovalab"})
    assert started.status_code == 200
    body = started.json()
    assert body["username"] == "earnovalab"
    assert "instagram.com/oauth/authorize" in body["authorization_url"]
    assert await redis.get(f"oauth_session:{body['session_id']}")


async def test_tenant_isolation_and_user_cascade(harness):
    client, factory, _ = harness
    first, _ = await register(client)
    second, _ = await register(client, "other_creator")
    me = (await client.get("/api/v1/me", headers=first)).json()
    async with factory() as db:
        memory = UserMemory(
            user_id=me["id"],
            fact_key="camera",
            kind="preference",
            content="No face",
            source="questionnaire",
            importance=5,
        )
        run = AuditRun(
            user_id=me["id"], status="queued", steps={"PROFILE": {"status": "pending"}}, context={}
        )
        db.add_all([memory, run, UserSummary(user_id=me["id"], content="No face")])
        await db.commit()
        memory_id, run_id = memory.id, run.id
    for method, path, body in [
        ("GET", f"/audits/{run_id}", None),
        ("POST", f"/audits/{run_id}/cancel", None),
        ("DELETE", f"/memory/{memory_id}", None),
        ("PATCH", f"/memory/{memory_id}", {"content": "Changed"}),
    ]:
        assert (
            await client.request(method, "/api/v1" + path, headers=second, json=body)
        ).status_code == 404
    assert (await client.get("/api/v1/memory", headers=second)).json() == []
    assert (await client.delete(f"/api/v1/memory/{memory_id}", headers=first)).status_code == 204
    assert (await client.get("/api/v1/memory/summary", headers=first)).json()["summary"] == ""
    assert (await client.delete("/api/v1/me", headers=first)).status_code == 204
    async with factory() as db:
        assert await db.get(AuditRun, run_id) is None
        assert await db.get(User, me["id"]) is None


async def test_prerequisites_and_schema(harness):
    client, _, _ = harness
    headers, _ = await register(client)
    response = await client.post("/api/v1/audits", headers=headers, json={})
    assert response.status_code == 422
    assert set(response.json()["error"]["details"]["missing"]) == {"influencers", "questionnaire"}
    schema = (await client.get("/api/v1/questionnaire/schema")).json()
    assert any(q["id"] == "niche" and q["required"] for q in schema["questions"])


async def test_queue_recovery_and_cancellation(harness):
    from app.services.queue import create_job, recover_jobs
    from app.workers.jobs import run_step

    client, factory, redis = harness
    headers, _ = await register(client)
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        redis.enqueue_job.side_effect = ConnectionError()
        run = await create_job(db, redis, user_id, "recommendations", {"question": "hi"})
        run.updated_at = now() - timedelta(minutes=2)
        await db.commit()
    redis.enqueue_job.side_effect = None
    await recover_jobs({"redis": redis})
    assert redis.enqueue_job.call_count == 2
    assert (await client.post(f"/api/v1/audits/{run.id}/cancel", headers=headers)).json()[
        "status"
    ] == "cancelled"
    await run_step({"redis": redis}, run.id, "RECOMMENDATIONS")
    async with factory() as db:
        assert (await db.get(AuditRun, run.id)).status == "cancelled"
