"""Opt-in real PostgreSQL/pgvector + Redis/ARQ test; CI enables this explicitly."""

import os
from unittest.mock import AsyncMock

import pytest
from arq import create_pool
from arq.connections import RedisSettings
from arq.worker import Worker
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.entities import AuditRun, User, UserMemory
from app.services.memory import MemoryService
from app.services.queue import create_job
from app.workers.jobs import run_step

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="Real PostgreSQL/Redis test runs in CI or with TEST_DATABASE_URL",
)


async def test_migrated_postgres_vector_and_real_arq(monkeypatch):
    engine = create_async_engine(os.environ["TEST_DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = await create_pool(
        RedisSettings.from_dsn(os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    )
    monkeypatch.setenv("EMBEDDINGS_ENABLED", "true")
    get_settings.cache_clear()
    monkeypatch.setattr("app.workers.jobs.Session", factory)
    monkeypatch.setattr(
        "app.services.pipeline.Pipeline.execute",
        AsyncMock(return_value=({"answer": "queued successfully"}, [])),
    )
    user_id = None
    try:
        async with factory() as db:
            assert (
                await db.scalar(text("SELECT extname FROM pg_extension WHERE extname='vector'"))
                == "vector"
            )
            from uuid import uuid4

            user = User(username=f"infra_{uuid4().hex[:12]}")
            db.add(user)
            await db.commit()
            user_id = user.id
            db.add(
                UserMemory(
                    user_id=user.id,
                    fact_key="goal.primary",
                    kind="goal",
                    content="Teach cooking",
                    importance=5,
                    source="test",
                    embedding=[1.0] + [0.0] * 1535,
                )
            )
            await db.commit()
            llm = AsyncMock()
            llm.embed.return_value = [1.0] + [0.0] * 1535
            memory = await MemoryService(db, user.id, llm).retrieve("cooking")
            assert memory["facts"][0]["content"] == "Teach cooking"
            run = await create_job(db, redis, user.id, "memory", {"question": "test"})
            run_id = run.id
        worker = Worker(
            functions=[run_step], redis_pool=redis, burst=True, handle_signals=False, keep_result=0
        )
        await worker.async_run()
        async with factory() as db:
            run = await db.scalar(select(AuditRun).where(AuditRun.id == run_id))
            assert run.status == "completed"
            assert run.context["result"]["answer"] == "queued successfully"
    finally:
        async with factory() as db:
            if user_id:
                user = await db.get(User, user_id)
                if user:
                    await db.delete(user)
                    await db.commit()
        await redis.aclose()
        await engine.dispose()
        get_settings.cache_clear()
