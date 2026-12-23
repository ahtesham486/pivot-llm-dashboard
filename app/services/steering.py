"""Explicit steering preferences; editing behaviour is never performance evidence."""

import re
from collections import Counter
from datetime import timedelta

from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import CreatorProfile, EngineEvent
from app.models.entities import now, uid
from app.services.engine_policy import CHIPS


async def steering_history(db, user_id):
    return (
        await db.scalars(
            select(EngineEvent)
            .where(
                EngineEvent.user_id == user_id,
                EngineEvent.kind == "steering",
                EngineEvent.created_at >= now() - timedelta(days=30),
            )
            .order_by(EngineEvent.created_at.desc())
        )
    ).all()


def direction_counts(events):
    counts: Counter[tuple[str, str]] = Counter()
    for event in events:
        for element in set(event.data.get("elements", ["whole_idea"])):
            directions = set(event.data.get("chips", []))
            directions.update(event.data.get("text_directions", {}).get(element, []))
            for chip in directions:
                counts[(element, chip)] += 1
    return counts


def canonical_directions(instruction, elements):
    """Count only unambiguous, single-element requests; abstain on negation.

    This is preference-prompt evidence, never consent or performance evidence.
    Original free text is not persisted in the observation event.
    """
    if len(elements) != 1 or elements[0] not in CHIPS:
        return {}
    text = " ".join(instruction.lower().split())
    if re.search(r"\b(?:not|no|never|don't|dont|avoid|nahi|nahin|mat)\b", text):
        return {}
    patterns = {
        "shorter": r"\b(?:shorter|shorten|chota|chhota|mukhtasar)\b",
        "simpler": r"\b(?:simpler|simplify|asaan|asan)\b",
        "more_examples": r"\b(?:more examples|add examples|misal do|misaal do)\b",
        "more_educational": r"\b(?:more educational|teach more)\b",
        "more_specific": r"\b(?:more specific|zyada specific)\b",
        "more_conversational": r"\b(?:more conversational)\b",
        "more_direct": r"\b(?:more direct|seedha)\b",
        "less_promotional": r"\b(?:less promotional|kam promotional)\b",
    }
    element = elements[0]
    matches = [
        chip for chip in CHIPS[element] if chip in patterns and re.search(patterns[chip], text)
    ]
    return {element: matches} if matches else {}


async def preference_suggestions(db, user_id):
    events = await steering_history(db, user_id)
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    decisions = (profile.data if profile else {}).get("steering_prompt_decisions", {})
    suggestions = []
    for (element, chip), count in direction_counts(events).items():
        state = decisions.get(element + ":" + chip, {})
        if state.get("accepted") or state.get("ignored", 0) >= 3:
            continue
        if count >= 5 or (count >= 2 and count / max(1, len(events)) > 0.20):
            suggestions.append(
                {
                    "element": element,
                    "chip": chip,
                    "occurrences": count,
                    "iterations": len(events),
                    "share": count / len(events),
                    "requires_opt_in": True,
                    "performance_evidence": False,
                }
            )
    return {
        "window_days": 30,
        "suggestions": sorted(
            suggestions, key=lambda row: (-row["occurrences"], row["element"], row["chip"])
        ),
        "automatic_preference_changes": False,
    }


async def decide_preference(db, user_id, body):
    allowed = (
        set(CHIPS.get(body.element, []))
        if body.element != "whole_idea"
        else {chip for values in CHIPS.values() for chip in values}
    )
    if body.chip not in allowed:
        raise AppError("INVALID_CHIP", "Choose a chip supported by this element", 422)
    profile = await db.scalar(
        select(CreatorProfile).where(CreatorProfile.user_id == user_id).with_for_update()
    )
    if not profile:
        raise AppError("PROFILE_REQUIRED", "Complete creator profile before setting defaults", 422)
    decisions = dict(profile.data.get("steering_prompt_decisions", {}))
    defaults = {
        key: list(value) for key, value in profile.data.get("steering_defaults", {}).items()
    }
    key = body.element + ":" + body.chip
    previous = decisions.get(key, {"ignored": 0, "accepted": False})
    if body.action == "accept":
        defaults[body.element] = sorted(set(defaults.get(body.element, [])) | {body.chip})
        decisions[key] = {**previous, "accepted": True}
    elif body.action == "ignore":
        decisions[key] = {**previous, "ignored": min(3, previous.get("ignored", 0) + 1)}
    else:
        defaults[body.element] = [
            value for value in defaults.get(body.element, []) if value != body.chip
        ]
        decisions[key] = {"ignored": 0, "accepted": False}
    profile.data = {
        **profile.data,
        "steering_defaults": defaults,
        "steering_prompt_decisions": decisions,
        "voice_preferences_updated_at": now().isoformat(),
    }
    db.add(
        EngineEvent(
            user_id=user_id,
            event_key="preference:" + uid(),
            kind="steering_preference_decision",
            subject_id=profile.id,
            data={
                **body.model_dump(),
                "explicit_consent": body.action == "accept",
                "performance_evidence": False,
            },
        )
    )
    await db.flush()
    return {
        "element": body.element,
        "chip": body.chip,
        "state": decisions[key],
        "defaults": defaults,
        "performance_evidence": False,
    }


async def ranked_chips(db, user_id, element, idea_id=None):
    if element not in CHIPS:
        raise AppError("UNKNOWN_ELEMENT", "Choose an element from the steering catalogue", 422)
    available, reason, version = True, None, None
    if idea_id:
        from app.api.deps import owned
        from app.models.engine import IdeaState
        from app.models.entities import ContentIdea

        idea = await owned(db, ContentIdea, idea_id, user_id)
        state = await db.scalar(
            select(IdeaState).where(IdeaState.idea_id == idea_id, IdeaState.user_id == user_id)
        )
        version = state.current_version if state else 1
        if element not in idea.data:
            available, reason = False, "element_not_in_this_format"
        elif state and element in state.locks:
            available, reason = False, "explicit_unlock_required"
    counts = direction_counts(await steering_history(db, user_id))
    values = sorted(
        CHIPS[element], key=lambda chip: (-counts[(element, chip)], CHIPS[element].index(chip))
    )
    return {
        "element": element,
        "idea_id": idea_id,
        "version": version,
        "available": available,
        "unavailable_reason": reason,
        "chips": values if available else [],
        "options": [{"chip": chip, "observed_uses": counts[(element, chip)]} for chip in values]
        if available
        else [],
        "ranking_basis": "observed_use_then_fixed_catalogue_order",
        "calibrated_confidence": None,
    }
