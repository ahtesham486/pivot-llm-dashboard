"""Freeze separate same-account, same-format age checkpoints known before publication."""

from statistics import median

from sqlalchemy import func, select

from app.models.engine import Outcome, Publication
from app.models.entities import now
from app.services.engine_policy import aware
from app.services.operations import finite_nonnegative


async def freeze_checkpoint_reference(
    db, user_id, account_id, published_at, content_format, checkpoint
):
    if checkpoint not in {"d7", "d28"}:
        raise ValueError("Only D7 and D28 mature references are supported")
    day = 7 if checkpoint == "d7" else 28
    from app.models.entities import InstagramAccount

    account = await db.scalar(
        select(InstagramAccount).where(
            InstagramAccount.user_id == user_id, InstagramAccount.id == account_id
        )
    )
    provider_id = account.ig_user_id if account else "__missing__"
    rows = (
        await db.execute(
            select(Outcome, Publication)
            .join(Publication, Publication.id == Outcome.publication_id)
            .where(
                Outcome.user_id == user_id,
                Publication.user_id == user_id,
                Publication.verified.is_(True),
                func.coalesce(Publication.data["availability"].as_string(), "active") != "removed",
                Publication.data["account_id"].as_string() == account_id,
                Publication.data["provider_user_id"].as_string() == provider_id,
                Publication.data["format"].as_string() == content_format,
                Outcome.checkpoint == checkpoint,
                Outcome.data["provenance"].as_string() == "meta",
                Outcome.data["measurement_version"].as_string() == "measurement-v1",
                Outcome.observed_at <= published_at,
                Publication.published_at < published_at,
            )
            .order_by(Outcome.observed_at.desc(), Outcome.id)
            .limit(50)
        )
    ).all()
    metrics: dict[str, list[float]] = {}
    sources = []
    allowed = {
        "play_count",
        "view_count",
        "likes_count",
        "comments_count",
        "saves_count",
        "shares_count",
        "reach",
    }
    for observation, publication in rows:
        if observation.data.get("provenance") not in {"meta", "apify"} or not observation.data.get(
            "mature"
        ):
            continue
        age = (
            aware(observation.observed_at) - aware(publication.published_at)
        ).total_seconds() / 86400
        # A current cumulative counter cannot reconstruct an earlier age checkpoint.
        if not day <= age < day + 1:
            continue
        measured = {
            key: value
            for key, value in observation.data.get("metrics", {}).items()
            if key in allowed and finite_nonnegative(value)
        }
        if not measured:
            continue
        for key, value in measured.items():
            metrics.setdefault(key, []).append(value)
        sources.append(
            {
                "outcome_id": observation.id,
                "publication_id": publication.id,
                "observed_at": observation.observed_at.isoformat(),
            }
        )
    registry = {
        key: {
            "median": median(values),
            "sample_count": len(values),
            "minimum": min(values),
            "maximum": max(values),
        }
        for key, values in metrics.items()
    }
    view_source = (
        "play_count"
        if "play_count" in registry
        else "view_count"
        if "view_count" in registry
        else None
    )
    return {
        "kind": f"frozen_prepublication_{checkpoint}_reference"
        if sources
        else "unavailable_at_publication",
        "captured_at": now().isoformat(),
        "as_of": aware(published_at).isoformat(),
        "account_id": account_id,
        "provider_user_id": provider_id if account else None,
        "format": content_format,
        "checkpoint": checkpoint,
        "provenance": "meta",
        "metric_definition_version": "meta-native-counters-v1",
        "sample_count": len(sources),
        "maturity_known": bool(sources),
        "metrics": registry,
        "sources": sources,
        "median_views": registry[view_source]["median"] if view_source else None,
        "view_metric_source": view_source,
        "causal_control": False,
        "qualification": "descriptive_mature_reference_not_proven_pattern",
        "limitations": [
            "Only facts captured before publication enter this frozen reference.",
            "Each metric retains its own denominator; play/view counters are never pooled.",
            "Only native Meta observations enter this reference; cross-provider metric definitions are not assumed equivalent.",
            "A descriptive reference is not a calibrated forecast or causal uplift estimate.",
        ],
    }


async def freeze_reference(db, user_id, account_id, published_at, content_format):
    from app.models.engine import EngineEvent

    references = {}
    for checkpoint in ("d7", "d28"):
        references[checkpoint] = await freeze_checkpoint_reference(
            db, user_id, account_id, published_at, content_format, checkpoint
        )
    # Preserve the existing D7 response fields. Older immutable records remain valid and unchanged.
    observation = await db.scalar(
        select(EngineEvent)
        .where(
            EngineEvent.user_id == user_id,
            EngineEvent.kind == "native_follower_observation",
            EngineEvent.subject_id == account_id,
            EngineEvent.data["provider_user_id"].as_string()
            == references["d7"].get("provider_user_id"),
            EngineEvent.created_at <= published_at,
        )
        .order_by(EngineEvent.created_at.desc())
        .limit(1)
    )
    denominator = {**observation.data, "source_event_id": observation.id} if observation else None
    return {
        **references["d7"],
        "references": references,
        "reference_schema_version": 3,
        "follower_denominator": denominator,
    }
