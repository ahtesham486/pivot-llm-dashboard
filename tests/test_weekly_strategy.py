from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import CreatorProfile, EngineEvent, IntelligenceBrief
from app.models.entities import AuditRun, User, now
from app.schemas.weekly import WeeklyStrategy, WeeklyStrategyInput
from app.services.orchestrator import EngineOrchestrator
from app.services.weekly import generate_week, strategy_for_day
from tests.conftest import register


def fixture_strategy(start):
    return {
        "goal": "grow",
        "goals": ["Test clear educational openings"],
        "days": [
            {
                "day": str(start + timedelta(days=i)),
                "action": "post" if i < 5 else "rest",
                "objective": "engage",
                "effort": "quick" if i < 5 else None,
                "planned_minutes": 15 if i < 5 else 0,
                "format_tests": ["reel"] if i < 5 else [],
                "direction": "Explain one useful idea",
            }
            for i in range(7)
        ],
        "limitations": ["Time estimates need creator review"],
    }


@pytest.mark.parametrize("invalid", ["dates", "time", "rest", "goal"])
def test_week_contract_rejects_unusable_strategy(invalid):
    start = now().date() - timedelta(days=now().weekday())
    data = fixture_strategy(start)
    if invalid == "dates":
        data["days"][1]["day"] = str(start)
    elif invalid == "time":
        data["days"][0]["planned_minutes"] = 400
    elif invalid == "rest":
        data["days"][6]["format_tests"] = ["reel"]
    else:
        data["goal"] = "engage"
    with pytest.raises(ValidationError):
        WeeklyStrategy.model_validate(
            data,
            context={
                "source": {
                    "week_start": str(start),
                    "goal": "grow",
                    "available_minutes": [30] * 5 + [0, 0],
                }
            },
        )


async def test_week_cache_ownership_and_daily_objective_freeze(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client)
    start = now().date() - timedelta(days=now().weekday())
    body = WeeklyStrategyInput(week_start=start, available_minutes=[30] * 5 + [0, 0], goal="grow")
    # Only the weekly-strategy call gets a WeeklyStrategy. Daily 3 below
    # calls generate() for other schemas (CandidateBatch, EngineIdea, ...);
    # returning a WeeklyStrategy for those violates generate()'s typed
    # contract (real generate validates against the requested schema) and
    # crashed candidates() on result.lane. Report the model unavailable for
    # non-weekly tasks instead, exercising Daily 3's deterministic fallback;
    # weekly_model.await_count then counts weekly calls only, as asserted.
    weekly_model = AsyncMock(
        return_value=WeeklyStrategy.model_validate(fixture_strategy(start))
    )

    async def model(self, task, data, schema, *args, **kwargs):
        if schema is WeeklyStrategy:
            return await weekly_model(task, data, schema)
        raise AppError("LLM_UNAVAILABLE", "Model unavailable in weekly test", 503)

    monkeypatch.setattr("app.services.llm.LLMClient.generate", model)
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(CreatorProfile(user_id=user.id, timezone="UTC", data={"strategy": "grow"}))
        await db.commit()
        first = await generate_week(db, user.id, None, body)
        await db.commit()
        repeat = await generate_week(db, user.id, None, body)
        assert repeat == first
        assert weekly_model.await_count == 1
        guidance = await strategy_for_day(db, user.id, now().date())
        assert guidance["day"]["objective"] == "engage"
        assert first["format_quotas_enforced"] is False
        run = AuditRun(
            user_id=user.id, kind="engine", status="running", steps={}, context={"action": "daily3"}
        )
        db.add(run)
        await db.commit()
        await EngineOrchestrator(db, redis, run).daily()
        brief = await db.scalar(select(IntelligenceBrief))
        assert brief.data["objective"] == "engage"
        assert brief.data["weekly_strategy"]["strategy_id"] == first["strategy_id"]
        await db.commit()
        assert (
            len(
                (
                    await db.scalars(
                        select(EngineEvent).where(EngineEvent.kind == "weekly_strategy")
                    )
                ).all()
            )
            == 1
        )
        changed = fixture_strategy(start)
        for entry in changed["days"]:
            entry["objective"] = "grow"
        weekly_model.return_value = WeeklyStrategy.model_validate(changed)
        alternative = await generate_week(
            db, user.id, None, body.model_copy(update={"notes": "Alternative week"})
        )
        assert (await strategy_for_day(db, user.id, now().date()))["strategy_id"] == alternative[
            "strategy_id"
        ]
        await generate_week(db, user.id, None, body)
        assert weekly_model.await_count == 2
        assert (await strategy_for_day(db, user.id, now().date()))["strategy_id"] == first[
            "strategy_id"
        ]
        assert brief.data["objective"] == "engage"
        await db.commit()
    own = await client.get("/api/v1/strategy/weekly", headers=headers)
    assert own.json()["status"] == "available"
    other, _ = await register(client, "other-week")
    assert (await client.get("/api/v1/strategy/weekly", headers=other)).json()["data"] is None
