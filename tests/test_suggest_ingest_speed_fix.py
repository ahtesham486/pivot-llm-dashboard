"""Suggest + ingest speed fix (v6) — first-bootstrap 2-minute wait.

Live, Dec 4 2026: a brand-new test user (testing111@gmail.com) registered,
connected Instagram, and opened the autosuggestion screen. Suggestions took
~2m51s, but the SUGGEST job itself was only 8.64s: it sat behind 4
ingest_content jobs (~35s each, serial behind the single per-user lock),
then 2 content_understanding jobs and a MEMORY_UPDATE. Two separate causes,
two fixes:

1. SUGGEST does not need post analysis at all. Pipeline.suggest() reads
   only the questionnaire, then OpenAI web search + the suggest LLM call —
   it never touches analysed posts, SourceEvidence, or account state, and
   writes only its own job result. So suggest runs now hold their own lock
   key (worker:suggest:{user_id}) instead of the shared per-user key, and
   recover_jobs deletes the matching key for a stuck run. The engine lock,
   dispatch() single-flight guard, and 12-minute stuck logic are unchanged.

2. Own-post ingest was one Apify actor run per post. ApifyService.
   get_reel_transcripts already takes a LIST (the leader side passes many
   shortcodes); own-post analyze_post passed a single-element list. The
   batch path makes one Apify call for all shortcodes and analyses the
   posts in parallel, each on its own DB session (same rule as the Daily 3
   v2 lanes). One post failing records that post as failed and the batch
   continues; only an all-failed batch reports failure.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import IngestedPost
from app.models.entities import AuditRun, User, now
from app.schemas.normalized import ReelNormalized
from app.services.ingestion import REVISION, IngestionService
from app.services.queue import lock_key_for, recover_jobs
from tests.test_stage_one import setup


def reel(index):
    return {
        "id": str(910000000 + index),
        "timestamp": (now() - timedelta(days=index + 1)).isoformat(),
        "media_type": "VIDEO",
        "caption": "Reel caption",
        "like_count": index,
        "permalink": f"https://www.instagram.com/reel/reel{index}/",
    }


async def test_lock_key_suggest_has_own_key(harness):
    assert lock_key_for("suggest", "user-1") == "worker:suggest:user-1"
    assert lock_key_for("engine", "user-1") == "worker:user:user-1"
    assert lock_key_for("engine", "user-1", "daily3") == "worker:user:user-1"
    assert lock_key_for("engine", "user-1", "daily_stories") == "worker:user:user-1"
    assert lock_key_for("regenerate", "user-1") == "worker:user:user-1"
    assert lock_key_for("memory", "user-1") == "worker:user:user-1"
    assert lock_key_for("audit", "user-1") == "worker:user:user-1"


async def _stuck_run(factory, user_id, kind, step, minutes=13, attempts=1):
    async with factory() as db:
        run = AuditRun(
            user_id=user_id,
            kind=kind,
            status="running",
            steps={step: {"status": "running", "progress": 10, "attempts": attempts}},
            context={},
        )
        db.add(run)
        await db.commit()
        run.updated_at = now() - timedelta(minutes=minutes)
        await db.commit()
        return run.id


async def test_recover_jobs_deletes_suggest_lock_for_stuck_suggest(harness):
    _, factory, redis = harness
    async with factory() as db:
        user = User(username="suggest-recover")
        db.add(user)
        await db.commit()
        user_id = user.id
    await _stuck_run(factory, user_id, "suggest", "SUGGEST")
    await redis.set(f"worker:suggest:{user_id}", "held")
    await redis.set(f"worker:user:{user_id}", "held")
    await recover_jobs({"redis": redis})
    assert await redis.get(f"worker:suggest:{user_id}") is None
    assert await redis.get(f"worker:user:{user_id}") == b"held"
    async with factory() as db:
        run = await db.scalar(select(AuditRun).where(AuditRun.kind == "suggest"))
        assert run.status == "queued"
        assert run.steps["SUGGEST"]["status"] == "pending"


async def test_recover_jobs_deletes_user_lock_for_stuck_engine(harness):
    _, factory, redis = harness
    async with factory() as db:
        user = User(username="engine-recover")
        db.add(user)
        await db.commit()
        user_id = user.id
    await _stuck_run(factory, user_id, "engine", "ENGINE")
    await redis.set(f"worker:suggest:{user_id}", "held")
    await redis.set(f"worker:user:{user_id}", "held")
    await recover_jobs({"redis": redis})
    assert await redis.get(f"worker:user:{user_id}") is None
    assert await redis.get(f"worker:suggest:{user_id}") == b"held"


async def _two_reels(harness, monkeypatch):
    _, factory, redis, _, _ = await setup(harness, monkeypatch, [reel(1), reel(2)])
    async with factory() as db:
        user = await db.scalar(select(User))
        service = IngestionService(db, user.id, redis)
        await service.synchronize("bootstrap")
        posts = (await db.scalars(select(IngestedPost))).all()
        assert len(posts) == 2
        run = AuditRun(
            user_id=user.id,
            kind="engine",
            status="running",
            steps={"ENGINE": {"status": "running", "progress": 10, "attempts": 1}},
            context={"action": "ingest_batch"},
        )
        db.add(run)
        await db.commit()
        by_code = {}
        for post in posts:
            permalink = (post.data.get("native") or {}).get("permalink", "")
            code = permalink.rstrip("/").rsplit("/", 1)[-1]
            by_code[code] = post.id
        assert set(by_code) == {"reel1", "reel2"}
        return factory, redis, user.id, run.id, by_code


def _apify_mock(calls):
    async def _transcripts(self, shortcodes_or_urls):
        calls.append(list(shortcodes_or_urls))
        return [
            ReelNormalized(
                shortcode=code,
                url=f"https://www.instagram.com/reel/{code}/",
                transcript=f"Spoken words for {code}",
                caption="Reel caption",
                timestamp=now(),
                likes_count=3,
                comments_count=1,
            )
            for code in shortcodes_or_urls
        ]

    return _transcripts


async def _analysis_mock(*args, **kwargs):
    return SimpleNamespace(
        model_dump=lambda mode="json": {"reel_breakdowns": [], "themes": []}
    )


async def test_synchronize_batches_multiple_pending_posts(harness, monkeypatch):
    _, factory, redis, _, _ = await setup(harness, monkeypatch, [reel(1), reel(2)])
    async with factory() as db:
        user = await db.scalar(select(User))
        await IngestionService(db, user.id, redis).synchronize("bootstrap")
        jobs = (await db.scalars(select(AuditRun))).all()
        actions = [job.context.get("action") for job in jobs]
        assert actions.count("ingest_batch") == 1
        assert actions.count("ingest_content") == 0
        batch = next(job for job in jobs if job.context.get("action") == "ingest_batch")
        assert len(batch.context["ingested_post_ids"]) == 2


async def test_synchronize_keeps_single_post_path(harness, monkeypatch):
    _, factory, redis, _, _ = await setup(harness, monkeypatch, [reel(1)])
    async with factory() as db:
        user = await db.scalar(select(User))
        await IngestionService(db, user.id, redis).synchronize("bootstrap")
        jobs = (await db.scalars(select(AuditRun))).all()
        actions = [job.context.get("action") for job in jobs]
        assert actions.count("ingest_content") == 1
        assert actions.count("ingest_batch") == 0


async def test_batch_calls_apify_once_with_both_shortcodes(harness, monkeypatch):
    factory, redis, user_id, run_id, by_code = await _two_reels(harness, monkeypatch)
    calls = []
    monkeypatch.setattr(
        "app.services.apify.ApifyService.get_reel_transcripts", _apify_mock(calls)
    )
    monkeypatch.setattr(
        "app.services.pipeline.Pipeline.analyze", AsyncMock(side_effect=_analysis_mock)
    )
    async with factory() as db:
        service = IngestionService(db, user_id, redis, run_id)
        result = await service.analyze_posts(list(by_code.values()))
    assert result["status"] == "complete"
    assert {entry["status"] for entry in result["posts"]} == {"complete"}
    assert len(calls) == 1
    assert set(calls[0]) == {"reel1", "reel2"}
    async with factory() as db:
        posts = (await db.scalars(select(IngestedPost))).all()
        assert all(p.data["analysis_state"] == "complete" for p in posts)
        assert all(p.data["analysis_revision"] == REVISION for p in posts)


async def test_batch_one_failure_keeps_other_post(harness, monkeypatch):
    factory, redis, user_id, run_id, by_code = await _two_reels(harness, monkeypatch)
    calls = []
    monkeypatch.setattr(
        "app.services.apify.ApifyService.get_reel_transcripts", _apify_mock(calls)
    )

    async def _analyze(self, data):
        code = data["reels"][0]["shortcode"]
        if code == "reel2":
            raise AppError("LLM_UNAVAILABLE", "Model unavailable for reel2", 503)
        return await _analysis_mock()

    monkeypatch.setattr("app.services.pipeline.Pipeline.analyze", _analyze)
    async with factory() as db:
        service = IngestionService(db, user_id, redis, run_id)
        result = await service.analyze_posts(list(by_code.values()))
    assert result["status"] == "partial"
    by_post = {entry["post_id"]: entry for entry in result["posts"]}
    assert by_post[str(by_code["reel1"])]["status"] == "complete"
    assert by_post[str(by_code["reel2"])]["status"] == "failed"
    assert by_post[str(by_code["reel2"])]["error"] == "LLM_UNAVAILABLE"
    assert len(calls) == 1
    async with factory() as db:
        posts = (await db.scalars(select(IngestedPost))).all()
        states = {str(p.id): p.data["analysis_state"] for p in posts}
        assert states[str(by_code["reel1"])] == "complete"
        assert states[str(by_code["reel2"])] == "failed"


async def test_batch_all_failed_reports_failure(harness, monkeypatch):
    factory, redis, user_id, run_id, by_code = await _two_reels(harness, monkeypatch)
    monkeypatch.setattr(
        "app.services.apify.ApifyService.get_reel_transcripts",
        _apify_mock([]),
    )

    async def _analyze(self, data):
        raise AppError("LLM_UNAVAILABLE", "Model unavailable", 503)

    monkeypatch.setattr("app.services.pipeline.Pipeline.analyze", _analyze)
    async with factory() as db:
        service = IngestionService(db, user_id, redis, run_id)
        with pytest.raises(AppError) as excinfo:
            await service.analyze_posts(list(by_code.values()))
    assert excinfo.value.code == "INGEST_BATCH_FAILED"
    async with factory() as db:
        posts = (await db.scalars(select(IngestedPost))).all()
        assert all(p.data["analysis_state"] == "failed" for p in posts)
