"""Slice E completion: visual/media/carousel/story (F058, F065, F011, F032,
F059, F064, F095, F096, F105, F108, F109, F110).

Honesty contract: every derived fact carries ``source`` in
{vision_model, ffmpeg_scene, heuristic, creator_supplied, unavailable}.
No visual fact is invented: without ffmpeg / a video file / a vision key the
relevant component is an explicit ``unavailable`` marker, and deterministic
local fallbacks are labelled ``heuristic``. Persistence is CompletionRecord.
"""

from __future__ import annotations

import hashlib
import html
import math
import re
import shutil
import statistics
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timezone
from enum import Enum
from itertools import combinations
from pathlib import Path

from sqlalchemy import select

from app.core.config import get_settings
from app.models.completion import CompletionRecord
from app.models.entities import now

MAX_FRAMES = 24
MAX_VISION_FRAMES = 6
FFMPEG_TIMEOUT = 90


# --------------------------------------------------------------------------- #
# Enums (F065) + fact helper
# --------------------------------------------------------------------------- #
class SlideRole(str, Enum):
    HOOK = "hook"
    PROBLEM = "problem"
    TEACH = "teach"
    EXAMPLE = "example"
    PROOF = "proof"
    TRANSITION = "transition"
    PAYOFF = "payoff"
    CTA = "cta"
    UNKNOWN = "unknown"


class TextDensity(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    UNKNOWN = "unknown"


class ContrastLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    UNKNOWN = "unknown"


class FocalPosition(str, Enum):
    LEFT = "left"
    CENTER = "center"
    RIGHT = "right"
    FULL_FRAME = "full_frame"
    MULTIPLE = "multiple"
    UNKNOWN = "unknown"


class SlidePurpose(str, Enum):
    TEACH = "teach"
    ANNOUNCE = "announce"
    PROMOTE = "promote"
    STORY = "story"
    ENTERTAIN = "entertain"
    UNKNOWN = "unknown"


class LayoutKind(str, Enum):
    TEXT_ONLY = "text_only"
    PHOTO = "photo"
    POSTER = "poster"
    SCREENSHOT = "screenshot"
    ILLUSTRATION = "illustration"
    MIXED = "mixed"
    VIDEO = "video"
    UNKNOWN = "unknown"


class CtaPlacement(str, Enum):
    FIRST = "first"
    MIDDLE = "middle"
    LAST = "last"
    NONE = "none"
    UNKNOWN = "unknown"


CAROUSEL_FEATURE_ENUMS = {
    "role": SlideRole,
    "text_density": TextDensity,
    "contrast": ContrastLevel,
    "focal_position": FocalPosition,
    "purpose": SlidePurpose,
    "layout": LayoutKind,
    "cta_placement": CtaPlacement,
}


def fact(value, source, **extra):
    assert source in {
        "vision_model",
        "ffmpeg_scene",
        "heuristic",
        "creator_supplied",
        "unavailable",
        # v4 slice C source labels
        "local_ocr",
        "official_meta",
        "apify_download",
        "stored_evidence",
    }
    return {"value": value, "source": source, **extra}


def unavailable(reason):
    return {"value": None, "source": "unavailable", "reason": reason}


async def save_record(
    db, user_id, kind, key, payload, status="active", origin="creator_owned", numeric_value=None
):
    row = CompletionRecord(
        user_id=user_id,
        kind=kind,
        key=str(key)[:200],
        status=status,
        origin=origin,
        payload=payload,
        numeric_value=numeric_value,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


def record_view(row):
    return {
        "id": row.id,
        "kind": row.kind,
        "key": row.key,
        "status": row.status,
        "origin": row.origin,
        "numeric_value": row.numeric_value,
        "payload": row.payload,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def list_records(db, user_id, kind, limit=50):
    rows = (
        await db.scalars(
            select(CompletionRecord)
            .where(CompletionRecord.user_id == user_id, CompletionRecord.kind == kind)
            .order_by(CompletionRecord.created_at.desc())
            .limit(min(limit, 200))
        )
    ).all()
    return [record_view(r) for r in rows]


# --------------------------------------------------------------------------- #
# F058/F059: ffmpeg frame extraction, scene cuts, pacing, vision (env-gated)
# --------------------------------------------------------------------------- #
def resolve_ffmpeg(settings=None):
    settings = settings or get_settings()
    exe = shutil.which(settings.ffmpeg_path) or (
        settings.ffmpeg_path if Path(settings.ffmpeg_path).is_file() else None
    )
    if not exe and settings.ffmpeg_path == "ffmpeg":
        try:
            import imageio_ffmpeg

            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            exe = None
    return exe


def _run(cmd, timeout=FFMPEG_TIMEOUT):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def probe_duration(exe, path):
    """Duration from `ffmpeg -i` stderr; None if unparseable (never guessed)."""
    try:
        out = _run([exe, "-nostdin", "-i", str(path)], timeout=30).stderr
    except (subprocess.TimeoutExpired, OSError):
        return None
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", out)
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def parse_scene_cuts(stderr):
    """Parse showinfo pts_time lines emitted after scene-select filter."""
    cuts = []
    for m in re.finditer(r"pts_time:([0-9]+(?:\.[0-9]+)?)", stderr or ""):
        t = round(float(m.group(1)), 3)
        if t > 0.05 and (not cuts or t - cuts[-1] > 0.2):
            cuts.append(t)
    return cuts


def detect_scene_cuts(exe, path, threshold=0.4):
    base = [
        exe,
        "-nostdin",
        "-v",
        "info",
        "-i",
        str(path),
        "-an",
        "-vf",
        f"select='gt(scene,{threshold})',showinfo",
    ]
    try:
        # FFmpeg 5+ prefers -fps_mode; older builds only understand -vsync.
        # Try the modern flag first, then retain compatibility with the older
        # Linux images used by the production worker.
        proc = _run(base + ["-fps_mode", "vfr", "-f", "null", "-"])
        if proc.returncode and "Unrecognized option 'fps_mode'" in (proc.stderr or ""):
            proc = _run(base + ["-vsync", "vfr", "-f", "null", "-"])
    except (subprocess.TimeoutExpired, OSError):
        return None
    return parse_scene_cuts(proc.stderr)


def extract_frames(exe, path, out_dir, duration, max_frames=MAX_FRAMES):
    """Bounded evenly-spaced JPEG frames. Returns list of dicts (no pixels kept
    beyond the caller's temp dir)."""
    max_frames = max(1, min(int(max_frames), MAX_FRAMES))
    fps = max_frames / duration if duration and duration > 0 else 1.0
    pattern = str(Path(out_dir) / "frame_%03d.jpg")
    try:
        proc = _run(
            [
                exe,
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-i",
                str(path),
                "-an",
                "-vf",
                f"fps={fps:.6f},scale='min(640,iw)':-2",
                "-frames:v",
                str(max_frames),
                "-q:v",
                "4",
                pattern,
            ]
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    frames = []
    for i, p in enumerate(sorted(Path(out_dir).glob("frame_*.jpg"))):
        data = p.read_bytes()
        if not data:
            continue
        frames.append(
            {
                "index": i,
                "path": str(p),
                "timestamp_seconds": round(i / fps, 3) if fps else None,
                "timestamp_basis": "even_sampling_estimate",
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return frames


_CTA_RE = re.compile(
    r"\b(follow|subscribe|comment|save|share|link in bio|dm me|"
    r"sign up|download|join|tap|click|check (?:out|the link))\b",
    re.I,
)
_HOOK_RE = re.compile(
    r"(\?|stop|never|nobody|secret|mistake|how to|why|"
    r"\d+\s+(?:ways|tips|things|reasons))",
    re.I,
)


def transcript_facts(segments):
    """Hook/CTA/payoff/pacing from supplied transcript timestamps (heuristic)."""
    segs = [s for s in (segments or []) if str(s.get("text", "")).strip()]
    if not segs:
        return {
            k: unavailable("no_transcript_segments_supplied")
            for k in ("hook", "cta", "payoff", "speech_pacing")
        }
    first, last = segs[0], segs[-1]
    cta = next((s for s in reversed(segs) if _CTA_RE.search(s["text"])), None)
    words = sum(len(s["text"].split()) for s in segs)
    span = max(0.0, float(last.get("end_seconds") or 0) - float(first.get("start_seconds") or 0))
    pauses = [
        max(0.0, float(b.get("start_seconds") or 0) - float(a.get("end_seconds") or 0))
        for a, b in zip(segs, segs[1:])
    ]
    return {
        "hook": fact(
            {
                "text": first["text"].strip()[:500],
                "start_seconds": first.get("start_seconds"),
                "pattern_match": bool(_HOOK_RE.search(first["text"])),
            },
            "heuristic",
            basis="first_transcript_segment",
        ),
        "cta": fact(
            {"text": cta["text"].strip()[:500], "start_seconds": cta.get("start_seconds")},
            "heuristic",
            basis="cta_phrase_match",
        )
        if cta
        else fact(None, "heuristic", basis="no_cta_phrase_in_transcript"),
        "payoff": fact(
            {"text": last["text"].strip()[:500], "start_seconds": last.get("start_seconds")},
            "heuristic",
            basis="final_transcript_segment_not_verified_payoff",
        ),
        "speech_pacing": fact(
            {
                "words": words,
                "span_seconds": round(span, 3),
                "words_per_minute": round(words * 60 / span, 1) if span > 0 else None,
                "mean_pause_seconds": round(statistics.mean(pauses), 3) if pauses else None,
                "segment_count": len(segs),
            },
            "heuristic",
            basis="transcript_timestamps",
        ),
    }


def pacing_facts(duration, cuts):
    if duration is None or cuts is None:
        return unavailable("duration_or_scene_detection_unavailable")
    bounds = [0.0, *cuts, duration]
    shots = [round(b - a, 3) for a, b in zip(bounds, bounds[1:]) if b > a]
    return fact(
        {
            "scene_cut_timestamps": cuts,
            "shot_count": len(shots),
            "cuts_per_minute": round(len(cuts) * 60 / duration, 2) if duration else None,
            "mean_shot_seconds": round(statistics.mean(shots), 3) if shots else None,
            "median_shot_seconds": round(statistics.median(shots), 3) if shots else None,
            "longest_shot_seconds": max(shots) if shots else None,
        },
        "ffmpeg_scene",
        basis="ffmpeg_scene_select_threshold_0.4",
    )


def vision_configured(settings=None):
    s = settings or get_settings()
    key = s.openrouter_api_key if s.llm_provider == "openrouter" else s.openai_api_key
    return bool(key and key.get_secret_value())


async def vision_frame_facts(db, user_id, frames, allow_external):
    """Reuse existing vision client pattern (LLMClient + ImageFacts prompt).
    Env/key-gated; any failure is an honest unavailable, never fabricated."""
    if not allow_external:
        return unavailable("external_analysis_not_consented")
    if not vision_configured():
        return unavailable("vision_model_key_not_configured")
    if not frames:
        return unavailable("no_frames_extracted")
    try:
        from app.schemas.vision import ImageFacts
        from app.services.llm import LLMClient
        from app.services.vision import prepare_image

        client = LLMClient(db, user_id)
        per_frame = []
        for frame in frames[:MAX_VISION_FRAMES]:
            prepared = prepare_image(frame["path"])
            descriptor = {k: prepared[k] for k in ("asset_key", "width", "height")}
            result = await client.generate(
                "image_facts", descriptor, ImageFacts, images=[{"data_url": prepared["data_url"]}]
            )
            facts = ImageFacts.model_validate(result.model_dump(), context={"source": descriptor})
            per_frame.append(
                {"timestamp_seconds": frame["timestamp_seconds"], "facts": facts.model_dump()}
            )
        ocr = [t["text"] for f in per_frame for t in f["facts"]["visible_text"]]
        return fact(
            {
                "frames": per_frame,
                "ocr_text": ocr,
                "visible_subjects": sorted(
                    {s for f in per_frame for s in f["facts"]["visible_subjects"]}
                ),
                "cta_texts": [f["facts"]["cta_text"] for f in per_frame if f["facts"]["cta_text"]],
            },
            "vision_model",
            basis="image_facts_prompt_on_extracted_frames",
            frames_analysed=len(per_frame),
        )
    except Exception as exc:  # provider/validation failure: label, don't invent
        return unavailable(f"vision_call_failed:{type(exc).__name__}")


async def analyze_video_path(
    db,
    user_id,
    path,
    *,
    transcript_segments=None,
    allow_external=False,
    max_frames=MAX_FRAMES,
    settings=None,
):
    """Full local pipeline for one video file (F058/F059).

    v4: delegates to v4_media.analyze_video_enriched (local tesseract OCR ->
    vision OCR -> honest unavailable; structured actions; ffmpeg scenes).
    """
    from app.services.v4_media import analyze_video_enriched

    return await analyze_video_enriched(
        db,
        user_id,
        path,
        transcript_segments=transcript_segments,
        allow_external=allow_external,
        max_frames=max_frames,
        settings=settings,
    )


async def analyze_upload(
    db, user_id, upload_id, *, transcript_segments=None, allow_external=False, max_frames=MAX_FRAMES
):
    from app.api.deps import owned
    from app.models.engine import MediaUpload
    from app.services.engine_policy import aware
    from app.services.uploads import upload_path

    row = await owned(db, MediaUpload, upload_id, user_id)
    if not row.mime_type.startswith("video/"):
        result = {
            "status": "unavailable",
            "coverage": "none",
            "reason": "upload_is_not_video",
            "mime_type": row.mime_type,
        }
    elif aware(row.expires_at) <= now():
        result = {"status": "unavailable", "coverage": "none", "reason": "upload_expired"}
    else:
        result = await analyze_video_path(
            db,
            user_id,
            upload_path(row.storage_key),
            transcript_segments=transcript_segments,
            allow_external=allow_external,
            max_frames=max_frames,
        )
    result.update(upload_id=row.id, feature="F058/F059")
    saved = await save_record(
        db, user_id, "media_visual_analysis", row.id, result, status=result["status"]
    )
    return {"record_id": saved.id, **result}


async def analyze_baseline_batch(db, user_id, upload_ids, *, allow_external=False, max_frames=12):
    """F058 batch over accessible baseline videos with coverage states."""
    results = []
    for uid_ in list(upload_ids)[:50]:
        try:
            r = await analyze_upload(
                db, user_id, uid_, allow_external=allow_external, max_frames=max_frames
            )
        except Exception as exc:
            r = {
                "upload_id": uid_,
                "status": "unavailable",
                "coverage": "none",
                "reason": getattr(exc, "code", type(exc).__name__),
            }
        results.append(
            {
                "upload_id": uid_,
                "status": r["status"],
                "coverage": r.get("coverage", "none"),
                "record_id": r.get("record_id"),
            }
        )
    counts = Counter(r["coverage"] for r in results)
    payload = {
        "feature": "F058",
        "requested": len(results),
        "results": results,
        "coverage_counts": {k: counts.get(k, 0) for k in ("full", "partial", "none")},
        "note": "Only supplied/accessible uploads are analysed; "
        "inaccessible baseline videos stay coverage=none.",
    }
    saved = await save_record(
        db,
        user_id,
        "media_visual_batch",
        "baseline",
        payload,
        status="complete" if counts.get("none", 0) == 0 else "partial",
    )
    return {"record_id": saved.id, **payload}


# --------------------------------------------------------------------------- #
# F065 carousel enums / calibration / contrast / conjunctions; F064/F096
# --------------------------------------------------------------------------- #
def classify_slide(slide, position=None, total=None):
    """Deterministic enum classification from supplied/vision slide facts."""
    text = " ".join(
        str(slide.get(k, "")) for k in ("visible_text", "text", "caption", "cta_text")
    ).strip()
    words = len(text.split())
    role_in = str(slide.get("role", "")).lower()
    if role_in in {r.value for r in SlideRole} and role_in != "unknown":
        role, basis = SlideRole(role_in), "creator_supplied"
    elif _CTA_RE.search(text):
        role, basis = SlideRole.CTA, "heuristic"
    elif position == 1:
        role, basis = SlideRole.HOOK, "heuristic"
    elif total and position == total:
        role, basis = SlideRole.PAYOFF, "heuristic"
    elif "?" in text:
        role, basis = SlideRole.PROBLEM, "heuristic"
    else:
        role, basis = SlideRole.TEACH, "heuristic"

    def enum_or(field, enum, default):
        v = str(slide.get(field, "")).lower()
        return (
            (enum(v), "creator_supplied")
            if v in {e.value for e in enum}
            else (default, "heuristic")
        )

    density, d_src = enum_or(
        "text_density",
        TextDensity,
        TextDensity.LOW if words <= 12 else TextDensity.MEDIUM if words <= 35 else TextDensity.HIGH,
    )
    contrast, c_src = enum_or("contrast", ContrastLevel, ContrastLevel.UNKNOWN)
    focal, f_src = enum_or("focal_position", FocalPosition, FocalPosition.UNKNOWN)
    purpose, p_src = enum_or(
        "purpose",
        SlidePurpose,
        SlidePurpose.PROMOTE if role == SlideRole.CTA else SlidePurpose.TEACH,
    )
    layout, l_src = enum_or(
        "layout",
        LayoutKind,
        LayoutKind.VIDEO
        if slide.get("media_type") == "VIDEO"
        else LayoutKind.TEXT_ONLY
        if words and not slide.get("has_image")
        else LayoutKind.UNKNOWN,
    )
    cta_place = (
        (
            CtaPlacement.FIRST
            if position == 1
            else CtaPlacement.LAST
            if total and position == total
            else CtaPlacement.MIDDLE
        )
        if role == SlideRole.CTA
        else CtaPlacement.NONE
    )
    fields = {
        "role": (role, basis),
        "text_density": (density, d_src),
        "contrast": (contrast, c_src),
        "focal_position": (focal, f_src),
        "purpose": (purpose, p_src),
        "layout": (layout, l_src),
        "cta_placement": (cta_place, "heuristic"),
    }
    return {
        "position": position,
        "features": {k: fact(v.value, s) for k, (v, s) in fields.items()},
        "word_count": words,
    }


def calibrate_features(examples):
    """examples: [{predicted:{field:value,confidence?}, gold:{field:value}}]"""
    fields = sorted({f for e in examples for f in e.get("gold", {})})
    per_field, bins = {}, defaultdict(lambda: [0, 0])
    for field in fields:
        pairs = [
            (e["predicted"].get(field), e["gold"][field])
            for e in examples
            if field in e.get("gold", {})
        ]
        correct = sum(1 for p, g in pairs if p == g)
        confusion = Counter(f"{g}->{p}" for p, g in pairs if p != g)
        per_field[field] = {
            "n": len(pairs),
            "accuracy": round(correct / len(pairs), 4) if pairs else None,
            "confusion": dict(confusion.most_common(10)),
            "calibrated": len(pairs) >= 30,
        }
    for e in examples:
        conf = e.get("predicted", {}).get("confidence")
        gold = e.get("gold", {})
        if isinstance(conf, (int, float)) and gold:
            b = min(9, int(max(0.0, min(1.0, conf)) * 10))
            bins[b][1] += 1
            bins[b][0] += int(all(e["predicted"].get(k) == v for k, v in gold.items()))
    return {
        "feature": "F065",
        "n_examples": len(examples),
        "per_field": per_field,
        "confidence_bins": {
            f"{b / 10:.1f}-{(b + 1) / 10:.1f}": {"n": n, "exact_match_rate": round(c / n, 4)}
            for b, (c, n) in sorted(bins.items())
        },
        "confidence_calibrated": len(examples) >= 30,
        "note": "Calibration is descriptive until >=30 gold examples/field.",
    }


def contrast_test(group_a, group_b, *, label_a="a", label_b="b"):
    """Welch t + Cohen's d with normal-approx p; small-n honestly flagged."""
    a, b = [float(x) for x in group_a], [float(x) for x in group_b]
    if len(a) < 2 or len(b) < 2:
        return {
            "feature": "F065",
            "status": "insufficient_data",
            "n": {label_a: len(a), label_b: len(b)},
            "reason": "need_at_least_2_observations_per_group",
        }
    ma, mb = statistics.mean(a), statistics.mean(b)
    va, vb = statistics.variance(a), statistics.variance(b)
    se = math.sqrt(va / len(a) + vb / len(b))
    t = (ma - mb) / se if se else 0.0
    pooled = (
        math.sqrt(((len(a) - 1) * va + (len(b) - 1) * vb) / (len(a) + len(b) - 2))
        if va + vb
        else 0.0
    )
    p = math.erfc(abs(t) / math.sqrt(2))  # normal approximation, labelled
    return {
        "feature": "F065",
        "status": "ok",
        "labels": [label_a, label_b],
        "n": {label_a: len(a), label_b: len(b)},
        "means": {label_a: round(ma, 4), label_b: round(mb, 4)},
        "difference": round(ma - mb, 4),
        "welch_t": round(t, 4),
        "cohens_d": round((ma - mb) / pooled, 4) if pooled else None,
        "p_value_normal_approx": round(p, 6),
        "evidence_tier": "adequate" if min(len(a), len(b)) >= 10 else "small_sample",
        "causal_claim": False,
        "note": "Observational contrast; not a causal effect.",
    }


def conjunction_learning(posts, *, min_support=3, top=10):
    """posts: [{features:{k:v}, outcome:float}] -> feature-pair conjunctions."""
    rows = [p for p in posts if isinstance(p.get("outcome"), (int, float))]
    if not rows:
        return {"feature": "F065", "status": "insufficient_data", "conjunctions": []}
    baseline = statistics.mean(p["outcome"] for p in rows)
    groups = defaultdict(list)
    for p in rows:
        items = sorted((k, str(v)) for k, v in (p.get("features") or {}).items())
        for pair in combinations(items, 2):
            groups[pair].append(float(p["outcome"]))
    out = []
    for pair, vals in groups.items():
        if len(vals) < min_support:
            continue
        mean = statistics.mean(vals)
        shrunk = (len(vals) * mean + min_support * baseline) / (len(vals) + min_support)
        out.append(
            {
                "conjunction": [f"{k}={v}" for k, v in pair],
                "support": len(vals),
                "mean_outcome": round(mean, 4),
                "baseline_mean": round(baseline, 4),
                "lift": round(mean - baseline, 4),
                "shrunk_lift": round(shrunk - baseline, 4),
            }
        )
    out.sort(key=lambda r: abs(r["shrunk_lift"]), reverse=True)
    return {
        "feature": "F065",
        "status": "ok",
        "n_posts": len(rows),
        "baseline_mean": round(baseline, 4),
        "min_support": min_support,
        "conjunctions": out[:top],
        "causal_claim": False,
    }


async def carousel_children(
    db, user_id, children, *, expected_count=None, allow_external=False, publication_id=None
):
    """F064: ordered children incl. VIDEO children.

    v4: video children are also analysed from a stored approved media_url or
    the official native manifest (publication_id) without an upload_id.
    """
    if publication_id or any(c.get("media_url") for c in (children or [])):
        from app.services.v4_media import carousel_children_v4

        return await carousel_children_v4(
            db,
            user_id,
            children,
            publication_id=publication_id,
            expected_count=expected_count,
            allow_external=allow_external,
        )
    children = sorted(children, key=lambda c: c.get("position", 0))
    total = expected_count or len(children)
    present = {c.get("position") for c in children}
    missing = sorted(set(range(1, total + 1)) - present)
    out = []
    for child in children:
        entry = {"position": child.get("position"), "media_type": child.get("media_type", "IMAGE")}
        if child.get("media_type") == "VIDEO":
            if child.get("upload_id"):
                entry["analysis"] = await analyze_upload(
                    db, user_id, child["upload_id"], allow_external=allow_external
                )
                entry["status"] = entry["analysis"]["status"]
            else:
                entry["status"] = "unavailable"
                entry["analysis"] = unavailable(
                    "video_child_media_not_supplied_supply_upload_id_media_url_or_publication_id"
                )
        else:
            entry["status"] = "classified"
            entry["classification"] = classify_slide(
                child, position=child.get("position"), total=total
            )
        out.append(entry)
    payload = {
        "feature": "F064",
        "expected_count": total,
        "provided_count": len(children),
        "missing_positions": missing,
        "complete": not missing and len(children) == total,
        "children": out,
        "note": "Order preserved; missing positions are unknown, not filled.",
    }
    saved = await save_record(
        db,
        user_id,
        "carousel_children",
        "carousel",
        payload,
        status="complete" if payload["complete"] else "partial",
    )
    return {"record_id": saved.id, **payload}


def source_media_analysis(slides, *, format="carousel"):
    """F096 source-media analysis for carousel/static packages."""
    total = len(slides)
    classified = [classify_slide(s, position=i + 1, total=total) for i, s in enumerate(slides)]
    roles = [c["features"]["role"]["value"] for c in classified]
    gaps = []
    if format == "carousel":
        if total < 2:
            gaps.append("carousel_needs_at_least_2_slides")
        if "hook" not in roles:
            gaps.append("no_hook_slide_detected")
        if "cta" not in roles:
            gaps.append("no_cta_slide_detected")
        if roles.count("teach") == 0:
            gaps.append("no_teach_slide_detected")
    if any(c["features"]["text_density"]["value"] == "high" for c in classified):
        gaps.append("high_text_density_slide_present")
    if any(c["features"]["contrast"]["value"] == "unknown" for c in classified):
        gaps.append("contrast_unknown_without_vision_facts")
    return {
        "feature": "F096",
        "format": format,
        "slide_count": total,
        "slides": classified,
        "roles": roles,
        "gaps": gaps,
        "source": "heuristic",
        "note": "Classification from supplied text/facts only; contrast/focal "
        "stay unknown without vision facts.",
    }


# --------------------------------------------------------------------------- #
# F011/F105 story patterns + insight capture
# --------------------------------------------------------------------------- #
STORY_PATTERNS = {
    "poll",
    "question",
    "quiz",
    "countdown",
    "link",
    "mention",
    "before_after",
    "behind_scenes",
    "testimonial",
    "offer",
    "tutorial_tease",
    "other",
}


async def capture_story_insight(db, user_id, body):
    views = int(body.get("views") or 0)
    exits, replies = int(body.get("exits") or 0), int(body.get("replies") or 0)
    taps_forward = int(body.get("taps_forward") or 0)
    taps_back = int(body.get("taps_back") or 0)
    pattern = str(body.get("pattern") or "other").lower()
    if pattern not in STORY_PATTERNS:
        pattern = "other"
    payload = {
        "feature": "F105",
        "pattern": pattern,
        "story_ref": body.get("story_ref"),
        "views": views,
        "replies": replies,
        "exits": exits,
        "taps_forward": taps_forward,
        "taps_back": taps_back,
        "link_clicks": int(body.get("link_clicks") or 0),
        "completion_rate": round(max(0.0, 1 - exits / views), 4) if views else None,
        "reply_rate": round(replies / views, 4) if views else None,
        "source": "creator_supplied",
        "captured_at": now().isoformat(),
    }
    saved = await save_record(
        db,
        user_id,
        "story_insight",
        str(body.get("story_ref") or pattern),
        payload,
        numeric_value=payload["completion_rate"],
    )
    return {"record_id": saved.id, **payload}


async def story_patterns(db, user_id):
    rows = await list_records(db, user_id, "story_insight", limit=200)
    groups = defaultdict(list)
    for r in rows:
        groups[r["payload"].get("pattern", "other")].append(r["payload"])
    patterns = []
    for name, items in sorted(groups.items()):
        rates = [i["completion_rate"] for i in items if i.get("completion_rate") is not None]
        reply = [i["reply_rate"] for i in items if i.get("reply_rate") is not None]
        patterns.append(
            {
                "pattern": name,
                "n": len(items),
                "mean_completion_rate": round(statistics.mean(rates), 4) if rates else None,
                "mean_reply_rate": round(statistics.mean(reply), 4) if reply else None,
                "evidence_tier": "own_evidence" if len(items) >= 5 else "thin_own_evidence",
            }
        )
    own = any(p["evidence_tier"] == "own_evidence" for p in patterns)
    return {
        "feature": "F011/F105",
        "patterns": patterns,
        "guidance_tier": "own_story_evidence" if own else "general",
        "note": "General guidance until >=5 captured insights per pattern.",
    }


# --------------------------------------------------------------------------- #
# F032 monthly DNA snapshot scheduling + shareable rendering
# --------------------------------------------------------------------------- #
def next_monthly_run(day_of_month, after=None):
    after = after or now()
    day = max(1, min(28, int(day_of_month)))

    def candidate(year, month):
        return datetime(year, month, day, 9, 0, tzinfo=timezone.utc)

    cand = candidate(after.year, after.month)
    if cand <= after:
        cand = candidate(after.year + (after.month == 12), after.month % 12 + 1)
    return cand


async def schedule_dna_snapshot(db, user_id, day_of_month=1, enabled=True):
    payload = {
        "feature": "F032",
        "day_of_month": max(1, min(28, int(day_of_month))),
        "enabled": bool(enabled),
        "next_run_at": next_monthly_run(day_of_month).isoformat(),
    }
    saved = await save_record(
        db,
        user_id,
        "dna_snapshot_schedule",
        "monthly",
        payload,
        status="active" if enabled else "disabled",
    )
    return {"record_id": saved.id, **payload}


async def run_due_dna_snapshot(db, user_id, *, at=None, profile_data=None):
    """Idempotent per calendar month; snapshot from supplied/CreatorProfile data."""
    at = at or now()
    month_key = at.strftime("%Y-%m")
    existing = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == "dna_monthly_snapshot",
            CompletionRecord.key == month_key,
        )
    )
    if existing:
        return {
            "status": "already_captured",
            "record_id": existing.id,
            "month": month_key,
            "snapshot": existing.payload,
        }
    schedules = await list_records(db, user_id, "dna_snapshot_schedule", limit=1)
    if schedules and not schedules[0]["payload"].get("enabled", True):
        return {"status": "disabled", "month": month_key}
    if profile_data is None:
        from app.models.engine import CreatorProfile

        profile = await db.scalar(select(CreatorProfile).where(CreatorProfile.user_id == user_id))
        profile_data = profile.data if profile else {}
    snapshot = {
        "feature": "F032",
        "month": month_key,
        "captured_at": at.isoformat(),
        "profile": profile_data or {},
        "evidence_origin": "creator_owned",
        "shareable_render": "svg_or_html_via_render_endpoint",
    }
    saved = await save_record(db, user_id, "dna_monthly_snapshot", month_key, snapshot)
    return {"status": "captured", "record_id": saved.id, "month": month_key, "snapshot": snapshot}


def _snapshot_lines(snapshot):
    profile = snapshot.get("profile") or {}
    lines = [
        ("Month", snapshot.get("month", "")),
        ("Captured", str(snapshot.get("captured_at", ""))[:10]),
    ]
    for key in (
        "content_areas",
        "niches",
        "tone",
        "formats",
        "audience",
        "posting_cadence",
        "strengths",
    ):
        val = profile.get(key)
        if val:
            lines.append(
                (
                    key.replace("_", " ").title(),
                    ", ".join(map(str, val)) if isinstance(val, list) else str(val),
                )
            )
    if len(lines) == 2:
        lines.append(("Profile", "No profile fields captured yet"))
    return lines


def render_snapshot_svg(snapshot, title="Creative DNA"):
    lines = _snapshot_lines(snapshot)
    height = 120 + 34 * len(lines)
    rows = "".join(
        f'<text x="40" y="{110 + 34 * i}" font-size="15" fill="#9fb3c8">'
        f"{html.escape(k)}</text>"
        f'<text x="230" y="{110 + 34 * i}" font-size="16" fill="#ffffff">'
        f"{html.escape(v[:64])}</text>"
        for i, (k, v) in enumerate(lines)
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="720" height="{height}" '
        f'viewBox="0 0 720 {height}"><rect width="720" height="{height}" rx="24" '
        f'fill="#101826"/><text x="40" y="58" font-size="30" font-weight="bold" '
        f'fill="#ffffff">{html.escape(title)}</text>{rows}</svg>'
    )


def render_snapshot_html(snapshot, title="Creative DNA"):
    rows = "".join(
        f"<tr><th>{html.escape(k)}</th><td>{html.escape(v)}</td></tr>"
        for k, v in _snapshot_lines(snapshot)
    )
    return (
        f"<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title></head><body>"
        f"<h1>{html.escape(title)}</h1><table>{rows}</table></body></html>"
    )


# --------------------------------------------------------------------------- #
# F095 feasibility, F108 semantic checks, F109 distribution, F110 adaptations
# --------------------------------------------------------------------------- #
def production_feasibility(package):
    shots = package.get("shots") or []
    locations = package.get("locations") or []
    props = package.get("props") or []
    minutes = float(package.get("available_minutes") or 0)
    est = float(package.get("estimated_minutes") or (len(shots) * 10))
    score, blockers, warnings = 100, [], []
    if not shots:
        blockers.append("no_shot_list")
        score -= 40
    if len(locations) > 2:
        warnings.append("multiple_locations")
        score -= 8 * (len(locations) - 2)
    if len(props) > 5:
        warnings.append("many_props")
        score -= 3 * (len(props) - 5)
    if package.get("needs_other_people") and not package.get("people_confirmed"):
        blockers.append("people_not_confirmed")
        score -= 25
    if package.get("needs_purchase") and not package.get("budget_confirmed"):
        blockers.append("purchase_without_budget")
        score -= 15
    if minutes and est > minutes:
        blockers.append("estimated_time_exceeds_available")
        score -= 25
    elif minutes and est > 0.8 * minutes:
        warnings.append("tight_time_budget")
        score -= 10
    if package.get("complex_editing") and not package.get("editing_skill_confirmed"):
        warnings.append("complex_editing_unconfirmed_skill")
        score -= 12
    score = max(0, min(100, score))
    return {
        "feature": "F095",
        "feasibility_score": score,
        "tier": "ready"
        if score >= 80 and not blockers
        else "feasible_with_fixes"
        if score >= 50
        else "not_feasible_yet",
        "blockers": blockers,
        "warnings": warnings,
        "estimated_minutes": est,
        "available_minutes": minutes or None,
        "source": "heuristic",
        "note": "Deterministic checklist score, not a calibrated predictor.",
    }


_STOP = set("the a an and or to of in on for with your you this that is are be".split())


def _tokens(text):
    return {t for t in re.findall(r"[a-z0-9]+", str(text).lower()) if t not in _STOP and len(t) > 2}


def semantic_checks(body):
    topic = _tokens(body.get("topic", "") + " " + body.get("script", ""))
    issues, checks = [], {}
    keywords = body.get("keywords") or []
    kw_hit = [k for k in keywords if _tokens(k) & topic]
    checks["keywords"] = {
        "supplied": keywords,
        "grounded": kw_hit,
        "ungrounded": [k for k in keywords if k not in kw_hit],
    }
    if keywords and len(kw_hit) < len(keywords):
        issues.append("some_keywords_not_grounded_in_topic_or_script")
    tags = body.get("hashtags") or []
    norm = [t.lower().lstrip("#") for t in tags]
    checks["hashtags"] = {
        "count": len(tags),
        "duplicates": len(norm) - len(set(norm)),
        "malformed": [t for t in tags if not re.fullmatch(r"#?[A-Za-z0-9_]+", t)],
        "grounded": [t for t in tags if _tokens(t) & topic],
    }
    if len(tags) > 15:
        issues.append("hashtag_count_above_15")
    if checks["hashtags"]["duplicates"]:
        issues.append("duplicate_hashtags")
    if checks["hashtags"]["malformed"]:
        issues.append("malformed_hashtags")
    alt, visible = body.get("alt_text", ""), body.get("visible_description", "")
    overlap = _tokens(alt) & _tokens(visible)
    checks["alt_text"] = {
        "length": len(alt),
        "present": bool(alt.strip()),
        "visible_overlap_terms": sorted(overlap),
        "grounded": bool(overlap) if visible else None,
    }
    if not alt.strip():
        issues.append("alt_text_missing")
    elif len(alt) < 20:
        issues.append("alt_text_too_short_to_describe")
    if visible and alt and not overlap:
        issues.append("alt_text_not_grounded_in_visible_description")
    if re.search(r"\b(image|picture|photo) of\b", alt, re.I):
        issues.append("alt_text_redundant_image_of_prefix")
    on_screen = body.get("on_screen_text", "")
    checks["on_screen_text"] = {
        "word_count": len(on_screen.split()),
        "readable_at_glance": len(on_screen.split()) <= 12,
    }
    if len(on_screen.split()) > 12:
        issues.append("on_screen_text_over_12_words")
    checks["location"] = {"present": bool(str(body.get("location", "")).strip())}
    score = max(0, 100 - 12 * len(issues))
    return {
        "feature": "F108",
        "score": score,
        "issues": issues,
        "checks": checks,
        "source": "heuristic",
        "note": "Lexical grounding checks; not a semantic accuracy benchmark.",
    }


def distribution_support(body):
    patterns = [
        p
        for p in (body.get("mature_patterns") or [])
        if int(p.get("sample_size") or 0) >= 10 and p.get("qualified")
    ]
    hook = str(body.get("hook") or "").strip()
    if patterns:
        best = max(patterns, key=lambda p: float(p.get("share_rate") or 0))
        tier, basis = "mature_own_patterns", f"pattern:{best.get('name', 'unnamed')}"
        share = best.get("share_trigger") or "Ask viewers to send this to one person it helps."
        save = best.get("save_value") or "End with a recap worth saving."
    else:
        tier, basis = "general", "no_mature_qualified_patterns_supplied"
        share = "Name the one person this helps and ask viewers to send it to them."
        save = "Include a checklist/recap slide viewers will want to revisit."
    covers = [hook[:60]] if hook else []
    covers += [c for c in (body.get("cover_candidates") or []) if c][:2]
    return {
        "feature": "F109",
        "evidence_tier": tier,
        "basis": basis,
        "share_trigger": fact(share, "heuristic"),
        "save_value": fact(save, "heuristic"),
        "cover_options": covers[:3] or ["Add a 3-5 word cover title from the hook."],
        "first_hour": [
            "Reply to early comments with a follow-up question.",
            "Pin a comment restating the payoff/CTA.",
            "Share to Stories with a poll sticker.",
        ],
        "mature_patterns_used": len(patterns),
    }


NATIVE_SPECS = {
    "instagram_reel": {
        "aspect": "9:16",
        "safe_zone": "keep text out of bottom 20%",
        "captions": "burned-in or auto captions on",
    },
    "tiktok": {
        "aspect": "9:16",
        "safe_zone": "keep text clear of right rail",
        "captions": "burned-in captions recommended",
    },
    "youtube_shorts": {
        "aspect": "9:16",
        "safe_zone": "keep text out of bottom 15%",
        "captions": "captions on",
    },
    "instagram_carousel": {"aspect": "4:5", "safe_zone": "margins on all sides", "captions": "n/a"},
    "instagram_story": {
        "aspect": "9:16",
        "safe_zone": "keep stickers tappable, text out of top/bottom 15%",
        "captions": "text overlay",
    },
}


def adaptations(body):
    """F110: recommendation strength capped by evidence tier."""
    own_n = int(body.get("own_sample_size") or 0)
    peer_n = int(body.get("peer_sample_size") or 0)
    if own_n >= 20 and body.get("own_median_duration_seconds"):
        tier, duration = "A_own_mature", float(body["own_median_duration_seconds"])
        timing = body.get("own_best_posting_time")
    elif peer_n >= 20 and body.get("peer_median_duration_seconds"):
        tier, duration = "B_peer", float(body["peer_median_duration_seconds"])
        timing = body.get("peer_best_posting_time")
    else:
        tier, duration, timing = "C_general", None, None
    platform = str(body.get("platform") or "instagram_reel")
    return {
        "feature": "F110",
        "evidence_tier": tier,
        "duration_seconds": fact(duration, "creator_supplied")
        if duration
        else unavailable("no_mature_duration_evidence"),
        "general_duration_guidance": "30-60s typical for short-form; not evidence for this account"
        if duration is None
        else None,
        "posting_time": fact(timing, "creator_supplied")
        if timing
        else unavailable("no_mature_timing_evidence"),
        "native_adaptation": {
            "platform": platform,
            **NATIVE_SPECS.get(platform, {}),
            "source": "heuristic",
            "known_platform": platform in NATIVE_SPECS,
        },
        "claim_strength": {
            "A_own_mature": "account_evidence",
            "B_peer": "peer_evidence_indicative",
            "C_general": "general_guidance_only",
        }[tier],
    }
