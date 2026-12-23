from unittest.mock import AsyncMock

from sqlalchemy import select

from app.models.entities import AuditRun, InstagramAccount, User
from app.services.pipeline import Pipeline
from tests.conftest import register

PROFILE = {
    "creator_name": "Test Creator",
    "username": "creator",
    "country": "Pakistan",
    "content_areas": ["Tech", "AI tools"],
    "goals": ["followers"],
    "timezone": "Asia/Karachi",
}


async def test_profile_save_waits_for_the_in_flight_save(harness):
    import asyncio

    client, factory, redis = harness
    headers, _ = await register(client)
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
    lock = redis.lock(f"api:user:{user_id}", timeout=30)
    assert await lock.acquire()

    async def save():
        return await client.put(
            "/api/v1/creator/profile",
            headers={**headers, "Idempotency-Key": "profile-while-busy"},
            json=PROFILE,
        )

    pending = asyncio.create_task(save())
    await asyncio.sleep(0.4)
    assert not pending.done()
    await lock.release()
    result = await pending
    assert result.status_code == 200
    assert result.json()["data"]["creator_name"] == "Test Creator"


async def test_progress_requires_connection_and_profile(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    async with factory() as db:
        account = await db.scalar(select(InstagramAccount))
        await db.delete(account)
        await db.commit()
    result = await client.put(
        "/api/v1/onboarding/progress",
        headers={**headers, "Idempotency-Key": "progress-no-ig"},
        json={"current_step": 2},
    )
    assert result.status_code == 409
    assert result.json()["error"]["code"] == "INSTAGRAM_REQUIRED"


async def test_setup_resume_is_persisted_and_account_isolated(harness):
    client, factory, redis = harness
    headers, _ = await register(client)
    other, _ = await register(client, "other")
    result = await client.put(
        "/api/v1/creator/profile",
        headers={**headers, "Idempotency-Key": "creator-profile"},
        json=PROFILE,
    )
    assert result.status_code == 200
    result = await client.put(
        "/api/v1/onboarding/progress",
        headers={**headers, "Idempotency-Key": "progress-first"},
        json={"current_step": 3, "follower_ranges": {"Instagram": "Under 1K"}},
    )
    assert result.status_code == 200
    assert result.json()["progress"]["current_step"] == 3
    denied = await client.put(
        "/api/v1/onboarding/progress",
        headers={**headers, "Idempotency-Key": "progress-no-leaders"},
        json={"current_step": 4, "dashboard_ready": True},
    )
    assert denied.status_code == 409
    selection = await client.put(
        "/api/v1/influencers/selection",
        headers={**headers, "Idempotency-Key": "select-one-leader"},
        json={"usernames": ["handlytech"]},
    )
    assert selection.status_code == 202
    ready = await client.put(
        "/api/v1/onboarding/progress",
        headers={**headers, "Idempotency-Key": "progress-ready"},
        json={"current_step": 4, "dashboard_ready": True},
    )
    assert ready.status_code == 200
    assert ready.json()["progress"]["dashboard_ready"] is True
    assert (await client.get("/api/v1/onboarding", headers=other)).json()["progress"] == {}
    # Updating a profile must preserve the independent UI resume marker.
    await client.put(
        "/api/v1/creator/profile",
        headers={**headers, "Idempotency-Key": "creator-profile-again"},
        json={**PROFILE, "tone": "Friendly"},
    )
    assert (await client.get("/api/v1/onboarding", headers=headers)).json()["progress"][
        "dashboard_ready"
    ] is True


async def test_leader_selection_queues_one_durable_analysis_continuation(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client)
    selected = AsyncMock(return_value={"selected": ["handlytech"]})
    monkeypatch.setattr("app.services.pipeline.select_leader_handles", selected)
    async with factory() as db:
        user = await db.scalar(select(User))
        run = AuditRun(
            user_id=user.id,
            kind="influencer_select",
            status="running",
            context={"usernames": ["handlytech"]},
            steps={},
        )
        db.add(run)
        await db.commit()
        pipeline = Pipeline(db, redis, run)
        first, _ = await pipeline.influencer_select()
        second, _ = await pipeline.influencer_select()
        assert first["analysis_job_id"] == second["analysis_job_id"]
        jobs = (await db.scalars(select(AuditRun).where(AuditRun.kind == "engine"))).all()
        assert len(jobs) == 1
        assert jobs[0].context["action"] == "bootstrap"
        assert jobs[0].user_id == user.id
        assert "request_idempotency_key" not in db.info


async def test_bootstrap_builds_identity_once_after_account_and_leader_analysis(
    harness, monkeypatch
):
    from app.services.orchestrator import EngineOrchestrator

    client, factory, redis = harness
    await register(client)
    monkeypatch.setattr(
        "app.services.sources.SourceService.bootstrap",
        AsyncMock(return_value={"imported_posts": 2}),
    )
    monkeypatch.setattr(
        "app.services.leaders.assign_curated_leaders",
        AsyncMock(return_value={"status": "selected"}),
    )
    monkeypatch.setattr(
        "app.services.pipeline.Pipeline.execute",
        AsyncMock(return_value=({"influencers": [{"username": "handlytech"}]}, [])),
    )
    identity = AsyncMock(
        return_value={"observations": [{"dimension": "niche", "value": "Tech"}], "limitations": []}
    )
    monkeypatch.setattr("app.services.identity.refresh", identity)
    monkeypatch.setattr(
        "app.services.generation.GenerationService.evidence", AsyncMock(return_value=[])
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        run = AuditRun(
            user_id=user.id,
            kind="engine",
            status="running",
            context={"action": "bootstrap"},
            steps={},
        )
        db.add(run)
        await db.commit()
        first = await EngineOrchestrator(db, redis, run).execute()
        second = await EngineOrchestrator(db, redis, run).execute()
        assert first["readiness"]["identity_built"] is True
        assert second["creator_identity"] == first["creator_identity"]
        assert identity.await_count == 1
