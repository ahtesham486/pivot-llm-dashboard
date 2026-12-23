"""Stage 2 user workflows and versioned administrator evaluation controls."""

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.admin import admin_access
from app.api.deps import DB, CurrentUser, owned
from app.api.engine import Key, engine_job, mutation
from app.core.config import get_settings
from app.models.engine import EngineEvent
from app.schemas.inputs import JobAccepted
from app.schemas.understanding import (
    AdmissionView,
    DeepBatchInput,
    EvaluationInput,
    GoldInput,
    UnderstandingInput,
    UnderstandingPage,
    UnderstandingView,
)
from app.services.ingestion import IngestionService
from app.services.understanding import UnderstandingService, admission, evaluate, save_gold

router = APIRouter(tags=["Content Understanding"])


@router.post("/analysis/content", status_code=202, response_model=JobAccepted)
async def analyze(body: UnderstandingInput, user: CurrentUser, db: DB, request: Request, key: Key):
    if body.post_id:
        await UnderstandingService(db, user.id).current_post(body.post_id)
    else:
        from app.models.engine import MediaUpload

        await owned(db, MediaUpload, body.upload_id, user.id)
    return await engine_job(
        request, db, user.id, "content_understanding", {"input": body.model_dump()}, key
    )


@router.get("/analysis/admission/{post_id}", response_model=AdmissionView)
async def inspect_admission(post_id: str, user: CurrentUser, db: DB):
    return admission(await UnderstandingService(db, user.id).current_post(post_id))


@router.post("/analysis/contrasting", status_code=202, response_model=JobAccepted)
async def deep(body: DeepBatchInput, user: CurrentUser, db: DB, request: Request, key: Key):
    await IngestionService(db, user.id).account()
    return await engine_job(
        request, db, user.id, "content_contrasting", {"input": body.model_dump()}, key
    )


@router.get("/analysis/content/{review_id}", response_model=UnderstandingView)
async def review(review_id: str, user: CurrentUser, db: DB):
    from app.core.errors import AppError

    row = await owned(db, EngineEvent, review_id, user.id)
    if row.kind != "content_understanding":
        raise AppError("NOT_FOUND", "Content analysis not found", 404)
    from app.models.engine import IngestedPost

    if await db.get(IngestedPost, row.subject_id):
        await UnderstandingService(db, user.id).current_post(row.subject_id)
    from datetime import datetime

    from app.models.entities import now
    from app.services.engine_policy import aware

    if (
        row.data.get("expires_at")
        and aware(datetime.fromisoformat(row.data["expires_at"])) <= now()
    ):
        raise AppError("ANALYSIS_EXPIRED", "Refresh analysis from a current permitted source", 410)
    if row.data.get("source", {}).get("post_id"):
        await UnderstandingService(db, user.id).current_post(row.data["source"]["post_id"])
    return {"id": row.id, "kind": row.kind, "data": row.data}


class SpeechPolicy(BaseModel):
    provider: Literal["local", "disabled"]
    model: Literal["tiny", "base", "small"] = "small"
    expected_version: int = Field(default=0, ge=0)


class SpeechCapability(BaseModel):
    provider: str
    model: str
    runtime_installed: bool
    video_visual_understanding: bool = False
    paid_speech_enabled: bool = False
    policy_version: int = 0
    model_cached: bool = False


@router.get("/analysis/speech-capability", response_model=SpeechCapability)
async def speech_capability(user: CurrentUser, db: DB):
    import importlib.util

    from app.services.foundation_controls import configuration

    settings = get_settings()
    policy = await configuration(db, "speech-policy")
    from pathlib import Path

    selected_model = policy.data["model"] if policy else settings.local_speech_model
    cached = any(
        Path(settings.local_speech_cache).glob(
            "models--Systran--faster-whisper-" + selected_model + "/snapshots/*/model.bin"
        )
    )
    return {
        "provider": policy.data["provider"] if policy else settings.transcription_provider,
        "model": policy.data["model"] if policy else settings.local_speech_model,
        "runtime_installed": bool(importlib.util.find_spec("faster_whisper")),
        "paid_speech_enabled": not policy and settings.transcription_provider == "openrouter",
        "policy_version": policy.version if policy else 0,
        "model_cached": cached,
    }


@router.put(
    "/admin/analysis/speech-policy",
    response_model=SpeechPolicy,
    dependencies=[Depends(admin_access)],
)
async def speech_policy(body: SpeechPolicy, user: CurrentUser, db: DB):
    from app.services.foundation_controls import write_configuration

    item = await write_configuration(
        db, "speech-policy", body.model_dump(exclude={"expected_version"}), body.expected_version
    )
    await db.commit()
    return {"provider": body.provider, "model": body.model, "expected_version": item.version}


@router.post(
    "/admin/analysis/gold-sets",
    status_code=201,
    response_model=UnderstandingView,
    dependencies=[Depends(admin_access)],
)
async def gold(body: GoldInput, user: CurrentUser, db: DB, request: Request, key: Key):
    return await mutation(
        request,
        db,
        user.id,
        "analysis:gold",
        key,
        body.model_dump(),
        lambda: save_gold(db, user.id, body),
    )


@router.post(
    "/admin/analysis/evaluations",
    status_code=201,
    response_model=UnderstandingView,
    dependencies=[Depends(admin_access)],
)
async def evaluation(body: EvaluationInput, user: CurrentUser, db: DB, request: Request, key: Key):
    return await mutation(
        request,
        db,
        user.id,
        "analysis:evaluate",
        key,
        body.model_dump(),
        lambda: evaluate(db, user.id, body),
    )


@router.get(
    "/admin/analysis/evaluations",
    response_model=UnderstandingPage,
    dependencies=[Depends(admin_access)],
)
async def evaluations(user: CurrentUser, db: DB):
    rows = (
        await db.scalars(
            select(EngineEvent)
            .where(
                EngineEvent.user_id == user.id,
                EngineEvent.kind.in_(["analysis_gold", "analysis_evaluation"]),
            )
            .order_by(EngineEvent.created_at.desc())
            .limit(100)
        )
    ).all()
    return {"items": [{"id": r.id, "kind": r.kind, "data": r.data} for r in rows]}
