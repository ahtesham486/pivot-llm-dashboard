from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from app.core.errors import ScrapeError
from app.models.entities import ScrapeCache, User
from app.services.apify import ApifyService
from tests.conftest import register


async def test_fake_apify_cache_cost_limits_and_normalization(harness):
    client, factory, redis = harness
    await register(client)
    actor = Mock(start=AsyncMock(return_value={"id": "run"}))
    run = Mock(
        wait_for_finish=AsyncMock(
            return_value={"status": "SUCCEEDED", "defaultDatasetId": "dataset"}
        ),
        abort=AsyncMock(),
    )
    dataset = Mock(
        list_items=AsyncMock(
            return_value=SimpleNamespace(
                items=[
                    {
                        "shortCode": "ABC",
                        "likesCount": -1,
                        "transcript": ".",
                        "videoUrl": "https://signed",
                    }
                ]
            )
        )
    )
    fake = Mock(
        actor=Mock(return_value=actor),
        run=Mock(return_value=run),
        dataset=Mock(return_value=dataset),
    )
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        service = ApifyService(db, user_id, redis, fake)
        first = await service.get_recent_reels("creator", 10)
        second = await service.get_recent_reels("creator", 10)
        assert first == second
        assert first[0].likes_count is None
        # Two-phase fetch (commit 90ac1fa): lightweight metadata for all 10
        # first, then the paid transcript add-on only for the 1 reel that
        # survives duration filtering. The repeat call above is cache-served,
        # so these two starts are the total.
        assert actor.start.call_count == 2
        metadata_call, transcript_call = actor.start.call_args_list
        assert metadata_call.kwargs["max_items"] == 10
        assert metadata_call.kwargs["run_input"]["includeTranscript"] is False
        assert transcript_call.kwargs["max_items"] == 1
        assert transcript_call.kwargs["run_input"]["includeTranscript"] is True
        assert all(
            call.kwargs["max_total_charge_usd"] == service.settings.apify_max_charge_usd
            for call in actor.start.call_args_list
        )
        cached = await db.scalar(select(ScrapeCache))
        assert "signed" not in str(cached.data)
        with pytest.raises(ScrapeError):
            await service.get_recent_reels("creator", 999)


async def test_reels_longer_than_configured_duration_are_excluded(harness):
    client, factory, redis = harness
    await register(client)
    actor = Mock(start=AsyncMock(return_value={"id": "run"}))
    run = Mock(
        wait_for_finish=AsyncMock(
            return_value={"status": "SUCCEEDED", "defaultDatasetId": "dataset"}
        ),
        abort=AsyncMock(),
    )
    dataset = Mock(
        list_items=AsyncMock(
            return_value=SimpleNamespace(
                items=[
                    {"shortCode": "SHORT", "videoDuration": 30},
                    {"shortCode": "LONG", "videoDuration": 30.1},
                ]
            )
        )
    )
    fake = Mock(
        actor=Mock(return_value=actor),
        run=Mock(return_value=run),
        dataset=Mock(return_value=dataset),
    )
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        reels = await ApifyService(db, user_id, redis, fake).get_recent_reels("creator", 10)
        assert [item.shortcode for item in reels] == ["SHORT"]


async def test_private_profile_not_cached(harness):
    client, factory, redis = harness
    await register(client)
    fake = Mock()
    fake.actor.return_value.start = AsyncMock(return_value={"id": "run"})
    fake.run.return_value.wait_for_finish = AsyncMock(
        return_value={"status": "SUCCEEDED", "defaultDatasetId": "data"}
    )
    fake.run.return_value.abort = AsyncMock()
    fake.dataset.return_value.list_items = AsyncMock(
        return_value=SimpleNamespace(items=[{"username": "private", "private": True}])
    )
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        with pytest.raises(ScrapeError, match="public"):
            await ApifyService(db, user_id, redis, fake).get_profile("private")
        assert await db.scalar(select(ScrapeCache)) is None


async def test_accepted_actor_resumes_after_result_read_failure_without_new_start(harness):
    client, factory, redis = harness
    await register(client)
    actor = Mock(start=AsyncMock(return_value={"id": "durable-run"}))
    run = Mock(
        wait_for_finish=AsyncMock(
            return_value={
                "status": "SUCCEEDED",
                "defaultDatasetId": "durable-data",
                "finishedAt": "2026-11-03T10:00:00Z",
            }
        ),
        abort=AsyncMock(),
    )
    dataset = Mock(list_items=AsyncMock(side_effect=RuntimeError("Interrupted result read")))
    fake = Mock(
        actor=Mock(return_value=actor),
        run=Mock(return_value=run),
        dataset=Mock(return_value=dataset),
    )
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        service = ApifyService(db, user_id, redis, fake)
        with pytest.raises(ScrapeError) as failed:
            await service.get_recent_reels("creator", 10)
        assert failed.value.details["retry_safe"]
        dataset.list_items.side_effect = None
        dataset.list_items.return_value = SimpleNamespace(
            items=[{"shortCode": "RECOVERED", "caption": "Real stored result"}]
        )
        result = await ApifyService(db, user_id, redis, fake).get_recent_reels("creator", 10)
        assert result[0].shortcode == "RECOVERED"
        assert result[0].acquired_at.isoformat() == "2026-11-03T10:00:00+00:00"
        assert actor.start.await_count == 2
        run.abort.assert_not_called()


async def test_ambiguous_actor_start_is_not_repeated(harness):
    import httpx

    client, factory, redis = harness
    await register(client)
    actor = Mock(start=AsyncMock(side_effect=httpx.ReadTimeout("Ambiguous start")))
    fake = Mock(actor=Mock(return_value=actor))
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        with pytest.raises(ScrapeError):
            await ApifyService(db, user_id, redis, fake).get_recent_reels("creator", 10)
        with pytest.raises(ScrapeError, match="reconcile"):
            await ApifyService(db, user_id, redis, fake).get_recent_reels("creator", 10)
        assert actor.start.await_count == 1
