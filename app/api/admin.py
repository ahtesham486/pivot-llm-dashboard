import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select

from app.api.deps import DB, bearer
from app.core.config import get_settings
from app.core.errors import AppError
from app.models.engine import AdminConfiguration, Entitlement
from app.models.entities import User
from app.schemas.commercial import (
    CapabilityInput,
    ConfigurationInput,
    EntitlementInput,
    TrendQualificationInput,
)
from app.schemas.publishing_views import CapabilityView
from app.schemas.strategy import OccasionInput
from app.services.entitlements import configuration


async def admin_access(
    db: DB,
    x_admin_key: Annotated[str | None, Header()] = None,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None,
):
    expected = get_settings().admin_api_key.get_secret_value()
    if expected and x_admin_key and hmac.compare_digest(x_admin_key, expected):
        return "service_admin"
    if credentials:
        from app.core.security import decode
        from app.models.engine import UserRole

        claims = decode(credentials.credentials, "access")
        role = await db.scalar(
            select(UserRole).where(UserRole.user_id == claims["sub"], UserRole.role == "admin")
        )
        account = await db.get(User, claims["sub"])
        if role and account is not None:
            return claims["sub"]
    raise AppError("ADMIN_REQUIRED", "Administrator authorization required", 403)


router = APIRouter(prefix="/admin", tags=["Administration"], dependencies=[Depends(admin_access)])


@router.get("/operations")
async def operations(db: DB, days: int = Query(7, ge=1, le=90)):
    from collections import Counter
    from datetime import timedelta

    from app.models.entities import AuditRun, LLMCall, now
    from app.services.operations import usage_summary

    cutoff = now() - timedelta(days=days)
    calls = (
        await db.scalars(
            select(LLMCall)
            .where(LLMCall.created_at >= cutoff)
            .order_by(LLMCall.created_at.desc())
            .limit(10001)
        )
    ).all()
    statuses = (
        await db.scalars(select(AuditRun.status).where(AuditRun.created_at >= cutoff).limit(10001))
    ).all()
    return {
        "since": cutoff,
        "usage": usage_summary(calls[:10000]),
        "run_statuses": dict(Counter(statuses[:10000])),
        "truncated": len(calls) > 10000 or len(statuses) > 10000,
        "sample_limit": 10000,
    }


@router.get("/configuration/{key}")
async def get_configuration(key: str, db: DB):
    row = await configuration(db, key)
    return {"key": key, "version": row.version if row else 0, "value": row.data if row else None}


@router.put("/users/{user_id}/role")
async def set_user_role(
    user_id: str, role: str, db: DB, actor: Annotated[str, Depends(admin_access)]
):
    from app.models.engine import EngineEvent, UserRole
    from app.models.entities import uid

    if role not in {"admin", "member"}:
        raise AppError("ROLE_UNKNOWN", "Use admin or member", 422)
    if not await db.get(User, user_id):
        raise AppError("USER_NOT_FOUND", "Unknown user", 404)
    await db.scalar(select(User).where(User.id == user_id).with_for_update())
    existing = await db.scalar(
        select(UserRole).where(UserRole.user_id == user_id, UserRole.role == "admin")
    )
    if role == "admin" and not existing:
        db.add(UserRole(user_id=user_id, role="admin"))
    elif role == "member" and existing:
        await db.delete(existing)
    db.add(
        EngineEvent(
            user_id=user_id,
            event_key="role:" + uid(),
            kind="role_changed",
            subject_id=user_id,
            data={"role": role, "actor": actor},
        )
    )
    await db.commit()
    return {"user_id": user_id, "role": role}


@router.put("/configuration/{key}")
async def put_configuration(key: str, body: ConfigurationInput, db: DB):
    from sqlalchemy import text

    from app.services.foundation_controls import FOUNDATION_PREFIXES

    if key.startswith(FOUNDATION_PREFIXES) or key in {
        "consent_policy",
        "performance_policy",
        "learning_policy",
    }:
        raise AppError(
            "DEDICATED_CONFIGURATION_API",
            "Use the validated foundation or performance endpoint",
            409,
        )

    if key == "leader_catalogue":
        from app.services.leaders import LeaderCatalogue

        try:
            body.value = LeaderCatalogue.model_validate(body.value).model_dump(mode="json")
        except ValueError as exc:
            raise AppError(
                "CATALOGUE_INVALID", "Review leader catalogue fields and dates", 422
            ) from exc

    if db.get_bind().dialect.name == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": "config:" + key}
        )
    row = await configuration(db, key)
    current = row.version if row else 0
    if body.expected_version != current:
        raise AppError(
            "CONFIGURATION_CONFLICT",
            "Reload current configuration version",
            409,
            current_version=current,
        )
    row = AdminConfiguration(key=key, version=current + 1, data=body.value)
    db.add(row)
    await db.commit()
    return {"key": key, "version": row.version, "value": row.data}


@router.put("/entitlements")
async def set_entitlement(body: EntitlementInput, db: DB):
    if not await db.get(User, body.user_id):
        raise AppError("USER_NOT_FOUND", "User does not exist", 404)
    await db.scalar(select(User).where(User.id == body.user_id).with_for_update())
    row = await db.scalar(select(Entitlement).where(Entitlement.user_id == body.user_id))
    expires = body.expires_at
    if expires and expires.tzinfo is None:
        raise AppError("TIMEZONE_REQUIRED", "Expiry requires timezone offset", 422)
    if row is None:
        row = Entitlement(user_id=body.user_id)
        db.add(row)
    row.plan_key, row.expires_at, row.data = (
        body.plan_key,
        expires,
        {"features": body.features, "source": "admin_grant"},
    )
    await db.commit()
    return {
        "user_id": body.user_id,
        "plan_key": row.plan_key,
        "features": body.features,
        "expires_at": expires,
    }


@router.post("/trends/{evidence_id}/qualify")
async def qualify_trend(evidence_id: str, body: "TrendQualificationInput", db: DB):
    from datetime import datetime

    from app.models.engine import SourceEvidence
    from app.models.entities import now
    from app.services.engine_policy import aware

    row = await db.get(SourceEvidence, evidence_id, with_for_update=True)
    if not row or row.lane != "trend":
        raise AppError("TREND_NOT_FOUND", "Unknown trend observation", 404)
    support = (
        await db.scalars(
            select(SourceEvidence).where(
                SourceEvidence.user_id == row.user_id,
                SourceEvidence.lane == "trend",
                SourceEvidence.id.in_(body.supporting_ids),
            )
        )
    ).all()
    owners = {r.data.get("owner_id") for r in support if r.data.get("owner_id")}
    if (
        len(support) != len(set(body.supporting_ids))
        or len(owners) < 3
        or any(r.data.get("topic") != row.data.get("topic") for r in support)
    ):
        raise AppError(
            "INSUFFICIENT_TREND_SUPPORT",
            "Need three distinct observed creators supporting the same topic",
            422,
        )
    velocities = []
    for source in support:
        previous_time = source.data.get("previous_observed_at")
        current = source.data.get("metrics", {})
        previous = source.data.get("previous_metrics", {})
        current_views = (
            current.get("play_count")
            if current.get("play_count") is not None
            else current.get("view_count")
        )
        previous_views = (
            previous.get("play_count")
            if previous.get("play_count") is not None
            else previous.get("view_count")
        )
        hours = (
            (
                aware(source.observed_at) - aware(datetime.fromisoformat(previous_time))
            ).total_seconds()
            / 3600
            if previous_time
            else 0
        )
        if (
            current_views is not None
            and previous_views is not None
            and hours > 0
            and current_views > previous_views
        ):
            velocities.append((current_views - previous_views) / hours)
    eligible = (
        len(velocities) >= 3
        and body.niche_relevance_verified
        and body.saturation in {"rising", "stable"}
        and bool(row.expires_at and aware(row.expires_at) > now())
    )
    row.eligible = eligible
    row.data = {
        **row.data,
        "support_accounts": len(owners),
        "support_ids": body.supporting_ids,
        "velocity_views_per_hour": sum(velocities) / len(velocities) if velocities else None,
        "saturation": body.saturation,
        "qualification_block": None
        if eligible
        else "momentum_relevance_saturation_or_recency_gate",
        "admin_review": {"note": body.review_note, "at": now().isoformat()},
    }
    await db.commit()
    return {
        "id": row.id,
        "eligible": eligible,
        "support_accounts": len(owners),
        "views_per_hour": row.data["velocity_views_per_hour"],
    }


@router.post("/occasions", status_code=201)
async def create_occasion(body: "OccasionInput", db: DB):
    from app.models.engine import Occasion

    if body.start_date > body.end_date:
        raise AppError("OCCASION_RANGE", "End date must follow start date", 422)
    row = Occasion(
        title=body.title,
        start_date=body.start_date,
        end_date=body.end_date,
        data=body.model_dump(mode="json"),
    )
    db.add(row)
    await db.commit()
    return {"id": row.id, "data": row.data}


@router.put("/capabilities", response_model=CapabilityView)
async def set_capability(body: CapabilityInput, db: DB):
    from app.models.engine import Capability
    from app.models.entities import now

    if not await db.scalar(select(User).where(User.id == body.user_id).with_for_update()):
        raise AppError("USER_NOT_FOUND", "Unknown user", 404)
    provider_user_id = None
    if body.name.startswith("trial_") and body.status == "proven":
        from app.models.entities import InstagramAccount
        from app.services.engine_policy import aware

        account = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == body.user_id)
        )
        if not account or body.account_id != account.id or aware(account.expires_at) <= now():
            raise AppError(
                "TRIAL_ACCOUNT_PROOF_REQUIRED",
                "Bind the proof to this user's active connected account",
                422,
            )
        provider_user_id = account.ig_user_id
    row = await db.scalar(
        select(Capability)
        .where(
            Capability.user_id == body.user_id,
            Capability.platform == "instagram",
            Capability.name == body.name,
        )
        .with_for_update()
    )
    if not row:
        row = Capability(user_id=body.user_id, platform="instagram", name=body.name)
        db.add(row)
    row.status = body.status
    row.data = {
        "proof_reference": body.proof_reference,
        "max_items": body.max_items,
        "reviewed_at": now().isoformat(),
        "verification": "admin_recorded_proof",
        "account_id": body.account_id,
        "provider_user_id": provider_user_id,
    }
    await db.commit()
    return {"name": row.name, "status": row.status, "proof": row.data}


@router.post("/evaluation/blind")
async def blind_evaluation(votes: list[str], db: DB):
    from app.services.engine_policy import fingerprint
    from app.services.evaluation import blind_preference_test

    if len(votes) > 10000:
        raise AppError("BENCHMARK_SAMPLE", "Maximum 10000 paired votes per evaluation", 422)
    result = blind_preference_test(votes)
    key = "benchmark:" + fingerprint(votes)[:32]
    prior = await configuration(db, key)
    if not prior:
        db.add(AdminConfiguration(key=key, version=1, data=result))
        await db.commit()
    return {"evaluation_id": key, "result": prior.data if prior else result}
