from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import AccountSync, EngineEvent, IngestedPost, Publication
from app.models.entities import AuditRun, InstagramAccount, User, now
from app.services.generation import GenerationService
from app.services.ingestion import IngestionService
from app.services.pipeline import Pipeline
from tests.conftest import register
from tests.test_engine import idea_seed


async def test_token_refresh_failure_isolated_and_reconnect_visible(harness, monkeypatch):
    from app.workers.jobs import refresh_instagram_tokens

    client, factory, redis = harness
    headers, _ = await register(client)
    await register(client, "second-refresh")
    async with factory() as db:
        for account in (await db.scalars(select(InstagramAccount))).all():
            account.expires_at = now() + timedelta(days=2)
            account.last_sync = now() - timedelta(days=2)
        await db.commit()
    seen = []

    async def refresh(self, account):
        seen.append(account.ig_user_id)
        if account.ig_user_id == "ig-creator":
            raise AppError("IG_RECONNECT_REQUIRED", "Revoked test token", 409)
        account.expires_at = now() + timedelta(days=30)

    monkeypatch.setattr("app.services.instagram.InstagramService.refresh", refresh)
    await refresh_instagram_tokens({"redis": redis})
    assert set(seen) == {"ig-creator", "ig-second-refresh"}
    response = await client.get("/api/v1/instagram/account", headers=headers)
    assert response.json()["status"] == "reconnect_required"


@pytest.mark.parametrize("scenario", ["inference", "ambiguous", "pending"])
async def test_matcher_exact_versions_ambiguity_and_pending_confirmation(harness, scenario):
    from app.models.engine import IdeaVersion
    from app.schemas.ingestion import MatchIntent
    from app.services.attribution import intent, match, text_of
    from app.services.versions import VersionService

    client, factory, _ = harness
    await register(client)
    idea_id = await idea_seed(factory)
    duplicate_id = await idea_seed(factory) if scenario == "ambiguous" else None
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(select(InstagramAccount))
        _, state = await VersionService(db, user.id).state(idea_id)
        state.metadata_json = {"daily_date": str(now().date())}
        state.format = "reel"
        if duplicate_id:
            _, other = await VersionService(db, user.id).state(duplicate_id)
            other.format = "reel"
        await db.flush()
        version = await db.scalar(select(IdeaVersion).where(IdeaVersion.idea_id == idea_id))
        if scenario == "pending":
            await intent(db, user.id, MatchIntent(idea_id=idea_id, version=1))
        post = Publication(
            user_id=user.id,
            platform_post_id="match-post",
            published_at=now(),
            verified=True,
            origin="unknown",
            baseline={},
            data={
                "account_id": account.id,
                "provider_user_id": account.ig_user_id,
                "caption": text_of(version.data),
                "format": "reel",
                "availability": "active",
                "historical": False,
            },
        )
        db.add(post)
        await db.flush()
        result = await match(db, user.id, post.id)
        assert (
            result["status"]
            == {
                "inference": "proposed",
                "ambiguous": "ambiguous",
                "pending": "pending_auto_confirmed",
            }[scenario]
        )
        if scenario == "ambiguous":
            assert result["selected"] is None and post.idea_id is None
        elif scenario == "inference":
            assert post.idea_id is None
            confirmed = await match(db, user.id, post.id, confirm=True)
            assert confirmed["status"] == "confirmed"
            assert post.idea_id == idea_id
        else:
            assert post.idea_id == idea_id and post.origin == "daily3_untouched"
        assert result["candidates"][0]["calibrated_probability"] is False
        await db.commit()


async def test_automatic_discovery_preference_and_durable_dedup(harness, monkeypatch):
    from app.workers.jobs import dispatch_instagram_discovery

    client, factory, redis, headers, _ = await setup(harness, monkeypatch, [media(1)])
    async with factory() as db:
        user = await db.scalar(select(User))
        await IngestionService(db, user.id, redis).synchronize("bootstrap", dispatch=False)
        state = await db.scalar(select(AccountSync))
        state.data = {**state.data, "last_sync": (now() - timedelta(days=2)).isoformat()}
        await db.commit()
    await dispatch_instagram_discovery({"redis": redis})
    await dispatch_instagram_discovery({"redis": redis})
    async with factory() as db:
        assert len((await db.scalars(select(AuditRun))).all()) == 1
    response = await client.put(
        "/api/v1/instagram/sync-preferences", headers=headers, json={"automatic_discovery": False}
    )
    assert response.status_code == 200
    async with factory() as db:
        assert (await db.scalar(select(AccountSync))).data["automatic_discovery"] is False


async def test_connection_queues_onboarding_and_expiry_is_explicit(harness):
    client, factory, redis = harness
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        result = await IngestionService(db, user.id, redis).connection_ready()
        assert result["status"] == "queued"
        job = await db.get(AuditRun, result["job_id"])
        assert job.context["input"]["mode"] == "bootstrap"
        account = await db.scalar(select(InstagramAccount))
        account.expires_at = now() - timedelta(seconds=1)
        await db.commit()
    response = await client.get("/api/v1/instagram/sync", headers=headers)
    assert response.json()["status"] == "reconnect_required"


async def test_same_day_delivery_preserves_separate_provider_histories(harness):
    from app.models.engine import DailySet, IntelligenceBrief

    client, factory, _ = harness
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(select(InstagramAccount))
        brief = IntelligenceBrief(
            user_id=user.id,
            account_id=account.id,
            fingerprint="b" * 64,
            expires_at=now() + timedelta(days=1),
            data={},
        )
        db.add(brief)
        await db.flush()
        for identity in ["ig-creator", "another-provider"]:
            db.add(
                DailySet(
                    user_id=user.id,
                    account_id=account.id,
                    provider_user_id=identity,
                    day=now().date(),
                    brief_id=brief.id,
                    data={
                        "day": str(now().date()),
                        "provider_user_id": identity,
                        "cards": [],
                        "status": identity,
                    },
                )
            )
        await db.commit()
    response = await client.get("/api/v1/daily3", headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "ig-creator"
    async with factory() as db:
        account = await db.scalar(select(InstagramAccount))
        account.ig_user_id = "another-provider"
        await db.commit()
        assert len((await db.scalars(select(DailySet))).all()) == 2
    assert (await client.get("/api/v1/daily3", headers=headers)).json()[
        "status"
    ] == "another-provider"


def media(index, days=1, caption="Original caption"):
    return {
        "id": str(900000000 + index),
        "timestamp": (now() - timedelta(days=days)).isoformat(),
        "media_type": "IMAGE",
        "caption": caption,
        "like_count": index,
        "permalink": f"https://www.instagram.com/p/post{index}/",
    }


async def setup(harness, monkeypatch, posts):
    client, factory, redis = harness
    headers, _ = await register(client)
    listing = AsyncMock(return_value=posts)
    monkeypatch.setattr("app.services.instagram.InstagramService.media", listing)
    monkeypatch.setattr(
        "app.services.instagram.InstagramService.profile",
        AsyncMock(
            return_value={
                "user_id": "ig-creator",
                "username": "creator",
                "account_type": "BUSINESS",
                "followers_count": 100,
            }
        ),
    )
    return client, factory, redis, headers, listing


def ingest_covered_post_ids(jobs):
    """Post ids covered by ingest jobs. v6 batches many posts into one
    ingest_batch job, so the job count no longer equals the post count;
    what the bootstrap tests pin is that every admitted post got a job."""
    covered = set()
    for job in jobs:
        ids = job.context.get("ingested_post_ids")
        if ids:
            covered.update(str(value) for value in ids)
        elif job.context.get("ingested_post_id") is not None:
            covered.add(str(job.context["ingested_post_id"]))
    return covered


async def test_bootstrap_last50_separate90_baseline_and_durable_dispatch(harness, monkeypatch):
    client, factory, redis, headers, listing = await setup(
        harness, monkeypatch, [media(i, days=i + 1) for i in range(95)]
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        result = await IngestionService(db, user.id, redis).synchronize("bootstrap")
        rows = (await db.scalars(select(IngestedPost))).all()
        assert len(rows) == 95
        assert sum(r.data["admission"] == "full_analysis" for r in rows) == 50
        assert result["data"]["metadata_overflow"] == 45
        assert len(result["data"]["pre_connection_baseline"]["source_ids"]) == 89
        assert (
            result["data"]["pre_connection_baseline"]["metric_age_basis"]
            == "current_lifetime_counters_not_d7"
        )
        assert len(
            ingest_covered_post_ids((await db.scalars(select(AuditRun))).all())
        ) == 50
        fixed = result["data"]["pre_connection_baseline"]
        cached = await IngestionService(db, user.id, redis).synchronize()
        assert cached["data"]["cached"] is True
        assert listing.await_count == 1
        again = await IngestionService(db, user.id, redis).synchronize(force=True)
        assert again["data"]["pre_connection_baseline"] == fixed
        assert len(
            ingest_covered_post_ids((await db.scalars(select(AuditRun))).all())
        ) == 50
    assert (await client.get("/api/v1/instagram/baselines", headers=headers)).status_code == 200
    assert len((await client.get("/api/v1/platforms", headers=headers)).json()["items"]) == 6


async def test_caption_change_removal_restoration_and_immutable_baseline(harness, monkeypatch):
    _, factory, redis, _, listing = await setup(harness, monkeypatch, [media(1), media(2, days=2)])
    async with factory() as db:
        user = await db.scalar(select(User))
        service = IngestionService(db, user.id, redis)
        first = await service.synchronize("bootstrap", dispatch=False)
        fixed = first["data"]["pre_connection_baseline"]
        state = await db.scalar(select(AccountSync))
        state.data = {**state.data, "last_reconciliation": (now() - timedelta(days=8)).isoformat()}
        listing.return_value = [media(1, caption="New #topic @someone")]
        result = await service.synchronize(force=True, dispatch=False)
        assert result["data"]["removed_ids"] == [str(900000002)]
        row = await db.scalar(select(IngestedPost).where(IngestedPost.media_id == str(900000001)))
        assert row.data["caption_version"] == 2
        assert row.data["caption_features"]["hashtags"] == ["topic"]
        assert row.data["analysis_revision"] == "ingestion-content-v1"
        listing.return_value = [media(1, caption="New #topic @someone"), media(2, days=2)]
        restored = await service.synchronize(force=True, dispatch=False)
        assert restored["data"]["restored_ids"] == [str(900000002)]
        assert restored["data"]["pre_connection_baseline"] == fixed


async def test_invalid_scan_does_not_advance_and_three_failures_require_reconnect(
    harness, monkeypatch
):
    _, factory, redis, _, listing = await setup(harness, monkeypatch, [media(1)])
    async with factory() as db:
        user = await db.scalar(select(User))
        service = IngestionService(db, user.id, redis)
        first = await service.synchronize("bootstrap", dispatch=False)
        high = first["data"]["high_water"]
        listing.return_value = [media(2), media(2)]
        with pytest.raises(AppError, match="missing or duplicate"):
            await service.synchronize(force=True, dispatch=False)
        assert (await db.scalar(select(AccountSync))).data["high_water"] == high
        listing.side_effect = AppError("META_UNAVAILABLE", "Temporary outage", 502)
        for i in range(3):
            with pytest.raises(AppError) as failure:
                await service.synchronize(force=True, dispatch=False)
            assert failure.value.code == ("IG_RECONNECT_REQUIRED" if i == 2 else "META_UNAVAILABLE")


async def test_account_switch_hides_evidence_posts_and_cached_analysis(harness, monkeypatch):
    client, factory, redis, headers, _ = await setup(harness, monkeypatch, [media(1)])
    async with factory() as db:
        user = await db.scalar(select(User))
        service = IngestionService(db, user.id, redis)
        await service.synchronize("bootstrap", dispatch=False)
        old = AuditRun(
            user_id=user.id,
            kind="reels",
            status="completed",
            context={"REELS_ANALYSIS": {"reels": [{"caption": "old"}]}},
        )
        db.add(old)
        await db.commit()
        account = await db.scalar(select(InstagramAccount))
        account.ig_user_id = "different-identity"
        await db.commit()
        run = AuditRun(user_id=user.id, kind="reels", status="queued", context={})
        db.add(run)
        await db.flush()
        assert await Pipeline(db, redis, run)._prior_context("REELS_ANALYSIS") is None
        assert await GenerationService(db, user.id).evidence("own") == []
        post = await db.scalar(select(IngestedPost))
        with pytest.raises(AppError) as failure:
            await service.analyze_post(post.id)
        assert failure.value.code == "ACCOUNT_CONTEXT_CHANGED"
        await db.commit()
    assert (await client.get("/api/v1/instagram/posts", headers=headers)).json()["items"] == []


async def test_metadata_only_no_fake_visual_evidence_and_analysis_revision(harness, monkeypatch):
    _, factory, redis, _, _ = await setup(harness, monkeypatch, [media(1)])
    monkeypatch.setattr(
        "app.services.native_visual.review_native",
        AsyncMock(return_value={"status": "unavailable", "unavailable": ["asset"]}),
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        service = IngestionService(db, user.id, redis)
        await service.synchronize("bootstrap", dispatch=False)
        post = await db.scalar(select(IngestedPost))
        result = await service.analyze_post(post.id)
        assert result["status"] == "metadata_only"
        history = (
            await db.scalars(select(EngineEvent).where(EngineEvent.kind == "ingestion_analysis"))
        ).all()
        assert len(history) == 1
        assert history[0].data["revision"] == "ingestion-content-v1"
        publication = await db.scalar(select(Publication))
        assert publication.origin == "unknown"


async def test_caption_only_semantics_are_grounded_and_never_rerun_video(harness, monkeypatch):
    from pydantic import ValidationError

    from app.schemas.ingestion import CaptionFacts

    _, factory, redis, _, _ = await setup(
        harness, monkeypatch, [media(1, caption="Learn better lighting. Follow for more tips.")]
    )
    generate = AsyncMock(
        return_value=CaptionFacts(
            topics=[{"topic": "lighting", "quote": "better lighting"}],
            hook_text="Learn better lighting.",
            cta_text="Follow for more tips.",
            limitations=[],
        )
    )
    monkeypatch.setattr("app.services.llm.LLMClient.generate", generate)
    async with factory() as db:
        user = await db.scalar(select(User))
        service = IngestionService(db, user.id, redis)
        await service.synchronize("bootstrap", dispatch=False)
        post = await db.scalar(select(IngestedPost))
        result = await service.extract_caption(post.id)
        assert result["video_reanalysis"] is False
        assert (await service.extract_caption(post.id))["status"] == "already_extracted"
        assert generate.await_count == 1
        assert post.data["caption_extraction"]["cta_text"] == "Follow for more tips."
    with pytest.raises(ValidationError):
        CaptionFacts.model_validate(
            {"topics": [], "hook_text": "invented", "cta_text": None, "limitations": []},
            context={"source": {"caption": "actual"}},
        )
