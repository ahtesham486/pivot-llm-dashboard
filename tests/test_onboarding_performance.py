from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.engine import AccountSync, IngestedPost
from app.models.entities import AuditRun, InstagramAccount, User, now
from app.services.pipeline import Pipeline
from app.services.sources import SourceService
from app.workers.jobs import run_step, wake_next_job
from tests.conftest import register
from tests.test_stage_one import ingest_covered_post_ids, media, setup


async def test_bootstrap_initial50_then_reuses_analysis_and_discovers_new_posts(harness, monkeypatch):
    _, factory, redis, _, listing = await setup(
        harness, monkeypatch, [media(i, days=i + 1) for i in range(55)]
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        service = SourceService(db, redis, user.id)
        first = await service.bootstrap()
        assert first["imported_posts"] == 50
        rows = (await db.scalars(select(IngestedPost))).all()
        assert sum(row.data["admission"] == "full_analysis" for row in rows) == 50
        post = next(row for row in rows if row.data["admission"] == "full_analysis")
        post.data = {**post.data, "analysis_state": "complete", "analysis": {"saved": True}}
        await db.commit()
        cached = await service.bootstrap()
        assert cached["data"]["cached"] is True
        assert listing.await_count == 1
        assert post.data["analysis_state"] == "complete"
        assert len(
            ingest_covered_post_ids((await db.scalars(select(AuditRun))).all())
        ) == 50

        state = await db.scalar(select(AccountSync))
        state.data = {**state.data, "last_sync": (now() - timedelta(days=2)).isoformat()}
        await db.commit()
        listing.return_value = [media(100, days=0), *listing.return_value]
        await service.bootstrap()
        assert listing.await_count == 2
        assert post.data["analysis_state"] == "complete"
        assert post.data["analysis"] == {"saved": True}


@pytest.mark.parametrize("scenario", ["fresh", "expired", "other_account", "force", "invalid"])
async def test_profile_reuses_only_fresh_matching_native_observation(harness, monkeypatch, scenario):
    client, factory, redis = harness
    await register(client)
    graph = AsyncMock(return_value={"user_id": "ig-creator", "username": "creator"})
    scraper = AsyncMock()
    monkeypatch.setattr("app.services.pipeline.InstagramService.profile", graph)
    monkeypatch.setattr("app.services.pipeline.ApifyService.get_profile", scraper)
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(select(InstagramAccount))
        stamp = now() - timedelta(minutes=10 if scenario == "expired" else 1)
        account.profile = {
            **account.profile,
            "_observed_at": "bad" if scenario == "invalid" else stamp.isoformat(),
            "user_id": "wrong" if scenario == "other_account" else account.ig_user_id,
            "followers_count": 123,
        }
        run = AuditRun(user_id=user.id, kind="profile", status="running", steps={},
                       context={"force_refresh": scenario == "force"})
        db.add(run)
        await db.commit()
        pipeline = Pipeline(db, redis, run)
        pipeline._prior_context = AsyncMock(return_value=None)
        # The fresh path should persist a real profile snapshot without network calls.
        if scenario != "fresh":
            from app.schemas.normalized import ProfileNormalized

            scraper.return_value = ProfileNormalized(username="creator")
        result, _ = await pipeline.profile()
        assert result["profile"]["username"] == "creator"
        if scenario == "fresh":
            graph.assert_not_awaited()
            scraper.assert_not_awaited()
            assert account.profile["_observed_at"] == stamp.isoformat()
            assert result["profile"]["followers"] == 123
        else:
            graph.assert_awaited_once()
            scraper.assert_awaited_once()


async def test_wakeup_uses_same_user_and_preserves_retry_backoff(harness):
    client, factory, redis = harness
    await register(client)
    await register(client, "other")
    async with factory() as db:
        users = (await db.scalars(select(User).order_by(User.created_at))).all()
        user, other = users
        runs = []
        for owner, status, attempts in [
            (other.id, "queued", 0), (user.id, "queued", 1),
            (user.id, "completed", 0), (user.id, "queued", 0),
        ]:
            run = AuditRun(user_id=owner, kind="profile", status=status, context={},
                           steps={"PROFILE": {"status": "pending", "attempts": attempts}})
            db.add(run)
            runs.append(run)
        await db.commit()
        user_id, wanted_id = user.id, runs[-1].id
    redis.enqueue_job.reset_mock()
    await wake_next_job(redis, user_id, "finished")
    redis.enqueue_job.assert_awaited_once_with(
        "run_step", wanted_id, "PROFILE", _job_id=f"{wanted_id}:PROFILE:0"
    )


async def test_worker_releases_lock_and_wakes_waiting_job(harness, monkeypatch):
    client, factory, redis = harness
    await register(client)
    monkeypatch.setattr(Pipeline, "execute", AsyncMock(return_value=({"ok": True}, [])))
    async with factory() as db:
        user = await db.scalar(select(User))
        runs = [AuditRun(user_id=user.id, kind="profile", status="queued", context={},
                         steps={"PROFILE": {"status": "pending", "attempts": 0}})
                for _ in range(2)]
        db.add_all(runs)
        await db.commit()
        current, waiting, user_id = runs[0].id, runs[1].id, user.id
    await run_step({"redis": redis}, current, "PROFILE")
    assert not await redis.exists(f"worker:user:{user_id}")
    redis.enqueue_job.assert_awaited_once_with(
        "run_step", waiting, "PROFILE", _job_id=f"{waiting}:PROFILE:0"
    )
    async with factory() as db:
        assert (await db.get(AuditRun, current)).status == "completed"


async def test_force_bootstrap_still_refreshes_provider(harness, monkeypatch):
    _, factory, redis, _, listing = await setup(harness, monkeypatch, [media(1)])
    async with factory() as db:
        user = await db.scalar(select(User))
        service = SourceService(db, redis, user.id)
        await service.bootstrap()
        await service.bootstrap(force=True)
        assert listing.await_count == 2
