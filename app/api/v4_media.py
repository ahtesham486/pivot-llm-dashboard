"""Pivot v4 slice C routes (F013/F040/F058/F059/F064).

Coordinator registers: ``app.include_router(router, prefix='/api/v1')``
(or without prefix, matching completion_media's current registration).
No arbitrary media URL is ever fetched: media_url must be a stored approved
Meta CDN URL or a gated Apify downloaded-media URL (enforced in service).
"""

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.api.deps import DB, CurrentUser
from app.services import v4_media as svc

router = APIRouter(prefix="/media-v4", tags=["media-v4"])


class VisualExecutionIn(BaseModel):
    expectation: dict[str, Any] = Field(default_factory=dict)
    upload_id: str | None = None
    publication_id: str | None = None
    media_url: str | None = Field(default=None, max_length=4000)
    transcript_text: str | None = Field(default=None, max_length=20000)
    allow_external_analysis: bool = False
    idea_id: str | None = None


class BaselineBatchIn(BaseModel):
    limit: int = Field(default=20, ge=1, le=100)
    allow_external_analysis: bool = False
    concurrency: int | None = Field(default=None, ge=1, le=8)
    candidate_ids: list[str] | None = Field(default=None, max_length=100)


class ChildrenIn(BaseModel):
    children: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    publication_id: str | None = None
    expected_count: int | None = Field(default=None, ge=1, le=20)
    allow_external_analysis: bool = False


@router.get("/capabilities")
async def capabilities(user: CurrentUser, db: DB):
    return svc.capabilities()


@router.post("/visual-execution/draft", status_code=201)  # F013
async def draft_visual(body: VisualExecutionIn, user: CurrentUser, db: DB):
    return await svc.draft_visual_execution(
        db, user.id, body.expectation, upload_id=body.upload_id,
        publication_id=body.publication_id, media_url=body.media_url,
        transcript_text=body.transcript_text,
        allow_external=body.allow_external_analysis, idea_id=body.idea_id,
    )


@router.post("/visual-execution/brief", status_code=201)  # F040
async def brief_visual(body: VisualExecutionIn, user: CurrentUser, db: DB):
    return await svc.brief_visual_execution(
        db, user.id, body.expectation, upload_id=body.upload_id,
        publication_id=body.publication_id, media_url=body.media_url,
        transcript_text=body.transcript_text,
        allow_external=body.allow_external_analysis, idea_id=body.idea_id,
    )


@router.get("/baseline-candidates")  # F058 enumeration
async def baseline_candidates(user: CurrentUser, db: DB, limit: int = 50):
    candidates = await svc.enumerate_baseline_candidates(db, user.id, limit=limit)
    return {"feature": "F058", "candidates": candidates, "count": len(candidates)}


@router.post("/baseline-batch", status_code=201)  # F058 batch
async def baseline_batch(body: BaselineBatchIn, user: CurrentUser, db: DB):
    return await svc.analyze_baseline_videos(
        db, user.id, limit=body.limit, allow_external=body.allow_external_analysis,
        concurrency=body.concurrency, candidate_ids=body.candidate_ids,
    )


@router.post("/carousel/children", status_code=201)  # F064
async def carousel_children(body: ChildrenIn, user: CurrentUser, db: DB):
    return await svc.carousel_children_v4(
        db, user.id, body.children, publication_id=body.publication_id,
        expected_count=body.expected_count,
        allow_external=body.allow_external_analysis,
    )
