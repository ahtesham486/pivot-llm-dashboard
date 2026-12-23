"""Observed performance only. Every policy/cohort must be authorized, versioned and live."""

from collections import defaultdict
from datetime import datetime

from sqlalchemy import select

from app.api.deps import owned
from app.core.errors import AppError
from app.models.engine import AdminConfiguration, EngineEvent, Outcome, Publication
from app.models.entities import InstagramAccount, now
from app.schemas.performance import (
    DIRECT_METRICS,
    CohortImport,
    NormalizedResult,
    NormalizeInput,
    PerformancePolicy,
    SuccessScoreResult,
)
from app.services.engine_policy import aware, fingerprint
from app.services.entitlements import configuration
from app.services.operations import finite_nonnegative


def quantile(values, probability):
    ordered = sorted(values)
    position = (len(ordered) - 1) * probability
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else ordered[middle - 1] / 2 + ordered[middle] / 2


def percentile(values, value):
    # Midrank treats ties symmetrically rather than awarding all ties a perfect score.
    return (
        100
        * (sum(item < value for item in values) + 0.5 * sum(item == value for item in values))
        / len(values)
    )


async def policy_record(db):
    record = await configuration(db, "performance_policy")
    if not record:
        return None, None
    try:
        policy = PerformancePolicy.model_validate(record.data)
    except ValueError:
        return record, None
    return record, policy if aware(policy.expires_at) > now() else None


async def save_configuration(db, key, data):
    from sqlalchemy import text

    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
    prior = await configuration(db, key)
    row = AdminConfiguration(key=key, version=prior.version + 1 if prior else 1, data=data)
    db.add(row)
    await db.flush()
    return row


def cohort_key(content_format, metric, denominator):
    return f"performance-cohort:instagram:{content_format}:d7:{metric}:{denominator}"


def aggregate_cohort(body, policy):
    groups = defaultdict(list)
    for row in body.observations:
        if row.observed_at > now() or row.published_at > now():
            raise AppError("FUTURE_COHORT_FACT", "Cohort facts cannot come from the future", 422)
        if (
            body.denominator == "frozen_followers"
            and (row.published_at - row.denominator_observed_at).total_seconds() / 3600
            > policy.maximum_follower_snapshot_age_hours
        ):
            raise AppError(
                "COHORT_DENOMINATOR_STALE", "Follower snapshot exceeds the approved age policy", 422
            )
        value = row.value if body.denominator == "none" else row.value / row.denominator_value
        if not finite_nonnegative(value):
            raise AppError(
                "COHORT_NORMALIZATION_INVALID", "Metric/denominator ratio must be finite", 422
            )
        groups[row.creator_key].append((row.observed_at, row.source_id, value))
    creator_values, included = [], 0
    for samples in groups.values():
        samples.sort(key=lambda item: (item[0], item[1]), reverse=True)
        selected = samples[: policy.maximum_posts_per_creator]
        included += len(selected)
        creator_values.append(median(item[2] for item in selected))
    if len(creator_values) < policy.minimum_cohort_creators:
        raise AppError("COHORT_TOO_SMALL", "Approved minimum distinct creators is not met", 422)
    lower, upper = (
        quantile(creator_values, policy.winsor_lower),
        quantile(creator_values, policy.winsor_upper),
    )
    clipped = sorted(min(upper, max(lower, value)) for value in creator_values)
    return {
        "creators": len(groups),
        "included_posts": included,
        "capped_posts": len(body.observations) - included,
        "values": clipped,
        "winsor_bounds": [lower, upper],
        "breakpoints": {str(p): quantile(clipped, p / 100) for p in (0, 10, 25, 50, 75, 90, 100)},
    }


async def import_cohort(db, body: CohortImport):
    from app.models.entities import User
    from app.services.foundation_controls import consent_state

    contributor_consents = {}
    source_ids = {o.source_id for o in body.observations}
    # Known local facts cannot be relabelled as external imports to bypass consent.
    local_owners = set(
        (
            await db.scalars(
                select(Publication.user_id).where(Publication.platform_post_id.in_(source_ids))
            )
        ).all()
    )
    local_owners.update(
        (await db.scalars(select(Outcome.user_id).where(Outcome.id.in_(source_ids)))).all()
    )
    contributor_ids = set(body.contributor_user_ids) | local_owners
    for user_id in sorted(contributor_ids):
        local_user = await db.scalar(select(User).where(User.id == user_id).with_for_update())
        state, _ = await consent_state(db, user_id)
        decision = state.get("collective_learning")
        if not local_user or not decision or not decision["effective_grant"]:
            raise AppError(
                "COHORT_CONSENT_REQUIRED", "Local contributors need current explicit consent", 422
            )
        contributor_consents[user_id] = decision["id"]
    record, policy = await policy_record(db)
    if not policy:
        raise AppError(
            "APPROVED_PERFORMANCE_POLICY_REQUIRED",
            "Record an approved, unexpired performance policy first",
            409,
        )
    if aware(body.expires_at) <= now():
        raise AppError("COHORT_ACCESS_EXPIRED", "Authorized cohort access has expired", 422)
    # These cohorts describe native counters, not imagined sales/attribution telemetry.
    from app.services.measurements import COUNTERS

    if body.metric not in COUNTERS:
        raise AppError(
            "COHORT_METRIC_UNSUPPORTED",
            "Native cohort definition does not support this metric",
            422,
        )
    summary = aggregate_cohort(body, policy)
    key = cohort_key(body.format, body.metric, body.denominator)
    row = await save_configuration(
        db,
        key,
        {
            "source": body.model_dump(mode="json"),
            "policy_version": record.version,
            "aggregate": summary,
            "contributor_user_ids": sorted(contributor_ids),
            "contributor_consents": contributor_consents,
        },
    )
    return {
        "key": row.key,
        "version": row.version,
        **{
            name: summary[name]
            for name in ("creators", "included_posts", "capped_posts", "breakpoints")
        },
        "serving_authorized_until": body.expires_at,
    }


async def permitted_cohort(db, content_format, metric, denominator, policy_version):
    row = await configuration(db, cohort_key(content_format, metric, denominator))
    if not row or row.data.get("policy_version") != policy_version or row.data.get("revoked"):
        return None
    from app.models.entities import User
    from app.services.foundation_controls import consent_state

    for user_id, decision_id in row.data.get("contributor_consents", {}).items():
        state, _ = await consent_state(db, user_id)
        decision = state.get("collective_learning")
        if (
            not await db.get(User, user_id)
            or not decision
            or not decision["effective_grant"]
            or decision["id"] != decision_id
        ):
            return None
    try:
        source = CohortImport.model_validate(row.data["source"])
    except (ValueError, KeyError):
        return None
    if aware(source.expires_at) <= now():
        return None
    if (
        source.format != content_format
        or source.metric != metric
        or source.denominator != denominator
    ):
        return None
    policy_row, policy = await policy_record(db)
    if not policy or policy_row.version != policy_version:
        return None
    from types import SimpleNamespace

    try:
        aggregate = aggregate_cohort(source, policy)
    except AppError:
        return None
    return SimpleNamespace(
        version=row.version, key=row.key, data={**row.data, "aggregate": aggregate}
    )


def observed_value(publication, outcome, metric, denominator, policy):
    if (
        outcome.checkpoint not in {"d7", "d28"}
        or outcome.data.get("provenance") != "meta"
        or not outcome.data.get("mature")
        or outcome.data.get("measurement_version") != "measurement-v1"
    ):
        return None, None, None, "mature_native_observation_required"
    age = (aware(outcome.observed_at) - aware(publication.published_at)).total_seconds() / 86400
    day = 7 if outcome.checkpoint == "d7" else 28
    if not day <= age < day + 1:
        return None, None, None, "observation_outside_exact_age_window"
    value = outcome.data.get("metrics", {}).get(metric)
    if not finite_nonnegative(value):
        return None, None, None, "metric_unavailable"
    if denominator == "none":
        return value, None, value, None
    if denominator == "frozen_followers":
        frozen = publication.baseline.get("follower_denominator") or {}
        divisor = frozen.get("value")
        try:
            observed = aware(datetime.fromisoformat(frozen["observed_at"]))
        except (KeyError, ValueError, TypeError):
            return value, None, None, "frozen_follower_denominator_unavailable"
        hours = (aware(publication.published_at) - observed).total_seconds() / 3600
        if (
            frozen.get("provenance") != "meta"
            or not frozen.get("provider_user_id")
            or frozen.get("provider_user_id") != publication.data.get("provider_user_id")
            or frozen.get("account_id") != publication.data.get("account_id")
            or not 0 <= hours <= policy.maximum_follower_snapshot_age_hours
        ):
            return value, None, None, "follower_denominator_not_comparable"
    else:
        divisor = outcome.data.get("metrics", {}).get(denominator)
    if divisor is None or not finite_nonnegative(divisor) or divisor <= 0:
        return value, divisor, None, "denominator_missing_or_zero"
    normalized = value / divisor
    return (
        (value, divisor, normalized, None)
        if finite_nonnegative(normalized)
        else (value, divisor, None, "non_finite_normalization")
    )


async def normalize(db, user_id, publication_id, body: NormalizeInput):
    publication = await owned(db, Publication, publication_id, user_id)
    result = NormalizedResult(
        publication_id=publication_id,
        checkpoint=body.checkpoint,
        metric=body.metric,
        denominator=body.denominator,
        status="unavailable",
    )
    record, policy = await policy_record(db)
    result.policy_version = record.version if record else None
    if not policy:
        result.exclusions = ["approved_performance_policy_unavailable"]
        return result
    if (
        not publication.verified
        or publication.data.get("availability") == "removed"
        or publication.data.get("historical")
    ):
        result.exclusions = ["publication_unverified_removed_or_historical"]
        return result
    outcome = await db.scalar(
        select(Outcome).where(
            Outcome.user_id == user_id,
            Outcome.publication_id == publication_id,
            Outcome.checkpoint == body.checkpoint,
        )
    )
    if not outcome:
        result.exclusions = ["checkpoint_not_observed"]
        return result
    result.outcome_id = outcome.id
    value, divisor, normalized, reason = observed_value(
        publication, outcome, body.metric, body.denominator, policy
    )
    result.observed_value, result.denominator_value, result.normalized_value = (
        value,
        divisor,
        normalized,
    )
    if reason:
        result.exclusions = [reason]
        return result
    cohort = (
        await permitted_cohort(
            db, publication.data.get("format"), body.metric, body.denominator, record.version
        )
        if body.checkpoint == "d7"
        else None
    )
    if cohort:
        low, high = cohort.data["aggregate"]["winsor_bounds"]
        result.collective_percentile = percentile(
            cohort.data["aggregate"]["values"], min(high, max(low, normalized))
        )
        result.cohort_version = cohort.version
        result.cohort_provenance = "admin_recorded_authorized_import"
        result.status = "available"
    reference = publication.baseline.get("references", {}).get(
        body.checkpoint, publication.baseline
    )
    if (
        reference.get("account_id") != publication.data.get("account_id")
        or not reference.get("provider_user_id")
        or reference.get("provider_user_id") != publication.data.get("provider_user_id")
        or reference.get("format") != publication.data.get("format")
        or reference.get("checkpoint") != body.checkpoint
        or reference.get("provenance") != "meta"
    ):
        result.exclusions = ["same_account_format_checkpoint_native_reference_required"]
        return result
    values = []
    source_ids = sorted({source["outcome_id"] for source in reference.get("sources", [])})[:50]
    records = (
        (
            await db.execute(
                select(Outcome, Publication)
                .join(Publication, Publication.id == Outcome.publication_id)
                .where(
                    Outcome.id.in_(source_ids),
                    Outcome.user_id == user_id,
                    Publication.user_id == user_id,
                    Outcome.observed_at <= publication.published_at,
                )
            )
        ).all()
        if source_ids
        else []
    )
    for row, previous in records:
        if (
            not previous
            or not previous.verified
            or previous.data.get("availability") == "removed"
            or previous.data.get("account_id") != publication.data.get("account_id")
            or previous.data.get("provider_user_id") != publication.data.get("provider_user_id")
            or previous.data.get("format") != publication.data.get("format")
            or row.checkpoint != body.checkpoint
        ):
            continue
        _, _, item, exclusion = observed_value(previous, row, body.metric, body.denominator, policy)
        if exclusion is None:
            values.append(item)
    result.reference_sample_count = len(values)
    if len(values) < policy.minimum_reference_posts:
        result.exclusions = ["insufficient_comparable_frozen_reference_posts"]
        return result
    low, high = quantile(values, policy.winsor_lower), quantile(values, policy.winsor_upper)
    clipped = [min(high, max(low, value)) for value in values]
    result.clipped_value = min(high, max(low, normalized))
    result.reference_median = median(clipped)
    result.personal_index = (
        result.clipped_value / result.reference_median if result.reference_median > 0 else None
    )
    if result.personal_index is None or not finite_nonnegative(result.personal_index):
        result.personal_index = None
        result.exclusions = ["zero_reference_median"]
        return result
    result.status = "available"
    return result


async def success_score(db, user_id, publication_id, body):
    await owned(db, Publication, publication_id, user_id)
    record, policy = await policy_record(db)
    result = SuccessScoreResult(
        publication_id=publication_id,
        objective=body.objective,
        format_scoring_objective={
            "views": "reach",
            "follower_growth": "followers",
            "sales": "conversion",
            "brand_deal_fitness": "authority",
            "subscription_conversion": "conversion",
        }[body.objective],
        objective_measurement="observed_engagement_proxy"
        if body.objective == "brand_deal_fitness"
        else "direct_observed_metric",
        status="unavailable",
        score=None,
        covered_weight=0,
        components=[],
        policy_version=record.version if record else None,
        exclusions=[],
    )
    if not policy:
        result.exclusions = ["approved_objective_weights_unavailable"]
        return result
    weighted = 0.0
    direct_available = False
    for weight in policy.objectives[body.objective]:
        normalized = await normalize(
            db,
            user_id,
            publication_id,
            NormalizeInput(
                checkpoint=body.checkpoint, metric=weight.metric, denominator=weight.denominator
            ),
        )
        if normalized.policy_version != record.version:
            result.components, result.covered_weight = [], 0
            result.exclusions = ["policy_changed_during_calculation_retry_required"]
            return result
        component = {
            "metric": weight.metric,
            "denominator": weight.denominator,
            "weight": weight.weight,
            "percentile": None,
            "cohort_version": normalized.cohort_version,
            "cohort_provenance": normalized.cohort_provenance,
            "normalization": normalized.model_dump(mode="json"),
        }
        if normalized.collective_percentile is not None:
            component["percentile"] = normalized.collective_percentile
            weighted += weight.weight * component["percentile"]
            result.covered_weight += weight.weight
            direct_available = direct_available or weight.metric in DIRECT_METRICS[body.objective]
        else:
            component["unavailable_reason"] = (
                "normalization_or_permitted_same_age_cohort_unavailable"
            )
        result.components.append(component)
    if (
        result.covered_weight + 1e-9 >= policy.minimum_objective_weight_coverage
        and direct_available
    ):
        result.status, result.score = "available", weighted / result.covered_weight
    else:
        result.exclusions = ["direct_objective_metric_or_approved_weight_coverage_unavailable"]
    data = result.model_dump(mode="json")
    key = "success-score:" + fingerprint(data)
    prior = await db.scalar(
        select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
    )
    if not prior:
        prior = EngineEvent(
            user_id=user_id,
            event_key=key,
            kind="objective_success_score",
            subject_id=publication_id,
            data=data,
        )
        db.add(prior)
        await db.flush()
    result.snapshot_id = prior.id
    return result


async def reliability(db, user_id, content_format, metric):
    from app.schemas.performance import ReliabilityResult

    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    record, policy = await policy_record(db)
    result = ReliabilityResult(
        status="unavailable",
        own_post_count=0,
        policy_version=record.version if record else None,
        exclusions=[],
    )
    if not policy or not account:
        result.exclusions = ["approved_policy_or_connected_account_unavailable"]
        return result
    cohort = await permitted_cohort(db, content_format, metric, "frozen_followers", record.version)
    if not cohort:
        result.exclusions = ["permitted_follower_based_d7_cohort_unavailable"]
        return result
    rows = (
        await db.execute(
            select(Outcome, Publication)
            .join(Publication, Publication.id == Outcome.publication_id)
            .where(
                Outcome.user_id == user_id,
                Publication.user_id == user_id,
                Publication.verified.is_(True),
                Publication.data["account_id"].as_string() == account.id,
                Publication.data["format"].as_string() == content_format,
                Outcome.checkpoint == "d7",
            )
            .order_by(Outcome.observed_at.desc())
            .limit(500)
        )
    ).all()
    values = []
    for outcome, publication in rows:
        if publication.data.get("availability") == "removed":
            continue
        _, _, value, reason = observed_value(
            publication, outcome, metric, "frozen_followers", policy
        )
        if reason is None:
            values.append(value)
    result.own_post_count = len(values)
    result.cohort_creators = cohort.data["aggregate"]["creators"]
    result.cohort_provenance = "admin_recorded_authorized_import"
    if len(values) < policy.minimum_own_posts:
        result.exclusions = ["insufficient_mature_own_posts"]
        return result
    values = values[: policy.maximum_posts_per_creator]
    low, high = cohort.data["aggregate"]["winsor_bounds"]
    own_value = median(min(high, max(low, value)) for value in values)
    result.status = "available"
    result.percentile = percentile(cohort.data["aggregate"]["values"], own_value)
    return result
