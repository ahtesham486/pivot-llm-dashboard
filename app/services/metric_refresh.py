"""Metric-only observation schedule. No LLM, transcript or video acquisition."""

from datetime import datetime, timedelta

from sqlalchemy import select

from app.api.deps import owned
from app.core.config import get_settings
from app.core.errors import AppError
from app.models.engine import Outcome, Publication
from app.models.entities import InstagramAccount, now
from app.services.engine_policy import aware, metric_value
from app.services.instagram import InstagramService


def due_checkpoint(published_at, instant, grace_hours=24):
    """Return the current capture window, never backfill a historical checkpoint."""
    age = (aware(instant) - aware(published_at)).total_seconds() / 3600
    windows = [("h1", 1, 6), ("h6", 6, 24), ("h24", 24, 48)]
    windows += [(f"d{day}", day * 24, (day + 1) * 24) for day in range(2, 28)]
    windows += [("d28", 28 * 24, 29 * 24)]
    windows += [(f"w{week}", week * 7 * 24, (week + 1) * 7 * 24) for week in range(5, 13)]
    windows += [(f"m{month}", month * 30 * 24, (month + 1) * 30 * 24) for month in range(4, 13)]
    for checkpoint, start, end in sorted(windows, key=lambda value: value[1], reverse=True):
        if checkpoint in {"d7", "d28"}:
            if grace_hours is None:
                continue
            end = min(end, start + grace_hours)
        if start <= age < end:
            return checkpoint
    return None


def native_metrics(post):
    result = {}
    for provider, canonical in [
        ("like_count", "likes_count"),
        ("comments_count", "comments_count"),
    ]:
        value = post.get(provider)
        result[canonical] = metric_value(value) if value is not None else None
    # Missing access is unknown, never zero and never inferred from likes.
    result.update(play_count=None, view_count=None, reach=None, saves_count=None, shares_count=None)
    return result


async def sync_owned_posts(db, user_id):
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not account or aware(account.expires_at) <= now():
        raise AppError("IG_DISCONNECTED", "Connect an active Instagram account", 409)
    posts = await InstagramService().media(account, 50)
    tracked = []
    for post in posts:
        row = await track_owned_post(db, account, post)
        tracked.append({"publication_id": row.id, "platform_post_id": row.platform_post_id})
    return {
        "tracked": tracked,
        "count": len(tracked),
        "limit": 50,
        "acquisition": "authorized_meta_media_listing",
        "analysis_calls": 0,
        "limitations": ["Unsupported view/reach/save metrics remain unknown."],
    }


async def track_owned_post(db, account, post, observed_at=None):
    instant = observed_at or now()
    if not isinstance(post.get("timestamp"), str):
        raise AppError(
            "INVALID_PUBLICATION_TIME", "Provider media timestamp is missing or invalid", 502
        )
    try:
        published = aware(datetime.fromisoformat(post["timestamp"].replace("Z", "+00:00")))
    except (KeyError, ValueError, TypeError):
        raise AppError(
            "INVALID_PUBLICATION_TIME", "Provider media timestamp is missing or invalid", 502
        ) from None
    if published > instant + timedelta(minutes=5):
        raise AppError("INVALID_PUBLICATION_TIME", "Provider media timestamp is in the future", 502)
    post_id = str(post["id"])
    content_format = (
        "carousel"
        if post.get("media_type") == "CAROUSEL_ALBUM"
        else "reel"
        if post.get("media_type") == "VIDEO"
        else "static"
    )
    row = await db.scalar(
        select(Publication)
        .where(Publication.user_id == account.user_id, Publication.platform_post_id == post_id)
        .with_for_update()
    )
    if row and row.data.get("provider_user_id") not in {None, account.ig_user_id}:
        raise AppError(
            "ACCOUNT_CONTEXT_CHANGED", "Media belongs to a different provider account", 409
        )
    if row is None:
        from app.services.baselines import freeze_reference

        baseline = await freeze_reference(
            db, account.user_id, account.id, published, content_format
        )
        row = Publication(
            user_id=account.user_id,
            platform_post_id=post_id,
            published_at=published,
            origin="unknown",
            verified=True,
            data={},
            baseline=baseline,
        )
        db.add(row)
        await db.flush()
    row.verified = True
    row.data = {
        **row.data,
        "account_id": account.id,
        "provider_user_id": account.ig_user_id,
        "verification": "owner_authorized_listing",
        "availability": "active",
        "historical": published < aware(account.created_at),
        "provider_published_at": published.isoformat(),
        "format": "carousel"
        if post.get("media_type") == "CAROUSEL_ALBUM"
        else "reel"
        if post.get("media_type") == "VIDEO"
        else "static",
    }
    # Provider timestamps are authoritative; retain any creator correction provenance.
    if aware(row.published_at) != published:
        row.data = {**row.data, "previous_recorded_published_at": row.published_at.isoformat()}
        row.published_at = published
    initial = await db.scalar(
        select(Outcome).where(Outcome.publication_id == row.id, Outcome.checkpoint == "initial")
    )
    if initial is None:
        db.add(
            Outcome(
                user_id=row.user_id,
                publication_id=row.id,
                checkpoint="initial",
                observed_at=instant,
                data={
                    "metrics": native_metrics(post),
                    "provenance": "meta",
                    "mature": False,
                    "learning_eligible": False,
                    "age_days": (instant - published).total_seconds() / 86400,
                    "exclusions": ["initial_snapshot_not_a_historical_checkpoint"],
                },
            )
        )
    await db.flush()
    return row


async def capture_metrics(db, user_id, publication_id):
    publication = await owned(db, Publication, publication_id, user_id)
    instant = now()
    if publication.data.get("availability") == "removed":
        return {"status": "post_removed", "publication_id": publication.id}
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    if not account or aware(account.expires_at) <= instant:
        raise AppError("IG_DISCONNECTED", "Connect an active Instagram account", 409)
    if (
        not publication.verified
        or publication.data.get("account_id") != account.id
        or publication.data.get("provider_user_id") != account.ig_user_id
    ):
        raise AppError(
            "PUBLICATION_OWNERSHIP_UNVERIFIED",
            "Verify this post through the authorized account media listing first",
            409,
        )
    checkpoint = due_checkpoint(
        publication.published_at, instant, get_settings().outcome_capture_grace_hours
    )
    if checkpoint is None:
        return {"status": "not_due", "publication_id": publication.id}
    prior = await db.scalar(
        select(Outcome).where(
            Outcome.publication_id == publication.id, Outcome.checkpoint == checkpoint
        )
    )
    if prior:
        if prior.data.get("provenance") not in {"meta", "apify"}:
            raise AppError(
                "OUTCOME_SOURCE_CONFLICT",
                "A legacy manual record occupies this provider checkpoint; preserve and reconcile its provenance before collection",
                409,
            )
        return {"status": "already_captured", "checkpoint": checkpoint, "outcome_id": prior.id}
    post = await InstagramService().media_metrics(account, publication.platform_post_id)
    captured = now()
    if (
        due_checkpoint(
            publication.published_at, captured, get_settings().outcome_capture_grace_hours
        )
        != checkpoint
    ):
        # A slow request crossing a window boundary is not labelled as the earlier window.
        return {"status": "capture_window_changed", "publication_id": publication.id}
    metrics = native_metrics(post)
    mature = checkpoint in {"d7", "d28"}
    from app.services.learning import freeze_pattern_text

    content_fingerprint = (
        await freeze_pattern_text(db, user_id, publication, post, captured) if mature else None
    )
    exclusions = [] if mature else ["early_or_long_tail_observation"]
    if publication.data.get("historical"):
        exclusions.append("historical_publication_baseline_unavailable")
    reference = publication.baseline.get("references", {}).get(checkpoint, publication.baseline)
    if not reference.get("maturity_known"):
        exclusions.append("publication_baseline_not_qualified")
    from app.services.measurements import comparable_metrics, observed_rates

    eligible_metrics = comparable_metrics(publication.baseline, metrics, checkpoint, "meta")
    if not eligible_metrics:
        exclusions.append("no_comparable_observed_metric")
    row = Outcome(
        user_id=user_id,
        publication_id=publication.id,
        checkpoint=checkpoint,
        observed_at=captured,
        data={
            "metrics": metrics,
            "rates": observed_rates(metrics),
            "measurement_version": "measurement-v1",
            "pattern_content_fingerprint": content_fingerprint,
            "provenance": "meta",
            "mature": mature,
            "learning_eligible": mature and not exclusions,
            "age_days": (captured - aware(publication.published_at)).total_seconds() / 86400,
            "exclusions": exclusions,
            "eligible_metrics": eligible_metrics if mature and not exclusions else [],
            "unavailable_metrics": [k for k, v in metrics.items() if v is None],
            "capture_policy": "metric-windows-v1",
            "capture_grace_hours": get_settings().outcome_capture_grace_hours,
        },
    )
    db.add(row)
    await db.flush()
    from app.services.learning import learning_state

    await learning_state(db, user_id, persist=True)
    return {
        "status": "captured",
        "checkpoint": checkpoint,
        "outcome_id": row.id,
        "metrics": metrics,
        "learning_eligible": row.data["learning_eligible"],
    }
