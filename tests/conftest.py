import os
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import fakeredis.aioredis
import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api.auth import issue
from app.core.config import get_settings
from app.core.security import cipher
from app.db.session import get_db
from app.main import app
from app.models.entities import Base, InstagramAccount, User, now


@pytest.fixture
async def harness(monkeypatch):
    monkeypatch.setenv("FERNET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    # Unit tests retain the deterministic OpenRouter mock transport. Runtime
    # uses the provider selected in the local .env (OpenAI for the demo).
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    get_settings.cache_clear()
    postgres_url = os.getenv("TEST_ENGINE_DATABASE_URL")
    test_schema = None
    root_engine = None
    if postgres_url:
        root_engine = create_async_engine(postgres_url)
        test_schema = "pivot_test_" + uuid4().hex
        async with root_engine.begin() as connection:
            await connection.execute(CreateSchema(test_schema))
        engine = root_engine.execution_options(schema_translate_map={None: test_schema})
    else:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(engine.sync_engine, "connect")
        def foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    app.state.session_factory = factory

    async def db_override():
        async with factory() as session:
            yield session

    redis = fakeredis.aioredis.FakeRedis()
    redis.enqueue_job = AsyncMock()
    app.state.redis = redis
    app.dependency_overrides[get_db] = db_override
    monkeypatch.setattr("app.workers.jobs.Session", factory)
    monkeypatch.setattr("app.db.session.Session", factory)
    monkeypatch.setattr("app.api.audits.Session", factory)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, factory, redis
    app.dependency_overrides.clear()
    await redis.aclose()
    if root_engine is not None and test_schema is not None:
        # Only the random schema created by this fixture is disposable. Public
        # creator data is never copied into it, queried or dropped by this harness.
        assert test_schema.startswith("pivot_test_") and len(test_schema) == 43
        async with root_engine.begin() as connection:
            await connection.execute(DropSchema(test_schema, cascade=True))
    await engine.dispose()
    get_settings.cache_clear()


async def register(client, username="creator"):
    """Create an Instagram-linked user and return bearer headers (no password)."""
    if "@" in username:
        username = username.split("@", 1)[0]
    factory = app.state.session_factory
    async with factory() as db:
        user = User(username=username)
        db.add(user)
        await db.flush()
        db.add(
            InstagramAccount(
                user_id=user.id,
                ig_user_id=f"ig-{username}",
                username=username,
                account_type="BUSINESS",
                encrypted_token=cipher().encrypt(b"test-token").decode(),
                expires_at=now() + timedelta(days=30),
                profile={
                    "user_id": f"ig-{username}",
                    "username": username,
                    "account_type": "BUSINESS",
                },
            )
        )
        await db.commit()
        tokens = await issue(db, user.id, username=username)
    return {"Authorization": "Bearer " + tokens.access_token}, tokens.model_dump()
