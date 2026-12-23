"""AREA A core-intelligence API (additive; coordinator registers the router).

Prefix-less paths: main mounts this router under /api/v1. Covers TikTok
connection/ingestion, Evidence Building Loop, the four named features,
combined video/carousel intelligence, comments (400 cap), leader coverage,
enriched trends, and Daily 3 lane/objective integrity. All endpoints are
authenticated and tenant-isolated except the TikTok OAuth callback, which
TikTok redirects to without a bearer token and which is authenticated by
the single-use state nonce issued by the authenticated connect call.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from app.api.deps import DB, CurrentUser
from app.services import backend_gaps_core as svc

router = APIRouter(tags=["Backend Gaps Core"])

Objective = Literal["followers", "engagement", "both"]
Lane = Literal["own", "leader", "trend"]


# --- Schemas -----------------------------------------------------------------

class EvidenceItem(BaseModel):
    source: str | None = None
    summary: str | None = None
    confidence: float | str | None = None
    sample_size: int | None = None


class EvidenceAssessInput(BaseModel):
    lane: Lane
    objective: Objective = "both"
    available_evidence: list[EvidenceItem] = Field(default_factory=list, max_length=100)


class ExperimentInput(BaseModel):
    lane: Lane
    objective: Objective = "both"
    topic: str | None = Field(default=None, max_length=500)
    format: str | None = Field(default=None, max_length=100)
    hook: str | None = Field(default=None, max_length=1000)
    metrics_to_measure: list[str] | None = None
    meaningful_result: str | None = Field(default=None, max_length=1000)
    future_effect: str | None = Field(default=None, max_length=1000)
    confidence_before: float | None = Field(default=None, ge=0, le=1)


class OutcomeInput(BaseModel):
    metrics: dict = Field(default_factory=dict)
    baseline: dict = Field(default_factory=dict)
    creator_dna_note: str | None = Field(default=None, max_length=1000)


class FeatureInput(BaseModel):
    post: dict = Field(default_factory=dict)
    idea: dict = Field(default_factory=dict)
    metrics: dict | None = None
    baseline: dict | None = None
    evidence: list[dict] = Field(default_factory=list, max_length=100)


class VideoCombineInput(BaseModel):
    transcript_segments: list[dict] = Field(default_factory=list, max_length=2000)
    keyframes: list[dict] = Field(default_factory=list, max_length=2000)
    ocr_items: list[dict] = Field(default_factory=list, max_length=2000)
    scenes: list[dict] = Field(default_factory=list, max_length=2000)
    duration_seconds: float | None = Field(default=None, gt=0)


class AcceptanceEvaluateInput(BaseModel):
    results: list[dict] = Field(default_factory=list, max_length=100)


class CarouselInput(BaseModel):
    slides: list[dict] = Field(default_factory=list, max_length=100)


class CommentsSampleInput(BaseModel):
    comments: list[dict] = Field(default_factory=list, max_length=10000)
    limit: int = Field(default=400, ge=0, le=400)


class CommentsAnalyzeInput(BaseModel):
    comments: list[dict] = Field(default_factory=list, max_length=10000)


class Daily3ValidateInput(BaseModel):
    cards: list[dict] = Field(default_factory=list, max_length=20)


class Daily3RankingInput(BaseModel):
    candidates: list[dict] = Field(default_factory=list, max_length=100)
    objective: Objective = "both"


# --- 1. TikTok ----------------------------------------------------------------

@router.get("/tiktok/status")
async def tiktok_status(db: DB, user: CurrentUser):
    return await svc.tiktok_status(db, user.id)


@router.post("/tiktok/connect")
async def tiktok_connect(db: DB, user: CurrentUser):
    return await svc.tiktok_connect(db, user.id)


@router.get("/tiktok/callback")
async def tiktok_callback(db: DB, code: str = Query(min_length=1),
                          state: str = Query(min_length=1)):
    return await svc.tiktok_callback(db, code, state)


@router.post("/tiktok/disconnect")
async def tiktok_disconnect(db: DB, user: CurrentUser):
    return await svc.tiktok_disconnect(db, user.id)


@router.post("/tiktok/sync")
async def tiktok_sync(db: DB, user: CurrentUser):
    return await svc.tiktok_sync(db, user.id)


@router.post("/tiktok/posts/{post_id}/analyze")
async def tiktok_analyze_post(post_id: str, db: DB, user: CurrentUser):
    return await svc.tiktok_analyze_post(db, user.id, post_id)


@router.get("/tiktok/account/analysis")
async def tiktok_account_analysis(db: DB, user: CurrentUser):
    return await svc.tiktok_account_analysis(db, user.id)


@router.get("/tiktok/scope")
async def tiktok_scope(db: DB, user: CurrentUser):
    status = await svc.tiktok_status(db, user.id)
    return status["scope"]


# --- 2. Evidence Building Loop -------------------------------------------------

@router.post("/evidence-loop/assess")
async def evidence_assess(body: EvidenceAssessInput, user: CurrentUser):
    return svc.evidence_assess(
        body.lane, body.objective,
        [item.model_dump() for item in body.available_evidence])


@router.post("/evidence-loop/experiments", status_code=201)
async def create_experiment(body: ExperimentInput, db: DB, user: CurrentUser):
    return await svc.create_experiment(db, user.id, body.model_dump())


@router.get("/evidence-loop/experiments")
async def list_experiments(db: DB, user: CurrentUser):
    return await svc.list_experiments(db, user.id)


@router.post("/evidence-loop/experiments/{experiment_id}/outcome")
async def experiment_outcome(experiment_id: str, body: OutcomeInput,
                             db: DB, user: CurrentUser):
    return await svc.experiment_outcome(db, user.id, experiment_id, body.model_dump())


@router.get("/evidence-loop/confidence")
async def confidence(db: DB, user: CurrentUser):
    return await svc.confidence_history(db, user.id)


# --- 3. Named features ----------------------------------------------------------

@router.post("/features/inside-the-post")
async def inside_the_post(body: FeatureInput, user: CurrentUser):
    return svc.inside_the_post(body.model_dump())


@router.post("/features/why-it-flopped")
async def why_it_flopped(body: FeatureInput, user: CurrentUser):
    return svc.why_it_flopped(body.model_dump())


@router.post("/features/before-you-post")
async def before_you_post(body: FeatureInput, user: CurrentUser):
    return svc.before_you_post(body.model_dump())


@router.post("/features/improve-my-idea")
async def improve_my_idea(body: FeatureInput, user: CurrentUser):
    return svc.improve_my_idea(body.model_dump())


# --- 4. Video intelligence -------------------------------------------------------

@router.post("/video-intelligence/combine")
async def video_combine(body: VideoCombineInput, user: CurrentUser):
    return svc.video_combine(body.model_dump())


@router.get("/video-intelligence/acceptance-corpus")
async def acceptance_corpus(user: CurrentUser):
    return svc.acceptance_corpus()


@router.post("/video-intelligence/acceptance/evaluate")
async def acceptance_evaluate(body: AcceptanceEvaluateInput, user: CurrentUser):
    return svc.acceptance_evaluate(body.results)


@router.post("/video-intelligence/carousel")
async def carousel(body: CarouselInput, user: CurrentUser):
    return svc.carousel_analyze(body.model_dump())


# --- 5. Comments ------------------------------------------------------------------

@router.post("/comments/sample")
async def comments_sample(body: CommentsSampleInput, user: CurrentUser):
    return svc.comments_sample(body.comments, body.limit)


@router.post("/comments/analyze-context")
async def comments_analyze(body: CommentsAnalyzeInput, user: CurrentUser):
    return svc.comments_analyze_context(body.comments)


# --- 6. Leaders / trends ------------------------------------------------------------

@router.get("/leaders/coverage-target")
async def leaders_coverage(db: DB, user: CurrentUser,
                           subcategory: str = Query(min_length=1, max_length=200)):
    return await svc.leaders_coverage(db, subcategory)


@router.get("/trends/enriched")
async def trends_enriched(db: DB, user: CurrentUser,
                          limit: int = Query(default=50, ge=1, le=100)):
    return await svc.trends_enriched(db, user.id, limit)


# --- 7. Daily 3 integrity --------------------------------------------------------------

@router.post("/daily3/validate-lanes")
async def daily3_validate(body: Daily3ValidateInput, user: CurrentUser):
    return svc.daily3_validate_lanes(body.cards)


@router.post("/daily3/objective-ranking")
async def daily3_ranking(body: Daily3RankingInput, user: CurrentUser):
    return svc.daily3_objective_ranking(body.candidates, body.objective)
