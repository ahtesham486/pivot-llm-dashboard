"""Weekly objectives feed daily scoring without allocating fixed format quotas."""

from datetime import timedelta

from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import CreatorProfile, EngineEvent
from app.models.entities import now
from app.schemas.weekly import WeeklyStrategy, WeeklyStrategyInput
from app.services.engine_policy import fingerprint
from app.services.llm import LLMClient
from app.services.planner import PlannerService


async def strategy_for_day(db, user_id, day):
    start = day - timedelta(days=day.weekday())
    pointer = await db.scalar(
        select(EngineEvent).where(
            EngineEvent.user_id == user_id, EngineEvent.event_key == f"weekly-active:{start}"
        )
    )
    if pointer:
        selected = await db.scalar(
            select(EngineEvent).where(
                EngineEvent.user_id == user_id,
                EngineEvent.id == pointer.data.get("strategy_id"),
                EngineEvent.kind == "weekly_strategy",
            )
        )
        rows = [selected] if selected else []
    else:
        rows = None
    rows = (
        rows
        if rows is not None
        else (
            await db.scalars(
                select(EngineEvent)
                .where(
                    EngineEvent.user_id == user_id,
                    EngineEvent.kind == "weekly_strategy",
                    EngineEvent.data["week_start"].as_string() == str(start),
                )
                .order_by(EngineEvent.created_at.desc())
                .limit(1)
            )
        ).all()
    )
    if not rows:
        return None
    result = rows[0].data
    entry = next((item for item in result["strategy"]["days"] if item["day"] == str(day)), None)
    return (
        {
            "strategy_id": rows[0].id,
            "week_start": str(start),
            "day": entry,
            "time_estimates_calibrated": False,
        }
        if entry
        else None
    )


async def activate_week(db, user_id, event):
    key = f"weekly-active:{event.data['week_start']}"
    pointer = await db.scalar(
        select(EngineEvent)
        .where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
        .with_for_update()
    )
    data = {"strategy_id": event.id, "selected_at": now().isoformat()}
    if pointer:
        pointer.data = data
    else:
        db.add(
            EngineEvent(
                user_id=user_id,
                event_key=key,
                kind="weekly_strategy_selection",
                subject_id=user_id,
                data=data,
            )
        )
    await db.flush()


async def generate_week(db, user_id, run_id, body: WeeklyStrategyInput):
    today = (await PlannerService(db, user_id).clock()).date()
    if body.week_start + timedelta(days=6) < today:
        raise AppError("PAST_STRATEGY", "Choose the current or a future week", 422)
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    if not profile:
        raise AppError("PROFILE_REQUIRED", "Complete creator profile first", 409)
    source = {**body.model_dump(mode="json"), "profile": profile.data, "timezone": profile.timezone}
    key = "weekly-strategy:" + fingerprint(source)
    previous = await db.scalar(
        select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
    )
    if previous:
        await activate_week(db, user_id, previous)
        return {"strategy_id": previous.id, **previous.data}
    strategy = await LLMClient(db, user_id, run_id).generate(
        "weekly_strategy", source, WeeklyStrategy
    )
    strategy = WeeklyStrategy.model_validate(
        strategy.model_dump(mode="json"), context={"source": source}
    )
    data = {
        "week_start": str(body.week_start),
        "timezone": profile.timezone,
        "strategy": strategy.model_dump(mode="json"),
        "available_minutes": body.available_minutes,
        "created_at": now().isoformat(),
        "format_quotas_enforced": False,
        "time_estimates_calibrated": False,
        "performance_evidence": False,
    }
    event = EngineEvent(
        user_id=user_id, event_key=key, kind="weekly_strategy", subject_id=user_id, data=data
    )
    db.add(event)
    await db.flush()
    await activate_week(db, user_id, event)
    return {"strategy_id": event.id, **data}
