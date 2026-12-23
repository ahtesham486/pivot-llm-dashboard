from datetime import date, datetime, timedelta

from sqlalchemy import select

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import BrandLead, EngineEvent, IdeaState, IdeaVersion, Publication
from app.models.entities import now, uid
from app.services.engine_policy import aware
from app.services.planner import PlannerService
from app.services.versions import VersionService

CLOSED = {"lost", "completed"}


def latest_follow_up(lead, today, week_end):
    events = [
        item
        for item in lead.data.get("outreach", [])
        if item.get("kind") in {"sent", "follow_up", "response"}
        and item.get("occurred_on")
        and item["occurred_on"] <= today.isoformat()
    ]
    if lead.stage in CLOSED or not any(item["kind"] in {"sent", "follow_up"} for item in events):
        return None
    events.sort(key=lambda item: item["occurred_on"])
    if not events or not events[-1].get("next_action_on"):
        return None
    event = events[-1]
    try:
        due = date.fromisoformat(event["next_action_on"])
    except (ValueError, TypeError):
        return None
    if due > week_end:
        return None
    return {
        "lead_id": lead.id,
        "brand_name": lead.data["brand_name"],
        "communication_id": event["id"],
        "due_on": due,
        "overdue": due < today,
        "provenance": "creator_recorded",
    }


async def create_plan(db, user_id, body):
    planner = PlannerService(db, user_id)
    local = await planner.clock()
    if body.week_start + timedelta(days=6) < local.date():
        raise AppError("PAST_MISSION_WEEK", "Choose the current or a future week", 422)
    for item in body.missions:
        lead = await owned(db, BrandLead, item.lead_id, user_id)
        if lead.stage in CLOSED:
            raise AppError(
                "BRAND_LEAD_CLOSED", "Reopen the brand lead before planning outreach", 409
            )
        _, state = await VersionService(db, user_id).state(item.idea_id)
        version = await db.scalar(
            select(IdeaVersion).where(
                IdeaVersion.user_id == user_id,
                IdeaVersion.idea_id == item.idea_id,
                IdeaVersion.number == item.version,
            )
        )
        if not version:
            raise AppError(
                "VERSION_NOT_FOUND", "Select an exact saved contextual post version", 404
            )
        post_local = item.contextual_post_at.astimezone(local.tzinfo)
        if post_local.date() > item.contact_on:
            raise AppError(
                "CONTEXT_BEFORE_OUTREACH",
                "Schedule the contextual post on or before the contact day; contact readiness requires actual publication",
                422,
            )
        if aware(item.contextual_post_at) < now():
            # Past contextual posts must already have a real, verified publication.
            publication = await db.scalar(
                select(Publication.id).where(
                    Publication.user_id == user_id,
                    Publication.idea_id == item.idea_id,
                    Publication.version == item.version,
                    Publication.verified.is_(True),
                    Publication.published_at <= now(),
                )
            )
            if not publication:
                raise AppError(
                    "PAST_CONTEXT_UNVERIFIED",
                    "Past contextual content needs a verified publication",
                    409,
                )
        elif state.scheduled_at and aware(state.scheduled_at) != aware(item.contextual_post_at):
            raise AppError(
                "CALENDAR_CONFLICT",
                "Reschedule the existing calendar entry explicitly before creating this mission",
                409,
            )
        else:
            state.scheduled_at = item.contextual_post_at
    event = EngineEvent(
        user_id=user_id,
        event_key=f"outreach-mission:{uid()}",
        kind="weekly_outreach_mission",
        subject_id=user_id,
        data=body.model_dump(mode="json"),
    )
    db.add(event)
    await db.flush()
    return await plan_view(db, user_id, event)


async def plan_view(db, user_id, event):
    local = await PlannerService(db, user_id).clock()
    today = local.date()
    steps = []
    for item in event.data["missions"]:
        lead = await db.scalar(
            select(BrandLead).where(BrandLead.user_id == user_id, BrandLead.id == item["lead_id"])
        )
        state = await db.scalar(
            select(IdeaState).where(
                IdeaState.user_id == user_id, IdeaState.idea_id == item["idea_id"]
            )
        )
        publication = await db.scalar(
            select(Publication)
            .where(
                Publication.user_id == user_id,
                Publication.idea_id == item["idea_id"],
                Publication.version == item["version"],
                Publication.verified.is_(True),
                Publication.published_at <= now(),
            )
            .order_by(Publication.published_at.desc())
            .limit(1)
        )
        if publication and publication.data.get("availability") == "removed":
            publication = None
        warnings = []
        status = "prepare_contextual_post"
        if not lead or not state:
            status = "source_unavailable"
        elif lead.stage in CLOSED:
            status = "closed"
        elif publication:
            status = (
                "ready_for_manual_contact"
                if today >= date.fromisoformat(item["contact_on"])
                else "wait_for_contact_day"
            )
            sent = [
                entry
                for entry in lead.data.get("outreach", [])
                if entry.get("kind") in {"sent", "follow_up"}
                and entry.get("occurred_on")
                and entry["occurred_on"] <= today.isoformat()
                and entry["occurred_on"]
                >= aware(publication.published_at).astimezone(local.tzinfo).date().isoformat()
            ]
            if sent:
                status = "creator_recorded_contact"
        if (
            state
            and state.scheduled_at
            and aware(state.scheduled_at)
            != aware(datetime.fromisoformat(item["contextual_post_at"]))
        ):
            warnings.append("Calendar rescheduled after this immutable mission snapshot")
        if state and state.current_version != item["version"]:
            warnings.append(
                "Current draft changed; this mission remains linked to its selected version"
            )
        steps.append(
            {
                **item,
                "brand_name": lead.data["brand_name"] if lead else "Unavailable brand record",
                "calendar_post_at": state.scheduled_at if state else None,
                "state": status,
                "publication_id": publication.id if publication else None,
                "warnings": warnings,
            }
        )
    leads = (await db.scalars(select(BrandLead).where(BrandLead.user_id == user_id))).all()
    week_end = date.fromisoformat(event.data["week_start"]) + timedelta(days=6)
    followups = [value for lead in leads if (value := latest_follow_up(lead, today, week_end))]
    return {
        "mission_plan_id": event.id,
        "week_start": event.data["week_start"],
        "target_brands": len(steps),
        "missions": steps,
        "due_follow_ups": sorted(followups, key=lambda item: (item["due_on"], item["lead_id"])),
        "automatically_sent": False,
    }
