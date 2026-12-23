"""Brands/commercial/subscription completion API (Slice G).

Router prefix ``/brands-completion``. Registration in ``app.main`` is the
integrator's step; this module is additive and edits nothing existing.
Brand endpoints keep the existing ``brand_outreach`` feature gate; add-on
and personal subscription endpoints do not, and verification decisions /
cohort intelligence are admin-only.
"""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser
from app.services.completion_brands import BrandsCompletionService
from app.services.entitlements import require_feature

router = APIRouter(prefix="/brands-completion", tags=["Brands Completion"])


async def _service(db, user, gate: bool = True) -> BrandsCompletionService:
    if gate:
        await require_feature(db, user.id, "brand_outreach")
    return BrandsCompletionService(db, user.id)


# -- Inputs -------------------------------------------------------------------


class VerificationRequestInput(BaseModel):
    programme_id: str | None = None
    evidence_urls: list[str] = Field(default_factory=list, max_length=20)
    note: str = Field(default="", max_length=2000)


class VerificationDecisionInput(BaseModel):
    decision: Literal["verified", "rejected", "needs_evidence"]
    note: str = Field(default="", max_length=2000)


class CampaignFitInput(BaseModel):
    programme_id: str | None = None
    brief: dict = Field(default_factory=dict)


class PolicyInput(BaseModel):
    weekly_cap: int | None = None
    cooldown_days: int | None = None
    declined_cooldown_days: int | None = None
    reservation_hours: int | None = None
    max_active_reservations: int | None = None
    followup_after_days: int | None = None
    max_followups: int | None = None


class ReserveInput(BaseModel):
    programme_id: str | None = None


class OutreachSentInput(BaseModel):
    draft_id: str | None = None
    kind: Literal["initial", "follow_up"] = "initial"
    channel: str = Field(default="manual", max_length=40)


class ResponseInput(BaseModel):
    response: Literal["replied", "interested", "no_response", "declined", "opted_out", "bounced"]
    note: str = Field(default="", max_length=2000)


class TemplateEvaluateInput(BaseModel):
    text: str = Field(min_length=1, max_length=10000)
    opportunity_type: str = "sponsored_post"
    brand_name: str = ""
    channel: Literal["dm", "email"] = "dm"
    recorded_facts: dict = Field(default_factory=dict)


class ClaimCheckInput(BaseModel):
    draft_text: str = Field(default="", max_length=20000)
    campaign_id: str | None = None
    brand_id: str | None = None
    recorded_facts: dict = Field(default_factory=dict)


class PitchDraftInput(BaseModel):
    brand_id: str
    opportunity_type: str = "sponsored_post"
    channel: Literal["dm", "email"] = "dm"
    text: str = Field(default="", max_length=10000)
    fields: dict = Field(default_factory=dict)
    programme_id: str | None = None


class PitchReviewInput(BaseModel):
    action: Literal["approve", "reject", "request_changes"]
    note: str = Field(default="", max_length=2000)
    edited_text: str | None = Field(default=None, max_length=10000)


class OfferInput(BaseModel):
    brand_id: str | None = None
    lead_id: str | None = None
    brand_name: str = Field(default="", max_length=300)
    opportunity_type: str = "sponsored_post"
    amount_minor: int | None = Field(default=None, ge=0)
    currency: str = Field(default="GBP", min_length=3, max_length=3)
    status: Literal["offered", "agreed", "declined", "completed"] = "offered"
    deliverables: list[str] = Field(default_factory=list, max_length=50)
    usage_rights: str = Field(default="", max_length=1000)
    exclusivity_days: int | None = Field(default=None, ge=0)
    revisions: int | None = Field(default=None, ge=0)
    payment_terms: str = Field(default="", max_length=1000)


class OfferStructureInput(BaseModel):
    opportunity_type: str = "sponsored_post"
    deliverables: list[str] = Field(default_factory=list, max_length=50)
    usage_rights: str = ""
    exclusivity_days: int | None = None
    revisions: int | None = None
    payment_terms: str = ""
    timeline: str = ""
    price_minor: int | None = Field(default=None, ge=0)
    currency: str | None = None


class OfferSequenceInput(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=3000)
    audience: str = Field(default="", max_length=500)
    price_minor: int | None = Field(default=None, ge=0)
    currency: str = "GBP"
    recorded_facts: dict = Field(default_factory=dict)
    recorded_proof: list[str] = Field(default_factory=list, max_length=20)
    objections: list[str] = Field(default_factory=list, max_length=20)
    launch_date: str | None = None


class SubscriptionEventInput(BaseModel):
    event_type: str
    plan_key: str = ""
    note: str = Field(default="", max_length=1000)


# -- F019/F128/F129 discovery, verification, fit ------------------------------


@router.get("/opportunities")
async def verified_opportunities(
    user: CurrentUser,
    db: DB,
    limit: int = Query(20, ge=1, le=100),
    opportunity_type: str | None = None,
):
    service = await _service(db, user)
    return await service.verified_opportunities(limit, opportunity_type)


@router.get("/brands/{brand_id}/verification")
async def verification_state(
    brand_id: str, user: CurrentUser, db: DB, programme_id: str | None = None
):
    service = await _service(db, user)
    brand = await service._brand(brand_id)
    programme = await service._programme(programme_id, brand_id) if programme_id else None
    return await service.brand_verification_state(brand, programme)


@router.post("/brands/{brand_id}/verification/request", status_code=201)
async def request_verification(
    brand_id: str, body: VerificationRequestInput, user: CurrentUser, db: DB
):
    service = await _service(db, user)
    result = await service.request_verification(
        brand_id, body.programme_id, body.evidence_urls, body.note
    )
    await db.commit()
    return result


@router.post("/verification/{record_id}/decide")
async def decide_verification(
    record_id: str,
    body: VerificationDecisionInput,
    db: DB,
    actor: Annotated[str, Depends(admin_access)],
):
    service = BrandsCompletionService(db, str(actor))
    result = await service.decide_verification(record_id, body.decision, str(actor), body.note)
    await db.commit()
    return result


@router.post("/brands/{brand_id}/revalidate")
async def revalidate_brand(brand_id: str, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.revalidate_brand(brand_id)
    await db.commit()
    return result


@router.post("/brands/{brand_id}/fit/campaign")
async def campaign_fit(brand_id: str, body: CampaignFitInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    return await service.campaign_fit(brand_id, body.programme_id, body.brief)


@router.get("/brands/{brand_id}/fit/cold-pitch")
async def cold_pitch_fit(
    brand_id: str, user: CurrentUser, db: DB, opportunity_type: str = "sponsored_post"
):
    service = await _service(db, user)
    return await service.cold_pitch_fit(brand_id, opportunity_type)


# -- F130/F131 weekly opportunities, caps, reservations, cooldowns ------------


@router.get("/weekly")
async def weekly(user: CurrentUser, db: DB, week_start: date | None = None):
    service = await _service(db, user)
    result = await service.weekly_opportunities(week_start, generate=False)
    await db.commit()  # lazy expiry / stale marking from revalidation
    return result


@router.post("/weekly/generate")
async def weekly_generate(user: CurrentUser, db: DB, week_start: date | None = None):
    service = await _service(db, user)
    result = await service.weekly_opportunities(week_start, generate=True)
    await db.commit()
    return result


@router.get("/policy")
async def get_policy(user: CurrentUser, db: DB):
    return await (await _service(db, user)).get_policy()


@router.put("/policy")
async def set_policy(body: PolicyInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.set_policy(body.model_dump(exclude_none=True))
    await db.commit()
    return result


@router.get("/caps")
async def caps(user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.cap_state()
    await db.commit()
    return result


@router.post("/brands/{brand_id}/reserve", status_code=201)
async def reserve_brand(brand_id: str, body: ReserveInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.reserve_brand(brand_id, body.programme_id)
    await db.commit()
    return result


@router.post("/brands/{brand_id}/reservation/release")
async def release_reservation(brand_id: str, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.release_reservation(brand_id)
    await db.commit()
    return result


@router.post("/brands/{brand_id}/outreach-sent", status_code=201)
async def outreach_sent(brand_id: str, body: OutreachSentInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.record_outreach_sent(brand_id, body.draft_id, body.kind, body.channel)
    await db.commit()
    return result


@router.post("/brands/{brand_id}/response")
async def record_response(brand_id: str, body: ResponseInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.record_response(brand_id, body.response, body.note)
    await db.commit()
    return result


# -- F031/F022/F132 templates, claim checks, pitch approval -------------------


@router.get("/templates/{opportunity_type}")
async def templates(
    opportunity_type: str,
    user: CurrentUser,
    db: DB,
    brand_name: str = "",
    programme_name: str = "",
    content_area: str = "",
    content_concept: str = "",
):
    service = await _service(db, user)
    fields = {
        k: v
        for k, v in {
            "brand_name": brand_name,
            "programme_name": programme_name,
            "content_area": content_area,
            "content_concept": content_concept,
        }.items()
        if v
    }
    return service.outreach_templates(opportunity_type, fields)


@router.post("/templates/evaluate")
async def evaluate_template(body: TemplateEvaluateInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    return service.evaluate_outreach_quality(
        body.text, body.opportunity_type, body.brand_name, body.channel, body.recorded_facts
    )


@router.post("/claim-check")
async def claim_check(body: ClaimCheckInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.campaign_claim_check(
        body.campaign_id, body.draft_text, body.brand_id, body.recorded_facts
    )
    await db.commit()
    return result


@router.post("/pitch-drafts", status_code=201)
async def create_pitch_draft(body: PitchDraftInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.create_pitch_draft(
        body.brand_id,
        body.opportunity_type,
        body.channel,
        body.text,
        body.fields,
        body.programme_id,
    )
    await db.commit()
    return result


@router.get("/pitch-drafts")
async def pitch_drafts(user: CurrentUser, db: DB, status: str | None = None):
    service = await _service(db, user)
    return await service.outreach_review_queue(status)


@router.post("/pitch-drafts/{draft_id}/review")
async def review_pitch_draft(draft_id: str, body: PitchReviewInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.review_pitch_draft(draft_id, body.action, body.note, body.edited_text)
    await db.commit()
    return result


# -- F133/F134 offer sequences, structure, pricing, revenue -------------------


@router.post("/offer-sequence", status_code=201)
async def offer_sequence(body: OfferSequenceInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.build_offer_sequence(body.model_dump())
    await db.commit()
    return result


@router.post("/offers", status_code=201)
async def record_offer(body: OfferInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    result = await service.record_offer(body.model_dump())
    await db.commit()
    return result


@router.get("/pricing-guidance")
async def pricing_guidance(
    user: CurrentUser, db: DB, currency: str | None = None, opportunity_type: str | None = None
):
    service = await _service(db, user)
    return await service.pricing_guidance(currency, opportunity_type)


@router.post("/offer-structure")
async def offer_structure(body: OfferStructureInput, user: CurrentUser, db: DB):
    service = await _service(db, user)
    return await service.offer_structure(body.model_dump())


@router.get("/revenue-attribution")
async def revenue_attribution(user: CurrentUser, db: DB):
    service = await _service(db, user)
    return await service.revenue_attribution()


# -- F047 add-on SKUs + checkout ----------------------------------------------


@router.get("/addons")
async def addons(user: CurrentUser, db: DB):
    service = await _service(db, user, gate=False)
    return await service.addon_catalogue()


@router.get("/addons/mine")
async def my_addons(user: CurrentUser, db: DB):
    service = await _service(db, user, gate=False)
    return await service.effective_addons()


@router.post("/addons/{sku}/checkout")
async def addon_checkout(sku: str, user: CurrentUser, db: DB):
    service = await _service(db, user, gate=False)
    result = await service.addon_checkout(sku, customer_email=user.email)
    await db.commit()
    return result


# -- F141 subscription intelligence -------------------------------------------


@router.post("/subscription/events", status_code=201)
async def subscription_event(body: SubscriptionEventInput, user: CurrentUser, db: DB):
    service = await _service(db, user, gate=False)
    result = await service.record_subscription_event(body.event_type, body.plan_key, body.note)
    await db.commit()
    return result


@router.get("/subscription/intelligence")
async def subscription_intelligence(user: CurrentUser, db: DB):
    service = await _service(db, user, gate=False)
    return await service.my_subscription_intelligence()


@router.get("/subscription/cohort-intelligence")
async def cohort_intelligence(
    db: DB, actor: Annotated[str, Depends(admin_access)], window_days: int = Query(90, ge=1, le=730)
):
    service = BrandsCompletionService(db, str(actor))
    return await service.cohort_subscription_intelligence(window_days)
