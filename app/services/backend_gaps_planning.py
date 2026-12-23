"""Area B backend gaps: planning/dashboard/analytics/creation/stories/content-bank.

Additive only. New state lives in tenant-scoped ``CompletionRecord`` rows
(kinds prefixed per feature); aggregates read existing models where safe
(ContentIdea/IdeaState, IngestedPost, Publication, Invoice, IssuedReport,
SourceEvidence, CreatorProfile, InstagramAccount, PublishingJob).

Honesty contract: no LLM calls and no fabricated metrics. Creation/story
drafts are deterministic templates grounded only in the supplied brief /
instruction / evidence refs and are labelled as drafts. Scores are
``unavailable`` with a reason when verified data is insufficient.
"""

from __future__ import annotations

import calendar as _calendar
import csv
import io
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select

from app.core.errors import AppError
from app.models.completion import CompletionRecord
from app.models.engine import (
    CreatorProfile,
    IdeaState,
    IngestedPost,
    Invoice,
    IssuedReport,
    PlanSlot,
    Publication,
    PublishingJob,
    SourceEvidence,
)
from app.models.entities import ContentIdea, InstagramAccount, now

PLATFORMS = {"tiktok", "instagram", "youtube", "linkedin", "x"}
EVENT_TYPES = {"post", "reminder", "task"}
EVENT_STATUSES = {"draft", "scheduled", "planned", "published", "cancelled"}
RECURRENCES = {"none", "daily", "weekly", "monthly"}
OBJECTIVES = {"followers", "engagement", "grow", "engage", "both"}
CREATION_TYPES = {"script", "caption", "hook", "cta", "carousel", "reel"}
CREATION_TONES = {"funny", "inspirational", "educational", "professional", "casual", "bold"}
STORY_DAILY_GENERATION_LIMIT = 5
CREATION_MONTHLY_LIMIT = 100
MAX_RECURRENCE_EXPANSION = 100
DEFAULT_EVENT_MINUTES = 60


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def aware(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def iso(value):
    return aware(value).isoformat() if value else None


def parse_dt(value, field):
    """Parse a tz-aware datetime; naive input is a 422 (timezone required)."""
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            raise AppError("INVALID_DATETIME", f"{field} must be ISO-8601 datetime", 422) from None
    if dt.tzinfo is None:
        raise AppError(
            "TIMEZONE_REQUIRED", f"{field} must include a timezone offset", 422, field=field
        )
    return dt.astimezone(UTC)


def parse_range_bound(value, field, *, end=False):
    if value is None:
        return None
    text = str(value)
    try:
        if len(text) == 10:  # plain date
            day = date.fromisoformat(text)
            base = datetime(day.year, day.month, day.day, tzinfo=UTC)
            return base + timedelta(days=1) if end else base
        return parse_dt(text, field)
    except AppError:
        raise
    except ValueError:
        raise AppError("INVALID_DATETIME", f"{field} must be ISO-8601 date/datetime", 422) from None


def tz_or_422(name):
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        raise AppError("INVALID_TIMEZONE", f"Unknown timezone: {name}", 422) from None


def check(value, allowed, field):
    if value not in allowed:
        raise AppError(
            "INVALID_VALUE", f"{field} must be one of {sorted(allowed)}", 422, field=field
        )
    return value


async def records(db, user_id, kind, status=None):
    query = select(CompletionRecord).where(
        CompletionRecord.user_id == user_id, CompletionRecord.kind == kind
    )
    if status:
        query = query.where(CompletionRecord.status == status)
    rows = (await db.scalars(query.order_by(CompletionRecord.created_at.desc()))).all()
    return list(rows)


async def add_record(
    db, user_id, kind, payload, *, key="", status="active", origin="creator_owned"
):
    row = CompletionRecord(
        user_id=user_id, kind=kind, key=key, status=status, origin=origin, payload=payload
    )
    db.add(row)
    await db.flush()
    return row


async def get_record(db, user_id, kind, record_id):
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == record_id,
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == kind,
        )
    )
    if not row:
        raise AppError("NOT_FOUND", "Resource not found", 404)
    return row


def objective_or_default(value):
    objective = (value or "both").lower()
    check(objective, OBJECTIVES, "objective")
    return {"grow": "followers", "engage": "engagement"}.get(objective, objective)


# --------------------------------------------------------------------------- #
# Calendar events
# --------------------------------------------------------------------------- #
def event_end(payload):
    start = aware(payload["starts_at"])
    if payload.get("ends_at"):
        return aware(payload["ends_at"])
    return start + timedelta(minutes=DEFAULT_EVENT_MINUTES)


def computed_state(payload, at=None):
    at = at or now()
    status = payload.get("status", "scheduled")
    if status == "cancelled":
        return "cancelled"
    if status == "published":
        return "published"
    start, end = aware(payload["starts_at"]), event_end(payload)
    if at < start:
        return "planned"
    if start <= at <= end:
        return "due"
    return "missed"


def event_view(row, payload=None, *, occurrence_index=0, starts_at=None):
    payload = dict(payload or row.payload)
    if starts_at is not None:
        duration = event_end(payload) - aware(payload["starts_at"])
        payload["starts_at"] = iso(starts_at)
        if payload.get("ends_at"):
            payload["ends_at"] = iso(starts_at + duration)
    return {
        "id": row.id,
        "title": payload.get("title"),
        "starts_at": payload.get("starts_at"),
        "ends_at": payload.get("ends_at"),
        "platform": payload.get("platform"),
        "type": payload.get("type", "post"),
        "status": payload.get("status", "scheduled"),
        "state": computed_state(payload),
        "description": payload.get("description"),
        "idea_id": payload.get("idea_id"),
        "story_id": payload.get("story_id"),
        "planner_slot_id": payload.get("planner_slot_id"),
        "recurrence": payload.get("recurrence", "none"),
        "recurrence_count": payload.get("recurrence_count"),
        "occurrence_index": occurrence_index,
        "is_recurring_occurrence": occurrence_index > 0,
        "source": payload.get("source", "manual"),
        "created_at": iso(row.created_at),
    }


def _add_months(dt, months):
    month = dt.month - 1 + months
    year, month = dt.year + month // 12, month % 12 + 1
    day = min(dt.day, _calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def occurrences(payload, range_start=None, range_end=None):
    """Yield (index, starts_at) for a (possibly recurring) event, capped."""
    start = aware(payload["starts_at"])
    recurrence = payload.get("recurrence", "none")
    count = payload.get("recurrence_count") or (1 if recurrence == "none" else 52)
    count = min(int(count), MAX_RECURRENCE_EXPANSION)
    for index in range(count):
        if recurrence == "daily":
            occ = start + timedelta(days=index)
        elif recurrence == "weekly":
            occ = start + timedelta(weeks=index)
        elif recurrence == "monthly":
            occ = _add_months(start, index)
        else:
            occ = start
        if range_start and occ < range_start:
            continue
        if range_end and occ >= range_end:
            if recurrence != "none":
                break
            continue
        yield index, occ


def validate_event_body(body, *, partial=False, existing=None):
    payload = dict(existing or {})
    fields = (
        "title",
        "platform",
        "type",
        "status",
        "description",
        "idea_id",
        "story_id",
        "planner_slot_id",
        "recurrence",
        "recurrence_count",
    )
    for field in fields:
        if body.get(field) is not None:
            payload[field] = body[field]
    if body.get("starts_at") is not None:
        payload["starts_at"] = iso(parse_dt(body["starts_at"], "starts_at"))
    if body.get("ends_at") is not None:
        payload["ends_at"] = iso(parse_dt(body["ends_at"], "ends_at"))
    if not partial:
        if not str(payload.get("title") or "").strip():
            raise AppError("TITLE_REQUIRED", "title is required", 422)
        if not payload.get("starts_at"):
            raise AppError("STARTS_AT_REQUIRED", "starts_at (tz-aware) is required", 422)
        payload.setdefault("type", "post")
        payload.setdefault("status", "scheduled")
        payload.setdefault("recurrence", "none")
        payload.setdefault("platform", "instagram")
    if payload.get("platform"):
        check(str(payload["platform"]).lower(), PLATFORMS, "platform")
        payload["platform"] = str(payload["platform"]).lower()
    check(payload.get("type", "post"), EVENT_TYPES, "type")
    check(payload.get("status", "scheduled"), EVENT_STATUSES, "status")
    check(payload.get("recurrence", "none"), RECURRENCES, "recurrence")
    if payload.get("recurrence_count") is not None:
        count = int(payload["recurrence_count"])
        if not 1 <= count <= MAX_RECURRENCE_EXPANSION:
            raise AppError("INVALID_VALUE", "recurrence_count must be 1..100", 422)
        payload["recurrence_count"] = count
    if payload.get("ends_at") and aware(payload["ends_at"]) <= aware(payload["starts_at"]):
        raise AppError("INVALID_RANGE", "ends_at must be after starts_at", 422)
    return payload


async def _conflicts(db, user_id, payload, exclude_id=None):
    """Overlapping non-cancelled post events (incl. recurring occurrences)."""
    if payload.get("type", "post") != "post" or payload.get("status") == "cancelled":
        return []
    duration = event_end(payload) - aware(payload["starts_at"])
    mine = [(occ, occ + duration) for _, occ in occurrences(payload)]
    found = []
    for row in await records(db, user_id, "calendar_event"):
        other = row.payload or {}
        if row.id == exclude_id or other.get("type", "post") != "post":
            continue
        if other.get("status") == "cancelled" or row.status == "cancelled":
            continue
        other_duration = event_end(other) - aware(other["starts_at"])
        for _, occ in occurrences(other):
            if any(occ < end and start < occ + other_duration for start, end in mine):
                found.append(row.id)
                break
    return found


async def create_event(db, user_id, body, *, force=False, source="manual"):
    payload = validate_event_body(body)
    payload["source"] = source
    conflicts = await _conflicts(db, user_id, payload)
    if conflicts and not force:
        raise AppError(
            "CALENDAR_CONFLICT",
            "Overlaps an existing post event; pass force=true to schedule anyway",
            409,
            conflicting_event_ids=conflicts,
        )
    row = await add_record(
        db,
        user_id,
        "calendar_event",
        payload,
        status="cancelled" if payload["status"] == "cancelled" else "active",
    )
    row.key = row.id
    await db.commit()
    view = event_view(row)
    view["conflicts"] = conflicts
    return view


async def list_events(
    db,
    user_id,
    *,
    range_from=None,
    range_to=None,
    type_=None,
    platform=None,
    status=None,
    timezone="UTC",
    limit=50,
    offset=0,
):
    tz = tz_or_422(timezone)
    start_bound = parse_range_bound(range_from, "from")
    end_bound = parse_range_bound(range_to, "to", end=True)
    items = []
    for row in await records(db, user_id, "calendar_event"):
        payload = row.payload or {}
        if type_ and payload.get("type", "post") != type_:
            continue
        if platform and payload.get("platform") != platform:
            continue
        if status and payload.get("status", "scheduled") != status:
            continue
        for index, occ in occurrences(payload, start_bound, end_bound):
            items.append(event_view(row, occurrence_index=index, starts_at=occ))
    items.sort(key=lambda item: item["starts_at"])
    total = len(items)
    page = items[offset : offset + limit]
    groups: dict[str, list[str]] = defaultdict(list)
    for item in page:
        local_day = aware(item["starts_at"]).astimezone(tz).date().isoformat()
        item["local_date"] = local_day
        groups[local_day].append(item["id"])
    return {
        "items": page,
        "total": total,
        "limit": limit,
        "offset": offset,
        "timezone": timezone,
        "groups": dict(groups),
        "recurrence_expansion_cap": MAX_RECURRENCE_EXPANSION,
    }


async def get_event(db, user_id, event_id):
    return event_view(await get_record(db, user_id, "calendar_event", event_id))


async def update_event(db, user_id, event_id, body, *, force=False):
    row = await get_record(db, user_id, "calendar_event", event_id)
    payload = validate_event_body(body, partial=True, existing=row.payload)
    conflicts = await _conflicts(db, user_id, payload, exclude_id=row.id)
    if conflicts and not force:
        raise AppError(
            "CALENDAR_CONFLICT",
            "Overlaps an existing post event; pass force=true to schedule anyway",
            409,
            conflicting_event_ids=conflicts,
        )
    row.payload = payload
    row.status = "cancelled" if payload.get("status") == "cancelled" else "active"
    await db.commit()
    view = event_view(row)
    view["conflicts"] = conflicts
    return view


async def delete_event(db, user_id, event_id):
    row = await get_record(db, user_id, "calendar_event", event_id)
    await db.delete(row)
    await db.commit()
    return {"id": event_id, "deleted": True}


async def cancel_event(db, user_id, event_id):
    row = await get_record(db, user_id, "calendar_event", event_id)
    payload = dict(row.payload or {})
    payload["status"] = "cancelled"
    row.payload, row.status = payload, "cancelled"
    await db.commit()
    return event_view(row)


async def upcoming_events(db, user_id, days=7):
    start = now()
    result = await list_events(
        db,
        user_id,
        range_from=iso(start),
        range_to=iso(start + timedelta(days=days)),
        limit=MAX_RECURRENCE_EXPANSION,
    )
    result["days"] = days
    return result


async def due_reminders(db, user_id):
    at = now()
    due = []
    for row in await records(db, user_id, "calendar_event"):
        payload = row.payload or {}
        if payload.get("type") != "reminder" or payload.get("status") == "cancelled":
            continue
        for index, occ in occurrences(payload):
            if occ <= at:
                due.append(event_view(row, occurrence_index=index, starts_at=occ))
    due.sort(key=lambda item: item["starts_at"])
    return {"items": due, "total": len(due), "as_of": iso(at)}


async def remind_event(db, user_id, event_id, body=None):
    row = await get_record(db, user_id, "calendar_event", event_id)
    payload = row.payload or {}
    note = {
        "event_id": row.id,
        "title": payload.get("title"),
        "starts_at": payload.get("starts_at"),
        "channel": (body or {}).get("channel", "in_app"),
        "message": (body or {}).get("message")
        or f"Reminder: {payload.get('title')} at {payload.get('starts_at')}",
        "delivery": "recorded_only",
        "delivery_note": "Notification record created; no external push provider is wired here.",
        "created_at": iso(now()),
    }
    record = await add_record(db, user_id, "notification", note, key=row.id)
    await db.commit()
    return {"id": record.id, "kind": "notification", **note}


async def event_from_planner_slot(db, user_id, body):
    slot_id = body.get("planner_slot_id") or body.get("slot_id")
    title = body.get("title")
    starts_at = body.get("starts_at")
    platform = body.get("platform", "instagram")
    if slot_id and (not title or not starts_at):
        slot = await db.scalar(
            select(PlanSlot).where(PlanSlot.id == slot_id, PlanSlot.user_id == user_id)
        )
        if slot:
            title = title or f"Planned {slot.format} post"
            starts_at = (
                starts_at
                or datetime(
                    slot.publish_date.year,
                    slot.publish_date.month,
                    slot.publish_date.day,
                    9,
                    0,
                    tzinfo=UTC,
                ).isoformat()
            )
            platform = (slot.platforms or [platform])[0]
    if not starts_at:
        raise AppError(
            "STARTS_AT_REQUIRED", "starts_at or a known planner_slot_id is required", 422
        )
    return await create_event(
        db,
        user_id,
        {
            "title": title or "Planned post",
            "starts_at": starts_at,
            "ends_at": body.get("ends_at"),
            "platform": platform,
            "type": "post",
            "description": body.get("description"),
            "planner_slot_id": slot_id,
            "idea_id": body.get("idea_id"),
        },
        force=bool(body.get("force")),
        source="planner_slot",
    )


async def event_from_story(db, user_id, body):
    story_id = body.get("story_id")
    if not story_id:
        raise AppError("STORY_ID_REQUIRED", "story_id is required", 422)
    if not body.get("starts_at"):
        raise AppError("STARTS_AT_REQUIRED", "starts_at (tz-aware) is required", 422)
    return await create_event(
        db,
        user_id,
        {
            "title": body.get("title") or "Story",
            "starts_at": body["starts_at"],
            "ends_at": body.get("ends_at"),
            "platform": body.get("platform", "instagram"),
            "type": "post",
            "description": body.get("description"),
            "story_id": story_id,
        },
        force=bool(body.get("force")),
        source="story",
    )


# --------------------------------------------------------------------------- #
# Shared aggregate pieces (dashboard + analytics)
# --------------------------------------------------------------------------- #
def _metric(data, *names):
    if not isinstance(data, dict):
        return None
    for name in names:
        value = data.get(name)
        if isinstance(value, (int, float)):
            return value
        nested = data.get("metrics") or data.get("insights") or {}
        if isinstance(nested, dict) and isinstance(nested.get(name), (int, float)):
            return nested[name]
    return None


def pivot_score(posts):
    """Transparent score only from verified engagement counters, else honest gap."""
    scored = []
    for post in posts:
        views = _metric(post.data, "views", "view_count", "play_count", "reach")
        likes = _metric(post.data, "likes", "like_count") or 0
        comments = _metric(post.data, "comments", "comment_count") or 0
        if views:
            scored.append((likes + comments) / views)
    if len(scored) < 5:
        return {
            "status": "unavailable",
            "score": None,
            "confidence": "low",
            "reason": (
                f"Pivot Score needs at least 5 posts with verified view/engagement "
                f"counters; {len(scored)} available."
            ),
            "posts_with_metrics": len(scored),
            "formula": "mean((likes+comments)/views) scaled to 0-100, capped at 10% rate",
        }
    rate = sum(scored) / len(scored)
    return {
        "status": "available",
        "score": round(min(rate / 0.10, 1.0) * 100, 1),
        "confidence": "medium" if len(scored) < 20 else "high",
        "reason": None,
        "posts_with_metrics": len(scored),
        "formula": "mean((likes+comments)/views) scaled to 0-100, capped at 10% rate",
    }


async def _count(db, model, user_id, *where):
    query = select(func.count()).select_from(model).where(model.user_id == user_id, *where)
    return int(await db.scalar(query) or 0)


async def dashboard_v2(db, user_id):
    ideas = await _count(db, ContentIdea, user_id)
    scheduled_ideas = await _count(db, IdeaState, user_id, IdeaState.scheduled_at.is_not(None))
    events = await records(db, user_id, "calendar_event")
    upcoming = sum(1 for row in events if computed_state(row.payload or {}) in {"planned", "due"})
    experiments = int(
        await db.scalar(
            select(func.count())
            .select_from(CompletionRecord)
            .where(
                CompletionRecord.user_id == user_id,
                CompletionRecord.kind.like("%experiment%"),
            )
        )
        or 0
    )
    posts = list(
        (await db.scalars(select(IngestedPost).where(IngestedPost.user_id == user_id))).all()
    )

    invoices = list((await db.scalars(select(Invoice).where(Invoice.user_id == user_id))).all())
    today = now().date()
    by_status, by_currency = Counter(), defaultdict(int)
    overdue = due_soon = 0
    for invoice in invoices:
        by_status[invoice.status] += 1
        by_currency[invoice.currency] += invoice.total_minor or 0
        if invoice.status not in {"paid", "cancelled", "written_off", "draft"}:
            if invoice.due_date and invoice.due_date < today:
                overdue += 1
            elif invoice.due_date and invoice.due_date <= today + timedelta(days=7):
                due_soon += 1
    invoices_summary = {
        "total": len(invoices),
        "by_status": dict(by_status),
        "total_minor_by_currency": dict(by_currency),
        "overdue": overdue,
        "due_soon_7d": due_soon,
        "source": "invoices table" if invoices else "invoices table (no invoices yet; zeros)",
    }

    trends = list(
        (
            await db.scalars(
                select(SourceEvidence).where(
                    SourceEvidence.user_id == user_id, SourceEvidence.lane == "trend"
                )
            )
        ).all()
    )
    trends_summary = {
        "total": len(trends),
        "eligible": sum(1 for row in trends if row.eligible),
        "latest_observed_at": iso(max((aware(r.observed_at) for r in trends), default=None)),
        "source": "source_evidence lane=trend",
    }

    reports = list(
        (await db.scalars(select(IssuedReport).where(IssuedReport.user_id == user_id))).all()
    )
    reports_summary = {
        "total": len(reports),
        "by_kind": dict(Counter(r.kind for r in reports)),
        "latest_period_end": str(max((r.period_end for r in reports), default=None) or "") or None,
        "source": "issued_reports table",
    }

    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if account and account.last_sync:
        age_minutes = round((now() - aware(account.last_sync)).total_seconds() / 60, 1)
        sync = {
            "status": "available",
            "platform": "instagram",
            "last_sync_at": iso(account.last_sync),
            "age_minutes": age_minutes,
            "target_minutes": 15,
            "stale": age_minutes > 15,
        }
    else:
        sync = {
            "status": "unavailable",
            "platform": "instagram",
            "last_sync_at": None,
            "age_minutes": None,
            "target_minutes": 15,
            "stale": None,
            "reason": "No connected Instagram account / sync timestamp recorded.",
        }
    jobs = list(
        (await db.scalars(select(PublishingJob).where(PublishingJob.user_id == user_id))).all()
    )
    job_status = {
        "source": "publishing_jobs table",
        "by_status": dict(Counter(j.status for j in jobs)),
        "failed": sum(1 for j in jobs if j.status in {"failed", "error"}),
        "note": None
        if jobs
        else "No publishing jobs recorded; analysis-job SLA is not tracked here.",
    }

    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    profile_data = (profile.data if profile else {}) or {}
    profile_niche = profile_data.get("niche") or profile_data.get("profile_niche")
    analysed = Counter()
    for post in posts:
        label = (post.data or {}).get("niche") or (post.data or {}).get("category")
        if label:
            analysed[str(label)] += 1
    mix = profile_data.get("niche_mix") or profile_data.get("analysed_mix")
    if not mix and analysed:
        total = sum(analysed.values())
        mix = {key: round(value / total, 3) for key, value in analysed.items()}
    if profile_niche and mix:
        top = max(mix, key=mix.get)
        niche_surface = {
            "status": "available",
            "profile_niche": profile_niche,
            "analysed_mix": mix,
            "mismatch": top.lower() != str(profile_niche).lower(),
            "correction": (
                "Update the profile niche or confirm the analysed mix; Daily 3/leaders/"
                "trends re-derive from the corrected niche on next generation."
            ),
        }
    else:
        niche_surface = {
            "status": "unavailable",
            "profile_niche": profile_niche,
            "analysed_mix": mix or None,
            "mismatch": None,
            "reason": "Profile niche and/or analysed content mix not recorded yet.",
        }

    objective = objective_or_default(profile_data.get("objective"))
    return {
        "numbers": {
            "content_ideas": ideas,
            "scheduled": scheduled_ideas + upcoming,
            "scheduled_ideas": scheduled_ideas,
            "upcoming_calendar_events": upcoming,
            "experiments": experiments,
            "ingested_posts": len(posts),
        },
        "pivot_score": pivot_score(posts),
        "invoices": invoices_summary,
        "trends": trends_summary,
        "reports": reports_summary,
        "sync": sync,
        "jobs": job_status,
        "niche": niche_surface,
        "objective": {
            "current": objective,
            "default": "both",
            "source": "creator profile" if profile_data.get("objective") else "default",
        },
        "generated_at": iso(now()),
    }


# --------------------------------------------------------------------------- #
# Analytics
# --------------------------------------------------------------------------- #
async def analytics_summary(db, user_id, *, range_from=None, range_to=None, platform=None):
    if platform:
        check(platform.lower(), PLATFORMS, "platform")
        platform = platform.lower()
    start_bound = parse_range_bound(range_from, "from")
    end_bound = parse_range_bound(range_to, "to", end=True)
    posts = list(
        (
            await db.scalars(
                select(IngestedPost)
                .where(IngestedPost.user_id == user_id)
                .order_by(IngestedPost.published_at)
            )
        ).all()
    )

    def post_platform(post):
        return str((post.data or {}).get("platform") or "instagram").lower()

    in_range = [
        post
        for post in posts
        if (not platform or post_platform(post) == platform)
        and (not start_bound or aware(post.published_at) >= start_bound)
        and (not end_bound or aware(post.published_at) < end_bound)
    ]
    publications = await _count(db, Publication, user_id)
    outcomes = await records(db, user_id, "content_bank_outcome")
    outcomes += await records(db, user_id, "story_outcome")

    def engagement(post):
        return (_metric(post.data, "likes", "like_count") or 0) + (
            _metric(post.data, "comments", "comment_count") or 0
        )

    best = None
    if in_range:
        top = max(in_range, key=engagement)
        best = {
            "media_id": top.media_id,
            "platform": post_platform(top),
            "format": top.format,
            "published_at": iso(top.published_at),
            "engagement": engagement(top),
            "views": _metric(top.data, "views", "view_count", "play_count", "reach"),
            "provenance": "ingested_posts (creator-owned account data)",
        }
    buckets: dict[str, dict] = {}
    for post in in_range:
        day = aware(post.published_at).date().isoformat()
        bucket = buckets.setdefault(day, {"date": day, "posts": 0, "engagement": 0, "views": 0})
        bucket["posts"] += 1
        bucket["engagement"] += engagement(post)
        bucket["views"] += _metric(post.data, "views", "view_count", "play_count", "reach") or 0
    last_post = max((aware(p.published_at) for p in posts), default=None)
    if in_range:
        empty_state = None
    elif posts:
        empty_state = {
            "reason": "posts_outside_range",
            "explanation": (
                "No posts fall inside the selected range/platform. Your most recent "
                f"ingested post is from {iso(last_post)}; widen the range to see it."
            ),
            "last_post_at": iso(last_post),
        }
    else:
        empty_state = {
            "reason": "no_posts_ingested",
            "explanation": "No posts have been ingested for this account yet.",
            "last_post_at": None,
        }
    return {
        "range": {"from": iso(start_bound), "to": iso(end_bound), "platform": platform},
        "counts": {
            "posts_in_range": len(in_range),
            "posts_total": len(posts),
            "publications": publications,
            "recorded_outcomes": len(outcomes),
        },
        "best_content": best,
        "time_series": [buckets[key] for key in sorted(buckets)],
        "empty_state": empty_state,
        "pivot_score": pivot_score(in_range or posts),
        "platform_provenance": {
            "instagram": {
                "source": "ingested_posts",
                "posts": sum(1 for p in posts if post_platform(p) == "instagram"),
            },
            "tiktok": {
                "source": "unavailable",
                "posts": sum(1 for p in posts if post_platform(p) == "tiktok"),
                "reason": "TikTok ingestion is not connected; no TikTok metrics are shown.",
            },
        },
    }


async def analytics_csv(db, user_id, *, range_from=None, range_to=None, platform=None):
    summary = await analytics_summary(
        db, user_id, range_from=range_from, range_to=range_to, platform=platform
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["date", "platform", "posts", "engagement", "views"])
    for bucket in summary["time_series"]:
        writer.writerow(
            [
                bucket["date"],
                platform or "all",
                bucket["posts"],
                bucket["engagement"],
                bucket["views"],
            ]
        )
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# AI Creation v2 (deterministic, template-grounded; no LLM call)
# --------------------------------------------------------------------------- #
_TONE_OPENERS = {
    "funny": "Okay, real talk —",
    "inspirational": "You are closer than you think —",
    "educational": "Here is what actually matters —",
    "professional": "A practical note —",
    "casual": "Quick one —",
    "bold": "Stop scrolling —",
}


def _creation_sections(kind, brief, tone, platform, objective):
    opener = _TONE_OPENERS.get(tone, "Here is the idea —")
    subject = brief.strip().rstrip(".")
    cta = {
        "followers": "Follow for the next part.",
        "engagement": "Tell me in the comments: what would you do?",
        "both": "Follow for more, and tell me your take in the comments.",
    }[objective]
    if kind == "hook":
        return [{"label": "hook", "text": f"{opener} {subject}."}]
    if kind == "cta":
        return [{"label": "cta", "text": cta}, {"label": "context", "text": subject}]
    if kind == "caption":
        return [
            {"label": "caption", "text": f"{opener} {subject}."},
            {"label": "cta", "text": cta},
        ]
    if kind == "carousel":
        return [
            {"label": "slide_1_hook", "text": f"{opener} {subject}."},
            {"label": "slide_2_point", "text": f"The core point: {subject}."},
            {"label": "slide_3_takeaway", "text": "Save this for when you need it."},
            {"label": "slide_4_cta", "text": cta},
        ]
    # script / reel
    return [
        {"label": "hook_0_3s", "text": f"{opener} {subject}."},
        {"label": "body", "text": f"Walk through it plainly: {subject}. Show, do not just tell."},
        {"label": "payoff", "text": "Land the one takeaway your viewer can use today."},
        {"label": "cta", "text": cta},
        {"label": "platform_note", "text": f"Formatted as a {kind} draft for {platform}."},
    ]


async def create_creation(db, user_id, body):
    kind = check(str(body.get("type") or "").lower(), CREATION_TYPES, "type")
    tone = check(str(body.get("tone") or "educational").lower(), CREATION_TONES, "tone")
    platform = check(str(body.get("platform") or "instagram").lower(), PLATFORMS, "platform")
    objective = objective_or_default(body.get("objective"))
    brief = str(body.get("brief") or "").strip()
    if not brief:
        raise AppError("BRIEF_REQUIRED", "brief is required; drafts are grounded in it", 422)
    evidence_refs = body.get("evidence_refs") or []
    if not isinstance(evidence_refs, list):
        raise AppError("INVALID_VALUE", "evidence_refs must be a list", 422)
    evidence = [
        {
            "ref": str(ref.get("ref") or ref.get("id") or ref)
            if isinstance(ref, dict)
            else str(ref),
            "label": (ref.get("label") if isinstance(ref, dict) else None) or "creator_supplied",
            "origin": (ref.get("origin") if isinstance(ref, dict) else None) or "creator_supplied",
        }
        for ref in evidence_refs
    ]
    confidence = 0.3 if not evidence else 0.55 if len(evidence) == 1 else 0.7
    payload = {
        "type": kind,
        "tone": tone,
        "platform": platform,
        "objective": objective,
        "brief": brief,
        "sections": _creation_sections(kind, brief, tone, platform, objective),
        "evidence": evidence,
        "evidence_label": "creator_supplied_evidence" if evidence else "brief_only_no_evidence",
        "confidence": confidence,
        "confidence_basis": "heuristic: count of supplied evidence refs; no metrics invented",
        "is_draft": True,
        "generation_method": "deterministic_template_no_llm",
        "label": "Draft grounded only in your brief/evidence — review before posting.",
        "created_at": iso(now()),
    }
    row = await add_record(db, user_id, "creation_v2", payload)
    row.key = row.id
    await db.commit()
    return {"id": row.id, "status": "completed", "result": payload, **payload}


async def creation_history(db, user_id, limit=30, offset=0):
    rows = await records(db, user_id, "creation_v2")
    page = rows[offset : offset + limit]
    return {
        "items": [{"id": row.id, "status": "completed", **(row.payload or {})} for row in page],
        "total": len(rows),
        "limit": limit,
        "offset": offset,
    }


async def get_creation(db, user_id, creation_id):
    row = await get_record(db, user_id, "creation_v2", creation_id)
    return {"id": row.id, "status": "completed", "result": row.payload, **(row.payload or {})}


async def creation_quota(db, user_id):
    rows = await records(db, user_id, "creation_v2")
    month = now().strftime("%Y-%m")
    used = sum(1 for row in rows if iso(row.created_at).startswith(month))
    return {
        "used_this_month": used,
        "limit_this_month": CREATION_MONTHLY_LIMIT,
        "remaining": max(CREATION_MONTHLY_LIMIT - used, 0),
        "period": month,
        "limit_source": "default planning limit (not plan-specific entitlement)",
    }


# --------------------------------------------------------------------------- #
# Stories v2
# --------------------------------------------------------------------------- #
async def generate_stories(db, user_id, body):
    count = int(body.get("count") or 3)
    if not 1 <= count <= 5:
        raise AppError("INVALID_VALUE", "count must be 1..5", 422)
    platform = check(str(body.get("platform") or "instagram").lower(), PLATFORMS, "platform")
    objective = objective_or_default(body.get("objective"))
    instruction = str(body.get("instruction") or body.get("feedback") or "").strip()
    today = now().date().isoformat()
    generations = [
        row
        for row in await records(db, user_id, "story_generation")
        if (row.payload or {}).get("day") == today
    ]
    if len(generations) >= STORY_DAILY_GENERATION_LIMIT:
        raise AppError(
            "STORY_QUOTA_EXCEEDED",
            f"Daily story generation limit reached ({STORY_DAILY_GENERATION_LIMIT}/day)",
            429,
            used_today=len(generations),
            limit=STORY_DAILY_GENERATION_LIMIT,
            day=today,
        )
    angles = ["question", "behind_the_scenes", "quick_tip", "poll", "recap"]
    stories = []
    for index in range(count):
        angle = angles[index % len(angles)]
        base = instruction or "Share one honest moment from today"
        payload = {
            "platform": platform,
            "objective": objective,
            "angle": angle,
            "instruction": instruction or None,
            "text": f"{base} ({angle.replace('_', ' ')})",
            "interactive_element": "poll"
            if angle == "poll"
            else "question_sticker"
            if angle == "question"
            else None,
            "is_draft": True,
            "generation_method": "deterministic_template_no_llm",
            "evidence_label": "creator_instruction"
            if instruction
            else "generic_structure_no_evidence",
            "confidence": 0.55 if instruction else 0.3,
            "day": today,
            "created_at": iso(now()),
        }
        row = await add_record(db, user_id, "story_v2", payload)
        row.key = row.id
        stories.append({"id": row.id, "story_id": row.id, **payload})
    await add_record(
        db,
        user_id,
        "story_generation",
        {
            "day": today,
            "count": count,
            "platform": platform,
            "objective": objective,
            "instruction": instruction or None,
        },
        key=today,
    )
    await db.commit()
    return {
        "stories": stories,
        "quota": {
            "used_today": len(generations) + 1,
            "limit": STORY_DAILY_GENERATION_LIMIT,
            "remaining": STORY_DAILY_GENERATION_LIMIT - len(generations) - 1,
            "day": today,
        },
    }


async def schedule_story(db, user_id, story_id, body):
    payload = dict(body or {})
    payload["story_id"] = story_id
    if not payload.get("title"):
        row = await db.scalar(
            select(CompletionRecord).where(
                CompletionRecord.id == story_id,
                CompletionRecord.user_id == user_id,
                CompletionRecord.kind == "story_v2",
            )
        )
        if row:
            payload["title"] = (row.payload or {}).get("text", "Story")[:120]
            payload.setdefault("platform", (row.payload or {}).get("platform", "instagram"))
    event = await event_from_story(db, user_id, payload)
    return {"story_id": story_id, "calendar_event": event, "scheduled": True}


async def story_outcome(db, user_id, story_id, body):
    payload = {
        "story_id": story_id,
        "published": bool(body.get("published", True)),
        "published_at": iso(parse_dt(body["published_at"], "published_at"))
        if body.get("published_at")
        else iso(now()),
        "metrics": body.get("metrics") or {},
        "feedback": body.get("feedback"),
        "learning_loop": "recorded_for_daily3_and_dna_confidence",
        "created_at": iso(now()),
    }
    row = await add_record(db, user_id, "story_outcome", payload, key=story_id)
    await db.commit()
    return {"id": row.id, **payload}


async def story_streak(db, user_id):
    days = set()
    for row in await records(db, user_id, "story_outcome"):
        payload = row.payload or {}
        if payload.get("published"):
            days.add(aware(payload.get("published_at") or row.created_at).date())
    for row in await records(db, user_id, "calendar_event"):
        payload = row.payload or {}
        if payload.get("story_id") and payload.get("status") == "published":
            days.add(aware(payload["starts_at"]).date())
    today = now().date()
    cursor = today if today in days else today - timedelta(days=1)
    streak = 0
    while cursor in days:
        streak += 1
        cursor -= timedelta(days=1)
    return {
        "streak_days": streak,
        "active_days": sorted(day.isoformat() for day in days),
        "last_active_day": max(days).isoformat() if days else None,
        "definition": (
            "A day counts when a story outcome is recorded as published (or a linked "
            "calendar story event is marked published). Generating or viewing a story "
            "does not count. Streak = consecutive counted days ending today, or "
            "yesterday if today has no publish yet."
        ),
    }


# --------------------------------------------------------------------------- #
# Content Bank v2
# --------------------------------------------------------------------------- #
def _source_bucket(source, status):
    if status == "archived":
        return "archived"
    source = str(source or "unknown").lower()
    if source in {"daily3", "daily_3", "daily"}:
        return "daily3"
    if source in {"week_plan", "weekly_plan", "planner", "plan", "weekly"}:
        return "week_plan"
    if source == "manual":
        return "manual"
    return source


async def create_manual_idea(db, user_id, body):
    title = str(body.get("title") or "").strip()
    if not title:
        raise AppError("TITLE_REQUIRED", "title is required", 422)
    platform = check(str(body.get("platform") or "instagram").lower(), PLATFORMS, "platform")
    payload = {
        "title": title,
        "description": body.get("description") or body.get("hook"),
        "format": body.get("format", "reel"),
        "platform": platform,
        "objective": objective_or_default(body.get("objective")),
        "source": "manual",
        "status": "saved",
        "created_at": iso(now()),
    }
    row = await add_record(db, user_id, "content_bank_manual", payload)
    row.key = row.id
    await db.commit()
    return {"id": row.id, **payload}


async def content_bank_v2(
    db, user_id, *, source=None, sort="newest", search=None, limit=30, offset=0
):
    if source:
        check(source, {"daily3", "week_plan", "manual", "archived"}, "source")
    check(sort, {"newest", "oldest", "title"}, "sort")
    items = []
    ideas = list(
        (await db.scalars(select(ContentIdea).where(ContentIdea.user_id == user_id))).all()
    )
    states = {
        state.idea_id: state
        for state in (await db.scalars(select(IdeaState).where(IdeaState.user_id == user_id))).all()
    }
    for idea in ideas:
        state = states.get(idea.id)
        status = state.status if state else "saved"
        if status == "deleted":
            continue
        data = idea.data or {}
        items.append(
            {
                "id": idea.id,
                "title": data.get("title") or data.get("hook") or data.get("headline"),
                "content": data,
                "status": status,
                "format": state.format if state else data.get("format", "reel"),
                "source": _source_bucket(state.source if state else data.get("source"), status),
                "objective": state.objective if state else data.get("objective"),
                "scheduled_at": iso(state.scheduled_at) if state else None,
                "created_at": iso(idea.created_at),
                "origin": "content_ideas",
            }
        )
    for row in await records(db, user_id, "content_bank_manual"):
        payload = row.payload or {}
        if payload.get("status") == "deleted" or row.status == "deleted":
            continue
        items.append(
            {
                "id": row.id,
                "title": payload.get("title"),
                "content": payload,
                "status": payload.get("status", "saved"),
                "format": payload.get("format", "reel"),
                "source": _source_bucket("manual", payload.get("status", "saved")),
                "objective": payload.get("objective"),
                "scheduled_at": payload.get("scheduled_at"),
                "created_at": payload.get("created_at") or iso(row.created_at),
                "origin": "manual_record",
            }
        )
    if source:
        items = [item for item in items if item["source"] == source]
    if search:
        needle = search.lower()
        items = [item for item in items if needle in str(item).lower()]
    if sort == "newest":
        items.sort(key=lambda item: item["created_at"] or "", reverse=True)
    elif sort == "oldest":
        items.sort(key=lambda item: item["created_at"] or "")
    else:
        items.sort(key=lambda item: str(item["title"] or "").lower())
    total = len(items)
    return {
        "items": items[offset : offset + limit],
        "total": total,
        "limit": limit,
        "offset": offset,
        "source": source,
        "sort": sort,
    }


async def content_bank_bulk(db, user_id, body):
    action = check(
        str(body.get("action") or "").lower(), {"archive", "schedule", "delete"}, "action"
    )
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids:
        raise AppError("IDS_REQUIRED", "ids must be a non-empty list", 422)
    scheduled_at = None
    if action == "schedule":
        if not body.get("scheduled_at"):
            raise AppError("SCHEDULED_AT_REQUIRED", "scheduled_at (tz-aware) is required", 422)
        scheduled_at = parse_dt(body["scheduled_at"], "scheduled_at")
    results = []
    for idea_id in ids:
        manual = await db.scalar(
            select(CompletionRecord).where(
                CompletionRecord.id == str(idea_id),
                CompletionRecord.user_id == user_id,
                CompletionRecord.kind == "content_bank_manual",
            )
        )
        state = await db.scalar(
            select(IdeaState).where(IdeaState.idea_id == str(idea_id), IdeaState.user_id == user_id)
        )
        idea = await db.scalar(
            select(ContentIdea).where(
                ContentIdea.id == str(idea_id), ContentIdea.user_id == user_id
            )
        )
        if not manual and not idea:
            results.append({"id": str(idea_id), "ok": False, "error": "not_found"})
            continue
        title = (
            (manual.payload or {}).get("title")
            if manual
            else (idea.data or {}).get("title") or "Scheduled idea"
        )
        if action == "archive":
            if manual:
                manual.payload = {**(manual.payload or {}), "status": "archived"}
                manual.status = "archived"
            if state:
                state.status = "archived"
            results.append({"id": str(idea_id), "ok": True, "action": "archived"})
        elif action == "delete":
            if manual:
                await db.delete(manual)
                results.append({"id": str(idea_id), "ok": True, "action": "deleted"})
            else:
                # Existing ideas may be referenced elsewhere; soft-delete via state.
                if state:
                    state.status = "deleted"
                results.append(
                    {
                        "id": str(idea_id),
                        "ok": True,
                        "action": "deleted",
                        "mode": "soft_delete_state" if state else "no_state_record",
                    }
                )
        else:  # schedule
            if state:
                state.scheduled_at = scheduled_at
                state.status = "scheduled"
            if manual:
                manual.payload = {
                    **(manual.payload or {}),
                    "status": "scheduled",
                    "scheduled_at": iso(scheduled_at),
                }
            event_row = await add_record(
                db,
                user_id,
                "calendar_event",
                {
                    "title": title,
                    "starts_at": iso(scheduled_at),
                    "ends_at": None,
                    "platform": body.get("platform", "instagram"),
                    "type": "post",
                    "status": "scheduled",
                    "description": None,
                    "idea_id": str(idea_id),
                    "story_id": None,
                    "planner_slot_id": None,
                    "recurrence": "none",
                    "recurrence_count": None,
                    "source": "content_bank_bulk",
                },
            )
            event_row.key = event_row.id
            results.append(
                {
                    "id": str(idea_id),
                    "ok": True,
                    "action": "scheduled",
                    "scheduled_at": iso(scheduled_at),
                    "calendar_event_id": event_row.id,
                }
            )
    await db.commit()
    return {"action": action, "results": results, "succeeded": sum(1 for r in results if r["ok"])}


async def content_bank_outcome(db, user_id, idea_id, body):
    payload = {
        "idea_id": idea_id,
        "published": bool(body.get("published", True)),
        "published_at": iso(parse_dt(body["published_at"], "published_at"))
        if body.get("published_at")
        else iso(now()),
        "metrics": body.get("metrics") or {},
        "feedback": body.get("feedback"),
        "experiment_id": body.get("experiment_id"),
        "learning_loop": "recorded_for_evidence_and_confidence",
        "created_at": iso(now()),
    }
    row = await add_record(db, user_id, "content_bank_outcome", payload, key=idea_id)
    await db.commit()
    return {"id": row.id, **payload}


# --------------------------------------------------------------------------- #
# Planner v2
# --------------------------------------------------------------------------- #
async def planner_validate(db, user_id, body):
    platforms = [str(p).lower() for p in (body.get("platforms") or ["instagram"])]
    for platform in platforms:
        check(platform, PLATFORMS, "platforms")
    objective = objective_or_default(body.get("objective"))
    slots_in = body.get("slots") or []
    if not isinstance(slots_in, list):
        raise AppError("INVALID_VALUE", "slots must be a list", 422)
    errors, warnings, slots = [], [], []
    seen = set()
    for index, slot in enumerate(slots_in):
        if not isinstance(slot, dict):
            errors.append({"slot": index, "error": "slot must be an object"})
            continue
        platform = str(slot.get("platform") or (platforms[0] if platforms else "instagram")).lower()
        if platform not in PLATFORMS:
            errors.append({"slot": index, "error": f"unsupported platform: {platform}"})
        if platform not in platforms:
            warnings.append(
                {"slot": index, "warning": f"platform {platform} not in plan platforms"}
            )
        when = slot.get("starts_at") or slot.get("date") or slot.get("publish_date")
        if not when:
            errors.append({"slot": index, "error": "starts_at/date is required"})
        key = (str(when), platform)
        if key in seen:
            warnings.append({"slot": index, "warning": "duplicate slot time/platform"})
        seen.add(key)
        evidence = slot.get("evidence") or slot.get("evidence_refs") or []
        slots.append(
            {
                **slot,
                "platform": platform,
                "objective": objective_or_default(slot.get("objective") or objective),
                "evidence_label": "creator_supplied_evidence" if evidence else "needs_evidence",
                "evidence": evidence,
                "confidence": 0.55 if evidence else 0.3,
            }
        )
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "platforms": platforms,
        "objective": objective,
        "slots": slots,
        "supported_platforms": sorted(PLATFORMS),
    }


def planner_single_source():
    return {
        "source_of_truth": "planner",
        "rule": (
            "Planner (/plans + plan_slots) is the canonical schedule. The What-to-Post "
            "week plan is a proposal: its slots only become scheduled truth when "
            "converted into planner/calendar events. On conflict (same time/platform) "
            "the planner/calendar event wins and the week-plan slot must be moved or "
            "dropped; neither system silently overwrites the other."
        ),
        "conflict_winner": "planner",
        "conversion": "POST /calendar/events/from-planner-slot",
        "calendar_sync": "Planner slots surface in Calendar via calendar events linked by planner_slot_id.",
    }


async def planner_slot_action(db, user_id, slot_id, action, body):
    slot = await db.scalar(
        select(PlanSlot).where(PlanSlot.id == slot_id, PlanSlot.user_id == user_id)
    )
    payload = {
        "planner_slot_id": slot_id,
        "action": action,
        "known_slot": bool(slot),
        "created_at": iso(now()),
    }
    if action == "reschedule":
        raw = body.get("starts_at") or body.get("new_date") or body.get("publish_date")
        if not raw:
            raise AppError("STARTS_AT_REQUIRED", "starts_at or new_date is required", 422)
        if len(str(raw)) == 10:
            new_day = date.fromisoformat(str(raw))
            starts_at = datetime(new_day.year, new_day.month, new_day.day, 9, tzinfo=UTC)
        else:
            starts_at = parse_dt(raw, "starts_at")
        payload["starts_at"] = iso(starts_at)
        if slot:
            slot.publish_date = starts_at.date()
        event = await create_event(
            db,
            user_id,
            {
                "title": body.get("title") or "Rescheduled planner slot",
                "starts_at": iso(starts_at),
                "platform": body.get("platform", "instagram"),
                "type": "post",
                "planner_slot_id": slot_id,
            },
            force=bool(body.get("force")),
            source="planner_slot_reschedule",
        )
        payload["calendar_event_id"] = event["id"]
    else:  # cancel
        if slot:
            slot.production_status = "cancelled"
            slot.generation_state = "cancelled"
        for row in await records(db, user_id, "calendar_event"):
            event_payload = row.payload or {}
            if (
                event_payload.get("planner_slot_id") == slot_id
                and event_payload.get("status") != "cancelled"
            ):
                row.payload = {**event_payload, "status": "cancelled"}
                row.status = "cancelled"
                payload.setdefault("cancelled_calendar_event_ids", []).append(row.id)
    row = await add_record(db, user_id, "planner_slot_action", payload, key=slot_id)
    await db.commit()
    return {"id": row.id, **payload}
