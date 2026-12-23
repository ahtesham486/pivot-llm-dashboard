"""Slice E routes. Parent wires: include_router(router, prefix='/api/v1')."""

from typing import Any

from fastapi import APIRouter, Response
from pydantic import BaseModel, Field

from app.api.deps import DB, CurrentUser, owned
from app.core.errors import AppError
from app.models.completion import CompletionRecord
from app.services import completion_media as svc

router = APIRouter(prefix="/media-completion", tags=["media-completion"])


class Segment(BaseModel):
    start_seconds: float = 0
    end_seconds: float = 0
    text: str = Field(max_length=5000)


class VideoAnalysisIn(BaseModel):
    upload_id: str
    allow_external_analysis: bool = False
    max_frames: int = Field(default=24, ge=1, le=24)
    transcript_segments: list[Segment] = Field(default_factory=list, max_length=500)


class BatchIn(BaseModel):
    upload_ids: list[str] = Field(min_length=1, max_length=50)
    allow_external_analysis: bool = False


class SlidesIn(BaseModel):
    slides: list[dict[str, Any]] = Field(min_length=1, max_length=20)
    format: str = "carousel"


class CalibrationIn(BaseModel):
    examples: list[dict[str, Any]] = Field(min_length=1, max_length=500)


class ContrastIn(BaseModel):
    group_a: list[float] = Field(max_length=500)
    group_b: list[float] = Field(max_length=500)
    label_a: str = "a"
    label_b: str = "b"


class ConjunctionIn(BaseModel):
    posts: list[dict[str, Any]] = Field(min_length=1, max_length=500)
    min_support: int = Field(default=3, ge=1, le=50)


class ChildrenIn(BaseModel):
    children: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    publication_id: str | None = None  # F064 v4: official native manifest path
    expected_count: int | None = Field(default=None, ge=1, le=20)
    allow_external_analysis: bool = False


class StoryInsightIn(BaseModel):
    pattern: str = "other"
    story_ref: str | None = None
    views: int = Field(default=0, ge=0)
    replies: int = Field(default=0, ge=0)
    exits: int = Field(default=0, ge=0)
    taps_forward: int = Field(default=0, ge=0)
    taps_back: int = Field(default=0, ge=0)
    link_clicks: int = Field(default=0, ge=0)


class DnaScheduleIn(BaseModel):
    day_of_month: int = Field(default=1, ge=1, le=28)
    enabled: bool = True


class DnaRunIn(BaseModel):
    profile_data: dict[str, Any] | None = None


@router.post("/video-analysis", status_code=201)  # F058/F059
async def video_analysis(body: VideoAnalysisIn, user: CurrentUser, db: DB):
    return await svc.analyze_upload(
        db,
        user.id,
        body.upload_id,
        allow_external=body.allow_external_analysis,
        max_frames=body.max_frames,
        transcript_segments=[s.model_dump() for s in body.transcript_segments],
    )


@router.post("/video-analysis/batch", status_code=201)  # F058 baseline batch
async def video_batch(body: BatchIn, user: CurrentUser, db: DB):
    return await svc.analyze_baseline_batch(
        db, user.id, body.upload_ids, allow_external=body.allow_external_analysis
    )


@router.get("/video-analysis")
async def video_analyses(user: CurrentUser, db: DB):
    return {"analyses": await svc.list_records(db, user.id, "media_visual_analysis")}


@router.post("/carousel/classify")  # F065 enums
async def carousel_classify(body: SlidesIn, user: CurrentUser, db: DB):
    slides = [
        svc.classify_slide(s, position=i + 1, total=len(body.slides))
        for i, s in enumerate(body.slides)
    ]
    return {
        "feature": "F065",
        "enums": {k: [e.value for e in v] for k, v in svc.CAROUSEL_FEATURE_ENUMS.items()},
        "slides": slides,
    }


@router.post("/carousel/calibration")  # F065
async def carousel_calibration(body: CalibrationIn, user: CurrentUser, db: DB):
    result = svc.calibrate_features(body.examples)
    saved = await svc.save_record(db, user.id, "carousel_calibration", "gold", result)
    return {"record_id": saved.id, **result}


@router.post("/carousel/contrast")  # F065
async def carousel_contrast(body: ContrastIn, user: CurrentUser, db: DB):
    return svc.contrast_test(body.group_a, body.group_b, label_a=body.label_a, label_b=body.label_b)


@router.post("/carousel/conjunctions")  # F065
async def carousel_conjunctions(body: ConjunctionIn, user: CurrentUser, db: DB):
    result = svc.conjunction_learning(body.posts, min_support=body.min_support)
    saved = await svc.save_record(db, user.id, "carousel_conjunctions", "posts", result)
    return {"record_id": saved.id, **result}


@router.post("/carousel/children", status_code=201)  # F064
async def carousel_children(body: ChildrenIn, user: CurrentUser, db: DB):
    return await svc.carousel_children(
        db,
        user.id,
        body.children,
        expected_count=body.expected_count,
        allow_external=body.allow_external_analysis,
        publication_id=body.publication_id,
    )


@router.post("/source-media/analysis")  # F096
async def source_media(body: SlidesIn, user: CurrentUser, db: DB):
    return svc.source_media_analysis(body.slides, format=body.format)


@router.post("/stories/insights", status_code=201)  # F105
async def story_insight(body: StoryInsightIn, user: CurrentUser, db: DB):
    return await svc.capture_story_insight(db, user.id, body.model_dump())


@router.get("/stories/patterns")  # F011/F105
async def story_patterns(user: CurrentUser, db: DB):
    return await svc.story_patterns(db, user.id)


@router.post("/dna/schedule", status_code=201)  # F032
async def dna_schedule(body: DnaScheduleIn, user: CurrentUser, db: DB):
    return await svc.schedule_dna_snapshot(db, user.id, body.day_of_month, body.enabled)


@router.post("/dna/run-due", status_code=201)  # F032 monthly capture
async def dna_run_due(body: DnaRunIn, user: CurrentUser, db: DB):
    return await svc.run_due_dna_snapshot(db, user.id, profile_data=body.profile_data)


@router.get("/dna/snapshots/{record_id}/render")  # F032 shareable render
async def dna_render(record_id: str, user: CurrentUser, db: DB, format: str = "svg"):
    row = await owned(db, CompletionRecord, record_id, user.id)
    if row.kind != "dna_monthly_snapshot":
        raise AppError("NOT_FOUND", "Snapshot not found", 404)
    if format == "html":
        return Response(svc.render_snapshot_html(row.payload), media_type="text/html")
    return Response(svc.render_snapshot_svg(row.payload), media_type="image/svg+xml")


@router.post("/production/feasibility")  # F095
async def feasibility(body: dict[str, Any], user: CurrentUser, db: DB):
    return svc.production_feasibility(body)


@router.post("/discovery/semantic-checks")  # F108
async def semantic(body: dict[str, Any], user: CurrentUser, db: DB):
    return svc.semantic_checks(body)


@router.post("/distribution/support")  # F109
async def distribution(body: dict[str, Any], user: CurrentUser, db: DB):
    return svc.distribution_support(body)


@router.post("/adaptations")  # F110
async def adaptations(body: dict[str, Any], user: CurrentUser, db: DB):
    return svc.adaptations(body)
