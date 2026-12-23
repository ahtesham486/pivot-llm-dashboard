import asyncio

import pytest
from sqlalchemy import func, select

from app.models.engine import IdeaState, IdeaVersion
from app.models.entities import User
from app.services.versions import VersionService
from tests.conftest import register
from tests.test_engine import idea_seed


async def test_concurrent_first_history_creates_one_initial_version(harness):
    client, factory, _ = harness
    await register(client)
    idea_id = await idea_seed(factory)
    async with factory() as db:
        if db.bind.dialect.name != "postgresql":
            pytest.skip("PostgreSQL row-lock contract")
        user_id = await db.scalar(select(User.id))

    async def read_history():
        async with factory() as db:
            result = await VersionService(db, user_id).history(idea_id)
            await db.commit()
            return result

    results = await asyncio.gather(read_history(), read_history())
    assert all(row["current_version"] == 1 and len(row["versions"]) == 1 for row in results)
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(IdeaState)) == 1
        assert await db.scalar(select(func.count()).select_from(IdeaVersion)) == 1
