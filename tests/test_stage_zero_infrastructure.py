"""Opt-in real Redis/ARQ checks using isolated SQL schemas and unique queue names."""

import asyncio
import os
from datetime import timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from arq import create_pool
from arq.connections import RedisSettings
from arq.worker import Worker
from sqlalchemy import select

from app.main import app
from app.models.entities import AuditRun, User, now
from app.services.queue import create_job, recover_jobs
from app.workers.jobs import run_step
from tests.conftest import register

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_STAGE0_REDIS_URL"), reason="Opt-in isolated real Redis checks"
)


async def cleanup_redis(redis, namespace, run_ids):
    # Only keys containing this test's UUIDs or queue name are disposable.
    for marker in [namespace, *run_ids]:
        assert len(marker) >= 36
        keys = [key async for key in redis.scan_iter(match="*" + marker + "*")]
        if keys:
            await redis.delete(*keys)


async def test_real_outbox_recovers_failed_enqueue_without_touching_default_queue(
    harness, monkeypatch
):
    client, factory, _ = harness
    await register(client)
    namespace = "stage0-test:" + str(uuid4())
    monkeypatch.setattr("arq.jobs.abort_jobs_ss", namespace + ":abort")
    monkeypatch.setattr("arq.worker.abort_jobs_ss", namespace + ":abort")
    redis = await create_pool(
        RedisSettings.from_dsn(os.environ["TEST_STAGE0_REDIS_URL"]), default_queue_name=namespace
    )
    worker = None
    run_ids = []
    execution = AsyncMock(return_value=({"answer": "isolated queue recovered"}, []))
    monkeypatch.setattr("app.workers.jobs.Pipeline.execute", execution)
    try:
        async with factory() as db:
            user_id = await db.scalar(select(User.id))
            failed_transport = Mock(
                enqueue_job=AsyncMock(side_effect=ConnectionError("fixture enqueue outage"))
            )
            run = await create_job(db, failed_transport, user_id, "memory", {})
            run.updated_at = now() - timedelta(seconds=60)
            await db.commit()
            run_ids.append(run.id)
        assert await redis.zcard(namespace) == 0
        await recover_jobs({"redis": redis})
        assert await redis.zcard(namespace) == 1
        worker = Worker(
            functions=[run_step],
            redis_pool=redis,
            queue_name=namespace,
            burst=True,
            handle_signals=False,
            keep_result=0,
            poll_delay=0.05,
            allow_abort_jobs=True,
            log_results=False,
        )
        await asyncio.wait_for(worker.async_run(), timeout=15)
        execution.assert_awaited_once()
        async with factory() as db:
            completed = await db.get(AuditRun, run_ids[0])
            assert completed.status == "completed"
            assert completed.context["result"]["answer"] == "isolated queue recovered"
    finally:
        await cleanup_redis(redis, namespace, run_ids)
        if worker and os.name != "nt":
            await worker.close()
        else:
            # ARQ close() uses SIGUSR1, unavailable on Windows. Work is already
            # awaited above and the isolated queue has been cleaned.
            await redis.aclose()


async def test_real_running_job_cancellation_releases_account_lock(harness, monkeypatch):
    client, factory, fake_redis = harness
    headers, _ = await register(client)
    namespace = "stage0-test:" + str(uuid4())
    monkeypatch.setattr("arq.jobs.abort_jobs_ss", namespace + ":abort")
    monkeypatch.setattr("arq.worker.abort_jobs_ss", namespace + ":abort")
    redis = await create_pool(
        RedisSettings.from_dsn(os.environ["TEST_STAGE0_REDIS_URL"]), default_queue_name=namespace
    )
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def pause_pipeline(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr("app.workers.jobs.Pipeline.execute", pause_pipeline)
    worker = None
    task = None
    run_ids = []
    try:
        async with factory() as db:
            user_id = await db.scalar(select(User.id))
            run = await create_job(db, redis, user_id, "memory", {})
            run_ids.append(run.id)
        worker = Worker(
            functions=[run_step],
            redis_pool=redis,
            queue_name=namespace,
            burst=True,
            handle_signals=False,
            keep_result=0,
            poll_delay=0.05,
            allow_abort_jobs=True,
            log_results=False,
        )
        task = asyncio.create_task(worker.async_run())
        await asyncio.wait_for(started.wait(), timeout=10)
        app.state.redis = redis
        cancelled = await client.post(f"/api/v1/jobs/{run_ids[0]}/cancel", headers=headers)
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled", (
            cancelled.text
        )
        await asyncio.wait_for(stopped.wait(), timeout=10)
        await asyncio.wait_for(task, timeout=10)
        assert not await redis.exists("worker:user:" + user_id)
        async with factory() as db:
            persisted = await db.get(AuditRun, run_ids[0])
            assert persisted.status == "cancelled"
    finally:
        app.state.redis = fake_redis
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await cleanup_redis(redis, namespace, run_ids)
        if worker and os.name != "nt":
            await worker.close()
        else:
            # ARQ close() uses SIGUSR1, unavailable on Windows. Work is already
            # awaited above and the isolated queue has been cleaned.
            await redis.aclose()
