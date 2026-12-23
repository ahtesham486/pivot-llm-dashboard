from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import AdminConfiguration, Entitlement
from app.models.entities import now
from app.services.engine_policy import aware


async def configuration(db, key):
    row = await db.scalar(
        select(AdminConfiguration)
        .where(AdminConfiguration.key == key)
        .order_by(AdminConfiguration.version.desc())
        .limit(1)
    )
    return row


async def require_feature(db, user_id, feature):
    from app.services.foundation_controls import check_flag

    await check_flag(db, feature)
    config = await configuration(db, "access_policy")
    # Existing installations keep creator functionality during migration. Premium
    # commercial features are never enabled by absence of billing configuration.
    creator = {"creator", "planner", "pre_post", "daily3"}
    entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == user_id))
    if entitlement and entitlement.expires_at and aware(entitlement.expires_at) <= now():
        raise AppError("ENTITLEMENT_EXPIRED", "Subscription/entitlement has expired", 403)
    # Dynamic plans: when a subscription/plan exists its live feature list
    # wins, so admin plan edits apply without rewriting every entitlement.
    eff = await effective_entitlement(db, user_id)
    if eff["source"] in {"subscription", "plan"}:
        if eff["expired"]:
            raise AppError("ENTITLEMENT_EXPIRED", "Subscription/entitlement has expired", 403)
        features = set(eff["features"])
    else:
        features = (
            set(entitlement.data.get("features", []))
            if entitlement
            else set(config.data.get("default_features", list(creator)) if config else creator)
        )
    if feature not in features:
        # F047: purchased add-ons grant features on top of the plan.
        try:
            from app.services.completion_brands import BrandsCompletionService

            addon_features = (
                await BrandsCompletionService(db, user_id).effective_addons()
            ).get("features", [])
            if feature in set(addon_features):
                return {"feature": feature, "plan": eff["plan"], "source": "addon",
                        "status": eff["status"],
                        "in_grace_period": eff["in_grace_period"]}
        except Exception:
            pass
        raise AppError(
            "FEATURE_NOT_INCLUDED",
            "Current entitlement does not include this feature",
            403,
            feature=feature,
        )
    return {
        "feature": feature,
        "plan": eff["plan"],
        "source": eff["source"],
        "status": eff["status"],
        "in_grace_period": eff["in_grace_period"],
    }


async def effective_entitlement(db, user_id) -> dict:
    """Plan/subscription-aware entitlement view (trial/grace aware).

    Falls back to the legacy beta default only when the user has neither a
    subscription nor an entitlement row, preserving existing behaviour.
    """
    from app.models.platform import SubscriptionPlan, UserSubscription

    sub = await db.scalar(select(UserSubscription).where(UserSubscription.user_id == user_id))
    entitlement = await db.scalar(select(Entitlement).where(Entitlement.user_id == user_id))
    plan = None
    if sub is not None and sub.plan_id:
        plan = await db.get(SubscriptionPlan, sub.plan_id)
    if plan is None and entitlement is not None:
        plan = await db.scalar(
            select(SubscriptionPlan).where(SubscriptionPlan.key == entitlement.plan_key)
        )
    if plan is not None:
        features, quotas = list(plan.features or []), dict(plan.quotas or {})
        source = "subscription" if sub is not None else "plan"
    elif entitlement is not None:
        features = list(entitlement.data.get("features", []))
        quotas = dict(entitlement.data.get("quotas", {}))
        source = "entitlement"
    else:
        config = await configuration(db, "access_policy")
        creator = ["creator", "planner", "pre_post", "daily3"]
        features = list(config.data.get("default_features", creator)) if config else creator
        quotas, source = {}, "configured_beta_default"
    status = sub.status if sub is not None else ("active" if entitlement else "beta")
    in_grace = bool(
        sub is not None
        and sub.status in {"past_due", "canceled"}
        and sub.grace_until
        and aware(sub.grace_until) > now()
    )
    expired = bool(
        entitlement is not None
        and entitlement.expires_at
        and aware(entitlement.expires_at) <= now()
        and not in_grace
    )
    return {
        "plan": (plan.key if plan else (entitlement.plan_key if entitlement else "creator_beta")),
        "plan_name": plan.name if plan else None,
        "status": status,
        "features": features,
        "quotas": quotas,
        "source": source,
        "in_grace_period": in_grace,
        "expired": expired,
        "trial_end": sub.trial_end if sub else None,
        "current_period_end": sub.current_period_end if sub else None,
        "cancel_at_period_end": sub.cancel_at_period_end if sub else False,
    }


def _period_key(metric: str) -> str:
    today = now().date()
    return today.strftime("%Y-%m") if metric.endswith("_per_month") else today.isoformat()


async def usage_summary(db, user_id) -> dict:
    from app.models.platform import UsageCounter

    eff = await effective_entitlement(db, user_id)
    rows = (
        await db.scalars(select(UsageCounter).where(UsageCounter.user_id == user_id))
    ).all()
    usage = {}
    for metric, limit in eff["quotas"].items():
        key = _period_key(metric)
        used = next(
            (r.count for r in rows if r.metric == metric and r.period_key == key), 0
        )
        usage[metric] = {"used": used, "limit": limit, "period": key,
                         "remaining": max(0, limit - used) if isinstance(limit, int) else None}
    return {"plan": eff["plan"], "status": eff["status"], "usage": usage}


async def consume_quota(db, user_id, metric: str, amount: int = 1, *, commit: bool = True) -> dict:
    """Server-side quota enforcement. No plan quota defined = unlimited
    (legacy behaviour preserved); a defined quota is hard-enforced."""
    from sqlalchemy.exc import IntegrityError

    from app.models.platform import UsageCounter

    eff = await effective_entitlement(db, user_id)
    limit = eff["quotas"].get(metric)
    if limit is None:
        return {"metric": metric, "limit": None, "used": None, "enforced": False}
    key = _period_key(metric)
    row = await db.scalar(
        select(UsageCounter)
        .where(
            UsageCounter.user_id == user_id,
            UsageCounter.metric == metric,
            UsageCounter.period_key == key,
        )
        .with_for_update()
    )
    if row is None:
        row = UsageCounter(user_id=user_id, metric=metric, period_key=key, count=0)
        db.add(row)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            row = await db.scalar(
                select(UsageCounter).where(
                    UsageCounter.user_id == user_id,
                    UsageCounter.metric == metric,
                    UsageCounter.period_key == key,
                )
            )
    if row.count + amount > limit:
        raise AppError(
            "QUOTA_EXCEEDED",
            f"Plan quota exceeded for {metric} ({row.count}/{limit})",
            403,
            metric=metric, used=row.count, limit=limit, plan=eff["plan"],
        )
    row.count += amount
    row.updated_at = now()
    if commit:
        await db.commit()
    else:
        await db.flush()
    return {"metric": metric, "limit": limit, "used": row.count, "enforced": True}
