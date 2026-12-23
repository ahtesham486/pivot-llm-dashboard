"""Pivot v4 slice C: media/vision completion (F013, F040, F058, F059, F064).

Honesty contract (extends completion_media): no visual fact is invented.
Every component is source-labelled in {vision_model, local_ocr, ffmpeg_scene,
heuristic, creator_supplied, official_meta, apify_download, stored_evidence,
unavailable}. Without ffmpeg / a video file / a vision key / tesseract the
component is an explicit ``unavailable`` marker with a reason. A lexical
fallback score is labelled ``not_visual`` and never sets
``visual_execution_verified``.

Approved media acquisition paths only (no direct scraping):
1. creator-owned ``MediaUpload`` files;
2. official Meta native manifest (``native_manifest``) -> Meta CDN URL ->
   ``media_fetch.fetch_meta_video`` / ``fetch_meta_image`` (host-allowlisted);
3. a stored media URL in SourceEvidence / PlatformContent / Publication data
   that is on the Meta CDN allowlist;
4. an Apify *downloaded-video* URL stored in evidence, only when
   ``APIFY_ENABLED`` + ``APIFY_TOKEN`` + ``APIFY_INCLUDE_DOWNLOADED_VIDEO``
   are all on and the URL is https on an Apify host (SSRF-guarded fetch).
Arbitrary user-supplied URLs are rejected as untrusted.

Env vars (coordinator: document in .env.example; config.py untouched):
- FFMPEG_PATH (existing), OPENAI_API_KEY / OPENROUTER_API_KEY + LLM_PROVIDER
  (existing, vision image_facts), APIFY_ENABLED / APIFY_TOKEN /
  APIFY_INCLUDE_DOWNLOADED_VIDEO (existing).
- TESSERACT_PATH (new, optional): local OCR binary; unset = PATH lookup.
- V4_MEDIA_MAX_CONCURRENCY (new, optional, default 3, clamped 1..8).
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import shutil
import socket
import statistics
import subprocess
import tempfile
from collections import Counter
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.entities import now
from app.services import completion_media as cm

fact = cm.fact
unavailable = cm.unavailable

META_CDN_DOMAINS = {"cdninstagram.com", "fbcdn.net"}
APIFY_DOMAINS = {"apify.com"}
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024

_LOCATOR_KEYS = (
    "downloaded_video_url",
    "downloadedVideoUrl",
    "downloaded_video",
    "downloadedVideo",
    "video_url",
    "videoUrl",
    "media_url",
    "mediaUrl",
    "download_url",
    "downloadUrl",
)


# --------------------------------------------------------------------------- #
# Capabilities / env-gated tooling
# --------------------------------------------------------------------------- #
def tesseract_path():
    """TESSERACT_PATH if set (must be executable), else PATH lookup."""
    configured = os.environ.get("TESSERACT_PATH", "").strip()
    if configured:
        return configured if os.access(configured, os.X_OK) else None
    return shutil.which("tesseract")


def max_concurrency(requested=None):
    if requested is None:
        try:
            requested = int(os.environ.get("V4_MEDIA_MAX_CONCURRENCY", "3"))
        except ValueError:
            requested = 3
    return max(1, min(8, int(requested)))


def capabilities(settings=None):
    s = settings or get_settings()
    return {
        "ffmpeg": bool(cm.resolve_ffmpeg(s)),
        "tesseract_ocr": bool(tesseract_path()),
        "vision_model": cm.vision_configured(s),
        "vision_provider": s.llm_provider,
        "apify_effective": bool(s.apify_effective),
        "apify_downloaded_video": bool(s.apify_effective and s.apify_include_downloaded_video),
        "max_concurrency": max_concurrency(),
        "approved_acquisition_paths": [
            "creator_upload",
            "official_meta_native_manifest",
            "stored_meta_cdn_url",
            "apify_downloaded_video_url_gated",
        ],
        "note": "Booleans only; no keys or tokens are exposed.",
    }


# --------------------------------------------------------------------------- #
# Stored-evidence media locators + approved fetching
# --------------------------------------------------------------------------- #
def extract_media_locator(data, _depth=0):
    """Find a stored media URL in evidence JSON (bounded recursion)."""
    if _depth > 4 or not isinstance(data, dict):
        return None
    for key in _LOCATOR_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.startswith("https://"):
            return {"url": value, "field": key}
        if isinstance(value, dict):  # e.g. downloadedVideo: {url: ...}
            nested = extract_media_locator(value, _depth + 1)
            if nested:
                return {"url": nested["url"], "field": f"{key}.{nested['field']}"}
    for key in ("media", "video", "asset", "assets", "children", "raw", "provider"):
        value = data.get(key)
        if isinstance(value, dict):
            nested = extract_media_locator(value, _depth + 1)
            if nested:
                return nested
        elif isinstance(value, list):
            for item in value[:20]:
                nested = extract_media_locator(item, _depth + 1)
                if nested:
                    return nested
    return None


def classify_media_url(url):
    try:
        parsed = urlsplit(url or "")
        port = parsed.port
    except ValueError:
        return "invalid"
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password or port not in {None, 443}:
        return "invalid"
    if any(host == d or host.endswith("." + d) for d in META_CDN_DOMAINS):
        return "meta_cdn"
    if any(host == d or host.endswith("." + d) for d in APIFY_DOMAINS):
        return "apify_host"
    return "untrusted_host"


async def _fetch_apify_download(url, *, video=True):
    """Bounded, SSRF-guarded fetch of an Apify downloaded-media URL."""
    settings = get_settings()
    if not (settings.apify_effective and settings.apify_include_downloaded_video):
        raise AppError(
            "APIFY_DOWNLOAD_DISABLED",
            "Apify downloaded-video path requires APIFY_ENABLED, APIFY_TOKEN and "
            "APIFY_INCLUDE_DOWNLOADED_VIDEO",
            409,
        )
    host = (urlsplit(url).hostname or "").lower()
    addresses = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise AppError("UNTRUSTED_MEDIA_ADDRESS", "Media address is not public", 422)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(60, connect=10), follow_redirects=False, trust_env=False
    ) as client:
        async with client.stream("GET", url, follow_redirects=False) as response:
            if response.status_code != 200:
                raise AppError("MEDIA_DOWNLOAD_FAILED", "Apify media could not be downloaded", 502)
            mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
            allowed = {"video/mp4", "video/quicktime"} if video else {"image/jpeg", "image/png"}
            if mime not in allowed:
                raise AppError("UNSUPPORTED_MEDIA", f"Downloaded media mime {mime!r} unsupported", 415)
            data = BytesIO()
            async for chunk in response.aiter_bytes():
                if data.tell() + len(chunk) > MAX_DOWNLOAD_BYTES:
                    raise AppError("MEDIA_TOO_LARGE", "Downloaded media exceeds bound", 413)
                data.write(chunk)
            data.seek(0)
            return data, mime


async def fetch_approved_media(url, *, video=True, acquisition=None):
    """Fetch only via approved paths; returns (BytesIO, mime, source_label)."""
    kind = classify_media_url(url)
    if kind == "meta_cdn":
        from app.services.media_fetch import fetch_meta_image, fetch_meta_video

        stream, mime = await (fetch_meta_video(url) if video else fetch_meta_image(url))
        return stream, mime, "official_meta"
    if kind == "apify_host":
        stream, mime = await _fetch_apify_download(url, video=video)
        return stream, mime, "apify_download"
    raise AppError(
        "UNTRUSTED_MEDIA_HOST",
        "Only stored Meta CDN URLs or gated Apify downloaded-media URLs are fetched; "
        "arbitrary URLs are never scraped",
        422,
    )


# --------------------------------------------------------------------------- #
# F059: OCR (local tesseract -> vision OCR -> honest unavailable), actions,
# scenes/pacing from ffmpeg scene detection. All source-labelled.
# --------------------------------------------------------------------------- #
def run_tesseract(exe, frame_path, timeout=30):
    try:
        proc = subprocess.run(
            [exe, str(frame_path), "stdout", "--psm", "6"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


async def ocr_frames(frames, vision):
    """OCR pipeline: local tesseract first, then vision OCR, else unavailable."""
    exe = tesseract_path()
    if exe and frames:
        texts = await asyncio.gather(
            *[asyncio.to_thread(run_tesseract, exe, f["path"]) for f in frames[: cm.MAX_FRAMES]]
        )
        if any(t is not None for t in texts):
            per_frame = [
                {"timestamp_seconds": f["timestamp_seconds"], "text": t or ""}
                for f, t in zip(frames, texts)
                if t is not None
            ]
            lines = [ln.strip() for t in texts if t for ln in t.splitlines() if ln.strip()]
            return fact(
                {"per_frame": per_frame, "ocr_text": lines},
                "local_ocr",
                basis="tesseract_psm6_on_extracted_frames",
                frames_analysed=len(per_frame),
            )
        local_reason = "tesseract_failed_on_all_frames"
    elif not exe:
        local_reason = "tesseract_not_installed"
    else:
        local_reason = "no_frames_extracted"
    if vision.get("source") == "vision_model":
        return fact(
            {
                "per_frame": [
                    {
                        "timestamp_seconds": f["timestamp_seconds"],
                        "text": "\n".join(t["text"] for t in f["facts"]["visible_text"]),
                    }
                    for f in vision["value"]["frames"]
                ],
                "ocr_text": vision["value"]["ocr_text"],
            },
            "vision_model",
            basis="image_facts_visible_text",
            frames_analysed=vision.get("frames_analysed"),
        )
    return unavailable(f"{local_reason};{vision.get('reason', 'vision_unavailable')}")


_ACTION_VERBS = {
    "holding", "pointing", "talking", "speaking", "walking", "running", "cooking",
    "applying", "showing", "demonstrating", "writing", "typing", "dancing",
    "exercising", "lifting", "pouring", "cutting", "opening", "closing",
    "smiling", "looking", "sitting", "standing", "gesturing", "presenting",
    "unboxing", "wearing", "eating", "drinking", "playing", "working",
}


def actions_from_vision(vision):
    """Structured visible actions/subjects from vision facts only.

    ImageFacts has no dedicated action field, so action phrases are the
    model's own observations containing an action verb, labelled as such;
    subjects are reported separately and never renamed as actions.
    """
    if vision.get("source") != "vision_model":
        return unavailable(vision.get("reason", "vision_unavailable"))
    per_frame = []
    for frame in vision["value"]["frames"]:
        facts = frame["facts"]
        phrases = [
            obs
            for obs in facts.get("observations", [])
            if _ACTION_VERBS & set(re.findall(r"[a-z]+", obs.lower()))
        ]
        per_frame.append(
            {
                "timestamp_seconds": frame["timestamp_seconds"],
                "visible_subjects": facts.get("visible_subjects", []),
                "action_phrases": phrases,
                "observations": facts.get("observations", []),
            }
        )
    return fact(
        {
            "per_frame": per_frame,
            "visible_subjects": vision["value"]["visible_subjects"],
            "action_phrases": sorted({p for f in per_frame for p in f["action_phrases"]}),
        },
        "vision_model",
        basis="visible_subjects_and_observations_from_image_facts_not_action_recognition",
    )


def scenes_from_cuts(duration, cuts, frames):
    if duration is None or cuts is None:
        return unavailable("duration_or_scene_detection_unavailable")
    bounds = [0.0, *cuts, duration]
    scenes = []
    for i, (start, end) in enumerate(zip(bounds, bounds[1:])):
        if end <= start:
            continue
        nearest = min(
            frames, key=lambda f: abs((f["timestamp_seconds"] or 0) - start), default=None
        )
        scenes.append(
            {
                "index": i,
                "start_seconds": round(start, 3),
                "end_seconds": round(end, 3),
                "duration_seconds": round(end - start, 3),
                "representative_frame_index": nearest["index"] if nearest else None,
            }
        )
    pacing = cm.pacing_facts(duration, cuts)
    return fact(
        {"scenes": scenes, "scene_count": len(scenes), "pacing": pacing["value"],
         # backwards-compatible pacing fields (completion_media consumers)
         "scene_cut_timestamps": cuts, **(pacing["value"] or {})},
        "ffmpeg_scene",
        basis="ffmpeg_scene_select_threshold_0.4",
    )


async def analyze_video_enriched(
    db,
    user_id,
    path,
    *,
    transcript_segments=None,
    allow_external=False,
    max_frames=cm.MAX_FRAMES,
    settings=None,
    acquisition="creator_upload",
):
    """F058/F059 full pipeline for one video file.

    speech/hook/CTA/payoff: transcript heuristics, upgraded with OCR/vision
    CTA text when present (labelled). OCR: tesseract -> vision -> unavailable.
    Scenes/pacing: ffmpeg. Actions: structured vision facts only.
    """
    path = Path(path)
    exe = cm.resolve_ffmpeg(settings)
    base = {
        "analysed_at": now().isoformat(),
        "acquisition": acquisition,
        "confidence_calibrated": False,
        "capabilities": capabilities(settings),
        "limitations": [
            "Scene cuts are ffmpeg threshold detections, not semantic scene understanding.",
            "Hook/CTA/payoff from transcript are heuristic unless vision/OCR facts are present.",
            "Actions are visible subjects + model observations, not action recognition.",
        ],
    }
    empty = ("frames", "scenes", "pacing", "ocr", "visible_actions", "vision")
    if not path.is_file():
        return {
            **base, "status": "unavailable", "coverage": "none", "reason": "video_file_absent",
            "components": {k: unavailable("video_file_absent") for k in empty},
        }
    if not exe:
        return {
            **base, "status": "unavailable", "coverage": "none", "reason": "ffmpeg_unavailable",
            "components": {k: unavailable("ffmpeg_unavailable") for k in empty},
            "transcript": cm.transcript_facts(transcript_segments),
        }
    duration = await asyncio.to_thread(cm.probe_duration, exe, path)
    with tempfile.TemporaryDirectory(prefix="pivot-frames-") as tmp:
        frames, cuts = await asyncio.gather(
            asyncio.to_thread(cm.extract_frames, exe, path, tmp, duration, max_frames),
            asyncio.to_thread(cm.detect_scene_cuts, exe, path),
        )
        vision = await cm.vision_frame_facts(db, user_id, frames, allow_external)
        ocr = await ocr_frames(frames, vision)
    tf = cm.transcript_facts(transcript_segments)
    vision_ok = vision["source"] == "vision_model"
    ocr_ok = ocr["source"] in {"local_ocr", "vision_model"}
    # CTA: prefer visible CTA text (vision) / OCR phrase match over transcript.
    cta = tf["cta"]
    if vision_ok and vision["value"]["cta_texts"]:
        cta = fact(
            {"text": vision["value"]["cta_texts"][0], "all_cta_texts": vision["value"]["cta_texts"]},
            "vision_model", basis="visible_cta_text_in_frames",
        )
    elif ocr_ok:
        hit = next((t for t in ocr["value"]["ocr_text"] if cm._CTA_RE.search(t)), None)
        if hit:
            cta = fact({"text": hit}, ocr["source"], basis="cta_phrase_in_ocr_text")
    hook = tf["hook"]
    if ocr_ok and ocr["value"]["per_frame"]:
        first_text = ocr["value"]["per_frame"][0]["text"].strip()
        if first_text:
            hook = fact(
                {"text": first_text[:500], "transcript_hook": tf["hook"]["value"]},
                ocr["source"], basis="first_frame_ocr_text_hook_frame",
            )
    components = {
        "frames": fact(
            [{k: f[k] for k in ("index", "timestamp_seconds", "timestamp_basis",
                                 "size_bytes", "sha256")} for f in frames],
            "ffmpeg_scene",
        ) if frames else unavailable("frame_extraction_produced_no_frames"),
        "scenes": scenes_from_cuts(duration, cuts, frames),
        "pacing": cm.pacing_facts(duration, cuts),
        "ocr": ocr,
        "visible_actions": actions_from_vision(vision),
        "vision": vision,
        "hook": hook,
        "cta": cta,
        "payoff": tf["payoff"],
        "speech_pacing": tf["speech_pacing"],
        "duration_seconds": fact(duration, "ffmpeg_scene")
        if duration is not None else unavailable("duration_unparseable"),
    }
    available = sum(1 for c in components.values() if c["source"] != "unavailable")
    coverage = (
        "full" if vision_ok and frames and cuts is not None
        else "partial" if frames or cuts is not None else "none"
    )
    return {
        **base,
        "status": "complete" if coverage == "full" else "partial" if coverage == "partial"
        else "unavailable",
        "coverage": coverage,
        "components_available": available,
        "components_total": len(components),
        "components": components,
        "visual_verified": bool(vision_ok or ocr_ok),
        "visual_verification_basis": (
            "vision_model_frames" if vision_ok else "local_ocr_frames" if ocr_ok else None
        ),
    }


# --------------------------------------------------------------------------- #
# F013/F040: deterministic visual-execution match vs draft critique / brief
# --------------------------------------------------------------------------- #
def _tokens(text):
    return cm._tokens(str(text or ""))


def _overlap(expected, actual_texts):
    """Token recall of expected text in any actual text (0..1)."""
    exp = _tokens(expected)
    if not exp:
        return None
    best = 0.0
    for actual in actual_texts or []:
        act = _tokens(actual)
        if act:
            best = max(best, len(exp & act) / len(exp))
    return round(best, 4)


def extract_expectations(expectation):
    """Normalize a draft critique / brief dict into visual expectations.

    Recognised keys (top level or nested under visual_brief/brief/draft):
    hook / hook_text, on_screen_text / text_overlay / overlay_text,
    cta / cta_text, subject / visible_subjects / subjects, composition /
    focal_position, text_density, contrast, media_kind / layout, shot_list
    [{description, on_screen_text, subject}]. Unknown keys are ignored, not
    guessed at.
    """
    src = dict(expectation or {})
    for nest in ("visual_brief", "brief", "draft", "critique", "recommendation"):
        if isinstance(src.get(nest), dict):
            merged = dict(src[nest])
            merged.update({k: v for k, v in src.items() if k != nest})
            src = merged
    def first(*keys):
        for key in keys:
            if src.get(key) not in (None, "", []):
                return src[key]
        return None

    subjects = first("visible_subjects", "subjects", "subject")
    if isinstance(subjects, str):
        subjects = [subjects]
    shots = src.get("shot_list") or src.get("shots") or []
    return {
        "hook_text": first("hook_text", "hook", "opening_line", "first_line"),
        "text_overlay": first("on_screen_text", "text_overlay", "overlay_text", "cover_text"),
        "cta_text": first("cta_text", "cta"),
        "subjects": subjects or [],
        "focal_position": first("focal_position", "composition"),
        "text_density": first("text_density"),
        "contrast": first("contrast"),
        "media_kind": first("media_kind", "layout"),
        "shot_list": [s for s in shots if isinstance(s, dict)][:20],
        "transcript_text": first("transcript_text", "script", "caption"),
    }


def score_visual_match(expectation, vision, ocr):
    """Deterministic visual-match scoring from vision/OCR facts only.

    Elements: hook_frame, text_overlay, cta, subject, composition,
    text_density, contrast, media_kind, shot_list. An element is scored
    only when both an expectation and the required visual evidence exist;
    otherwise it is ``unavailable`` and excluded from the denominator,
    with coverage reported. Returns score=None when nothing is scorable.
    """
    exp = extract_expectations(expectation)
    vision_ok = vision.get("source") == "vision_model"
    ocr_ok = ocr.get("source") in {"local_ocr", "vision_model"}
    frames = vision["value"]["frames"] if vision_ok else []
    ocr_lines = ocr["value"]["ocr_text"] if ocr_ok else []
    first_frame_texts = []
    if frames:
        first_frame_texts = [t["text"] for t in frames[0]["facts"]["visible_text"]]
    if ocr_ok and ocr["value"]["per_frame"]:
        first_frame_texts.append(ocr["value"]["per_frame"][0]["text"])
    all_texts = ocr_lines + [t["text"] for f in frames for t in f["facts"]["visible_text"]]
    subjects_seen = vision["value"]["visible_subjects"] if vision_ok else []

    elements = {}

    def add(name, weight, score, basis, evidence=None, reason=None):
        if score is None:
            elements[name] = {"score": None, "status": "unavailable", "weight": weight,
                              "basis": basis, "reason": reason or "visual_evidence_absent"}
        else:
            elements[name] = {
                "score": round(score, 4), "weight": weight, "basis": basis,
                "status": "match" if score >= 0.8 else "partial" if score >= 0.4 else "miss",
                "evidence": evidence,
            }

    if exp["hook_text"]:
        if first_frame_texts:
            add("hook_frame", 2.0, _overlap(exp["hook_text"], first_frame_texts),
                "hook_text_vs_first_frame_visible_text", first_frame_texts[:3])
        elif vision_ok:
            # Hook frame exists but carries no visible text: presence only.
            add("hook_frame", 2.0, 0.0, "first_frame_has_no_visible_text", [])
        else:
            add("hook_frame", 2.0, None, "hook_frame", reason="no_vision_or_ocr_facts")
    if exp["text_overlay"]:
        if all_texts:
            add("text_overlay", 2.0, _overlap(exp["text_overlay"], all_texts),
                "overlay_text_vs_ocr_visible_text", all_texts[:5])
        else:
            add("text_overlay", 2.0, None, "text_overlay",
                reason="no_ocr_or_vision_text" if not (vision_ok or ocr_ok)
                else "no_visible_text_detected")
            if vision_ok or ocr_ok:
                elements["text_overlay"].update(score=0.0, status="miss")
    if exp["cta_text"]:
        cta_texts = vision["value"]["cta_texts"] if vision_ok else []
        pool = cta_texts + all_texts
        if pool:
            add("cta", 1.0, _overlap(exp["cta_text"], pool), "cta_vs_visible_text", pool[:3])
        else:
            add("cta", 1.0, None, "cta", reason="no_vision_or_ocr_facts")
    if exp["subjects"]:
        if vision_ok:
            per = [_overlap(s, subjects_seen) or 0.0 for s in exp["subjects"]]
            add("subject", 2.0, statistics.mean(per), "subjects_vs_visible_subjects",
                subjects_seen[:10])
        else:
            add("subject", 2.0, None, "subject", reason="vision_model_required_for_subjects")
    for name, field in (("composition", "focal_position"), ("text_density", "text_density"),
                        ("contrast", "contrast"), ("media_kind", "media_kind")):
        expected = exp[field]
        if not expected:
            continue
        if vision_ok:
            values = [f["facts"].get(field) for f in frames]
            known = [v for v in values if v and v != "unknown"]
            if known:
                add(name, 1.0, known.count(str(expected).lower()) / len(known),
                    f"{field}_match_share_across_frames", known)
            else:
                add(name, 1.0, None, name, reason=f"vision_{field}_unknown_all_frames")
        else:
            add(name, 1.0, None, name, reason="vision_model_required")
    if exp["shot_list"]:
        if vision_ok or ocr_ok:
            per_shot = []
            for shot in exp["shot_list"]:
                wanted = " ".join(str(shot.get(k, "")) for k in
                                  ("description", "on_screen_text", "subject", "text"))
                pool = all_texts + subjects_seen + [
                    obs for f in frames for obs in f["facts"].get("observations", [])
                ]
                per_shot.append(_overlap(wanted, pool) or 0.0)
            add("shot_list", 2.0, statistics.mean(per_shot),
                "shot_descriptions_vs_frame_facts_best_match", per_shot)
        else:
            add("shot_list", 2.0, None, "shot_list", reason="no_vision_or_ocr_facts")

    scored = {k: v for k, v in elements.items() if v["score"] is not None}
    total_weight = sum(v["weight"] for v in elements.values())
    scored_weight = sum(v["weight"] for v in scored.values())
    if not elements:
        return {"score": None, "status": "unavailable", "elements": {},
                "reason": "no_visual_expectations_in_draft_or_brief", "coverage": 0.0}
    if not scored:
        return {"score": None, "status": "unavailable", "elements": elements,
                "reason": "no_scorable_visual_elements", "coverage": 0.0}
    score = round(100 * sum(v["score"] * v["weight"] for v in scored.values()) / scored_weight, 2)
    return {
        "score": score,
        "status": "scored",
        "elements": elements,
        "coverage": round(scored_weight / total_weight, 4) if total_weight else 0.0,
        "elements_scored": len(scored),
        "elements_total": len(elements),
    }


def lexical_fallback(expectation, transcript_text):
    """Clearly-labelled NOT-visual fallback (transcript/caption overlap)."""
    exp = extract_expectations(expectation)
    wanted = " ".join(str(exp[k] or "") for k in ("hook_text", "text_overlay", "cta_text"))
    score = _overlap(wanted, [transcript_text]) if wanted and transcript_text else None
    return {
        "score": round(100 * score, 2) if score is not None else None,
        "method": "not_visual_lexical_fallback",
        "visual_execution_verified": False,
        "basis": "transcript_or_caption_token_overlap_only_pixels_not_examined",
    }


async def _resolve_video_path(db, user_id, *, upload_id=None, publication_id=None,
                              media_url=None, video_path=None, tmp_dir=None):
    """Return (path, acquisition_label, cleanup_path_or_None)."""
    if video_path:  # internal/tests only; never accepted from the API layer
        return Path(video_path), "local_file", None
    if upload_id:
        from app.api.deps import owned
        from app.models.engine import MediaUpload
        from app.services.engine_policy import aware
        from app.services.uploads import upload_path

        row = await owned(db, MediaUpload, upload_id, user_id)
        if not row.mime_type.startswith("video/"):
            raise AppError("UPLOAD_NOT_VIDEO", "Upload is not a video", 422)
        if aware(row.expires_at) <= now():
            raise AppError("UPLOAD_EXPIRED", "Upload expired", 410)
        return upload_path(row.storage_key), "creator_upload", None
    url, acquisition = media_url, "stored_media_url"
    if publication_id:
        from app.services.native_visual import native_manifest

        _pub, _account, manifest = await native_manifest(db, user_id, publication_id)
        videos = [a for a in manifest["assets"] if a.get("media_type") == "VIDEO"]
        if len(manifest["assets"]) != 1 or not videos or not videos[0].get("media_url"):
            raise AppError(
                "NATIVE_VIDEO_UNAVAILABLE",
                "Publication is not a single authorized video with a media URL; "
                "use carousel children analysis for albums",
                409,
            )
        url, acquisition = videos[0]["media_url"], "official_meta_native_manifest"
    if url:
        stream, mime, source = await fetch_approved_media(url, video=True)
        suffix = ".mov" if mime == "video/quicktime" else ".mp4"
        target = Path(tmp_dir) / f"fetched{suffix}"
        target.write_bytes(stream.getvalue())
        return target, f"{acquisition}:{source}", target
    raise AppError(
        "MEDIA_SOURCE_REQUIRED",
        "Supply upload_id, publication_id (official native), or a stored approved media_url",
        422,
    )


async def visual_execution_score(
    db, user_id, expectation, *, feature="F040", upload_id=None, publication_id=None,
    media_url=None, video_path=None, transcript_text=None, transcript_segments=None,
    allow_external=False, idea_id=None, persist=True,
):
    """F013/F040 end-to-end: frames -> vision/OCR -> deterministic match.

    ``feature`` is F013 (draft critique vs published) or F040 (recommendation
    execution vs brief); the visual pipeline is identical, the expectation
    source differs. Without vision/OCR evidence the result is an honest
    unavailable visual score plus a labelled not-visual lexical fallback
    when transcript text is available.
    """
    if feature not in {"F013", "F040"}:
        raise AppError("INVALID_FEATURE", "feature must be F013 or F040", 422)
    with tempfile.TemporaryDirectory(prefix="pivot-visual-exec-") as tmp:
        try:
            path, acquisition, _cleanup = await _resolve_video_path(
                db, user_id, upload_id=upload_id, publication_id=publication_id,
                media_url=media_url, video_path=video_path, tmp_dir=tmp,
            )
        except AppError as exc:
            result = {
                "feature": feature, "status": "unavailable", "reason": exc.code,
                "visual_execution_score": None, "visual_execution_verified": False,
                "method": "deterministic_visual_match_v1",
                "fallback": lexical_fallback(expectation, transcript_text),
                "idea_id": idea_id,
            }
            if persist and db is not None:
                saved = await cm.save_record(
                    db, user_id, "v4_visual_execution", f"{feature}:{idea_id or 'adhoc'}",
                    result, status="unavailable")
                result["record_id"] = saved.id
            return result
        analysis = await analyze_video_enriched(
            db, user_id, path, transcript_segments=transcript_segments,
            allow_external=allow_external, acquisition=acquisition,
        )
    components = analysis.get("components", {})
    vision = components.get("vision", unavailable("vision_not_run"))
    ocr = components.get("ocr", unavailable("ocr_not_run"))
    match = score_visual_match(expectation, vision, ocr)
    verified = match["score"] is not None and analysis.get("visual_verified", False)
    result = {
        "feature": feature,
        "status": "scored" if match["score"] is not None else "unavailable",
        "visual_execution_score": match["score"],
        "visual_execution_verified": bool(verified),
        "verification_basis": analysis.get("visual_verification_basis"),
        "method": "deterministic_visual_match_v1",
        "coverage": match.get("coverage", 0.0),
        "elements": match.get("elements", {}),
        "reason": match.get("reason"),
        "acquisition": acquisition,
        "analysis_coverage": analysis.get("coverage"),
        "frames": components.get("frames"),
        "ocr_source": ocr.get("source"),
        "vision_source": vision.get("source"),
        "fallback": lexical_fallback(expectation, transcript_text)
        if match["score"] is None else None,
        "idea_id": idea_id,
        "confidence_calibrated": False,
        "note": "Visual score covers only elements with both an expectation and "
        "visual evidence; coverage states the scored share.",
    }
    if persist and db is not None:
        saved = await cm.save_record(
            db, user_id, "v4_visual_execution", f"{feature}:{idea_id or 'adhoc'}",
            result, status=result["status"], numeric_value=match["score"])
        result["record_id"] = saved.id
    return result


async def draft_visual_execution(db, user_id, draft, **kwargs):
    """F013: visual execution of the draft critique against the published cut."""
    return await visual_execution_score(db, user_id, draft, feature="F013", **kwargs)


async def brief_visual_execution(db, user_id, brief, **kwargs):
    """F040: visual execution match of the published cut against the brief."""
    return await visual_execution_score(db, user_id, brief, feature="F040", **kwargs)


# --------------------------------------------------------------------------- #
# F058: batch analysis of every accessible baseline video (beyond uploads)
# --------------------------------------------------------------------------- #
_VIDEO_FORMATS = {"reel", "video", "reels", "clip", "short"}


def _candidate_access(data, *, publication_id=None):
    data = data or {}
    if data.get("upload_id"):
        return {"kind": "creator_upload", "upload_id": data["upload_id"]}
    locator = extract_media_locator(data)
    if locator:
        kind = classify_media_url(locator["url"])
        if kind == "meta_cdn":
            return {"kind": "stored_meta_cdn_url", "media_url": locator["url"],
                    "field": locator["field"]}
        if kind == "apify_host":
            settings = get_settings()
            gated = bool(settings.apify_effective and settings.apify_include_downloaded_video)
            return {"kind": "apify_downloaded_url" if gated else "apify_download_gated_off",
                    "media_url": locator["url"], "field": locator["field"]}
        return {"kind": "untrusted_stored_url", "field": locator["field"]}
    if publication_id:
        return {"kind": "official_meta_native_manifest", "publication_id": publication_id}
    return {"kind": "none"}


async def enumerate_baseline_candidates(db, user_id, *, limit=50, lanes=("own",)):
    """Enumerate accessible baseline videos from stored evidence.

    Sources: SourceEvidence, PlatformContent, Publication (own baseline),
    and creator video MediaUploads. Deduplicated by external/platform id.
    Each candidate states its approved access path or ``none`` — inaccessible
    videos are listed honestly, never silently dropped or fabricated.
    """
    from app.models.engine import MediaUpload, Publication, SourceEvidence
    from app.models.platform import PlatformContent

    limit = max(1, min(100, int(limit)))
    candidates, seen = [], set()

    def add(candidate):
        key = candidate.get("external_id") or candidate["candidate_id"]
        if key in seen or len(candidates) >= limit:
            return
        seen.add(key)
        candidates.append(candidate)

    evidence = (await db.scalars(
        select(SourceEvidence).where(SourceEvidence.user_id == user_id,
                                     SourceEvidence.lane.in_(list(lanes)))
        .order_by(SourceEvidence.observed_at.desc()).limit(limit * 2)
    )).all()
    for row in evidence:
        fmt = str(row.format or (row.data or {}).get("format") or "").lower()
        if fmt and fmt not in _VIDEO_FORMATS and "video" not in fmt and "reel" not in fmt:
            continue
        data = row.data or {}
        add({
            "candidate_id": f"source_evidence:{row.id}",
            "origin_table": "source_evidence", "external_id": row.external_id,
            "platform": row.platform, "lane": row.lane, "format": row.format,
            "access": _candidate_access(data, publication_id=data.get("publication_id")),
            "transcript": data.get("transcript"),
            "source": "stored_evidence",
        })
    content = (await db.scalars(
        select(PlatformContent).where(PlatformContent.user_id == user_id,
                                      PlatformContent.lane.in_(list(lanes)))
        .order_by(PlatformContent.updated_at.desc()).limit(limit * 2)
    )).all()
    for row in content:
        fmt = str(row.format or "").lower()
        if fmt and fmt not in _VIDEO_FORMATS and "video" not in fmt and "reel" not in fmt:
            continue
        data = row.data or {}
        add({
            "candidate_id": f"platform_content:{row.id}",
            "origin_table": "platform_content", "external_id": row.external_id,
            "platform": row.platform, "lane": row.lane, "format": row.format,
            "source_path": row.source_path, "stored_coverage": row.coverage,
            "access": _candidate_access(data, publication_id=data.get("publication_id")),
            "transcript": data.get("transcript"),
            "source": "stored_evidence",
        })
    publications = (await db.scalars(
        select(Publication).where(Publication.user_id == user_id)
        .order_by(Publication.published_at.desc()).limit(limit)
    )).all()
    for row in publications:
        data = row.data or {}
        fmt = str(data.get("format") or "").lower()
        if fmt and fmt not in _VIDEO_FORMATS and "video" not in fmt and "reel" not in fmt:
            continue
        access = _candidate_access(data, publication_id=row.id if row.verified else None)
        if not row.verified and access["kind"] == "none":
            access = {"kind": "publication_unverified"}
        add({
            "candidate_id": f"publication:{row.id}",
            "origin_table": "publications", "external_id": row.platform_post_id,
            "platform": "instagram", "lane": "own", "format": data.get("format"),
            "verified": row.verified, "access": access,
            "transcript": data.get("transcript"), "source": "stored_evidence",
        })
    uploads = (await db.scalars(
        select(MediaUpload).where(MediaUpload.user_id == user_id,
                                  MediaUpload.mime_type.like("video/%"),
                                  MediaUpload.expires_at > now())
        .order_by(MediaUpload.created_at.desc()).limit(limit)
    )).all()
    for row in uploads:
        add({
            "candidate_id": f"media_upload:{row.id}",
            "origin_table": "media_uploads", "external_id": None,
            "platform": None, "lane": "own", "format": "video",
            "access": {"kind": "creator_upload", "upload_id": row.id},
            "transcript": None, "source": "creator_supplied",
        })
    return candidates[:limit]


async def _analyze_candidate(db, user_id, candidate, *, allow_external=False, max_frames=12):
    access = candidate.get("access") or {"kind": "none"}
    kind = access.get("kind")
    base = {"candidate_id": candidate["candidate_id"],
            "external_id": candidate.get("external_id"),
            "origin_table": candidate.get("origin_table"), "access_kind": kind}
    if kind in {"none", "publication_unverified", "untrusted_stored_url",
                "apify_download_gated_off"}:
        reason = {
            "none": "no_approved_media_path_in_stored_evidence",
            "publication_unverified": "publication_ownership_unverified_official_path_blocked",
            "untrusted_stored_url": "stored_url_not_on_approved_host_allowlist",
            "apify_download_gated_off": "apify_downloaded_video_gate_off",
        }[kind]
        return {**base, "status": "unavailable", "coverage": "none", "reason": reason}
    segments = None
    if candidate.get("transcript"):
        segments = [{"start_seconds": 0, "end_seconds": 0, "text": candidate["transcript"]}]
    try:
        with tempfile.TemporaryDirectory(prefix="pivot-baseline-") as tmp:
            path, acquisition, _ = await _resolve_video_path(
                db, user_id,
                upload_id=access.get("upload_id"),
                publication_id=access.get("publication_id"),
                media_url=access.get("media_url"),
                tmp_dir=tmp,
            )
            analysis = await analyze_video_enriched(
                db, user_id, path, transcript_segments=segments,
                allow_external=allow_external, max_frames=max_frames,
                acquisition=acquisition,
            )
    except AppError as exc:
        return {**base, "status": "unavailable", "coverage": "none", "reason": exc.code}
    except Exception as exc:  # partial failure stays per-video honest
        return {**base, "status": "unavailable", "coverage": "none",
                "reason": f"analysis_failed:{type(exc).__name__}"}
    saved = await cm.save_record(
        db, user_id, "media_visual_analysis", candidate["candidate_id"],
        {"feature": "F058", **base, **analysis}, status=analysis["status"])
    return {**base, "status": analysis["status"], "coverage": analysis["coverage"],
            "record_id": saved.id, "visual_verified": analysis.get("visual_verified", False)}


async def analyze_baseline_videos(db, user_id, *, limit=20, allow_external=False,
                                  concurrency=None, candidate_ids=None, lanes=("own",)):
    """F058 batch: enumerate -> bounded-concurrency analysis -> coverage.

    Each candidate runs on its own DB session (shared AsyncSession is not
    concurrency-safe); if the session factory is unavailable the batch falls
    back to sequential execution on the caller's session and says so.
    """
    candidates = await enumerate_baseline_candidates(db, user_id, limit=limit, lanes=lanes)
    if candidate_ids:
        wanted = set(candidate_ids)
        candidates = [c for c in candidates if c["candidate_id"] in wanted]
    bound = max_concurrency(concurrency)
    semaphore = asyncio.Semaphore(bound)
    factory = None
    try:
        from app.db.session import Session

        factory = Session
    except Exception:
        factory = None

    async def run(candidate):
        async with semaphore:
            if factory is not None:
                async with factory() as session:
                    return await _analyze_candidate(
                        session, user_id, candidate, allow_external=allow_external)
            return await _analyze_candidate(db, user_id, candidate,
                                            allow_external=allow_external)

    if factory is not None:
        results = await asyncio.gather(*(run(c) for c in candidates))
        execution = f"bounded_concurrency_{bound}_own_session_per_candidate"
    else:
        results = [await run(c) for c in candidates]
        execution = "sequential_session_factory_unavailable"
    counts = Counter(r["coverage"] for r in results)
    payload = {
        "feature": "F058",
        "requested": len(results),
        "results": list(results),
        "coverage_counts": {k: counts.get(k, 0) for k in ("full", "partial", "none")},
        "execution": execution,
        "note": "Every enumerated baseline video is reported; inaccessible ones "
        "stay coverage=none with a reason (partial failure is honest).",
    }
    saved = await cm.save_record(
        db, user_id, "media_visual_batch", "baseline_v4", payload,
        status="complete" if results and counts.get("none", 0) == 0 else "partial")
    return {"record_id": saved.id, **payload}


# --------------------------------------------------------------------------- #
# F064: ordered carousel children incl. video children without upload_id
# --------------------------------------------------------------------------- #
async def _analyze_image_child(db, user_id, child, *, allow_external, total):
    entry = {"position": child.get("position"), "media_type": "IMAGE"}
    classification = cm.classify_slide(child, position=child.get("position"), total=total)
    entry["classification"] = classification
    path, acquisition, tmp = None, None, None
    try:
        if child.get("upload_id"):
            from app.api.deps import owned
            from app.models.engine import MediaUpload
            from app.services.uploads import upload_path

            row = await owned(db, MediaUpload, child["upload_id"], user_id)
            path, acquisition = upload_path(row.storage_key), "creator_upload"
        elif child.get("media_url"):
            stream, mime, source = await fetch_approved_media(child["media_url"], video=False)
            tmp = tempfile.TemporaryDirectory(prefix="pivot-child-")
            path = Path(tmp.name) / ("child.png" if mime == "image/png" else "child.jpg")
            path.write_bytes(stream.getvalue())
            acquisition = f"stored_media_url:{source}"
        if path is None:
            entry.update(status="classified", analysis=unavailable("image_media_not_supplied"))
            return entry
        frames = [{"index": 0, "path": str(path), "timestamp_seconds": 0.0}]
        vision = await cm.vision_frame_facts(db, user_id, frames, allow_external)
        ocr = await ocr_frames(frames, vision)
        entry.update(
            status="complete" if vision["source"] == "vision_model" else "partial",
            acquisition=acquisition,
            analysis={"vision": vision, "ocr": ocr,
                      "actions": actions_from_vision(vision)},
        )
        return entry
    except AppError as exc:
        entry.update(status="unavailable", analysis=unavailable(exc.code))
        return entry
    finally:
        if tmp is not None:
            tmp.cleanup()


async def _analyze_video_child(db, user_id, child, *, allow_external):
    entry = {"position": child.get("position"), "media_type": "VIDEO"}
    try:
        with tempfile.TemporaryDirectory(prefix="pivot-child-") as tmp:
            path, acquisition, _ = await _resolve_video_path(
                db, user_id, upload_id=child.get("upload_id"),
                media_url=child.get("media_url"), tmp_dir=tmp)
            analysis = await analyze_video_enriched(
                db, user_id, path, allow_external=allow_external, max_frames=12,
                acquisition=acquisition)
        entry.update(status=analysis["status"], acquisition=acquisition, analysis=analysis)
    except AppError as exc:
        entry.update(status="unavailable", analysis=unavailable(exc.code))
    return entry


async def carousel_children_v4(db, user_id, children=None, *, publication_id=None,
                               expected_count=None, allow_external=False):
    """F064: ordered children; video children analysed from the official
    native manifest (publication_id) or a stored approved media_url, with no
    upload_id required. Order and missing positions are preserved/reported.
    """
    order_basis = "creator_supplied_positions"
    if publication_id:
        from app.services.native_visual import native_manifest

        _pub, _account, manifest = await native_manifest(db, user_id, publication_id)
        children = [
            {"position": a["position"], "media_type": a.get("media_type", "IMAGE"),
             "media_url": a.get("media_url"), "native_child_id": str(a.get("id"))}
            for a in manifest["assets"]
        ]
        expected_count = expected_count or len(children)
        order_basis = manifest.get("order_basis", "provider_children_response_order")
        if not manifest["complete"]:
            payload = {
                "feature": "F064", "status": "provider_listing_incomplete",
                "expected_count": expected_count, "provided_count": len(children),
                "missing_positions": [], "complete": False, "children": children,
                "order_basis": order_basis,
                "note": "Provider children listing incomplete; no sequence conclusions.",
            }
            saved = await cm.save_record(db, user_id, "carousel_children", "carousel_v4",
                                         payload, status="partial")
            return {"record_id": saved.id, **payload}
    children = sorted(children or [], key=lambda c: c.get("position", 0))
    total = expected_count or len(children)
    present = {c.get("position") for c in children}
    missing = sorted(set(range(1, total + 1)) - present)
    out = []
    for child in children:
        if str(child.get("media_type", "IMAGE")).upper() == "VIDEO":
            entry = await _analyze_video_child(db, user_id, child,
                                               allow_external=allow_external)
        else:
            entry = await _analyze_image_child(db, user_id, child,
                                               allow_external=allow_external, total=total)
        if child.get("native_child_id"):
            entry["native_child_id"] = child["native_child_id"]
        out.append(entry)
    roles = [
        (e.get("classification") or {}).get("features", {}).get("role", {}).get("value")
        or ("video" if e["media_type"] == "VIDEO" else "unknown")
        for e in out
    ]
    payload = {
        "feature": "F064",
        "expected_count": total,
        "provided_count": len(children),
        "missing_positions": missing,
        "complete": not missing and len(children) == total
        and all(e["status"] != "unavailable" for e in out),
        "children": out,
        "sequence_roles": roles,
        "order_basis": order_basis,
        "note": "Order preserved; missing/unavailable children are reported, not filled.",
    }
    saved = await cm.save_record(
        db, user_id, "carousel_children", "carousel_v4", payload,
        status="complete" if payload["complete"] else "partial")
    return {"record_id": saved.id, **payload}
