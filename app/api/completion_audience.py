"""Audience/Reignite completion routes (Slice D): F034, F072, F073,
F010, F030, F069, F071, F074-F077. Router is not self-registering;
the parent wires it into app/main.py under /api/v1.
"""

from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser
from app.services import completion_audience as svc
from app.services.entitlements import effective_entitlement

router = APIRouter(prefix="/audience-completion", tags=["Audience Completion"])

PREMIUM_FEATURES = {"premium", "audience_recheck", "premium_recheck"}


async def _is_premium(db, user_id) -> bool:
    eff = await effective_entitlement(db, user_id)
    if eff.get("expired"):
        return False
    features = {str(f).lower() for f in eff.get("features", [])}
    plan = str(eff.get("plan") or "").lower()
    return bool(features & PREMIUM_FEATURES) or "premium" in plan or plan.endswith("_pro")


class ConsentInput(BaseModel):
    enabled: bool
    threshold_multiple: float = Field(default=3.0, ge=1.5, le=100)
    min_views: float = Field(default=1000.0, ge=0)
    metric: str = "view_count"


class ProposalDecision(BaseModel):
    approve: bool


class SafeguardEvaluate(BaseModel):
    threshold: float = Field(default=0.20, gt=0, lt=1)
    population_size: int | None = Field(default=None, ge=1)


class AdminReview(BaseModel):
    user_id: str
    decision: Literal["uphold", "dismiss"]
    note: str = ""


class OverrideInput(BaseModel):
    reason: str = Field(min_length=10, max_length=2000)


class GoldItem(BaseModel):
    comment_id: str
    sentiment: Literal["positive", "neutral", "negative", "unclear"] | None = None
    target: str | None = None
    intent: str | None = None


class GoldInput(BaseModel):
    items: list[GoldItem] = Field(min_length=1, max_length=500)


class TransitionInput(BaseModel):
    action: Literal["answer_manual", "verify_answer", "undo", "reopen", "expire"]
    answer_idea_id: str | None = None
    concept: str | None = None
    verification_method: str | None = None
    evidence_comment_ids: list[str] | None = None
    note: str = ""


class ExternalPlanInput(BaseModel):
    origin: Literal["leader", "trend"]
    external_post_id: str = Field(min_length=1, max_length=160)
    source_evidence_id: str | None = None
    comment_limit: int = Field(default=100, ge=1, le=1000)
    estimated_unit_cost_usd: float = Field(default=0.0, ge=0)


class ExternalResultInput(BaseModel):
    origin: Literal["leader", "trend"]
    external_post_id: str
    comments_collected: int = Field(ge=0)
    actual_cost_usd: float = Field(ge=0)


# F034 viral-spike consent / detection / proposals (never auto-send)
@router.put("/reignite/spike-consent")
async def put_consent(body: ConsentInput, user: CurrentUser, db: DB):
    return await svc.set_spike_consent(db, user.id, **body.model_dump())


@router.get("/reignite/spike-consent")
async def get_consent(user: CurrentUser, db: DB):
    return await svc.get_spike_consent(db, user.id)


@router.get("/reignite/spikes")
async def spikes(user: CurrentUser, db: DB):
    return await svc.detect_viral_spikes(db, user.id)


@router.post("/reignite/spike-proposals/run")
async def run_proposals(user: CurrentUser, db: DB):
    return await svc.run_spike_proposal_job(db, user.id)


@router.post("/reignite/spike-proposals/{reel_id}/decision")
async def decide_proposal(reel_id: str, body: ProposalDecision, user: CurrentUser, db: DB):
    return await svc.decide_spike_proposal(db, user.id, reel_id, approve=body.approve)


# F010 calibrated scoring / F030 packaging export
@router.get("/reignite/calibrated-scoring")
async def calibrated_scoring(user: CurrentUser, db: DB):
    return await svc.reignite_calibrated_scoring(db, user.id)


@router.post("/reignite/variations/{idea_id}/export")
async def export_variation(idea_id: str, user: CurrentUser, db: DB):
    return await svc.export_variation_package(db, user.id, idea_id)


# F069 collection scheduling (Apify-gated plan/dispatch descriptors)
@router.post("/comments/collection-plan")
async def collection_plan(
    user: CurrentUser,
    db: DB,
    baseline_size: int = Query(50, ge=1, le=50),
    new_post_days: int = Query(7, ge=1, le=90),
):
    return await svc.plan_comment_collection(
        db, user.id, baseline_size=baseline_size, new_post_days=new_post_days
    )


@router.post("/comments/collection-dispatch")
async def collection_dispatch(user: CurrentUser, db: DB):
    return await svc.dispatch_comment_collection(db, user.id)


# F072 estimate / F076 brand view + deletion + retention
@router.get("/estimate")
async def estimate(
    user: CurrentUser,
    db: DB,
    post_id: str | None = None,
    population_size: int | None = Query(None, ge=1),
):
    return await svc.audience_estimate(db, user.id, post_id, population_size=population_size)


@router.get("/brand-view")
async def brand_view(user: CurrentUser, db: DB, post_id: str | None = None):
    return await svc.brand_audience_view(db, user.id, post_id)


@router.delete("/comments/{comment_id}")
async def delete_comment(comment_id: str, user: CurrentUser, db: DB):
    return await svc.delete_comment_with_audit(db, user.id, comment_id)


@router.get("/retention-audit")
async def retention(user: CurrentUser, db: DB):
    return await svc.retention_audit(db, user.id)


# F073 safeguard workflow
@router.post("/safeguard/{post_id}/evaluate")
async def safeguard_evaluate(post_id: str, body: SafeguardEvaluate, user: CurrentUser, db: DB):
    return await svc.evaluate_negative_safeguard(db, user.id, post_id, **body.model_dump())


@router.post("/safeguard/{post_id}/premium-recheck")
async def safeguard_recheck(post_id: str, user: CurrentUser, db: DB):
    return await svc.premium_recheck(
        db, user.id, post_id, is_premium=await _is_premium(db, user.id)
    )


@router.post("/safeguard/{post_id}/creator-override")
async def safeguard_override(post_id: str, body: OverrideInput, user: CurrentUser, db: DB):
    return await svc.creator_override_safeguard(db, user.id, post_id, reason=body.reason)


@router.post("/admin/safeguard/{post_id}/review", dependencies=[Depends(admin_access)])
async def safeguard_admin_review(
    post_id: str, body: AdminReview, db: DB, actor: str = Depends(admin_access)
):
    return await svc.admin_review_safeguard(
        db, body.user_id, post_id, admin_actor=str(actor), decision=body.decision, note=body.note
    )


# F071 gold-set calibration
@router.post("/classifier/gold-labels")
async def gold_labels(body: GoldInput, user: CurrentUser, db: DB):
    return await svc.add_gold_labels(db, user.id, [item.model_dump() for item in body.items])


@router.get("/classifier/calibration")
async def calibration(user: CurrentUser, db: DB):
    return await svc.evaluate_classifier_calibration(db, user.id)


# F074 top themes / F075 lifecycle
@router.get("/requests/top-themes")
async def top_themes(user: CurrentUser, db: DB):
    return await svc.top_request_themes(db, user.id)


@router.post("/requests/{request_id}/transition")
async def transition(request_id: str, body: TransitionInput, user: CurrentUser, db: DB):
    return await svc.transition_request(db, user.id, request_id, **body.model_dump())


@router.post("/requests/sweep-expired")
async def sweep(user: CurrentUser, db: DB, expiry_days: int = Query(90, ge=1, le=3650)):
    return await svc.sweep_expired_requests(db, user.id, expiry_days=expiry_days)


# F077 external leader/trend evidence + cost ledger
@router.post("/external-evidence/plan")
async def external_plan(body: ExternalPlanInput, user: CurrentUser, db: DB):
    return await svc.plan_external_comment_evidence(db, user.id, **body.model_dump())


@router.post("/external-evidence/result")
async def external_result(body: ExternalResultInput, user: CurrentUser, db: DB):
    return await svc.record_external_evidence_result(db, user.id, **body.model_dump())


@router.get("/external-evidence/cost-ledger")
async def ledger(user: CurrentUser, db: DB):
    return await svc.cost_ledger(db, user.id)
