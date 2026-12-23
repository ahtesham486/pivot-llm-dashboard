"""Slice H API: multi-platform completion, per-platform DNA/evidence/Daily 3
scoping, voice steering/interaction and generated social graphics.

Router prefix ``/platforms-completion`` (mounted under /api/v1 by main).
Additive only. Unconfigured providers surface as honest 503s with the service
envelope as detail; no platform/voice data is ever fabricated. Non-Instagram
fetch is gated by the existing ``multi_platform`` entitlement feature (F047
registry side; the purchasable add-on SKU is Slice G).
"""

from __future__ import annotations

import base64
import binascii
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import DB, CurrentUser
from app.core.errors import AppError
from app.services import completion_platforms as svc
from app.services.entitlements import effective_entitlement, require_feature

router = APIRouter(prefix="/platforms-completion", tags=["Platforms Completion"])


# --- Schemas ----------------------------------------------------------------


class FetchInput(BaseModel):
    account_ref: str = Field(default="", max_length=300)
    limit: int = Field(default=10, ge=1, le=50)
    lane: Literal["own", "leader", "trend"] = "own"
    source_path: Literal["official", "apify"] = "official"
    persist: bool = False


class Daily3PackageInput(BaseModel):
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    package: dict = Field(default_factory=dict)


class VoiceMergeInput(BaseModel):
    instruction: str = Field(default="", max_length=4000)
    voice_transcript: str = Field(default="", max_length=4000)
    chips: list[str] = Field(default_factory=list, max_length=20)
    elements: list[str] = Field(default_factory=list, max_length=10)


class VoiceIntentInput(BaseModel):
    transcript: str = Field(min_length=1, max_length=4000)
    elements: list[str] = Field(default_factory=list, max_length=10)


class VoiceTranscribeInput(BaseModel):
    audio_base64: str = Field(min_length=1, max_length=20_000_000)
    filename: str = Field(default="voice.webm", max_length=120)
    content_type: str = Field(default="audio/webm", max_length=80)


class VoiceTTSInput(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class VoiceInteractInput(BaseModel):
    transcript: str = Field(default="", max_length=4000)
    audio_base64: str = Field(default="", max_length=20_000_000)
    filename: str = Field(default="voice.webm", max_length=120)
    content_type: str = Field(default="audio/webm", max_length=80)
    instruction: str = Field(default="", max_length=4000)
    chips: list[str] = Field(default_factory=list, max_length=20)
    elements: list[str] = Field(default_factory=list, max_length=10)
    response_text: str = Field(default="", max_length=1000)


class GraphicStat(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    value: str | int | float


class GraphicInput(BaseModel):
    template: Literal["quote_card", "stat_card", "dna_card"] = "quote_card"
    headline: str = Field(default="", max_length=300)
    subtext: str = Field(default="", max_length=500)
    brand_name: str = Field(default="", max_length=120)
    handle: str = Field(default="", max_length=120)
    platform: str = Field(default="", max_length=30)
    stats: list[GraphicStat] = Field(default_factory=list, max_length=4)
    colors: dict = Field(default_factory=dict)
    width: int = Field(default=1080, ge=320, le=2160)
    height: int = Field(default=1080, ge=320, le=2160)


class GraphicFromDNAInput(BaseModel):
    brand_name: str = Field(default="", max_length=120)
    handle: str = Field(default="", max_length=120)
    headline: str = Field(default="", max_length=300)
    colors: dict = Field(default_factory=dict)
    rebuild_dna: bool = False


def _raise_envelope(envelope: dict) -> None:
    if envelope.get("status") != "ok":
        raise HTTPException(status_code=int(envelope.get("http_status") or 502), detail=envelope)


def _decode_audio(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AppError("AUDIO_BASE64_INVALID", "audio_base64 is not valid base64", 422) from exc


# --- Registry / status / add-on gating (F048/F047) ---------------------------


@router.get("/registry")
async def get_registry(user: CurrentUser):
    return svc.registry()


@router.get("/completeness-matrix")
async def get_completeness_matrix(user: CurrentUser):
    """F048 per-platform completeness: configured vs code-complete vs
    missing external input (key/scope/Snapchat product confirmation)."""
    return svc.completeness_matrix()


@router.get("/isolation-summary")
async def get_isolation_summary(db: DB, user: CurrentUser):
    return await svc.platform_isolation_summary(db, user.id)


@router.get("/voice/status")
async def get_voice_status(user: CurrentUser):
    return svc.voice_status()


@router.get("/{platform}/status")
async def get_platform_status(platform: str, user: CurrentUser):
    return svc.platform_status(platform)


@router.get("/{platform}/addon-capability")
async def get_addon_capability(platform: str, db: DB, user: CurrentUser):
    entitlement = await effective_entitlement(db, user.id)
    decision = svc.platform_addon_capability(platform, entitlement["features"])
    decision["entitlement"] = {
        "plan": entitlement["plan"],
        "source": entitlement["source"],
        "features": entitlement["features"],
        "expired": entitlement["expired"],
    }
    return decision


@router.post("/{platform}/fetch")
async def fetch_platform(platform: str, body: FetchInput, db: DB, user: CurrentUser):
    status = svc.platform_status(platform)  # 422 on unknown platform
    if status["addon_required"]:
        await require_feature(db, user.id, svc.ADDON_FEATURE_CODE)
    envelope = await svc.fetch_platform(
        platform,
        account_ref=body.account_ref,
        limit=body.limit,
        lane=body.lane,
        source_path=body.source_path,
    )
    _raise_envelope(envelope)
    if body.persist:
        envelope["persistence"] = await svc.persist_fetch(db, user.id, envelope)
        await db.commit()
    return envelope


# --- Per-platform DNA / evidence / Daily 3 (F049) ----------------------------


@router.post("/{platform}/dna/build")
async def build_dna(platform: str, db: DB, user: CurrentUser):
    snapshot = await svc.build_platform_dna(db, user.id, platform)
    await db.commit()
    return snapshot


@router.get("/{platform}/dna")
async def get_dna(platform: str, db: DB, user: CurrentUser):
    snapshot = await svc.latest_platform_dna(db, user.id, platform)
    if snapshot is None:
        raise AppError(
            "PLATFORM_DNA_NOT_BUILT",
            f"No DNA snapshot recorded for {platform} yet",
            404,
            platform=platform,
        )
    return snapshot


@router.get("/{platform}/evidence")
async def get_evidence(
    platform: str,
    db: DB,
    user: CurrentUser,
    lane: Literal["own", "leader", "trend"] = "own",
    limit: int = Query(default=25, ge=1, le=100),
):
    return await svc.evidence_lane(db, user.id, platform, lane, limit)


@router.get("/{platform}/daily3/scope")
async def get_daily3_scope(platform: str, user: CurrentUser):
    return svc.daily3_lane_scope(platform)


@router.get("/{platform}/daily3/evidence")
async def get_daily3_evidence(
    platform: str, db: DB, user: CurrentUser, limit_per_lane: int = Query(default=25, ge=1, le=100)
):
    return await svc.daily3_lane_evidence(db, user.id, platform, limit_per_lane)


@router.post("/{platform}/daily3/package")
async def post_daily3_package(platform: str, body: Daily3PackageInput, db: DB, user: CurrentUser):
    record = await svc.record_daily3_package(db, user.id, platform, body.day, body.package)
    await db.commit()
    return record


@router.get("/{platform}/daily3/package")
async def get_daily3_package(
    platform: str, db: DB, user: CurrentUser, day: str = Query(pattern=r"^\d{4}-\d{2}-\d{2}$")
):
    record = await svc.get_daily3_package(db, user.id, platform, day)
    if record is None:
        raise AppError(
            "PLATFORM_DAILY3_PACKAGE_NOT_FOUND",
            f"No Daily 3 package recorded for {platform} on {day}",
            404,
            platform=platform,
            day=day,
        )
    return record


# --- Voice steering / interaction (F004/F142) --------------------------------


@router.post("/voice/merge")
async def post_voice_merge(body: VoiceMergeInput, user: CurrentUser):
    return svc.merge_voice_steering(
        body.instruction, body.voice_transcript, body.chips, body.elements
    )


@router.post("/voice/intent")
async def post_voice_intent(body: VoiceIntentInput, user: CurrentUser):
    return svc.parse_voice_intent(body.transcript, body.elements)


@router.post("/voice/transcribe")
async def post_voice_transcribe(body: VoiceTranscribeInput, user: CurrentUser):
    result = await svc.transcribe_voice(
        _decode_audio(body.audio_base64), filename=body.filename, content_type=body.content_type
    )
    if not result["available"]:
        raise HTTPException(status_code=int(result["http_status"]), detail=result)
    return result


@router.post("/voice/tts")
async def post_voice_tts(body: VoiceTTSInput, user: CurrentUser):
    result = await svc.synthesize_voice(body.text)
    if not result["available"]:
        raise HTTPException(status_code=int(result["http_status"]), detail=result)
    return result


@router.post("/voice/interact")
async def post_voice_interact(body: VoiceInteractInput, user: CurrentUser):
    transcript = body.transcript.strip()
    transcription = None
    if not transcript and body.audio_base64:
        transcription = await svc.transcribe_voice(
            _decode_audio(body.audio_base64), filename=body.filename, content_type=body.content_type
        )
        if not transcription["available"]:
            raise HTTPException(status_code=int(transcription["http_status"]), detail=transcription)
        transcript = transcription["transcript"]
    if not transcript:
        raise AppError("VOICE_INPUT_REQUIRED", "Provide transcript or audio_base64", 422)
    result = {
        "transcript": transcript,
        "transcription": transcription,
        "intent": svc.parse_voice_intent(transcript, body.elements),
        "steering": svc.merge_voice_steering(
            body.instruction, transcript, body.chips, body.elements
        ),
        "tts": None,
    }
    if body.response_text.strip():
        result["tts"] = await svc.synthesize_voice(body.response_text)
    return result


# --- Generated social graphics (F142) -----------------------------------------


@router.post("/graphics/render")
async def post_graphic_render(body: GraphicInput, user: CurrentUser):
    return svc.render_social_graphic(
        template=body.template,
        headline=body.headline,
        subtext=body.subtext,
        brand_name=body.brand_name,
        handle=body.handle,
        platform=body.platform,
        stats=[s.model_dump() for s in body.stats],
        colors=body.colors,
        width=body.width,
        height=body.height,
    )


@router.post("/graphics/from-dna/{platform}")
async def post_graphic_from_dna(
    platform: str, body: GraphicFromDNAInput, db: DB, user: CurrentUser
):
    snapshot = None
    if not body.rebuild_dna:
        snapshot = await svc.latest_platform_dna(db, user.id, platform)
    if snapshot is None:
        snapshot = await svc.build_platform_dna(db, user.id, platform)
        await db.commit()
    graphic = svc.graphic_from_dna(
        snapshot,
        brand_name=body.brand_name,
        handle=body.handle,
        headline=body.headline,
        colors=body.colors,
    )
    graphic["dna_platform"] = platform
    graphic["dna_fingerprint"] = snapshot.get("fingerprint")
    return graphic
