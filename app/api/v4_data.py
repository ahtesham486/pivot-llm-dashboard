"""Pivot v4 slice E APIs: data / calibration / seed.

Creator router prefix /v4-data; admin_router prefix /admin/v4-data
(admin auth identical to the completion routers). Coordinator registers
both (e.g. under /api/v1) and may schedule
``v4_data.recalibrate_all_trend_indices`` as a job.
"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser
from app.schemas.responses import ErrorResponse
from app.services import v4_data as svc
from app.services.entitlements import effective_entitlement

ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 422, 500, 503)
}
router = APIRouter(prefix="/v4-data", tags=["V4 Data"], responses=ERRORS)
admin_router = APIRouter(
    prefix="/admin/v4-data",
    tags=["Administration"],
    dependencies=[Depends(admin_access)],
    responses=ERRORS,
)
Admin = Annotated[str, Depends(admin_access)]

PREMIUM_FEATURES = {"premium", "audience_recheck", "premium_recheck"}


async def _is_premium(db, user_id) -> bool:
    eff = await effective_entitlement(db, user_id)
    if eff.get("expired"):
        return False
    features = {str(f).lower() for f in eff.get("features", [])}
    plan = str(eff.get("plan") or "").lower()
    return bool(features & PREMIUM_FEATURES) or "premium" in plan or plan.endswith("_pro")


# --- F045 derived segments ---------------------------------------------------


@router.get("/segments")
async def segments(db: DB, user: CurrentUser,
                   min_posts: int = Query(3, ge=1, le=50),
                   min_comments: int = Query(10, ge=1, le=1000)):
    """Recorded platform segments when present, else labelled derived ones."""
    return await svc.derived_segments(db, user.id, min_posts=min_posts,
                                      min_comments=min_comments)


# --- F073 second-model recheck + admin queue ---------------------------------


@router.post("/safeguard/{post_id}/second-model-recheck")
async def second_model_recheck(post_id: str, db: DB, user: CurrentUser):
    return await svc.second_model_recheck(
        db, user.id, post_id, is_premium=await _is_premium(db, user.id))


@admin_router.get("/safeguard/review-queue")
async def review_queue(db: DB, actor: Admin):
    return await svc.admin_review_queue(db)


class ReviewDecisionInput(BaseModel):
    user_id: str
    decision: Literal["uphold", "dismiss"]
    note: str = ""


@admin_router.post("/safeguard/{post_id}/review")
async def review_safeguard(post_id: str, body: ReviewDecisionInput, db: DB, actor: Admin):
    return await svc.resolve_admin_review(
        db, body.user_id, post_id, admin_actor=actor,
        decision=body.decision, note=body.note)


# --- F083 leader seed import + principle extraction --------------------------


@admin_router.get("/leaders/seed-schema")
async def seed_schema(db: DB, actor: Admin):
    """Documented seed format. Seed content is admin-supplied only; no
    example accounts are shipped or loaded by default."""
    return svc.LEADER_SEED_SCHEMA


class LeaderSeedInput(BaseModel):
    entries: list[dict] = Field(max_length=5000)
    target_per_niche: int = Field(default=50, ge=1, le=1000)
    dry_run: bool = False


@admin_router.post("/leaders/seed/import")
async def seed_import(body: LeaderSeedInput, db: DB, actor: Admin):
    return await svc.import_leader_seed(
        db, body.entries, actor=actor, target_per_niche=body.target_per_niche,
        dry_run=body.dry_run)


@admin_router.post("/leaders/seed/validate")
async def seed_validate(body: LeaderSeedInput, db: DB, actor: Admin):
    report = svc.validate_leader_seed(body.entries,
                                      target_per_niche=body.target_per_niche)
    report.pop("valid_entries", None)
    return report


@admin_router.post("/leaders/{leader_id}/principles")
async def leader_principles(leader_id: str, db: DB, actor: Admin):
    """LLM extraction when PRINCIPLE_LLM_ENABLED, else labelled deterministic."""
    return await svc.extract_principles_llm(db, leader_id)


# --- F085 trend calibration ---------------------------------------------------


class TrendLinkInput(BaseModel):
    topic: str = Field(min_length=1, max_length=200)
    publication_id: str
    composite_index: float | None = Field(default=None, ge=0, le=100)


@router.post("/trends/outcome-link", status_code=201)
async def trend_outcome_link(body: TrendLinkInput, db: DB, user: CurrentUser):
    return await svc.record_trend_outcome_link(
        db, user.id, topic=body.topic, publication_id=body.publication_id,
        composite_index=body.composite_index)


@router.get("/trends/calibration")
async def trend_calibration(db: DB, user: CurrentUser,
                            min_n: int = Query(8, ge=1, le=200)):
    return await svc.calibrate_trend_indices(db, user.id, min_n=min_n)


@router.get("/trends/scores")
async def trend_scores(db: DB, user: CurrentUser, topic: str | None = None,
                       niche_terms: str | None = None):
    terms = [t.strip() for t in niche_terms.split(",")] if niche_terms else None
    return await svc.trend_scores_calibrated(db, user.id, topic=topic, niche_terms=terms)


@admin_router.post("/trends/recalibrate")
async def trend_recalibrate(db: DB, actor: Admin, min_n: int = Query(8, ge=1, le=200)):
    """Job-callable recalibration across creators with stored trend scores."""
    return await svc.recalibrate_all_trend_indices(db, min_n=min_n)


# --- F119 cohort priors --------------------------------------------------------


class CohortComputeInput(BaseModel):
    platform: str = "instagram"
    content_format: str = "reel"
    metric: str = "play_count"
    checkpoint: Literal["d7", "d28"] = "d7"
    min_creators: int = Field(default=20, ge=5, le=1000)
    expires_days: int = Field(default=90, ge=1, le=365)


@admin_router.post("/cohort-prior/compute")
async def cohort_compute(body: CohortComputeInput, db: DB, actor: Admin):
    return await svc.compute_cohort_prior(db, actor=actor, **body.model_dump())


class CohortSeedInput(BaseModel):
    platform: str = "instagram"
    content_format: str = "reel"
    metric: str = "play_count"
    median_ratio: float = Field(gt=0)
    breakpoints: dict[str, float]
    creators: int = Field(ge=1)
    provenance: str = Field(min_length=1, max_length=300)
    expires_days: int = Field(default=90, ge=1, le=365)


@admin_router.post("/cohort-prior/seed")
async def cohort_seed(body: CohortSeedInput, db: DB, actor: Admin):
    return await svc.seed_cohort_prior(db, actor=actor, **body.model_dump())


class CandidateInput(BaseModel):
    id: str
    score: float | None = None
    platform: str = "instagram"


class CohortRankInput(BaseModel):
    candidates: list[CandidateInput]
    platform: str = "instagram"
    content_format: str = "reel"
    metric: str = "play_count"
    prior_weight: float = Field(default=0.25, ge=0, le=0.5)


@router.post("/cohort-prior/rank")
async def cohort_rank(body: CohortRankInput, db: DB, user: CurrentUser):
    return await svc.apply_cohort_priors_v4(
        db, user.id, [c.model_dump() for c in body.candidates],
        platform=body.platform, content_format=body.content_format,
        metric=body.metric, prior_weight=body.prior_weight)


# --- F121 blind comparison ------------------------------------------------------


class BlindPairInput(BaseModel):
    pair_id: str = Field(min_length=1, max_length=200)
    engine_ref: str = Field(min_length=1, max_length=500)
    generic_ref: str = Field(min_length=1, max_length=500)
    source: str = Field(min_length=1, max_length=300)
    approved_by: str = Field(min_length=1, max_length=120)
    approved_at: str | None = None


class BlindImportInput(BaseModel):
    pairs: list[BlindPairInput] = Field(min_length=1, max_length=5000)
    corpus_name: str = Field(default="default", max_length=100)


@admin_router.post("/blind-comparison/pairs/import")
async def blind_import(body: BlindImportInput, db: DB, actor: Admin):
    return await svc.import_approved_pairs(
        db, [p.model_dump() for p in body.pairs],
        corpus_name=body.corpus_name, actor=actor)


@admin_router.get("/blind-comparison/corpus")
async def blind_corpus(db: DB, actor: Admin, corpus_name: str = "default"):
    return await svc.build_blind_corpus(db, corpus_name=corpus_name)


@admin_router.post("/blind-comparison/run")
async def blind_run(db: DB, actor: Admin, corpus_name: str = "default"):
    """Execute a run on the real corpus; reports actual N, no claim <200."""
    return await svc.run_blind_comparison(db, corpus_name=corpus_name, actor=actor)
