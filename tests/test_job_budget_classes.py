import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.entities import User
from app.services.queue import create_job
from tests.conftest import register


async def test_monthly_planner_and_native_metrics_do_not_consume_general_model_job_budget(
    harness, monkeypatch
):
    client, factory, redis = harness
    await register(client)
    monkeypatch.setenv("DAILY_JOB_LIMIT", "1")
    monkeypatch.setenv("DAILY_METRIC_JOB_LIMIT", "1")
    get_settings.cache_clear()
    async with factory() as db:
        user = await db.scalar(select(User))
        await create_job(db, redis, user.id, "engine", {"action": "planner_slot"})
        await create_job(db, redis, user.id, "engine", {"action": "metrics_sync"})
        await create_job(db, redis, user.id, "memory", {})
        with pytest.raises(AppError) as general:
            await create_job(db, redis, user.id, "memory", {})
        assert general.value.code == "DAILY_LIMIT"
        with pytest.raises(AppError) as native:
            await create_job(db, redis, user.id, "engine", {"action": "metrics_refresh"})
        assert native.value.code == "DAILY_LIMIT"
