from unittest.mock import AsyncMock

from sqlalchemy import select

from app.models.entities import User, UserMemory, UserSummary
from app.schemas.audit import MemoryExtraction
from app.services.memory import MemoryService
from tests.conftest import register


async def test_user_correction_during_model_call_survives_stale_identity_map(harness):
    client, factory, _ = harness
    await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        fact = UserMemory(
            user_id=user.id,
            fact_key="voice",
            kind="preference",
            content="Old inferred preference",
            source="model",
            importance=3,
        )
        db.add(fact)
        await db.commit()
        # Keep this object alive: a plain SELECT would return its stale state.
        assert fact.source == "model"

        async def infer(*args, **kwargs):
            async with factory() as editor:
                corrected = await editor.get(UserMemory, fact.id)
                corrected.content = "Use concise Roman Urdu"
                corrected.source = "user_edit"
                await editor.commit()
            return MemoryExtraction.model_validate(
                {
                    "facts": [
                        {
                            "fact_key": "voice",
                            "kind": "preference",
                            "content": "Use lengthy English",
                            "importance": 4,
                        }
                    ],
                    "summary": "Use lengthy English",
                }
            )

        model = AsyncMock()
        model.generate.side_effect = infer
        await MemoryService(db, user.id, model).update({}, "audit")
        await db.refresh(fact)
        summary = await db.scalar(select(UserSummary).where(UserSummary.user_id == user.id))
        assert fact.source == "user_edit"
        assert fact.content == "Use concise Roman Urdu"
        assert summary.content == "Use concise Roman Urdu"
