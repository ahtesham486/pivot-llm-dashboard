"""Pivot v4 slice B workers: F044/F069/F077/F144 execution, crons, locks."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select

from app.core.errors import AppError
from app.models.completion import CompletionRecord
from app.models.engine import EngineEvent, IngestedPost, SourceEvidence
from app.models.entities import InstagramAccount, Reel, User, now
from app.services import completion_audience as audience
from app.services import completion_leaders as leaders
from app.services import v4_workers as svc


def stub_settings(*, apify=True, llm_key="test-llm-key"):
    return SimpleNamespace(
        apify_enabled=apify,
        apify_token=SecretStr("tok" if apify else ""),
        apify_effective=apify,
        apify_max_charge_usd=5.0,
        apify_max_results=50,
        llm_provider="openai",
        openai_api_key=SecretStr(llm_key),
        openrouter_api_key=SecretStr(""),
    )


async def make_user(factory, username="creator", *, account=True, reels=0):
    async with factory() as db:
        user = User(username=username)
        db.add(user)
        await db.flush()
        account_id = None
        if account:
            row = InstagramAccount(
                user_id=user.id, ig_user_id=f"ig-{username}", username=username,
                account_type="BUSINESS", encrypted_token="x",
                expires_at=now() + timedelta(days=30), profile={},
            )
            db.add(row)
            await db.flush()
            account_id = row.id
        for i in range(reels):
            db.add(Reel(
                user_id=user.id, shortcode=f"SC{i}", owner_type="self",
                data={"caption": "learn this simple guide step by step",
                      "timestamp": (now() - timedelta(days=1 + i)).isoformat(),
                      "view_count": 100},
            ))
        await db.commit()
        return user.id, account_id


async def records(factory, kind, user_id=None):
    async with factory() as db:
        stmt = select(CompletionRecord).where(CompletionRecord.kind == kind)
        if user_id:
            stmt = stmt.where(CompletionRecord.user_id == user_id)
        return (await db.scalars(stmt)).all()


# --- registration ------------------------------------------------------------


def test_v4_crons_and_functions_registered():
    from app.workers.jobs import WorkerSettings

    cron_names = {job.coroutine.__name__ for job in WorkerSettings.cron_jobs}
    assert {
        "completion_fingerprint_refresh",
        "completion_own_comment_collection",
        "completion_external_comment_collection",
        "completion_profile_analysis_queue",
    } <= cron_names
    function_names = {fn.__name__ for fn in WorkerSettings.functions}
    assert {
        "v4_refresh_fingerprint", "v4_collect_own_comments",
        "v4_collect_external_comments", "v4_execute_profile_analysis",
    } <= function_names


# --- F044 --------------------------------------------------------------------


async def test_f044_due_refresh_executes_once_and_lock_not_held(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory, reels=2)
    calls = []

    async def fake_refresh(db, user_id):
        calls.append(user_id)
        # The claim lock must be released before LLM work: acquiring the
        # same lock key here (non-blocking) has to succeed.
        key = svc._claim_lock_key(svc.K_FINGERPRINT_RUN, uid, "scheduled")
        probe = redis.lock(key, timeout=5, blocking_timeout=0)
        assert await probe.acquire()
        await probe.release()
        return {"source_fingerprint": "hash-1"}

    async with factory() as db:
        done = await svc.refresh_fingerprint_for_user(
            db, redis, uid, refresh_fn=fake_refresh, settings=stub_settings())
        assert done["status"] == "completed" and done["refreshed"] is True
        assert done["recorded"]["fingerprint_hash"] == "hash-1"
        assert done["recorded"]["tone_profile"]["sample_count"] == 2
        again = await svc.refresh_fingerprint_for_user(
            db, redis, uid, refresh_fn=fake_refresh, settings=stub_settings())
        assert again["status"] == "not_due" and again["refreshed"] is False
    assert calls == [uid]  # idempotent: second run is a no-op


async def test_f044_honest_skips_evidence_and_llm_key(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory)  # account, but zero own evidence
    calls = []

    async def fake_refresh(db, user_id):
        calls.append(user_id)
        return {}

    async with factory() as db:
        skipped = await svc.refresh_fingerprint_for_user(
            db, redis, uid, refresh_fn=fake_refresh, settings=stub_settings())
        assert skipped["status"] == "skipped"
        assert skipped["reason"] == "no_own_evidence"
        # Cooldown: immediate re-run does not retry/re-record.
        cooled = await svc.refresh_fingerprint_for_user(
            db, redis, uid, refresh_fn=fake_refresh, settings=stub_settings())
        assert cooled["status"] == "skipped_cooldown"
        db.add(Reel(user_id=uid, shortcode="SCX", owner_type="self",
                    data={"caption": "guide", "timestamp": now().isoformat()}))
        await db.commit()
        no_key = await svc.refresh_fingerprint_for_user(
            db, redis, uid, refresh_fn=fake_refresh,
            settings=stub_settings(llm_key=""), force=True)
        assert no_key["status"] == "skipped" and no_key["reason"] == "llm_key_absent"
    assert calls == []
    # Fingerprint state remains due (never marked refreshed).
    async with factory() as db:
        assert (await leaders.fingerprint_refresh_due(db, uid))["due"] is True


async def test_f044_claim_blocks_concurrent_and_expired_claim_reclaimed(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory, reels=1)
    async with factory() as db:
        db.add(CompletionRecord(
            user_id=uid, kind=svc.K_FINGERPRINT_RUN, key="scheduled",
            status="running",
            payload={"claim_token": "other",
                     "claim_expires_at": (now() + timedelta(minutes=5)).isoformat()},
        ))
        await db.commit()
    calls = []

    async def fake_refresh(db, user_id):
        calls.append(user_id)
        return {"source_fingerprint": "h"}

    async with factory() as db:
        blocked = await svc.refresh_fingerprint_for_user(
            db, redis, uid, refresh_fn=fake_refresh, settings=stub_settings())
        assert blocked["status"] == "already_running" and calls == []
        row = (await records(factory, svc.K_FINGERPRINT_RUN, uid))[0]
        async with factory() as db2:
            stored = await db2.get(CompletionRecord, row.id)
            stored.payload = {**stored.payload,
                              "claim_expires_at": (now() - timedelta(minutes=1)).isoformat()}
            await db2.commit()
        done = await svc.refresh_fingerprint_for_user(
            db, redis, uid, refresh_fn=fake_refresh, settings=stub_settings())
        assert done["status"] == "completed" and calls == [uid]


async def test_f044_batch_is_bounded_and_rotates(harness):
    _, factory, redis = harness
    await make_user(factory, "user-a")
    await make_user(factory, "user-b")
    first = await svc.run_fingerprint_refresh_batch(
        factory, redis, limit=1, settings=stub_settings())
    second = await svc.run_fingerprint_refresh_batch(
        factory, redis, limit=1, settings=stub_settings())
    assert first["users_checked"] == second["users_checked"] == 1
    assert first["skipped"] == second["skipped"] == 1  # no evidence
    outcomes = await records(factory, svc.K_FINGERPRINT_RUN)
    assert len({row.user_id for row in outcomes}) == 2  # cursor rotated


# --- F069 --------------------------------------------------------------------


async def test_f069_apify_off_is_unavailable_and_never_collects(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory, reels=3)
    calls = []

    async def fake_collect(db, user_id, post_id):
        calls.append(post_id)
        return {"imported": 1, "completeness": "complete", "provenance": "apify"}

    async with factory() as db:
        result = await svc.collect_own_comments_for_user(
            db, redis, uid, collect_fn=fake_collect, settings=stub_settings(apify=False))
    assert result["status"] == "unavailable"
    assert result["coverage"] == "metadata_only" and calls == []
    run_rows = await records(factory, svc.K_OWN_COLLECTION_RUN, uid)
    assert run_rows[0].status == "unavailable"


async def test_f069_executes_descriptors_bounded_deduped_recent_skipped(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory, reels=3)
    calls = []

    async def fake_collect(db, user_id, post_id):
        calls.append(post_id)
        # Mirror CommentService.collect's persisted collection marker.
        db.add(EngineEvent(
            user_id=user_id, event_key=f"comments-collected:{post_id}",
            kind="comments_collected", subject_id=post_id,
            data={"last_collected_at": now().isoformat(), "imported": 4},
        ))
        await db.commit()
        return {"imported": 4, "completeness": "complete", "provenance": "apify"}

    async with factory() as db:
        first = await svc.collect_own_comments_for_user(
            db, redis, uid, collect_fn=fake_collect,
            settings=stub_settings(), post_limit=2)
        assert first["collected"] == 2 and first["remaining_descriptors"] == 1
        assert all(r["coverage"] == "complete" for r in first["results"])
        second = await svc.collect_own_comments_for_user(
            db, redis, uid, collect_fn=fake_collect,
            settings=stub_settings(), post_limit=2)
        assert second["collected"] == 1 and second["skipped_recent"] == 2
        third = await svc.collect_own_comments_for_user(
            db, redis, uid, collect_fn=fake_collect,
            settings=stub_settings(), post_limit=2)
        assert third["collected"] == 0 and third["skipped_recent"] == 3
    assert sorted(calls) == ["SC0", "SC1", "SC2"]  # each post exactly once
    post_rows = await records(factory, svc.K_OWN_COLLECTION, uid)
    assert len(post_rows) == 3
    assert all(r.payload["evidence_origin"] == "creator_owned" for r in post_rows)


async def test_f069_ingested_only_post_held_and_no_redis_unavailable(harness):
    _, factory, redis = harness
    uid, account_id = await make_user(factory)
    async with factory() as db:
        db.add(IngestedPost(
            user_id=uid, account_id=account_id, provider_user_id="ig-creator",
            media_id="m1", format="reel", published_at=now(),
            data={"shortcode": "NEW1"},
        ))
        await db.commit()

    async def fake_collect(db, user_id, post_id):
        raise AppError("OWN_POST_REQUIRED", "own acquired posts only", 409)

    async with factory() as db:
        held = await svc.collect_own_comments_for_user(
            db, redis, uid, collect_fn=fake_collect, settings=stub_settings())
        assert held["held"] == 1 and held["collected"] == 0
        assert held["results"][0]["error_code"] == "OWN_POST_REQUIRED"
        no_queue = await svc.collect_own_comments_for_user(
            db, None, uid, collect_fn=fake_collect, settings=stub_settings())
        assert no_queue["locked"] == 1
        assert no_queue["results"][0]["status"] == "queue_unavailable"


# --- F077 --------------------------------------------------------------------


async def _plan_external(factory, uid, **kwargs):
    async with factory() as db:
        return await audience.plan_external_comment_evidence(
            db, uid, settings=stub_settings(), **kwargs)


async def test_f077_apify_off_leaves_plan_queued(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    await _plan_external(factory, uid, origin="leader", external_post_id="L1")
    calls = []

    async def fake_scrape(db, user_id, origin, post_id, limit):
        calls.append(post_id)
        return []

    async with factory() as db:
        result = await svc.collect_external_comments_for_user(
            db, redis, uid, scrape_fn=fake_scrape, settings=stub_settings(apify=False))
    assert result["status"] == "unavailable" and result["queued_plans"] == 1
    assert calls == []
    plans = await records(factory, audience.EXTERNAL_KIND, uid)
    assert plans[0].status == "queued_for_worker"


async def test_f077_collects_origin_separated_with_honest_ledger(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    async with factory() as db:
        evidence = SourceEvidence(user_id=uid, lane="leader", external_id="e1", data={})
        db.add(evidence)
        await db.commit()
        evidence_id = evidence.id
    await _plan_external(
        factory, uid, origin="leader", external_post_id="L1",
        source_evidence_id=evidence_id, comment_limit=10,
        estimated_unit_cost_usd=0.01)
    calls = []

    async def fake_scrape(db, user_id, origin, post_id, limit):
        calls.append((origin, post_id, limit))
        return [
            {"id": "c1", "account_pseudonym": "p1", "text": "great", "likes": 2,
             "created_at": now().isoformat(), "creator": False},
            {"id": "c1", "account_pseudonym": "p1", "text": "great", "likes": 2,
             "created_at": now().isoformat(), "creator": False},
            {"id": "c2", "account_pseudonym": "p2", "text": "how?", "likes": 0,
             "created_at": now().isoformat(), "creator": False},
        ]

    async with factory() as db:
        done = await svc.collect_external_comments_for_user(
            db, redis, uid, scrape_fn=fake_scrape, settings=stub_settings())
        assert done["collected"] == 1
        assert done["results"][0]["comments_collected"] == 2  # de-duplicated
        assert done["results"][0]["evidence_origin"] == "leader_corpus"
        assert done["results"][0]["actual_cost_usd"] is None  # unknown, not 0
        again = await svc.collect_external_comments_for_user(
            db, redis, uid, scrape_fn=fake_scrape, settings=stub_settings())
        assert again["queued_plans"] == 0 and again["collected"] == 0
        ledger = await audience.cost_ledger(db, uid)
    assert calls == [("leader", "L1", 10)]  # idempotent re-run
    stored = await records(factory, svc.K_EXTERNAL_COMMENTS, uid)
    assert stored[0].origin == "leader_corpus"
    assert stored[0].payload["evidence_origin"] == "leader_corpus"
    assert len(stored[0].payload["comments"]) == 2
    actuals = [e for e in ledger["entries"] if e["status"] == "actual"]
    assert actuals[0]["payload"]["actual_cost_usd"] is None
    assert "unknown" in actuals[0]["payload"]["cost_basis"]


async def test_f077_cost_cap_and_scope_checks_hold_without_scraping(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    await _plan_external(
        factory, uid, origin="trend", external_post_id="T1",
        comment_limit=100, estimated_unit_cost_usd=1.0)  # estimate $100
    async with factory() as db:
        db.add(CompletionRecord(
            user_id=uid, kind=audience.EXTERNAL_KIND, key="leader:BAD1",
            status="queued_for_worker", origin="leader_corpus",
            payload={"origin": "leader", "external_post_id": "BAD1",
                     "source_evidence_id": "missing-evidence",
                     "comment_limit": 10, "estimated_cost_usd": 0.0},
        ))
        await db.commit()
    calls = []

    async def fake_scrape(db, user_id, origin, post_id, limit):
        calls.append(post_id)
        return []

    async with factory() as db:
        result = await svc.collect_external_comments_for_user(
            db, redis, uid, scrape_fn=fake_scrape, settings=stub_settings(),
            cost_cap_usd=5.0)
    assert calls == [] and result["held"] == 2 and result["collected"] == 0
    reasons = {r["external_post_id"]: r["reason"] for r in result["results"]}
    assert reasons["T1"] == "estimated_cost_over_cap"
    assert reasons["BAD1"] == "source_evidence_not_found_or_not_owned"
    plans = {r.key: r for r in await records(factory, audience.EXTERNAL_KIND, uid)}
    assert plans["trend:T1"].status == "queued_for_worker"  # cap can release it
    assert plans["leader:BAD1"].status == "held"


async def test_f077_retryable_failure_requeues_then_succeeds(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    await _plan_external(factory, uid, origin="trend", external_post_id="T9")
    attempts = []

    async def flaky_scrape(db, user_id, origin, post_id, limit):
        attempts.append(post_id)
        if len(attempts) == 1:
            raise AppError("SCRAPE_ERROR", "provider busy", 502, retry_safe=True)
        return {"comments": [{"id": "c1", "account_pseudonym": "p",
                               "text": "hi", "likes": 1,
                               "created_at": now().isoformat()}],
                "actual_cost_usd": 0.25}

    async with factory() as db:
        first = await svc.collect_external_comments_for_user(
            db, redis, uid, scrape_fn=flaky_scrape, settings=stub_settings())
        assert first["results"][0]["status"] == "queued_retry"
        second = await svc.collect_external_comments_for_user(
            db, redis, uid, scrape_fn=flaky_scrape, settings=stub_settings())
        assert second["collected"] == 1
        assert second["results"][0]["actual_cost_usd"] == 0.25
        ledger = await audience.cost_ledger(db, uid)
    assert ledger["by_origin"]["trend"]["actual_usd"] == 0.25


# --- F144 --------------------------------------------------------------------


async def _queued_profile_analysis(factory, uid, monkeypatch, handle="target"):
    monkeypatch.setattr(leaders, "get_settings", lambda: stub_settings())
    async with factory() as db:
        queued = await leaders.request_profile_analysis(
            db, uid, username=handle, consent=True,
            consent_text_version="v1", source_path="apify")
    assert queued["status"] == "queued_external_fetch"
    return queued["analysis_id"]


async def test_f144_queued_fetch_executes_and_persists_analysis(harness, monkeypatch):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    analysis_id = await _queued_profile_analysis(factory, uid, monkeypatch)
    calls = []

    async def fake_fetch(db, user_id, handle):
        calls.append(handle)
        return {
            "profile": {"username": handle, "name": "Target", "biography": "coach",
                        "followers": 12000, "following": 10, "media_count": 40,
                        "is_private": False},
            "reels": [{"shortcode": "R1", "caption": "learn this guide #fitness",
                       "timestamp": now().isoformat()}],
            "reels_error_code": None,
        }

    async with factory() as db:
        done = await svc.execute_profile_analysis(
            db, redis, uid, analysis_id, fetch_fn=fake_fetch,
            settings=stub_settings())
        assert done["status"] == "completed" and done["executed"] is True
        assert done["analysis"]["metrics"]["followers"] == 12000
        assert done["analysis"]["fingerprint"]["sample_count"] == 1
        assert done["analysis"]["evidence_origin"] == "apify_public"
        again = await svc.execute_profile_analysis(
            db, redis, uid, analysis_id, fetch_fn=fake_fetch,
            settings=stub_settings())
        assert again["status"] == "completed" and again["executed"] is False
    assert calls == ["target"]


async def test_f144_apify_off_stays_queued_then_consent_withdrawn(harness, monkeypatch):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    analysis_id = await _queued_profile_analysis(factory, uid, monkeypatch)
    calls = []

    async def fake_fetch(db, user_id, handle):
        calls.append(handle)
        return {"profile": {}, "reels": []}

    async with factory() as db:
        off = await svc.execute_profile_analysis(
            db, redis, uid, analysis_id, fetch_fn=fake_fetch,
            settings=stub_settings(apify=False))
        assert off["status"] == "queued_external_fetch"
        assert off["reason"] == "apify_disabled_or_unconfigured"
        await leaders.withdraw_profile_analysis_consent(db, uid, analysis_id)
        withdrawn = await svc.execute_profile_analysis(
            db, redis, uid, analysis_id, fetch_fn=fake_fetch,
            settings=stub_settings())
        assert withdrawn["status"] == "consent_withdrawn"
    assert calls == []


async def test_f144_rate_limit_rechecked_at_execution(harness, monkeypatch):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    analysis_id = await _queued_profile_analysis(factory, uid, monkeypatch)
    # Simulate a creation-time race: three earlier analyses land after this
    # row was queued, so execution must re-check and block on the limit.
    async with factory() as db:
        for i in range(3):
            db.add(CompletionRecord(
                user_id=uid, kind=leaders.K_PROFILE_ANALYSIS, key=f"prior{i}",
                status="completed", origin="apify",
                created_at=now() - timedelta(hours=1),
                payload={"username": f"prior{i}", "consent": {"granted": True}},
            ))
        await db.commit()
    calls = []

    async def fake_fetch(db, user_id, handle):
        calls.append(handle)
        return {"profile": {}, "reels": []}

    async with factory() as db:
        result = await svc.execute_profile_analysis(
            db, redis, uid, analysis_id, fetch_fn=fake_fetch,
            settings=stub_settings())
    assert result["status"] == "blocked"
    assert result["reason"] == "rate_limited_at_execution" and calls == []


async def test_f144_withdrawal_during_fetch_wins(harness, monkeypatch):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    analysis_id = await _queued_profile_analysis(factory, uid, monkeypatch)

    async def withdrawing_fetch(db, user_id, handle):
        await leaders.withdraw_profile_analysis_consent(db, user_id, analysis_id)
        return {"profile": {"username": handle, "followers": 1}, "reels": []}

    async with factory() as db:
        result = await svc.execute_profile_analysis(
            db, redis, uid, analysis_id, fetch_fn=withdrawing_fetch,
            settings=stub_settings())
        assert result["status"] == "consent_withdrawn"
        row = await db.get(CompletionRecord, analysis_id, populate_existing=True)
        assert row.status == "consent_withdrawn"
        assert row.payload["analysis"] is None


async def test_f144_batch_drains_queue_bounded(harness, monkeypatch):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    await _queued_profile_analysis(factory, uid, monkeypatch, "one")
    await _queued_profile_analysis(factory, uid, monkeypatch, "two")

    async def fake_fetch(db, user_id, handle):
        return {"profile": {"username": handle, "followers": 5}, "reels": []}

    summary = await svc.run_profile_analysis_batch(
        factory, redis, limit=1, fetch_fn=fake_fetch, settings=stub_settings())
    assert summary["queued_checked"] == 1 and summary["completed"] == 1
    summary = await svc.run_profile_analysis_batch(
        factory, redis, limit=10, fetch_fn=fake_fetch, settings=stub_settings())
    assert summary["completed"] == 1


# --- API router ---------------------------------------------------------------


async def test_v4_api_router_triggers_and_status(harness):
    _, factory, redis = harness
    uid, _ = await make_user(factory)
    from app.api import v4_workers as api
    from app.api.admin import admin_access
    from app.api.deps import get_current_user, get_db

    app = FastAPI()

    @app.exception_handler(AppError)
    async def _app_error(_request, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=exc.status, content={"code": exc.code})
    app.include_router(api.router, prefix="/api/v1")
    app.include_router(api.admin_router, prefix="/api/v1")
    redis.enqueue_job = AsyncMock(return_value=object())
    app.state.redis = redis

    async def db_override():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uid)
    app.dependency_overrides[admin_access] = lambda: "service_admin"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        run = await client.post("/api/v1/workers-completion/own_comments/run")
        assert run.status_code == 202, run.text
        assert run.json()["function"] == "v4_collect_own_comments"
        assert run.json()["status"] == "queued"
        status = await client.get("/api/v1/workers-completion/status")
        assert status.status_code == 200 and status.json()["scope"] == "user"
        batch = await client.post("/api/v1/admin/workers-completion/profile_analysis/run")
        assert batch.status_code == 202, batch.text
        assert batch.json()["function"] == "completion_profile_analysis_queue"
        missing = await client.post(
            "/api/v1/workers-completion/profile-analysis/nope/execute")
        assert missing.status_code == 404
    enqueued = [call.args[0] for call in redis.enqueue_job.call_args_list]
    assert enqueued == ["v4_collect_own_comments", "completion_profile_analysis_queue"]
