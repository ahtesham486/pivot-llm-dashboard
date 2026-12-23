"""Pivot v2: plans/Stripe, taxonomy, leaders, brands, CI, DNA, social,
caching, Daily 3 next-day guarantees, Apify gate, embedding isolation."""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.entities import User, now
from app.services.billing import sign_test_payload
from tests.conftest import register


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "v2-test-admin")
    get_settings.cache_clear()
    return {"X-Admin-Key": "v2-test-admin"}


async def test_plan_crud_seed_assign_quota_and_feature_gate(harness, admin):
    client, factory, _ = harness
    headers, _ = await register(client)
    r = await client.post("/api/v1/admin/plans/seed-defaults", headers=admin)
    assert r.status_code == 200 and set(r.json()["created"]) == {
        "free", "creator", "brand_outreach"
    }
    plans = (await client.get("/api/v1/billing/plans")).json()["plans"]
    assert [p["key"] for p in plans] == ["free", "creator", "brand_outreach"]
    # Invalid feature rejected against catalogue
    bad = await client.post(
        "/api/v1/admin/plans", headers=admin,
        json={"key": "bad", "name": "Bad", "features": ["nope"]},
    )
    assert bad.status_code == 422
    # Custom plan with tight quota, assign to user
    r = await client.post(
        "/api/v1/admin/plans", headers=admin,
        json={"key": "tiny", "name": "Tiny", "monthly_price_minor": 100,
              "features": ["creator", "daily3"], "quotas": {"daily3_per_day": 1}},
    )
    assert r.status_code == 201
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
    r = await client.put(f"/api/v1/admin/users/{user_id}/plan?plan_key=tiny", headers=admin)
    assert r.status_code == 200 and r.json()["plan"] == "tiny"
    sub = (await client.get("/api/v1/billing/subscription", headers=headers)).json()
    assert sub["features"] == ["creator", "daily3"]
    assert sub["usage"]["daily3_per_day"]["limit"] == 1
    # Quota enforcement: first consume ok, second blocked
    from app.services.entitlements import consume_quota, require_feature

    async with factory() as db:
        await consume_quota(db, user_id, "daily3_per_day")
        with pytest.raises(AppError) as exc:
            await consume_quota(db, user_id, "daily3_per_day")
        assert exc.value.code == "QUOTA_EXCEEDED"
        with pytest.raises(AppError) as exc:
            await require_feature(db, user_id, "brand_outreach")
        assert exc.value.code == "FEATURE_NOT_INCLUDED"
    # Archive hides from public list
    tiny = next(p for p in (await client.get("/api/v1/admin/plans", headers=admin)).json()["plans"]
                if p["key"] == "tiny")
    r = await client.post(f"/api/v1/admin/plans/{tiny['id']}/archive", headers=admin)
    assert r.json()["status"] == "archived"
    assert "tiny" not in [p["key"] for p in (await client.get("/api/v1/billing/plans")).json()["plans"]]


async def test_stripe_webhook_signed_idempotent_and_checkout_gates(harness, admin, monkeypatch):
    client, factory, _ = harness
    headers, _ = await register(client)
    await client.post("/api/v1/admin/plans/seed-defaults", headers=admin)
    # Checkout without Stripe keys: honest 503
    r = await client.post("/api/v1/billing/checkout", headers=headers,
                          json={"plan_key": "creator"})
    assert r.status_code == 503
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    get_settings.cache_clear()
    event = {
        "id": "evt_1", "type": "checkout.session.completed",
        "data": {"object": {"id": "cs_1", "customer": "cus_1", "subscription": "sub_1",
                            "metadata": {"user_id": user_id, "plan_key": "creator"}}},
    }
    body, sig = sign_test_payload(event, "whsec_test")
    r = await client.post("/api/v1/billing/stripe/webhook", content=body,
                          headers={"Stripe-Signature": sig, "Content-Type": "application/json"})
    assert r.status_code == 200 and r.json()["applied"] is True
    r2 = await client.post("/api/v1/billing/stripe/webhook", content=body,
                           headers={"Stripe-Signature": sig, "Content-Type": "application/json"})
    assert r2.json()["duplicate"] is True
    bad = await client.post("/api/v1/billing/stripe/webhook", content=body,
                            headers={"Stripe-Signature": "t=1,v1=bad"})
    assert bad.status_code == 400
    sub = (await client.get("/api/v1/billing/subscription", headers=headers)).json()
    assert sub["plan"] == "creator" and "brand_outreach" not in sub["features"]


async def test_taxonomy_leaders_brands_ci_dna_social(harness, admin):
    client, factory, _ = harness
    headers, _ = await register(client)
    await client.post("/api/v1/admin/plans/seed-defaults", headers=admin)
    async with factory() as db:
        user_id = await db.scalar(select(User.id))
    await client.put(f"/api/v1/admin/users/{user_id}/plan?plan_key=brand_outreach", headers=admin)
    # Taxonomy tree + relationship validation
    ind = (await client.post("/api/v1/admin/taxonomy", headers=admin,
                             json={"name": "Fitness", "kind": "industry"})).json()
    sub = await client.post("/api/v1/admin/taxonomy", headers=admin,
                            json={"name": "Home Workouts", "kind": "subcategory",
                                  "parent_id": ind["id"]})
    assert sub.status_code == 201
    orphan = await client.post("/api/v1/admin/taxonomy", headers=admin,
                               json={"name": "Orphan", "kind": "subcategory"})
    assert orphan.status_code == 422
    tree = (await client.get("/api/v1/taxonomy")).json()["taxonomy"]
    assert tree[0]["children"][0]["name"] == "Home Workouts"
    # Leaders: create -> approve requires evidence -> assign -> rotate
    leader = (await client.post("/api/v1/admin/leaders", headers=admin, json={
        "username": "fitcoach", "tier": "mid", "content_areas": ["Fitness"],
        "screening_notes": "Screened manually", "source_url": "https://instagram.com/fitcoach",
    })).json()
    r = await client.post(f"/api/v1/admin/leaders/{leader['id']}/review?decision=approved",
                          headers=admin)
    assert r.json()["status"] == "approved"
    assigned = (await client.post("/api/v1/admin/leaders/assign", headers=admin,
                                  json=["Fitness"])).json()
    assert assigned["leaders"][0]["username"] == "fitcoach"
    assert assigned["leaders"][0]["assign_count"] == 1
    analysis = (await client.post(f"/api/v1/admin/leaders/{leader['id']}/analyze",
                                  headers=admin)).json()
    assert analysis["analysis"]["metrics"] is None  # never fabricated
    # Brands + fit + Google honest 503
    brand = (await client.post("/api/v1/admin/brands", headers=admin, json={
        "name": "Acme", "domain": "https://www.acme.example/shop", "industry": "Fitness",
        "status": "verified",
    })).json()
    assert brand["domain"] == "acme.example"
    fit = (await client.post(f"/api/v1/brands/{brand['id']}/fit", headers=headers)).json()
    assert fit["basis"] == "stored_evidence_only"
    r = await client.post("/api/v1/brands/discovery/google?query=fitness+brands",
                          headers=headers)
    assert r.status_code == 503  # Google unset: honest, not fabricated
    # Content Intelligence + DNA + social registry
    ci = (await client.get("/api/v1/content-intelligence/overview", headers=headers)).json()
    assert ci["evidence_origin"] == "creator_owned" and "scanned_posts" in ci["counts"]
    snap = (await client.post("/api/v1/creator/dna/snapshot", headers=headers)).json()
    assert snap["version"] == 1
    fixed = (await client.patch(f"/api/v1/creator/dna/snapshot/{snap['id']}",
                                headers=headers, json={"corrections": {"tone": "calm"}})).json()
    assert fixed["corrections"]["tone"] == "calm"
    platforms = (await client.get("/api/v1/platforms/social")).json()["platforms"]
    by_code = {p["platform"]: p for p in platforms}
    assert by_code["instagram"]["implemented"] is True
    assert by_code["tiktok"]["implemented"] is False
    r = await client.post("/api/v1/platforms/accounts", headers=headers,
                          json={"platform": "tiktok", "external_id": "x1"})
    assert r.status_code == 503
    # Admin catalogue/metrics/integrations
    catalogue = (await client.get("/api/v1/admin/feature-catalogue", headers=admin)).json()
    assert any(f["code"] == "daily3" for f in catalogue["features"])
    apis = (await client.get("/api/v1/admin/api-catalogue", headers=admin)).json()
    assert apis["count"] > 250
    status = (await client.get("/api/v1/admin/integrations/status", headers=admin)).json()
    assert status["google"]["custom_search"] is False


async def test_llm_exact_cache_and_daily_package_reuse(harness):
    client, factory, redis = harness
    headers, _ = await register(client)
    from app.services.llm_cache import (
        cache_get,
        cache_key,
        cache_put,
        daily_package_latest_before,
        daily_package_put,
        fingerprint,
        lane_reuse_decision,
    )

    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        key = cache_key("analysis", "m1", "v1", fingerprint({"a": 1}), "s1")
        assert await cache_get(db, redis, key) is None
        await cache_put(db, redis, key, user_id=user_id, task="analysis", model="m1",
                        prompt_version="v1", evidence_fp=fingerprint({"a": 1}),
                        result={"answer": 42})
        assert (await cache_get(db, redis, key)) == {"answer": 42}
        # Changed evidence = different key = miss (freshness inherent)
        key2 = cache_key("analysis", "m1", "v1", fingerprint({"a": 2}), "s1")
        assert await cache_get(db, redis, key2) is None
        # Daily package: yesterday persisted, today can reuse unchanged lanes
        yesterday = date.today() - timedelta(days=1)
        await daily_package_put(
            db, user_id, "acct", yesterday, fp="fp1",
            lane_fps={"own": "a", "leader": "b", "trend": "c"},
            package={"cards": [{"lane": "own"}, {"lane": "leader"}, {"lane": "trend"}]},
        )
        prev = await daily_package_latest_before(db, user_id, "acct", date.today())
        assert prev is not None and len(prev.package["cards"]) == 3
    assert lane_reuse_decision(
        {"own": "a", "leader": "b"}, {"own": "a", "leader": "changed"}
    ) == {"leader": "regenerate", "own": "reuse"}


async def test_daily3_next_day_guarantees(harness):
    """Root-cause regressions: auto-generate default, delivery due, empty pool."""
    from app.schemas.engine import CreatorProfileInput
    from app.services.delivery import delivery_due

    profile = SimpleNamespace(
        timezone="Europe/London",
        data={"daily_delivery_time": "09:00"},  # no daily_auto_generate flag
    )
    due = delivery_due(profile, now().replace(hour=12, minute=0))
    assert due is not None  # missing flag = enabled (was: never enqueued day 2)
    profile.data["daily_auto_generate"] = False
    assert delivery_due(profile, now().replace(hour=12, minute=0)) is None
    assert CreatorProfileInput(
        creator_name="A", username="a", country="UK",
        content_areas=["Fitness"], goals=["followers"],
    ).daily_auto_generate is True


async def test_apify_disabled_gate(harness, monkeypatch):
    client, factory, redis = harness
    await register(client)
    monkeypatch.setenv("APIFY_ENABLED", "false")
    monkeypatch.setenv("APIFY_TOKEN", "token-present-but-disabled")
    get_settings.cache_clear()
    from app.services.apify import ApifyService

    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        service = ApifyService(db, user_id, redis)
        assert service.enabled is False
        with pytest.raises(AppError) as exc:
            await service.get_profile("someone")
        assert exc.value.details.get("category") == "apify_disabled"
        assert exc.value.details.get("coverage") == "metadata_only"


async def test_embedding_tenant_isolation(harness):
    client, factory, _ = harness
    await register(client)
    from app.services.embeddings import similar, upsert_embedding

    class FakeLLM:
        async def embed(self, text):
            seed = sum(text.encode()) % 7
            return [1.0 if i % 7 == seed else 0.0 for i in range(1536)]

    async with factory() as db:
        user_id = await db.scalar(select(User.id))
        await upsert_embedding(db, FakeLLM(), scope="user", owner_key=user_id,
                               kind="dna", ref_id="mine", text="fitness creator")
        await upsert_embedding(db, FakeLLM(), scope="user", owner_key="other-user",
                               kind="dna", ref_id="theirs", text="fitness creator")
        hits = await similar(db, FakeLLM(), scope="user", owner_key=user_id,
                             kind="dna", text="fitness creator")
        assert [h["ref_id"] for h in hits] == ["mine"]  # zero cross-tenant leakage
