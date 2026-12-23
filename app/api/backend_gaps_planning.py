"""Area B routes: calendar/dashboard/analytics/creation/stories/content-bank/planner.

Prefix-less router; coordinator mounts it under /api/v1. Existing routes
(GET /calendar, /dashboard, /content-bank, /stories/daily, /creation, /plans)
are untouched — everything here is additive (v2 / new sub-paths).
"""

from __future__ import annotations

from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.api.deps import DB, CurrentUser
from app.services import backend_gaps_planning as svc

router = APIRouter(tags=["backend-gaps-planning"])


class Body(BaseModel):
    model_config = {"extra": "allow"}


class EventBody(Body):
    title: str | None = None
    starts_at: str | None = None
    ends_at: str | None = None
    platform: str | None = None
    type: str | None = None
    status: str | None = None
    description: str | None = None
    idea_id: str | None = None
    story_id: str | None = None
    planner_slot_id: str | None = None
    recurrence: str | None = None
    recurrence_count: int | None = None
    force: bool = False


def _dump(body: BaseModel) -> dict:
    return {k: v for k, v in body.model_dump().items() if v is not None}


# ------------------------------------------------------------------ Calendar
@router.post("/calendar/events/from-planner-slot", status_code=201)
async def event_from_planner_slot(body: Body, user: CurrentUser, db: DB):
    return await svc.event_from_planner_slot(db, user.id, body.model_dump())


@router.post("/calendar/events/from-story", status_code=201)
async def event_from_story(body: Body, user: CurrentUser, db: DB):
    return await svc.event_from_story(db, user.id, body.model_dump())


@router.post("/calendar/events", status_code=201)
async def create_event(body: EventBody, user: CurrentUser, db: DB):
    data = _dump(body)
    return await svc.create_event(db, user.id, data, force=bool(data.pop("force", False)))


@router.get("/calendar/events")
async def list_events(
    user: CurrentUser,
    db: DB,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    type: str | None = None,
    platform: str | None = None,
    status: str | None = None,
    timezone: str = "UTC",
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    return await svc.list_events(
        db,
        user.id,
        range_from=from_,
        range_to=to,
        type_=type,
        platform=platform,
        status=status,
        timezone=timezone,
        limit=limit,
        offset=offset,
    )


@router.get("/calendar/upcoming")
async def upcoming(user: CurrentUser, db: DB, days: int = Query(7, ge=1, le=90)):
    return await svc.upcoming_events(db, user.id, days)


@router.get("/calendar/reminders")
async def reminders(user: CurrentUser, db: DB):
    return await svc.due_reminders(db, user.id)


@router.get("/calendar/events/{event_id}")
async def get_event(event_id: str, user: CurrentUser, db: DB):
    return await svc.get_event(db, user.id, event_id)


@router.patch("/calendar/events/{event_id}")
async def update_event(event_id: str, body: EventBody, user: CurrentUser, db: DB):
    data = _dump(body)
    return await svc.update_event(db, user.id, event_id, data, force=bool(data.pop("force", False)))


@router.delete("/calendar/events/{event_id}")
async def delete_event(event_id: str, user: CurrentUser, db: DB):
    return await svc.delete_event(db, user.id, event_id)


@router.post("/calendar/events/{event_id}/cancel")
async def cancel_event(event_id: str, user: CurrentUser, db: DB):
    return await svc.cancel_event(db, user.id, event_id)


@router.post("/calendar/events/{event_id}/remind", status_code=201)
async def remind_event(event_id: str, user: CurrentUser, db: DB, body: Body | None = None):
    return await svc.remind_event(db, user.id, event_id, body.model_dump() if body else None)


# ----------------------------------------------------------------- Dashboard
@router.get("/dashboard/v2")
async def dashboard_v2(user: CurrentUser, db: DB):
    return await svc.dashboard_v2(db, user.id)


# ----------------------------------------------------------------- Analytics
@router.get("/analytics/summary")
async def analytics_summary(
    user: CurrentUser,
    db: DB,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    platform: str | None = None,
):
    return await svc.analytics_summary(
        db, user.id, range_from=from_, range_to=to, platform=platform
    )


@router.get("/analytics/export.csv")
async def analytics_export(
    user: CurrentUser,
    db: DB,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    platform: str | None = None,
):
    content = await svc.analytics_csv(db, user.id, range_from=from_, range_to=to, platform=platform)
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="analytics-export.csv"'},
    )


# ------------------------------------------------------------------ Creation
class CreationBody(Body):
    type: str
    tone: str | None = None
    platform: str | None = None
    objective: str | None = None
    brief: str
    evidence_refs: list = Field(default_factory=list)


@router.post("/creation/v2", status_code=201)
async def create_creation(body: CreationBody, user: CurrentUser, db: DB):
    return await svc.create_creation(db, user.id, body.model_dump())


@router.get("/creation/history")
async def creation_history(
    user: CurrentUser,
    db: DB,
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    return await svc.creation_history(db, user.id, limit, offset)


@router.get("/creation/quota")
async def creation_quota(user: CurrentUser, db: DB):
    return await svc.creation_quota(db, user.id)


@router.get("/creation/{creation_id}")
async def get_creation(creation_id: str, user: CurrentUser, db: DB):
    return await svc.get_creation(db, user.id, creation_id)


# ------------------------------------------------------------------- Stories
@router.post("/stories/v2/generate", status_code=201)
async def generate_stories(body: Body, user: CurrentUser, db: DB):
    return await svc.generate_stories(db, user.id, body.model_dump())


@router.get("/stories/streak")
async def story_streak(user: CurrentUser, db: DB):
    return await svc.story_streak(db, user.id)


@router.post("/stories/{story_id}/schedule", status_code=201)
async def schedule_story(story_id: str, body: Body, user: CurrentUser, db: DB):
    return await svc.schedule_story(db, user.id, story_id, body.model_dump())


@router.post("/stories/{story_id}/outcome", status_code=201)
async def story_outcome(story_id: str, body: Body, user: CurrentUser, db: DB):
    return await svc.story_outcome(db, user.id, story_id, body.model_dump())


# --------------------------------------------------------------- Content bank
@router.post("/content-bank/manual", status_code=201)
async def create_manual(body: Body, user: CurrentUser, db: DB):
    return await svc.create_manual_idea(db, user.id, body.model_dump())


@router.get("/content-bank/v2")
async def content_bank_v2(
    user: CurrentUser,
    db: DB,
    source: str | None = None,
    sort: str = "newest",
    search: str | None = Query(None, max_length=200),
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    return await svc.content_bank_v2(
        db, user.id, source=source, sort=sort, search=search, limit=limit, offset=offset
    )


@router.post("/content-bank/bulk")
async def content_bank_bulk(body: Body, user: CurrentUser, db: DB):
    return await svc.content_bank_bulk(db, user.id, body.model_dump())


@router.post("/content-bank/{idea_id}/outcome", status_code=201)
async def content_bank_outcome(idea_id: str, body: Body, user: CurrentUser, db: DB):
    return await svc.content_bank_outcome(db, user.id, idea_id, body.model_dump())


# ------------------------------------------------------------------- Planner
@router.post("/planner/v2/validate")
async def planner_validate(body: Body, user: CurrentUser, db: DB):
    return await svc.planner_validate(db, user.id, body.model_dump())


@router.get("/planner/v2/single-source")
async def planner_single_source(user: CurrentUser, db: DB):
    return svc.planner_single_source()


@router.post("/planner/v2/slots/{slot_id}/reschedule", status_code=201)
async def planner_slot_reschedule(slot_id: str, body: Body, user: CurrentUser, db: DB):
    return await svc.planner_slot_action(db, user.id, slot_id, "reschedule", body.model_dump())


@router.post("/planner/v2/slots/{slot_id}/cancel", status_code=201)
async def planner_slot_cancel(slot_id: str, user: CurrentUser, db: DB, body: Body | None = None):
    return await svc.planner_slot_action(
        db, user.id, slot_id, "cancel", body.model_dump() if body else {}
    )
