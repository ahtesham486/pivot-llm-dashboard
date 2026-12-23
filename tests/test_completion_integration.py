"""v3 integration: completion routers mounted, F086 redaction on the real
creator endpoint, F047 add-on webhook -> entitlement, catalogue codes,
migration tables, completion crons registered."""

import pytest

from app.main import app
from app.models.entities import Base, Influencer
from tests.conftest import register


def test_completion_routers_mounted():
    paths = app.openapi()["paths"]
    for prefix in (
        "/api/v1/engine-completion",
        "/api/v1/reports-completion",
        "/api/v1/audience-completion",
        "/api/v1/media-completion",
        "/api/v1/leaders-completion",
        "/api/v1/admin/leaders-completion",
        "/api/v1/brands-completion",
        "/api/v1/platforms-completion",
    ):
        assert any(p.startswith(prefix) for p in paths), prefix


def test_completion_tables_and_catalogue():
    assert "completion_records" in Base.metadata.tables
    assert "admin_completion_records" in Base.metadata.tables
    from app.services.feature_catalogue import FEATURE_CODES, QUOTA_CODES

    assert "tracked_accounts" in FEATURE_CODES
    assert "tracked_accounts_max" in QUOTA_CODES


def test_completion_crons_registered():
    from app.workers.jobs import WorkerSettings

    names = {job.coroutine.__name__ for job in WorkerSettings.cron_jobs}
    assert {
        "completion_monthly_rotation",
        "completion_scheduled_reports",
        "completion_dna_snapshots",
        "completion_spike_proposals",
        "completion_audience_sweep",
    } <= names


@pytest.mark.asyncio
async def test_influencers_endpoint_hides_leader_identity(harness):
    client, factory, _redis = harness
    headers, tokens = await register(client, "redactme")
    async with factory() as db:
        from sqlalchemy import select

        from app.models.entities import User

        user = await db.scalar(select(User).where(User.username == "redactme"))
        db.add(
            Influencer(
                user_id=user.id,
                username="secret_leader_handle",
                profile={"display_name": "Secret Leader", "followers": 1000},
            )
        )
        await db.commit()
    response = await client.get("/api/v1/influencers?include_inactive=true", headers=headers)
    assert response.status_code == 200, response.text
    assert "secret_leader_handle" not in response.text
    assert "Secret Leader" not in response.text
    assert "leader_" in response.text


@pytest.mark.asyncio
async def test_addon_webhook_grants_feature(harness):
    _client, factory, _redis = harness

    from app.models.entities import User
    from app.services.billing import apply_stripe_event
    from app.services.entitlements import require_feature

    async with factory() as db:
        user = User(username="addonbuyer")
        db.add(user)
        await db.commit()
        user_id = user.id
    event = {
        "id": "evt_addon_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_addon_1",
                "metadata": {
                    "kind": "addon",
                    "user_id": user_id,
                    "addon_sku": "multi_platform_addon",
                },
            }
        },
    }
    async with factory() as db:
        result = await apply_stripe_event(db, event)
    assert result["applied"] is True
    async with factory() as db:
        # Duplicate delivery is idempotent.
        dup = await apply_stripe_event(db, event)
        assert dup["duplicate"] is True
        granted = await require_feature(db, user_id, "multi_platform")
        assert granted["source"] == "addon"
