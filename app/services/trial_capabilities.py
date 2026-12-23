from sqlalchemy import select

from app.models.engine import Capability
from app.models.entities import InstagramAccount, now
from app.services.engine_policy import aware

TRIAL_FLAGS = ("trial_feature", "trial_publish", "trial_metrics")


def trial_flag(row, account, instant):
    return bool(
        row
        and account
        and row.status == "proven"
        and row.data.get("account_id") == account.id
        and row.data.get("provider_user_id") == account.ig_user_id
        and row.data.get("proof_reference")
        and aware(account.expires_at) > instant
    )


async def trial_capabilities(db, user_id):
    account = await db.scalar(select(InstagramAccount).where(InstagramAccount.user_id == user_id))
    rows = (
        await db.scalars(
            select(Capability).where(
                Capability.user_id == user_id,
                Capability.platform == "instagram",
                Capability.name.in_(TRIAL_FLAGS),
            )
        )
    ).all()
    by_name = {row.name: row for row in rows}
    instant = now()
    return {
        "account_id": account.id if account else None,
        "feature": trial_flag(by_name.get("trial_feature"), account, instant),
        "publish": trial_flag(by_name.get("trial_publish"), account, instant),
        "metrics": trial_flag(by_name.get("trial_metrics"), account, instant),
        "automatic_publishing": False,
        "delivery_mode": "manual_plan_and_export",
        "proof_policy": "independent_admin_recorded_account_bound_platform_proofs",
    }
