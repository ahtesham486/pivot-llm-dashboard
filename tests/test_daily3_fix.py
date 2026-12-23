"""Daily 3 fix — Dec 4 2026 live failure, job 475dd9b1.

Live: Daily 3 stuck at progress 10 for 6+ minutes. DB proved only 2
llm_calls (engine_candidates success, then fail "Model referenced evidence
outside frozen brief", no repair call) and 5 INSERT INTO engine_events
blocked on a transactionid lock for 8+ minutes. Root causes: recover_jobs
re-dispatched a running ENGINE step after 30 s of no updated_at, duplicate
run_step attempts collided on the same EngineEvent unique key, and one bad
citation failed the whole candidate batch (same family as the
creator_identity exact-quote bug). The strict validators are NOT changed.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy import select

from app.models.entities import AuditRun, User, now
from app.schemas.engine import CandidateBatch
from app.services.generation import GenerationService
from app.services.llm import LLMClient
from app.services.queue import dispatch, recover_jobs


def _evidence():
    return [
        {
            "id": f"actual-{i}",
            "metrics": {"views": 100},
            "qualification": "observed_sample_not_proven_pattern",
            "format": "reel",
            "topic": f"Observed topic {i}",
            "caption": f"Observed caption {i}",
        }
        for i in (1, 2)
    ]


def _candidate(title, source_id):
    return {
        "title": title,
        "angle": "A practical explanation",
        "hook": "Try this",
        "outline": ["Explain", "Demonstrate"],
        "cta": "Save",
        "category": "topic",
        "rationale": "An observed transferable mechanism",
        "evidence": [{"source_id": source_id, "metric": "views", "value": 100}],
        "fits": {"reel": "strong", "carousel": "acceptable", "static": "weak"},
    }


def _batch(*source_ids):
    # Validated without a source context, so the batch-level grounded
    # validator does not run here — exactly what a mocked llm.generate
    # returns to candidates(): the per-candidate drop is what is tested.
    return CandidateBatch.model_validate(
        {
            "lane": "own",
            "candidates": [
                _candidate(f"Concept {i}", source_id)
                for i, source_id in enumerate(source_ids)
            ],
        }
    )


def _brief():
    return SimpleNamespace(id=str(uuid4()), data={"learning_context": {"prior_weight": 0}})


async def _user_id(factory, username):
    async with factory() as db:
        user = User(username=username)
        db.add(user)
        await db.commit()
        return user.id


async def test_candidates_drops_out_of_brief_citation_not_whole_batch(harness):
    _, factory, _ = harness
    user_id = await _user_id(factory, "daily3-drop")
    evidence = _evidence()
    batch = _batch("actual-1", "actual-2", "invented")
    async with factory() as db:
        gen = GenerationService(db, user_id)
        gen.llm.generate = AsyncMock(return_value=batch)
        result, rejected = await gen.candidates("own", "both", evidence, [], _brief())
    assert [c["title"] for c in result] == ["Concept 0", "Concept 1"]
    assert all(c["evidence"][0]["source_id"] != "invented" for c in result)
    assert [r["reason"] for r in rejected] == ["ungrounded:unknown_evidence"]
    async with factory() as db:
        from app.models.engine import EngineEvent

        cached = await db.scalar(
            select(EngineEvent).where(
                EngineEvent.user_id == user_id, EngineEvent.kind == "candidate_pool"
            )
        )
        assert cached is not None
        assert [c["title"] for c in cached.data["candidates"]] == ["Concept 0", "Concept 1"]


async def test_candidates_all_ungrounded_falls_back_deterministically(harness):
    _, factory, _ = harness
    user_id = await _user_id(factory, "daily3-fallback")
    evidence = _evidence()
    batch = _batch("invented", "invented", "invented")
    async with factory() as db:
        gen = GenerationService(db, user_id)
        gen.llm.generate = AsyncMock(return_value=batch)
        result, _rejected = await gen.candidates("own", "both", evidence, [], _brief())
    # Deterministic fallback from evidence[:5], not an empty pool or an error.
    assert len(result) == 2
    assert all(
        c["ranking_basis"] == "deterministic_evidence_fallback" for c in result
    )
    assert {c["evidence"][0]["source_id"] for c in result} == {"actual-1", "actual-2"}


async def test_dispatch_does_not_enqueue_running_step(harness):
    _, factory, redis = harness
    user_id = await _user_id(factory, "daily3-dispatch")
    async with factory() as db:
        running = AuditRun(
            user_id=user_id,
            kind="engine",
            status="running",
            steps={"ENGINE": {"status": "running", "progress": 10, "attempts": 2}},
            context={"action": "daily3"},
        )
        db.add(running)
        await db.commit()
    redis.enqueue_job.reset_mock()
    await dispatch(redis, running)
    redis.enqueue_job.assert_not_called()
    async with factory() as db:
        queued = AuditRun(
            user_id=user_id,
            kind="engine",
            status="queued",
            steps={"ENGINE": {"status": "pending", "progress": 0, "attempts": 0}},
            context={"action": "daily3"},
        )
        db.add(queued)
        await db.commit()
    await dispatch(redis, queued)
    assert redis.enqueue_job.call_count == 1


async def test_recover_jobs_skips_running_but_redispatches_queued(harness):
    _, factory, redis = harness
    user_id = await _user_id(factory, "daily3-recover")
    async with factory() as db:
        running = AuditRun(
            user_id=user_id,
            kind="engine",
            status="running",
            steps={"ENGINE": {"status": "running", "progress": 10, "attempts": 1}},
            context={"action": "daily3"},
        )
        queued = AuditRun(
            user_id=user_id,
            kind="engine",
            status="queued",
            steps={"ENGINE": {"status": "pending", "progress": 0, "attempts": 0}},
            context={"action": "daily3"},
        )
        db.add(running)
        db.add(queued)
        await db.commit()
        # 40 s stale: past the old 30 s re-dispatch cutoff, well inside the
        # 12-minute stuck cutoff — exactly the Dec 4 duplicate-dispatch case.
        running.updated_at = now() - timedelta(seconds=40)
        queued.updated_at = now() - timedelta(seconds=40)
        await db.commit()
        queued_id = queued.id
    redis.enqueue_job.reset_mock()
    await recover_jobs({"redis": redis})
    assert redis.enqueue_job.call_count == 1
    assert redis.enqueue_job.call_args.args[1] == queued_id


async def test_models_for_candidates_uses_fast_model(harness):
    _, factory, _ = harness
    async with factory() as db:
        llm = LLMClient(db, str(uuid4()))
        assert llm._models_for("engine_candidates")[0] == "gpt-4o-mini"
        assert llm._models_for("engine_idea")[0] == "gpt-4.1-mini"
