"""Slice G: brands/commercial/subscription completion (service-level).

Covers F019, F022, F031, F047, F128-F134, F141 against the conftest
harness. Opportunities/pricing/intelligence must come from recorded rows
only; shortage and unavailable states are asserted, never filled in.
"""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.engine import BrandLead, Campaign, CreatorProfile, Invoice, PaymentEvent
from app.models.entities import User
from app.models.platform import (
    BrandFit,
    BrandProgramme,
    BrandRegistry,
    SubscriptionPlan,
    UsageCounter,
    UserSubscription,
)
from app.services import completion_brands as svc_module
from app.services.completion_brands import BrandsCompletionService
from tests.conftest import register

T0 = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)  # a Monday


class Clock:
    def __init__(self, start=T0):
        self.value = start

    def __call__(self):
        return self.value

    def advance(self, **kwargs):
        self.value += timedelta(**kwargs)


async def make_user(factory, client, username="creator"):
    await register(client, username)
    async with factory() as db:
        user_id = await db.scalar(select(User.id).where(User.username == username))
        db.add(
            CreatorProfile(
                user_id=user_id, data={"content_areas": ["fitness"], "creator_name": "Test"}
            )
        )
        await db.commit()
    return user_id


async def seed_brand(
    factory,
    user_id,
    name,
    *,
    status="verified",
    programme=True,
    programme_status="open",
    kind="affiliate",
    website=None,
    source_url=None,
    data=None,
    fit_score=80.0,
):
    slug = name.casefold().replace(" ", "-")
    domain = f"{slug}.example.com"
    async with factory() as db:
        brand = BrandRegistry(
            name=name,
            domain=domain,
            website=website if website is not None else f"https://{domain}",
            industry="fitness",
            country="GB",
            status=status,
            source="manual",
            data=data
            if data is not None
            else {
                "niches": ["fitness"],
                "permitted_use": {"cold_outreach": True},
                "contact": "creators@example.com",
            },
        )
        db.add(brand)
        await db.flush()
        programme_id = None
        if programme:
            row = BrandProgramme(
                brand_id=brand.id,
                name=f"{name} Creators",
                kind=kind,
                status=programme_status,
                source_url=source_url if source_url is not None else f"https://{domain}/creators",
                data={},
            )
            db.add(row)
            await db.flush()
            programme_id = row.id
        if fit_score is not None:
            db.add(
                BrandFit(
                    user_id=user_id,
                    brand_id=brand.id,
                    score=fit_score,
                    reasons=["seeded fit"],
                    data={},
                )
            )
        await db.commit()
        return brand.id, programme_id


# -- F130 weekly opportunities: shortage honesty, fill, idempotence, stale ----


async def test_weekly_shortage_then_complete_then_stale(harness):
    client, factory, _ = harness
    user_id = await make_user(factory, client)
    await seed_brand(factory, user_id, "Alpha")
    await seed_brand(factory, user_id, "Beta")
    await seed_brand(factory, user_id, "Unverified", status="discovered")
    await seed_brand(factory, user_id, "NoProg", programme=False)
    clock = Clock()
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        result = await service.weekly_opportunities(date(2026, 12, 14))
        await db.commit()
        assert result["state"] == "shortage"
        assert result["found"] == 2 and result["target"] == 3
        assert result["shortage"]["missing"] == 1
        assert result["shortage"]["excluded_reasons"]["unverified_or_evidence_missing"] == 1
        assert result["shortage"]["excluded_reasons"]["no_open_programme"] == 1
        names = {o["brand_name"] for o in result["opportunities"]}
        assert names == {"Alpha", "Beta"}  # never invented / unverified filler
        assert all(o["evidence"] for o in result["opportunities"])

    gamma_id, gamma_prog = await seed_brand(factory, user_id, "Gamma")
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        result = await service.weekly_opportunities(date(2026, 12, 16))  # same ISO week
        await db.commit()
        assert result["state"] == "complete" and result["found"] == 3
        assert result["week_start"] == "2026-12-14"
        again = await service.weekly_opportunities(date(2026, 12, 14))
        await db.commit()
        assert again["found"] == 3
        assert {o["record_id"] for o in again["opportunities"]} == {
            o["record_id"] for o in result["opportunities"]
        }  # cadence: no re-roll

    async with factory() as db:
        programme = await db.get(BrandProgramme, gamma_prog)
        programme.status = "closed"
        await db.commit()
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        result = await service.weekly_opportunities(date(2026, 12, 14))
        await db.commit()
        assert result["found"] == 2 and result["state"] == "shortage"
        assert len(result["stale"]) == 1  # revalidation caught the closed programme


# -- F128 verification workflow + permitted use, F019 discovery ---------------


async def test_verification_workflow_and_permitted_use(harness):
    client, factory, _ = harness
    user_id = await make_user(factory, client)
    brand_id, programme_id = await seed_brand(factory, user_id, "Delta", status="discovered")
    clock = Clock()
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        discovery = await service.verified_opportunities()
        assert discovery["found"] == 0  # discovered != verified
        request = await service.request_verification(brand_id, programme_id)
        await db.commit()
        assert request["status"] == "pending"
        assert request["verification"]["state"] == "discovered_unverified"
        admin = BrandsCompletionService(db, "admin", clock=clock)
        decided = await admin.decide_verification(request["id"], "verified", "admin")
        await db.commit()
        assert decided["status"] == "verified"
        discovery = await service.verified_opportunities()
        assert discovery["found"] == 1
        assert discovery["opportunities"][0]["brand_name"] == "Delta"

    # Evidence-missing brand cannot be approved even by a reviewer.
    bad_id, bad_prog = await seed_brand(
        factory,
        user_id,
        "Mismatch",
        status="discovered",
        website="https://unrelated.example.org",
        source_url="https://unrelated.example.org/creators",
    )
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        request = await service.request_verification(bad_id, bad_prog)
        await db.commit()
        admin = BrandsCompletionService(db, "admin", clock=clock)
        with pytest.raises(AppError) as exc:
            await admin.decide_verification(request["id"], "verified", "admin")
        assert exc.value.code == "VERIFICATION_EVIDENCE_MISSING"
        state = await service.revalidate_brand(bad_id)
        assert state["eligible_now"] is False
        assert state["verification"]["state"] == "needs_evidence"

    # Permitted-use: explicit block and invite-only without invitation.
    blocked_id, _ = await seed_brand(
        factory, user_id, "Blocked", data={"blocked_uses": ["cold_outreach"]}
    )
    invite_id, invite_prog = await seed_brand(
        factory, user_id, "InviteOnly", programme_status="invite_only"
    )
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        brand = await db.get(BrandRegistry, blocked_id)
        assert service.permitted_use(brand, None, "cold_outreach")["state"] == "blocked"
        assert service.permitted_use(brand, None, "programme_application")["state"] == "unknown"
        invite_brand = await db.get(BrandRegistry, invite_id)
        invite_programme = await db.get(BrandProgramme, invite_prog)
        assert (
            service.permitted_use(invite_brand, invite_programme, "programme_application")["state"]
            == "blocked"
        )


# -- F131 caps / reservations / cooldowns / response controls -----------------


async def test_caps_reservations_cooldowns_and_response_controls(harness):
    client, factory, _ = harness
    user_id = await make_user(factory, client)
    ids = {}
    for name in ("Alpha", "Beta", "Gamma", "Delta"):
        ids[name], _ = await seed_brand(factory, user_id, name)
    clock = Clock()
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        policy = await service.get_policy()
        assert policy["cooldown_days"] == 14  # default
        await service.set_policy({"weekly_cap": 2})
        await db.commit()

        await service.reserve_brand(ids["Alpha"])
        await service.reserve_brand(ids["Beta"])
        with pytest.raises(AppError) as exc:
            await service.reserve_brand(ids["Gamma"])
        assert exc.value.code == "BRAND_WEEKLY_CAP"
        await service.release_reservation(ids["Beta"])
        await service.reserve_brand(ids["Gamma"])
        await db.commit()

        sent = await service.record_outreach_sent(ids["Alpha"])
        await db.commit()
        assert sent["cooldown_days"] == 14
        assert sent["cooldown_until"] == (T0 + timedelta(days=14)).isoformat()
        with pytest.raises(AppError) as exc:  # initial re-approach in cooldown
            await service.record_outreach_sent(ids["Alpha"])
        assert exc.value.code == "BRAND_COOLDOWN_ACTIVE"
        with pytest.raises(AppError) as exc:  # unreserved send over weekly cap
            await service.record_outreach_sent(ids["Delta"])
        assert exc.value.code == "BRAND_WEEKLY_CAP"
        with pytest.raises(AppError) as exc:  # follow-up too early
            await service.record_outreach_sent(ids["Alpha"], kind="follow_up")
        assert exc.value.code == "FOLLOWUP_TOO_EARLY"

        # Opt-out: permanent block + reservation released.
        response = await service.record_response(ids["Gamma"], "opted_out")
        await db.commit()
        assert response["followup_permitted"] is False
        cap = await service.cap_state()
        assert cap["active_reservations"] == 0
        with pytest.raises(AppError) as exc:
            await service.record_outreach_sent(ids["Gamma"])
        assert exc.value.code == "BRAND_BLOCKED"

        # Declined: long (90d) cooldown.
        declined = await service.record_response(ids["Beta"], "declined")
        await db.commit()
        assert declined["cooldown"]["payload"]["until"] == (T0 + timedelta(days=90)).isoformat()

        # Follow-ups: allowed after 7d, capped at 2.
        clock.advance(days=8)
        await service.record_outreach_sent(ids["Alpha"], kind="follow_up")
        await db.commit()
        clock.advance(days=8)
        await service.record_outreach_sent(ids["Alpha"], kind="follow_up")
        await db.commit()
        clock.advance(days=8)
        with pytest.raises(AppError) as exc:
            await service.record_outreach_sent(ids["Alpha"], kind="follow_up")
        assert exc.value.code == "FOLLOWUP_CAP_REACHED"

        # Replied clears follow-up permission via response control.
        await service.record_response(ids["Delta"], "replied")
        await db.commit()


# -- F022/F133 claim checks, F031 templates/quality, F132 approval ------------


async def test_claim_checks_templates_quality_and_pitch_approval(harness):
    client, factory, _ = harness
    user_id = await make_user(factory, client)
    brand_id, programme_id = await seed_brand(factory, user_id, "Acme")
    clock = Clock()
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        clean = service.check_claims(
            "I reach 12,000 followers. This is a sponsored post. #ad",
            {"followers": 12000},
            "sponsored_post",
        )
        assert clean["passed"] is True
        dirty = service.check_claims(
            "Guaranteed 500% more sales from the best, clinically proven product!",
            {},
            "sponsored_post",
        )
        assert dirty["passed"] is False
        kinds = {f["type"] for f in dirty["flags"]}
        assert {
            "percentage_claim",
            "guarantee_claim",
            "superlative_claim",
            "efficacy_claim",
            "disclosure_missing",
        } <= kinds

        templates = service.outreach_templates(
            "affiliate",
            {
                "brand_name": "Acme",
                "programme_name": "Acme Creators",
                "content_area": "fitness",
                "content_concept": "a routine video",
            },
        )
        assert "Acme" in templates["dm_template"]
        assert templates["unresolved_fields"] == []
        for opportunity_type in (
            "paid",
            "gifted",
            "ambassador",
            "ugc",
            "event",
            "live",
            "long_term_partnership",
        ):
            assert service.outreach_templates(opportunity_type)["dm_template"]

        good = service.evaluate_outreach_quality(
            "Hi Acme — I create fitness content and have a concept for a sponsored "
            "post video, disclosed as #ad. Open to a short call?",
            "sponsored_post",
            "Acme",
        )
        assert good["passes"] is True and good["score"] >= 60
        bad = service.evaluate_outreach_quality(
            "Dear sir/madam {brand_name} guaranteed viral", "sponsored_post", "Acme"
        )
        assert bad["passes"] is False

        # Draft approval is gated on claim checks; editing can fix it.
        draft = await service.create_pitch_draft(
            brand_id, "sponsored_post", text="Hi Acme, best product, guaranteed 500% more sales!"
        )
        await db.commit()
        with pytest.raises(AppError) as exc:
            await service.review_pitch_draft(draft["id"], "approve")
        assert exc.value.code == "CLAIM_CHECK_FAILED"
        with pytest.raises(AppError) as exc:  # sent requires approval
            await service.record_outreach_sent(brand_id, draft_id=draft["id"])
        assert exc.value.code == "DRAFT_NOT_APPROVED"
        reviewed = await service.review_pitch_draft(
            draft["id"],
            "approve",
            edited_text="Hi Acme — concept for a sponsored post video, disclosed "
            "as #ad. Open to a call?",
        )
        await db.commit()
        assert reviewed["status"] == "approved"
        sent = await service.record_outreach_sent(brand_id, draft_id=draft["id"])
        await db.commit()
        assert sent["outreach"]["payload"]["automatically_sent"] is False
        queue = await service.outreach_review_queue()
        assert queue["counts_by_status"]["sent_recorded"] == 1

    # Campaign brief claim check (F022).
    async with factory() as db:
        lead = BrandLead(
            user_id=user_id,
            brand_key="acme",
            stage="agreed",
            data={
                "brand_name": "Acme",
                "opportunity_type": "paid",
                "currency": "GBP",
                "agreed_minor": 40000,
                "brand_id": brand_id,
            },
        )
        db.add(lead)
        await db.flush()
        campaign = Campaign(
            user_id=user_id,
            lead_id=lead.id,
            status="planned",
            data={
                "title": "Launch",
                "deliverables": ["1 reel"],
                "brief": "Say it is the number one product.",
                "opportunity_type": "paid",
                "brand_id": brand_id,
            },
        )
        db.add(campaign)
        await db.commit()
        campaign_id = campaign.id
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        result = await service.campaign_claim_check(campaign_id=campaign_id)
        await db.commit()
        assert result["passed"] is False
        assert any(f["type"] == "superlative_claim" for f in result["flags"])


# -- F129 campaign / cold-pitch fit -------------------------------------------


async def test_campaign_and_cold_pitch_fit(harness):
    client, factory, _ = harness
    user_id = await make_user(factory, client)
    brand_id, programme_id = await seed_brand(factory, user_id, "Acme")
    no_contact_id, _ = await seed_brand(factory, user_id, "Silent", data={"niches": []})
    clock = Clock()
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        fit = await service.campaign_fit(
            brand_id,
            programme_id,
            {"deliverables": ["fitness video"], "deadline": "2026-12-31", "budget_minor": 50000},
        )
        assert fit["score"] > 0 and fit["blockers"] == []
        assert fit["calibrated"] is False
        past = await service.campaign_fit(
            brand_id, programme_id, {"deliverables": ["fitness video"], "deadline": "2026-12-01"}
        )
        assert past["score"] == 0.0 and past["blockers"]

        cold = await service.cold_pitch_fit(brand_id, "sponsored_post")
        assert cold["blockers"] == [] and cold["score"] > 0
        blocked = await service.cold_pitch_fit(no_contact_id, "sponsored_post")
        assert blocked["score"] == 0.0
        assert any("contact" in b for b in blocked["blockers"])
        assert any("permitted-use" in b for b in blocked["blockers"])


# -- F133 offer sequence, F134 pricing / structure / revenue ------------------


async def test_offer_sequence_pricing_structure_and_revenue(harness):
    client, factory, _ = harness
    user_id = await make_user(factory, client)
    brand_id, _ = await seed_brand(factory, user_id, "Acme")
    clock = Clock()
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        guidance = await service.pricing_guidance("GBP")
        assert guidance["available"] is False and guidance["guidance"] is None

        sequence = await service.build_offer_sequence(
            {
                "name": "Fitness Plan",
                "description": "A recorded offer.",
                "audience": "beginners",
                "price_minor": 4900,
                "currency": "GBP",
            }
        )
        await db.commit()
        proof_step = next(s for s in sequence["steps"] if s["kind"] == "proof")
        assert proof_step["status"] == "unavailable_no_recorded_proof"

        for amount in (10000, 20000, 30000, 40000):
            await service.record_offer(
                {
                    "brand_id": brand_id,
                    "brand_name": "Acme",
                    "opportunity_type": "paid",
                    "amount_minor": amount,
                    "currency": "GBP",
                    "status": "agreed",
                }
            )
        await service.record_offer(
            {  # offered (not agreed) must not skew guidance
                "brand_id": brand_id,
                "opportunity_type": "paid",
                "amount_minor": 999999,
                "currency": "GBP",
                "status": "offered",
            }
        )
        await db.commit()
        guidance = await service.pricing_guidance("GBP", "sponsored_post")
        block = guidance["guidance_by_currency"]["GBP"]
        assert guidance["n"] == 4 and block["median_minor"] == 25000
        assert block["suggested_floor_minor"] == 17500
        assert block["suggested_stretch_minor"] == 32500
        assert block["small_n"] is True and "recorded deal" in block["label"]

        structure = await service.offer_structure(
            {"opportunity_type": "paid", "deliverables": ["1 reel"], "currency": "GBP"}
        )
        assert structure["price"]["source"] == "recorded_deal_guidance"
        assert "usage_rights" in structure["missing_terms"]
        complete = await service.offer_structure(
            {
                "opportunity_type": "paid",
                "deliverables": ["1 reel"],
                "usage_rights": "30 days organic",
                "exclusivity_days": 0,
                "revisions": 1,
                "payment_terms": "14 days",
                "price_minor": 25000,
                "currency": "GBP",
            }
        )
        assert complete["complete"] is True
        assert complete["price"]["source"] == "creator_supplied"

    async with factory() as db:
        lead = BrandLead(
            user_id=user_id,
            brand_key="acme",
            stage="agreed",
            data={
                "brand_name": "Acme",
                "opportunity_type": "paid",
                "currency": "GBP",
                "brand_id": brand_id,
            },
        )
        db.add(lead)
        await db.flush()
        invoice = Invoice(
            user_id=user_id,
            lead_id=lead.id,
            number=1,
            currency="GBP",
            status="sent",
            total_minor=50000,
            due_date=date(2027, 1, 1),
            data={},
        )
        db.add(invoice)
        await db.flush()
        db.add(
            PaymentEvent(
                user_id=user_id,
                invoice_id=invoice.id,
                event_key="pay-1",
                kind="payment",
                amount_minor=30000,
                data={},
            )
        )
        await db.commit()
    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        revenue = await service.revenue_attribution()
        entry = next(e for e in revenue["by_brand"] if e["brand"] == brand_id)
        assert entry["invoiced_minor"] == 50000
        assert entry["received_minor"] == 30000
        assert entry["agreed_minor"] == 100000  # four agreed offers
        by_type = next(
            e for e in revenue["by_opportunity_type"] if e["opportunity_type"] == "sponsored_post"
        )
        assert by_type["received_minor"] == 30000


# -- F047 add-on SKUs + Stripe checkout (env-gated, mocked) -------------------


async def test_addon_catalogue_checkout_gates_and_grant(harness, monkeypatch):
    client, factory, _ = harness
    user_id = await make_user(factory, client)
    clock = Clock()
    monkeypatch.setenv("STRIPE_SECRET_KEY", "")
    monkeypatch.delenv("STRIPE_ADDON_BRAND_OUTREACH_ADDON_PRICE_ID", raising=False)
    get_settings.cache_clear()
    try:
        async with factory() as db:
            service = BrandsCompletionService(db, user_id, clock=clock)
            catalogue = await service.addon_catalogue()
            sku = next(a for a in catalogue["addons"] if a["sku"] == "brand_outreach_addon")
            assert sku["purchasable"] is False
            assert sku["price_minor"] is None  # no invented price
            with pytest.raises(AppError) as exc:
                await service.addon_checkout("brand_outreach_addon")
            assert exc.value.status == 503
            assert exc.value.code == "STRIPE_NOT_CONFIGURED"

        monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_dummy")
        get_settings.cache_clear()
        async with factory() as db:
            service = BrandsCompletionService(db, user_id, clock=clock)
            with pytest.raises(AppError) as exc:  # configured Stripe, no price ID
                await service.addon_checkout("brand_outreach_addon")
            assert exc.value.status == 503
            assert exc.value.code == "STRIPE_ADDON_PRICE_NOT_SET"

        monkeypatch.setenv("STRIPE_ADDON_BRAND_OUTREACH_ADDON_PRICE_ID", "price_test_1")
        calls = {}

        async def fake_stripe_post(path, form):
            calls["path"], calls["form"] = path, form
            return {"id": "cs_test_1", "url": "https://checkout.example/cs_test_1"}

        monkeypatch.setattr(svc_module, "stripe_post", fake_stripe_post)
        async with factory() as db:
            service = BrandsCompletionService(db, user_id, clock=clock)
            result = await service.addon_checkout("brand_outreach_addon")
            await db.commit()
            assert result["checkout_url"].endswith("cs_test_1")
            assert result["entitlement_granted"] is False
            assert calls["path"] == "checkout/sessions"
            assert calls["form"]["line_items[0][price]"] == "price_test_1"
            assert calls["form"]["metadata[addon_sku]"] == "brand_outreach_addon"

            obj = {
                "id": "cs_test_1",
                "metadata": {
                    "kind": "addon",
                    "user_id": user_id,
                    "addon_sku": "brand_outreach_addon",
                },
            }
            granted = await service.apply_addon_checkout_completed(obj)
            await db.commit()
            assert granted["duplicate"] is False
            again = await service.apply_addon_checkout_completed(obj)
            assert again["duplicate"] is True
            effective = await service.effective_addons()
            assert "brand_outreach" in effective["features"]
            assert effective["quota_boosts"]["brand_pitches_per_month"] == 60
    finally:
        get_settings.cache_clear()


# -- F141 subscription intelligence -------------------------------------------


async def test_subscription_intelligence_personal_and_cohort(harness):
    client, factory, _ = harness
    user_id = await make_user(factory, client)
    clock = Clock()
    async with factory() as db:
        creator_plan = SubscriptionPlan(
            key="creator",
            name="Creator",
            monthly_price_minor=2900,
            currency="GBP",
            features=["creator"],
            quotas={"brand_pitches_per_month": 10},
            status="active",
            data={},
        )
        pro_plan = SubscriptionPlan(
            key="pro",
            name="Pro",
            monthly_price_minor=5900,
            currency="GBP",
            features=["creator", "brand_outreach"],
            quotas={"brand_pitches_per_month": 60},
            status="active",
            data={},
        )
        db.add_all([creator_plan, pro_plan])
        await db.flush()
        db.add(
            UserSubscription(
                user_id=user_id,
                plan_id=creator_plan.id,
                plan_key="creator",
                status="active",
                cancel_at_period_end=True,
                created_at=datetime(2026, 11, 1, tzinfo=UTC),
                data={},
            )
        )
        db.add(
            UsageCounter(
                user_id=user_id, metric="brand_pitches_per_month", period_key="2026-12", count=9
            )
        )
        # Two more subscribers in the same cohort month (small-n cohort).
        for name in ("sub2", "sub3"):
            other = User(username=name)
            db.add(other)
            await db.flush()
            db.add(
                UserSubscription(
                    user_id=other.id,
                    plan_id=creator_plan.id,
                    plan_key="creator",
                    status="canceled",
                    created_at=datetime(2026, 11, 5, tzinfo=UTC),
                    data={},
                )
            )
        await db.commit()

    async with factory() as db:
        service = BrandsCompletionService(db, user_id, clock=clock)
        mine = await service.my_subscription_intelligence()
        signals = {s["signal"] for s in mine["signals"]}
        assert {"cancel_at_period_end", "high_quota_usage"} <= signals
        assert mine["usage_ratios"]["brand_pitches_per_month"]["ratio"] == 0.9
        assert mine["upsell"]["plan_key"] == "pro"
        assert mine["upsell"]["added_features"] == ["brand_outreach"]

        cohort = await service.cohort_subscription_intelligence()
        assert cohort["total_subscriptions"] == 3 and cohort["small_n"] is True
        november = next(c for c in cohort["retention"]["cohorts"] if c["cohort_month"] == "2026-11")
        assert november["n"] == 3
        assert november["retention_rate_current_state"] is None  # suppressed, honest
        assert cohort["reactivation"]["reactivation_rate"] is None
        assert cohort["upsell"]["high_usage_non_top_plan_users"] == 1

        for _ in range(5):
            await service.record_subscription_event("canceled", "creator")
        for _ in range(2):
            await service.record_subscription_event("reactivated", "creator")
        await db.commit()
        cohort = await service.cohort_subscription_intelligence()
        assert cohort["reactivation"]["reactivation_rate"] == 0.4
        assert cohort["recorded_events_total"]["canceled"] == 5


# -- API router smoke (mounted standalone; main registration is integrator's) -


async def test_api_router_smoke(harness, monkeypatch):
    client, factory, _ = harness
    user_id = await make_user(factory, client)
    await seed_brand(factory, user_id, "Acme")

    from app.api import completion_brands as api
    from app.api.admin import admin_access
    from app.api.deps import get_current_user, get_db

    async def no_gate(db, uid, feature):
        return {"feature": feature}

    monkeypatch.setattr(api, "require_feature", no_gate)
    app = FastAPI()
    app.include_router(api.router)
    assert api.router.prefix == "/brands-completion"
    assert all(route.path.startswith("/brands-completion") for route in api.router.routes)

    async def db_override():
        async with factory() as session:
            yield session

    async def user_override():
        return SimpleNamespace(id=user_id, email=None)

    async def admin_override():
        return "admin"

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = user_override
    app.dependency_overrides[admin_access] = admin_override
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        r = await http.get("/brands-completion/opportunities")
        assert r.status_code == 200 and r.json()["found"] == 1
        r = await http.post("/brands-completion/weekly/generate")
        assert r.status_code == 200 and r.json()["state"] == "shortage"
        r = await http.get("/brands-completion/addons")
        assert r.status_code == 200 and r.json()["addons"]
        r = await http.get("/brands-completion/subscription/cohort-intelligence")
        assert r.status_code == 200 and "limitations" in r.json()
        r = await http.get("/brands-completion/pricing-guidance", params={"currency": "GBP"})
        assert r.status_code == 200 and r.json()["available"] is False
