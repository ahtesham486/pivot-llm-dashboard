from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import CreatorProfile, EngineEvent
from app.models.entities import now, uid


async def confirmed_constraints(db, user_id):
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    return list(profile.data.get("constraints", [])) if profile else []


async def decide_constraint(db, user_id, body):
    profile = await db.scalar(
        select(CreatorProfile).where(CreatorProfile.user_id == user_id).with_for_update()
    )
    if not profile:
        raise AppError("PROFILE_REQUIRED", "Complete the creator profile first", 409)
    values = list(profile.data.get("constraints", []))
    previous = list(values)
    if body.action == "add" and body.constraint not in values:
        if len(values) >= 30:
            raise AppError(
                "CONSTRAINT_LIMIT", "At most 30 persistent constraints are supported", 422
            )
        values.append(body.constraint)
    elif body.action == "remove":
        values = [value for value in values if value != body.constraint]
    profile.data = {**profile.data, "constraints": values}
    profile.updated_at = now()
    event = EngineEvent(
        user_id=user_id,
        event_key=f"constraint-decision:{uid()}",
        kind="constraint_decision",
        subject_id=profile.id,
        data={
            "confirmed": True,
            "action": body.action,
            "constraint": body.constraint,
            "before": previous,
            "after": values,
            "changed": previous != values,
            "source": "explicit_creator_confirmation",
            "retroactive_rewrite": False,
        },
    )
    db.add(event)
    await db.flush()
    return {
        "decision_id": event.id,
        "constraints": values,
        "changed": previous != values,
        "scope": "future_generation_and_iteration",
    }
