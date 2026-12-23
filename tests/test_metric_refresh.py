from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.engine import Outcome
from app.models.entities import InstagramAccount, User, now
from app.services.metric_refresh import capture_metrics, due_checkpoint, track_owned_post
from app.services.outcomes import OutcomeService
from tests.conftest import register


@pytest.mark.parametrize(
    "hours,expected",
    [
        (0.5, None),
        (1, "h1"),
        (6, "h6"),
        (24, "h24"),
        (48, "d2"),
        (168, "d7"),
        (192, "d8"),
        (672, "d28"),
        (720, None),
        (840, "w5"),
        (2880, "m4"),
    ],
)
def test_metric_capture_windows_do_not_backfill_late_d7(hours, expected):
    instant = now()
    assert due_checkpoint(instant - timedelta(hours=hours), instant) == expected


async def test_metrics_only_capture_is_immutable_owned_and_does_not_consume_analysis(
    harness, monkeypatch
):
    client, factory, _ = harness
    headers, _ = await register(client)
    instant = now()
    monkeypatch.setattr("app.services.metric_refresh.now", lambda: instant)
    request = AsyncMock(return_value={"id": "123456789", "like_count": 24, "comments_count": 3})
    monkeypatch.setattr("app.services.instagram.InstagramService.media_metrics", request)

    async def no_analysis(*args, **kwargs):
        raise AssertionError("Metric refresh must not invoke LLM or scraping")

    monkeypatch.setattr("app.services.llm.LLMClient.generate", no_analysis)
    monkeypatch.setattr("app.services.apify.ApifyService.scrape", no_analysis)
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(select(InstagramAccount))
        account.created_at = instant - timedelta(days=30)
        post = {
            "id": "123456789",
            "timestamp": (instant - timedelta(hours=2)).isoformat(),
            "media_type": "VIDEO",
            "like_count": 20,
            "comments_count": 2,
        }
        publication = await track_owned_post(db, account, post, instant)
        baseline = dict(publication.baseline)
        await db.commit()
        result = await capture_metrics(db, user.id, publication.id)
        await db.commit()
        assert result["checkpoint"] == "h1" and result["metrics"]["likes_count"] == 24
        assert result["metrics"]["view_count"] is None
        assert not result["learning_eligible"]
        assert (await capture_metrics(db, user.id, publication.id))["status"] == "already_captured"
        assert request.await_count == 1
        assert publication.baseline == baseline
        publication_id = publication.id
        assert len((await db.scalars(select(Outcome))).all()) == 2
    response = await client.get(
        f"/api/v1/publications/{publication_id}/observations", headers=headers
    )
    assert response.status_code == 200 and len(response.json()["observations"]) == 2
    other, _ = await register(client, "other-metrics")
    assert (
        await client.get(f"/api/v1/publications/{publication_id}/observations", headers=other)
    ).status_code == 404


async def test_manual_d7_does_not_occupy_official_slot_or_supply_a_qualified_baseline(
    harness, monkeypatch
):
    client, factory, _ = harness
    await register(client)
    instant = now()
    monkeypatch.setattr("app.services.metric_refresh.now", lambda: instant)
    monkeypatch.setattr(
        "app.services.instagram.InstagramService.media_metrics",
        AsyncMock(return_value={"id": "123456789", "like_count": 10, "comments_count": 1}),
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(select(InstagramAccount))
        account.created_at = instant - timedelta(days=30)
        publication = await track_owned_post(
            db,
            account,
            {"id": "123456789", "timestamp": (instant - timedelta(days=7, hours=1)).isoformat()},
            instant,
        )
        manual = await OutcomeService(db, user.id).observe(
            publication.id, "d7", instant, {"views": 9999}, "creator_recorded"
        )
        await db.commit()
        assert manual.checkpoint == "manual_d7"
        result = await capture_metrics(db, user.id, publication.id)
        assert result["checkpoint"] == "d7" and not result["learning_eligible"]
        official = await db.get(Outcome, result["outcome_id"])
        assert "publication_baseline_not_qualified" in official.data["exclusions"]
        assert official.data["metrics"]["view_count"] is None
        assert manual.data["metrics"]["views"] == 9999
