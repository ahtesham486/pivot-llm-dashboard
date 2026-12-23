"""Creator-local delivery outbox; generation never implies external notification."""

from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models.engine import CreatorProfile, DailySet, EngineEvent
from app.models.entities import InstagramAccount, User, now
from app.services.engine_policy import aware
from app.services.queue import create_job, safe_dispatch


def delivery_due(profile, instant: datetime):
    local = aware(instant).astimezone(ZoneInfo(profile.timezone))
    data = profile.data
    # Missing flag = enabled (profiles created before the default flipped);
    # only an explicit False opts out. Story delivery passes an explicit bool.
    if data.get("daily_auto_generate", True) is False or data.get("paused"):
        return None
    if data.get("holiday_until") and str(local.date()) <= data["holiday_until"]:
        return None
    if local.strftime("%H:%M") < data.get("daily_delivery_time", "09:00"):
        return None
    return local.date()


async def enqueue_delivery(db, redis, user_id, instant=None):
    # User lock also serializes manual API jobs and quota/entitlement decisions.
    await db.scalar(select(User).where(User.id == user_id).with_for_update())
    profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
    day = delivery_due(profile, instant or now()) if profile else None
    if day is None:
        return None
    from app.services.weekly import strategy_for_day

    weekly = await strategy_for_day(db, user_id, day)
    if weekly and weekly["day"]["action"] == "rest":
        return None
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not account or aware(account.expires_at) <= (instant or now()):
        return None
    event_key = f"daily-delivery:{account.id}:{day}"
    prior = await db.scalar(
        select(EngineEvent).where(
            EngineEvent.user_id == user_id, EngineEvent.event_key == event_key
        )
    )
    delivered = await db.scalar(
        select(DailySet.id).where(
            DailySet.user_id == user_id,
            DailySet.day == day,
            DailySet.account_id == account.id,
            DailySet.provider_user_id == account.ig_user_id,
        )
    )
    if delivered:
        return None
    if prior:
        # A queued marker must not burn the whole day when its job failed or
        # was cancelled: allow exactly one re-enqueue by repointing the marker.
        from app.models.entities import AuditRun

        prior_run = await db.get(AuditRun, prior.subject_id) if prior.subject_id else None
        if prior_run is None or prior_run.status not in {"failed", "cancelled"}:
            return None
        await db.delete(prior)
        await db.flush()
    run = await create_job(
        db,
        redis,
        user_id,
        "engine",
        {"action": "daily3", "delivery_day": str(day), "delivery_timezone": profile.timezone},
        commit=False,
    )
    db.add(
        EngineEvent(
            user_id=user_id,
            event_key=event_key,
            kind="daily_delivery_queued",
            subject_id=run.id,
            data={"day": str(day), "timezone": profile.timezone, "notification_sent": False},
        )
    )
    await db.commit()
    await safe_dispatch(redis, run)
    return run.id


async def enqueue_story_delivery(db, redis, user_id, instant=None):
    from types import SimpleNamespace

    await db.scalar(select(User).where(User.id == user_id).with_for_update())
    profile = await db.scalar(
        select(CreatorProfile)
        .where(CreatorProfile.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    if not profile:
        return None
    proxy = SimpleNamespace(
        timezone=profile.timezone,
        data={
            **profile.data,
            "daily_auto_generate": profile.data.get("daily_story_auto_generate", True),
        },
    )
    day = delivery_due(proxy, instant or now())
    if day is None:
        return None
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not account or aware(account.expires_at) <= (instant or now()):
        return None
    key = f"story-delivery:{account.id}:{day}"
    if await db.scalar(
        select(EngineEvent.id).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
    ):
        return None
    if await db.scalar(
        select(EngineEvent.id).where(
            EngineEvent.user_id == user_id,
            EngineEvent.event_key == f"daily-stories:{account.id}:{day}",
        )
    ):
        return None
    job = await create_job(
        db,
        redis,
        user_id,
        "engine",
        {
            "action": "daily_stories",
            "input": {"count": profile.data.get("daily_story_count", 3)},
            "delivery_day": str(day),
            "scheduled": True,
        },
        commit=False,
    )
    db.add(
        EngineEvent(
            user_id=user_id,
            event_key=key,
            kind="daily_story_delivery_queued",
            subject_id=job.id,
            data={"day": str(day), "notification_sent": False},
        )
    )
    await db.commit()
    await safe_dispatch(redis, job)
    return job.id
