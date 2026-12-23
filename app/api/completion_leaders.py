"""Slice F APIs: leaders/taxonomy/influencer/tracked/profile completion.

Creator router prefix /leaders-completion; admin_router prefix
/admin/leaders-completion. Coordinator mounts both (e.g. under /api/v1)
and wires crons: monthly run_monthly_rotation (F043) and fingerprint
refresh check (F044). Creator responses never contain curated leader
identity (F086); user-supplied handles (tracked F046 / profile analysis
F144) and marketplace reviewer names (F036) are labelled as such.
"""

import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser
from app.core.errors import AppError
from app.services import completion_leaders as svc

router = APIRouter(prefix="/leaders-completion", tags=["Leaders completion"])
admin_router = APIRouter(
    prefix="/admin/leaders-completion",
    tags=["Administration"],
    dependencies=[Depends(admin_access)],
)
Admin = Annotated[str, Depends(admin_access)]


def _weights(raw: str | None):
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise AppError("NICHE_WEIGHTS_INVALID", "niche_weights must be a JSON object", 422) from exc
    if not isinstance(value, dict):
        raise AppError("NICHE_WEIGHTS_INVALID", "niche_weights must be a JSON object", 422)
    return value


# --- F028 tiers / F083 assign / F084 fingerprint+gap / F085 trends ----------


@router.get("/tiers")
async def tiers(
    db: DB, user: CurrentUser, preferred_tier: str | None = None, niche_weights: str | None = None
):
    weights = _weights(niche_weights)
    if weights is None:
        try:
            from app.services.identity import leader_profile

            profile = await leader_profile(db, user.id)
            weights = profile.get("niche_weights")
            preferred_tier = preferred_tier or profile.get("leader_tier")
        except Exception:
            weights = None
    result = await svc.leader_tier_segmentation(
        db, niche_weights=weights, preferred_tier=preferred_tier
    )
    return await svc.redact_creator_payload(db, user.id, result)


@router.post("/assign")
async def assign(db: DB, user: CurrentUser, limit: int = Query(3, ge=1, le=10)):
    return await svc.assign_from_corpus(db, user.id, limit=limit)


@router.get("/influencers/{influencer_id}/fingerprint")
async def fingerprint(influencer_id: str, db: DB, user: CurrentUser):
    return await svc.influencer_fingerprint(db, user.id, influencer_id)


@router.get("/influencers/{influencer_id}/gap")
async def gap(
    influencer_id: str,
    db: DB,
    user: CurrentUser,
    min_sample: int = Query(5, ge=1, le=50),
    window_days: int = Query(90, ge=1, le=365),
):
    return await svc.qualified_gap_comparison(
        db, user.id, influencer_id, min_sample=min_sample, window_days=window_days
    )


@router.get("/trends/scores")
async def trend_scores(
    db: DB, user: CurrentUser, topic: str | None = None, niche_terms: str | None = None
):
    terms = [t.strip() for t in niche_terms.split(",")] if niche_terms else None
    return await svc.trend_scores(db, user.id, topic=topic, niche_terms=terms)


# --- F044 fingerprint/tone refresh -------------------------------------------


@router.get("/fingerprint-refresh/due")
async def fingerprint_due(
    db: DB,
    user: CurrentUser,
    cadence_days: int = Query(30, ge=1, le=365),
    new_post_threshold: int = Query(10, ge=1, le=1000),
):
    return await svc.fingerprint_refresh_due(
        db, user.id, cadence_days=cadence_days, new_post_threshold=new_post_threshold
    )


@router.post("/fingerprint-refresh/confirm-tone")
async def confirm_tone(db: DB, user: CurrentUser):
    """Creator confirms the recorded tone profile (never auto-confirmed)."""
    state = await svc._fingerprint_state(db, user.id)
    if state is None:
        raise AppError("TONE_PROFILE_MISSING", "No recorded fingerprint refresh to confirm", 409)
    payload = {**(state.payload or {}), "tone_confirmed": True}
    state.payload = payload
    await db.commit()
    return payload


# --- F086 redaction layer ------------------------------------------------------


class PayloadInput(BaseModel):
    payload: Any


@router.post("/redaction/audit")
async def redaction_audit(body: PayloadInput, db: DB, user: CurrentUser):
    return await svc.audit_creator_payload(db, user.id, body.payload)


@router.post("/redaction/redact")
async def redaction_redact(body: PayloadInput, db: DB, user: CurrentUser):
    return {"payload": await svc.redact_creator_payload(db, user.id, body.payload)}


# --- F036 human-review marketplace ---------------------------------------------


@router.get("/reviewers")
async def reviewers(
    db: DB, user: CurrentUser, niche: str | None = None, language: str | None = None
):
    return await svc.list_reviewers(db, niche=niche, language=language)


class ReviewRequestInput(BaseModel):
    topic: str = Field(min_length=1, max_length=500)
    content_ref: str = ""
    niche: str = ""
    language: str = ""
    notes: str = ""


@router.post("/review-requests", status_code=201)
async def create_review(body: ReviewRequestInput, db: DB, user: CurrentUser):
    return await svc.create_review_request(db, user.id, **body.model_dump())


@router.get("/review-requests")
async def my_reviews(db: DB, user: CurrentUser):
    return await svc.list_review_requests(db, user.id)


class RatingInput(BaseModel):
    rating: float = Field(ge=1, le=5)


@router.post("/review-requests/{request_id}/rate")
async def rate(request_id: str, body: RatingInput, db: DB, user: CurrentUser):
    return await svc.rate_review(db, user.id, request_id, rating=body.rating)


@router.post("/review-requests/{request_id}/cancel")
async def cancel(request_id: str, db: DB, user: CurrentUser):
    return await svc.cancel_review_request(db, user.id, request_id)


class ReviewerInput(BaseModel):
    display_name: str = Field(min_length=1, max_length=200)
    expertise: list[str] = Field(min_length=1, max_length=20)
    languages: list[str] = Field(default_factory=list)
    rate_minor: int | None = Field(default=None, ge=0)
    currency: str = "GBP"
    capacity: int = Field(default=3, ge=1, le=100)
    payout_ref_external: str = ""


@admin_router.post("/reviewers", status_code=201)
async def register_reviewer(body: ReviewerInput, db: DB, actor: Admin):
    return await svc.register_reviewer(db, actor=actor, **body.model_dump())


@admin_router.get("/reviewers")
async def admin_reviewers(db: DB, actor: Admin):
    return await svc.list_reviewers(db, include_suspended=True)


@admin_router.put("/reviewers/{reviewer_id}/status")
async def reviewer_status(
    reviewer_id: str, status: Literal["active", "suspended"], db: DB, actor: Admin
):
    return await svc.set_reviewer_status(db, reviewer_id, status)


class AssignInput(BaseModel):
    reviewer_id: str | None = None


@admin_router.post("/review-requests/{request_id}/assign")
async def assign_review(request_id: str, body: AssignInput, db: DB, actor: Admin):
    return await svc.assign_review(db, request_id, reviewer_id=body.reviewer_id, actor=actor)


class CompleteInput(BaseModel):
    feedback: str = Field(min_length=1, max_length=8000)
    score: float | None = None


@admin_router.post("/review-requests/{request_id}/complete")
async def complete_review(request_id: str, body: CompleteInput, db: DB, actor: Admin):
    return await svc.complete_review(
        db, request_id, feedback=body.feedback, score=body.score, actor=actor
    )


class PaymentInput(BaseModel):
    payment_state: Literal["unpaid_external", "invoice_sent_external", "paid_external", "waived"]
    payment_ref_external: str = ""


@admin_router.post("/review-requests/{request_id}/payment-state")
async def payment_state(request_id: str, body: PaymentInput, db: DB, actor: Admin):
    return await svc.set_review_payment_state(
        db,
        request_id,
        payment_state=body.payment_state,
        payment_ref_external=body.payment_ref_external,
        actor=actor,
    )


# --- F046 premium tracked-accounts lane -----------------------------------------


class TrackedInput(BaseModel):
    username: str = Field(min_length=1, max_length=60)
    platform: str = "instagram"


@router.get("/tracked")
async def tracked(db: DB, user: CurrentUser):
    return await svc.list_tracked_accounts(db, user.id)


@router.post("/tracked", status_code=201)
async def add_tracked(body: TrackedInput, db: DB, user: CurrentUser):
    return await svc.add_tracked_account(
        db, user.id, username=body.username, platform=body.platform
    )


@router.delete("/tracked/{tracked_id}")
async def remove_tracked(tracked_id: str, db: DB, user: CurrentUser):
    return await svc.remove_tracked_account(db, user.id, tracked_id)


class SwapInput(BaseModel):
    new_username: str = Field(min_length=1, max_length=60)


@router.post("/tracked/{tracked_id}/swap")
async def swap_tracked(tracked_id: str, body: SwapInput, db: DB, user: CurrentUser):
    return await svc.swap_tracked_account(db, user.id, tracked_id, new_username=body.new_username)


@router.get("/tracked/refresh-due")
async def tracked_due(db: DB, user: CurrentUser):
    return await svc.due_tracked_refreshes(db, user.id)


class TrackedRefreshInput(BaseModel):
    # Creator-recorded refreshes are manual/stored only; official/Apify
    # origins are worker/admin asserted via the admin endpoint below.
    evidence_origin: Literal["manual", "stored_evidence"] = "manual"
    evidence_summary: dict | None = None


@router.post("/tracked/{tracked_id}/refresh")
async def tracked_refresh(tracked_id: str, body: TrackedRefreshInput, db: DB, user: CurrentUser):
    return await svc.record_tracked_refresh(
        db,
        user.id,
        tracked_id,
        evidence_origin=body.evidence_origin,
        evidence_summary=body.evidence_summary,
    )


@admin_router.get("/tracked/refresh-due")
async def admin_tracked_due(db: DB, actor: Admin):
    return await svc.due_tracked_refreshes(db)


class AdminTrackedRefreshInput(BaseModel):
    user_id: str
    evidence_origin: Literal["official", "apify", "stored_evidence", "manual"]
    evidence_summary: dict | None = None


@admin_router.post("/tracked/{tracked_id}/refresh")
async def admin_tracked_refresh(
    tracked_id: str, body: AdminTrackedRefreshInput, db: DB, actor: Admin
):
    return await svc.record_tracked_refresh(
        db,
        body.user_id,
        tracked_id,
        evidence_origin=body.evidence_origin,
        evidence_summary=body.evidence_summary,
    )


# --- F144 user-initiated profile analysis ---------------------------------------


class ProfileAnalysisInput(BaseModel):
    username: str = Field(min_length=1, max_length=60)
    consent: bool
    consent_text_version: str = ""
    purpose: str = ""
    source_path: Literal["stored_evidence", "official", "apify"] = "stored_evidence"


@router.post("/profile-analysis", status_code=201)
async def profile_analysis(body: ProfileAnalysisInput, db: DB, user: CurrentUser):
    return await svc.request_profile_analysis(db, user.id, **body.model_dump())


@router.get("/profile-analysis")
async def profile_analyses(db: DB, user: CurrentUser):
    return await svc.list_profile_analyses(db, user.id)


@router.delete("/profile-analysis/{analysis_id}")
async def withdraw_analysis(analysis_id: str, db: DB, user: CurrentUser):
    return await svc.withdraw_profile_analysis_consent(db, user.id, analysis_id)


# --- F043 rotation / F083 corpus + principles (admin) ----------------------------


@admin_router.get("/rotation/due")
async def rotation_due(db: DB, actor: Admin, cadence_days: int = Query(30, ge=1, le=365)):
    return await svc.rotation_due(db, cadence_days=cadence_days)


@admin_router.post("/rotation/run")
async def rotation_run(
    db: DB, actor: Admin, force: bool = False, cadence_days: int = Query(30, ge=1, le=365)
):
    return await svc.run_monthly_rotation(db, actor=actor, force=force, cadence_days=cadence_days)


class CorpusImportInput(BaseModel):
    entries: list[dict] = Field(max_length=5000)
    target_per_niche: int = Field(default=50, ge=1, le=1000)


@admin_router.post("/corpus/import")
async def corpus_import(body: CorpusImportInput, db: DB, actor: Admin):
    return await svc.import_corpus_seed(
        db, body.entries, actor=actor, target_per_niche=body.target_per_niche
    )


@admin_router.get("/corpus/coverage")
async def corpus_coverage(db: DB, actor: Admin, target_per_niche: int = Query(50, ge=1, le=1000)):
    return await svc.corpus_coverage(db, target_per_niche=target_per_niche)


@admin_router.post("/leaders/{leader_id}/principles")
async def leader_principles(leader_id: str, db: DB, actor: Admin):
    return await svc.extract_leader_principles(db, leader_id)


@admin_router.get("/tiers")
async def admin_tiers(
    db: DB, actor: Admin, preferred_tier: str | None = None, niche_weights: str | None = None
):
    return await svc.leader_tier_segmentation(
        db,
        niche_weights=_weights(niche_weights),
        preferred_tier=preferred_tier,
        include_identity=True,
    )
