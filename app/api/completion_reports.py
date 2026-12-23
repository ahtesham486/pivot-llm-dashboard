"""Slice C router: prediction / reports / experiments / learning completion.

Wired by the coordinator (not imported in main yet).  Prefix
``/reports-completion``; every handler is tenant-scoped via CurrentUser.
Writes commit here; the service only flushes.
"""

from datetime import date
from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.api.deps import DB, CurrentUser
from app.schemas.responses import ErrorResponse
from app.services.completion_reports import CompletionReportsService

ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse} for code in (401, 403, 404, 409, 422, 500, 503)
}
router = APIRouter(prefix="/reports-completion", tags=["Reports Completion"], responses=ERRORS)


def svc(db, user):
    return CompletionReportsService(db, user.id)


class SegmentIn(BaseModel):
    start_seconds: float = Field(ge=0)
    end_seconds: float = Field(gt=0)
    retention_rate: float | None = Field(default=None, ge=0, le=1)
    conversions: float | None = Field(default=None, ge=0)
    label: str | None = None


class RetentionIn(BaseModel):
    publication_id: str
    segments: list[SegmentIn] = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=100)


class ShadowIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    control_weights: dict[str, float]
    variant_weights: dict[str, float]


class ShadowScoreIn(BaseModel):
    subject_id: str
    features: dict[str, float]
    publication_id: str | None = None


class ConsentIn(BaseModel):
    platform: str = "instagram"
    granted: bool


class CandidateIn(BaseModel):
    id: str
    score: float | None = None
    platform: str = "instagram"
    lane: str | None = None
    untested: bool = False
    negative_evidence_checked: bool = False
    known_negative: bool = False
    source_id: str | None = None
    publication_id: str | None = None


class PriorRankIn(BaseModel):
    candidates: list[CandidateIn]
    platform: str = "instagram"
    content_format: str = "reel"
    metric: str = "play_count"
    prior_weight: float = 0.25


class ExplorationIn(BaseModel):
    day: date
    candidates: list[CandidateIn]
    epsilon: float = Field(default=0.2, ge=0, le=1)


class BlindPairIn(BaseModel):
    pair_id: str
    engine_ref: str | None = None
    generic_ref: str | None = None


class BlindTestIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    pairs: list[BlindPairIn] = Field(min_length=1, max_length=1000)


class BlindVoteIn(BaseModel):
    pair_id: str
    choice: Literal["A", "B", "tie"]
    voter_key: str = Field(min_length=1, max_length=100)


class LiveAssignIn(BaseModel):
    experiment: str = Field(min_length=1, max_length=100)
    subject_id: str
    lane: str = "leader"
    generic_share: float = 0.05
    authorized: bool = False
    publication_id: str | None = None


class LiveUseIn(BaseModel):
    experiment: str
    subject_id: str
    used: bool
    publication_id: str | None = None


class ForecastIn(BaseModel):
    kind: Literal["beat_baseline", "brand_response", "invoice_paid"] = "beat_baseline"
    checkpoint: str = "d7"
    metric: str = "play_count"
    content_format: str | None = None
    publication_id: str | None = None
    threshold_ratio: float = 1.0
    amount_minor: int | None = None


class ReportIn(BaseModel):
    kind: Literal["weekly", "monthly"]
    period_start: date
    period_end: date
    metric: str = "play_count"


# ------------------------------------------------------------------ reads
@router.get("/baseline-lift")
async def baseline_lift(
    user: CurrentUser,
    db: DB,
    checkpoint: str = "d7",
    metric: str = "play_count",
    start: date | None = None,
    end: date | None = None,
):
    return await svc(db, user).baseline_lift(checkpoint, metric, start, end)


@router.get("/conversion-retention-segments")
async def conversion_retention(user: CurrentUser, db: DB):
    return await svc(db, user).conversion_retention_segments()


@router.get("/draft-vs-published")
async def draft_vs_published(
    user: CurrentUser, db: DB, checkpoint: str = "d7", metric: str = "play_count"
):
    return await svc(db, user).draft_vs_published(checkpoint, metric)


@router.get("/patterns")
async def patterns(user: CurrentUser, db: DB, checkpoint: str = "d7", metric: str = "play_count"):
    return await svc(db, user).personal_patterns(checkpoint, metric)


@router.get("/cold-start")
async def cold_start(user: CurrentUser, db: DB):
    result = await svc(db, user).cold_start_state()
    await db.commit()
    return result


@router.get("/diagnosis/{publication_id}")
async def diagnosis(
    publication_id: str,
    user: CurrentUser,
    db: DB,
    checkpoint: str = "d7",
    metric: str = "play_count",
):
    return await svc(db, user).single_post_diagnosis(publication_id, checkpoint, metric)


@router.get("/refine-effects")
async def refine_effects(
    user: CurrentUser, db: DB, checkpoint: str = "d7", metric: str = "play_count"
):
    return await svc(db, user).refine_effects(checkpoint, metric)


@router.get("/engine-vs-original")
async def engine_vs_original(
    user: CurrentUser,
    db: DB,
    checkpoint: str = "d7",
    metric: str = "play_count",
    start: date | None = None,
    end: date | None = None,
):
    return await svc(db, user).engine_vs_original(checkpoint, metric, start, end)


@router.get("/cohort-prior")
async def cohort_prior(
    user: CurrentUser,
    db: DB,
    platform: str = "instagram",
    content_format: str = "reel",
    metric: str = "play_count",
):
    return await svc(db, user).cohort_prior(platform, content_format, metric)


@router.get("/exploration-brake")
async def exploration_brake(user: CurrentUser, db: DB):
    return await svc(db, user).exploration_brake()


@router.get("/period-summaries")
async def period_summaries(
    user: CurrentUser,
    db: DB,
    start: date,
    end: date,
    checkpoint: str = "d7",
    metric: str = "play_count",
):
    return await svc(db, user).period_summaries(start, end, checkpoint, metric)


@router.get("/brand-period")
async def brand_period(user: CurrentUser, db: DB, start: date, end: date):
    return await svc(db, user).brand_period_summary(start, end)


@router.get("/report-maturity")
async def report_maturity(
    user: CurrentUser, db: DB, kind: str, start: date, end: date, metric: str = "play_count"
):
    result = await svc(db, user).report_maturity(kind, start, end, metric)
    await db.commit()  # addendum may have been recorded
    return result


@router.get("/shadow-experiments/{experiment_id}/evaluation")
async def shadow_evaluation(
    experiment_id: str,
    user: CurrentUser,
    db: DB,
    checkpoint: str = "d7",
    metric: str = "play_count",
):
    return await svc(db, user).shadow_evaluation(experiment_id, checkpoint, metric)


@router.get("/blind-tests/{test_id}/analysis")
async def blind_analysis(test_id: str, user: CurrentUser, db: DB):
    return await svc(db, user).blind_test_analysis(test_id)


@router.get("/live-tests/{experiment}/itt")
async def live_itt(
    experiment: str, user: CurrentUser, db: DB, checkpoint: str = "d7", metric: str = "play_count"
):
    return await svc(db, user).live_test_itt(experiment, checkpoint, metric)


# ----------------------------------------------------------------- writes
@router.post("/retention-segments")
async def record_retention(body: RetentionIn, user: CurrentUser, db: DB):
    result = await svc(db, user).record_retention_segments(
        body.publication_id, [s.model_dump() for s in body.segments], body.source
    )
    await db.commit()
    return result


@router.post("/shadow-experiments")
async def create_shadow(body: ShadowIn, user: CurrentUser, db: DB):
    result = await svc(db, user).create_shadow_experiment(
        body.name, body.control_weights, body.variant_weights
    )
    await db.commit()
    return result


@router.post("/shadow-experiments/{experiment_id}/score")
async def shadow_score(experiment_id: str, body: ShadowScoreIn, user: CurrentUser, db: DB):
    result = await svc(db, user).shadow_score(
        experiment_id, body.subject_id, body.features, body.publication_id
    )
    await db.commit()
    return result


@router.post("/cohort-consent")
async def cohort_consent(body: ConsentIn, user: CurrentUser, db: DB):
    result = await svc(db, user).set_cohort_consent(body.platform, body.granted)
    await db.commit()
    return result


@router.post("/cohort-priors/rank")
async def cohort_rank(body: PriorRankIn, user: CurrentUser, db: DB):
    return await svc(db, user).apply_cohort_priors(
        [c.model_dump() for c in body.candidates],
        body.platform,
        body.content_format,
        body.metric,
        body.prior_weight,
    )


@router.post("/exploration/choice")
async def exploration_choice(body: ExplorationIn, user: CurrentUser, db: DB):
    result = await svc(db, user).exploration_choice(
        body.day, [c.model_dump() for c in body.candidates], body.epsilon
    )
    await db.commit()
    return result


@router.post("/blind-tests")
async def create_blind(body: BlindTestIn, user: CurrentUser, db: DB):
    result = await svc(db, user).create_blind_test(body.name, [p.model_dump() for p in body.pairs])
    await db.commit()
    return result


@router.post("/blind-tests/{test_id}/votes")
async def blind_vote(test_id: str, body: BlindVoteIn, user: CurrentUser, db: DB):
    result = await svc(db, user).record_blind_vote(
        test_id, body.pair_id, body.choice, body.voter_key
    )
    await db.commit()
    return result


@router.post("/live-tests/assign")
async def live_assign(body: LiveAssignIn, user: CurrentUser, db: DB):
    result = await svc(db, user).live_test_assign(
        body.experiment,
        body.subject_id,
        body.lane,
        body.generic_share,
        body.authorized,
        body.publication_id,
    )
    await db.commit()
    return result


@router.post("/live-tests/use")
async def live_use(body: LiveUseIn, user: CurrentUser, db: DB):
    result = await svc(db, user).live_test_record_use(
        body.experiment, body.subject_id, body.used, body.publication_id
    )
    await db.commit()
    return result


@router.post("/forecast")
async def forecast(body: ForecastIn, user: CurrentUser, db: DB):
    result = await svc(db, user).forecast(
        body.kind,
        body.checkpoint,
        body.metric,
        body.content_format,
        body.publication_id,
        body.threshold_ratio,
        body.amount_minor,
    )
    await db.commit()
    return result


@router.post("/reports/build")
async def build_report(body: ReportIn, user: CurrentUser, db: DB):
    return await svc(db, user).build_period_report(
        body.kind, body.period_start, body.period_end, body.metric
    )


@router.post("/reports/issue")
async def issue_report(body: ReportIn, user: CurrentUser, db: DB):
    result = await svc(db, user).issue_period_report(
        body.kind, body.period_start, body.period_end, body.metric
    )
    await db.commit()
    return result


@router.post("/reports/run-scheduled")
async def run_scheduled(
    user: CurrentUser, db: DB, today: date | None = None, metric: str = "play_count"
):
    result = await svc(db, user).run_scheduled_reports(today, metric)
    await db.commit()
    return result
