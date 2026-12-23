"""Versioned provider routes, benchmark gates, platform policies and consent."""

from datetime import datetime

from sqlalchemy import func, select, text

from app.core.errors import AppError
from app.models.engine import AdminConfiguration, EngineEvent
from app.models.entities import User, now, uid
from app.services.engine_policy import aware
from app.services.entitlements import configuration

WORKLOADS = {
    "analysis",
    "vision",
    "classification",
    "brief",
    "writing",
    "memory",
    "embedding",
    "transcription",
    "acquisition_profile",
    "acquisition_reel",
    "acquisition_comment",
}
DISABLED_UNTIL_APPROVED = {"collective_ranking", "exploration", "live_test", "forecasts"}
FOUNDATION_PREFIXES = (
    "provider-route:",
    "speech-policy",
    "identity-risk-policy",
    "platform-policy:",
    "cost-allocation:",
    "performance-cohort:",
)


async def write_configuration(db, key, value, expected_version):
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})
    row = await configuration(db, key)
    if (row.version if row else 0) != expected_version:
        raise AppError("CONFIGURATION_CONFLICT", "Reload the current configuration", 409)
    item = AdminConfiguration(key=key, version=expected_version + 1, data=value)
    db.add(item)
    await db.flush()
    return item


async def record_benchmark(db, user_id, body, actor):
    from app.services.engine_policy import fingerprint

    if aware(body.expires_at) <= now():
        raise AppError("BENCHMARK_EXPIRED", "Benchmark expiry must be in the future", 422)
    candidate = body.candidate_passes / body.sample_count
    reference = body.reference_passes / body.sample_count
    accepted = (
        candidate >= body.minimum_pass_rate and reference - candidate <= body.maximum_regression
    )
    key = "provider-benchmark:" + fingerprint(body.model_dump(mode="json"))
    await db.scalar(select(User).where(User.id == user_id).with_for_update())
    prior = await db.scalar(
        select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
    )
    if prior:
        return prior
    row = EngineEvent(
        user_id=user_id,
        event_key=key,
        kind="provider_benchmark",
        data={
            **body.model_dump(mode="json"),
            "accepted": accepted,
            "actor": actor,
            "candidate_pass_rate": candidate,
            "reference_pass_rate": reference,
            "basis": "administrator_supplied_measured_counts",
            "calibrated_probability": False,
        },
    )
    db.add(row)
    await db.flush()
    return row


async def set_route(db, workload, body, actor):
    if workload not in WORKLOADS:
        raise AppError("WORKLOAD_UNKNOWN", "Choose a registered workload", 422)
    models = [body.primary, *body.fallbacks]
    if len(set(models)) != len(models) or any(not m.strip() for m in models):
        raise AppError("ROUTE_INVALID", "Use unique nonempty model or actor identifiers", 422)
    if (
        workload
        in {
            "embedding",
            "transcription",
            "acquisition_profile",
            "acquisition_reel",
            "acquisition_comment",
        }
        and body.fallbacks
    ):
        raise AppError(
            "ROUTE_FALLBACK_UNSUPPORTED", "This adapter does not support automatic fallbacks", 422
        )
    rows = (
        await db.scalars(
            select(EngineEvent).where(
                EngineEvent.id.in_(body.benchmark_ids), EngineEvent.kind == "provider_benchmark"
            )
        )
    ).all()
    valid = {
        r.data["candidate"]
        for r in rows
        if r.data.get("workload") == workload
        and r.data.get("accepted") is True
        and aware(datetime.fromisoformat(r.data["expires_at"])) > now()
    }
    if not set(models).issubset(valid):
        raise AppError(
            "BENCHMARK_REQUIRED", "Each route needs a live accepted quality benchmark", 422
        )
    return await write_configuration(
        db,
        "provider-route:" + workload,
        {
            "primary": body.primary,
            "fallbacks": body.fallbacks,
            "benchmark_ids": body.benchmark_ids,
            "actor": actor,
        },
        body.expected_version,
    )


async def routed_models(db, workload, defaults):
    row = await configuration(db, "provider-route:" + workload)
    if row is None:
        return defaults, 0
    models = [row.data["primary"], *row.data.get("fallbacks", [])]
    proofs = (
        await db.scalars(
            select(EngineEvent).where(
                EngineEvent.id.in_(row.data["benchmark_ids"]),
                EngineEvent.kind == "provider_benchmark",
            )
        )
    ).all()
    valid = {
        p.data.get("candidate")
        for p in proofs
        if p.data.get("accepted") is True
        and p.data.get("workload") == workload
        and aware(datetime.fromisoformat(p.data["expires_at"])) > now()
    }
    if not set(models).issubset(valid):
        # Never quietly revert a revoked/expired administrator route to an unapproved model.
        raise AppError("PROVIDER_ROUTE_EXPIRED", "Refresh the provider quality evidence", 409)
    return models, row.version


async def active_policy(db, platform="instagram"):
    row = await configuration(db, "platform-policy:" + platform)
    if row and aware(datetime.fromisoformat(row.data["expires_at"])) <= now():
        raise AppError("PLATFORM_POLICY_EXPIRED", "Refresh the approved platform rules", 409)
    return row


async def check_flag(db, feature, platform="instagram"):
    row = await active_policy(db, platform)
    enabled = row.data.get("features", {}).get(feature) if row else None
    if enabled is False or (feature in DISABLED_UNTIL_APPROVED and enabled is not True):
        raise AppError(
            "FEATURE_DISABLED", "Feature is disabled by platform policy", 409, feature=feature
        )
    return row.version if row else 0


def latest_consent_query(user_id):
    ranked = (
        select(
            EngineEvent.id,
            func.row_number()
            .over(
                partition_by=EngineEvent.data["purpose"].as_string(),
                order_by=(EngineEvent.created_at.desc(), EngineEvent.id.desc()),
            )
            .label("position"),
        )
        .where(EngineEvent.user_id == user_id, EngineEvent.kind == "consent_decision")
        .subquery()
    )
    return (
        select(EngineEvent)
        .join(ranked, ranked.c.id == EngineEvent.id)
        .where(ranked.c.position == 1)
    )


async def consent_state(db, user_id):
    rows = (await db.scalars(latest_consent_query(user_id))).all()
    latest = {}
    policy = await configuration(db, "consent_policy")
    for row in rows:
        purpose = row.data["purpose"]
        if purpose not in latest:
            current = bool(policy and row.data["policy_version"] == policy.version)
            latest[purpose] = {
                **row.data,
                "id": row.id,
                "current_policy": current,
                "effective_grant": row.data["granted"] and current,
            }
    return latest, policy


async def require_processing(db, user_id):
    state, policy = await consent_state(db, user_id)
    decision = state.get("processing")
    # Explicit withdrawal always applies, including after policy version changes.
    if (decision and not decision["granted"]) or (
        policy and not (decision and decision["effective_grant"])
    ):
        raise AppError(
            "PROCESSING_CONSENT_REQUIRED", "Review the current data processing consent", 403
        )


async def set_consent(db, user_id, body):
    policy = await configuration(db, "consent_policy")
    if not policy or policy.version != body.policy_version:
        raise AppError("CONSENT_POLICY_CHANGED", "Read the current consent policy first", 409)
    state, _ = await consent_state(db, user_id)
    prior = state.get(body.purpose)
    if (
        prior
        and prior["policy_version"] == body.policy_version
        and prior["granted"] == body.granted
    ):
        return await db.get(EngineEvent, prior["id"])
    item = EngineEvent(
        user_id=user_id,
        event_key="consent:" + uid(),
        kind="consent_decision",
        data=body.model_dump(mode="json"),
    )
    db.add(item)
    await db.flush()
    if not body.granted:
        await revoke_contributions(db, user_id)
    return item


async def revoke_contributions(db, user_id):
    keys = (
        await db.scalars(
            select(AdminConfiguration.key)
            .where(AdminConfiguration.key.like("performance-cohort:%"))
            .distinct()
        )
    ).all()
    for key in keys:
        row = await configuration(db, key)
        if user_id in row.data.get("contributor_user_ids", []) and not row.data.get("revoked"):
            versions = (
                await db.scalars(select(AdminConfiguration).where(AdminConfiguration.key == key))
            ).all()
            for version in versions:
                # Remove retained raw observations from every private historical
                # pool version, not just the current serving pointer.
                source = dict(version.data.get("source", {}))
                source["observations"] = []
                source["contributor_user_ids"] = []
                version.data = {
                    **version.data,
                    "source": source,
                    "aggregate": {},
                    "contributor_user_ids": [],
                    "contributor_consents": {},
                    "revoked": True,
                    "revocation_reason": "contributor_data_withdrawn",
                }
            await write_configuration(db, key, row.data, row.version)
