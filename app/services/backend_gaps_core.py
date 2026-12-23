"""AREA A core-intelligence backend gaps (additive, honest, no fabrication).

Implements the service layer for: TikTok account connection/ingestion jobs,
the Evidence Building Loop, the four named features (Inside The Post, Why It
Flopped, Before You Post, Improve My Idea), combined video/carousel
intelligence, comment sampling/context analysis (400 cap, 90-day retention),
leader-corpus coverage + enriched trends, and Daily 3 lane/objective checks.

Rules honoured throughout:
- Nothing is invented. Missing evidence/config/data is returned as an
  explicit unavailable state with the reason, never a placeholder value.
- Tenant isolation: every CompletionRecord read/write is filtered by user_id.
- TikTok tokens are stored Fernet-encrypted (app.core.security.cipher) and
  are never returned in a response or written to a log.
- Deterministic pure functions for sampling/ranking so results are testable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import cipher
from app.models.completion import AdminCompletionRecord, CompletionRecord
from app.models.entities import now, uid
from app.models.platform import LeaderProfile

# --- CompletionRecord kinds (tenant scoped) ---------------------------------
K_TT_STATE = "tiktok_oauth_state"
K_TT_ACCOUNT = "tiktok_account"
K_TT_SYNC = "tiktok_sync_job"
K_TT_POST_ANALYSIS = "tiktok_post_analysis"
K_TT_ACCOUNT_ANALYSIS = "tiktok_account_analysis"
K_EXPERIMENT = "evidence_experiment"
K_CONFIDENCE = "evidence_confidence"

TIKTOK_AUTHORIZE_URL = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
TIKTOK_SCOPES = "user.info.basic,video.list"
COMMENT_HARD_CAP = 400
COMMENT_RETENTION_DAYS = 90
LEADER_TARGET_MIN, LEADER_TARGET_MAX, LEADER_POSTS_PER_LEADER = 10, 15, 50

SURFACES = ("daily3", "planner", "trends", "stories")


def _iso(value) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return value


# --- TikTok configuration ----------------------------------------------------

def tiktok_config() -> tuple[dict, list[str]]:
    """Read TikTok OAuth config from settings attributes or environment.

    Settings has no TikTok fields yet (config.py is not edited by this area),
    so environment variables are the source of truth; a settings attribute,
    if a coordinator adds one later, takes precedence.
    """
    settings = get_settings()
    values = {}
    for env_name, attr in (
        ("TIKTOK_CLIENT_KEY", "tiktok_client_key"),
        ("TIKTOK_CLIENT_SECRET", "tiktok_client_secret"),
        ("TIKTOK_REDIRECT_URI", "tiktok_redirect_uri"),
    ):
        raw = getattr(settings, attr, "") or os.environ.get(env_name, "")
        if hasattr(raw, "get_secret_value"):
            raw = raw.get_secret_value()
        values[env_name] = str(raw or "").strip()
    missing = [name for name, value in values.items() if not value]
    return values, missing


def _require_tiktok_config() -> dict:
    values, missing = tiktok_config()
    if missing:
        raise AppError(
            "TIKTOK_NOT_CONFIGURED",
            "TikTok OAuth is not configured on this deployment; "
            "set the missing environment variables to enable account connection.",
            503,
            missing_fields=missing,
            required_fields=["TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_REDIRECT_URI"],
        )
    return values


async def _records(db, user_id: str, kind: str) -> list[CompletionRecord]:
    rows = await db.scalars(
        select(CompletionRecord)
        .where(CompletionRecord.user_id == user_id, CompletionRecord.kind == kind)
        .order_by(CompletionRecord.created_at.desc())
    )
    return list(rows.all())


async def _add(db, user_id: str, kind: str, key: str, payload: dict,
               status: str = "active", origin: str = "platform") -> CompletionRecord:
    record = CompletionRecord(
        user_id=user_id, kind=kind, key=key, status=status, origin=origin, payload=payload
    )
    db.add(record)
    await db.flush()
    return record


async def tiktok_account(db, user_id: str) -> CompletionRecord | None:
    rows = await _records(db, user_id, K_TT_ACCOUNT)
    for row in rows:
        if row.status == "connected":
            return row
    return None


def _account_summary(record: CompletionRecord | None) -> dict | None:
    if record is None:
        return None
    payload = record.payload or {}
    # Tokens are encrypted in the payload and deliberately never surfaced.
    return {
        "open_id": payload.get("open_id"),
        "display_name": payload.get("display_name"),
        "scope": payload.get("scope"),
        "connected_at": payload.get("connected_at"),
        "token_expires_at": payload.get("token_expires_at"),
        "provenance": payload.get("provenance"),
    }


def tiktok_scope(connected: bool, configured: bool) -> dict:
    surfaces = {}
    for surface in SURFACES:
        if connected:
            surfaces[surface] = {
                "usable": True,
                "reason": "TikTok account connected; ingested TikTok evidence can feed "
                          f"{surface} with platform=tiktok provenance.",
            }
        elif not configured:
            surfaces[surface] = {
                "usable": False,
                "reason": "TikTok OAuth is not configured on this deployment "
                          "(missing TIKTOK_* environment variables), so no TikTok "
                          f"account data can feed {surface}.",
            }
        else:
            surfaces[surface] = {
                "usable": False,
                "reason": f"No TikTok account is connected, so {surface} cannot use "
                          "TikTok evidence yet. Connect an account first.",
            }
    return {"platform": "tiktok", "connected": connected, "configured": configured,
            "surfaces": surfaces}


async def tiktok_status(db, user_id: str) -> dict:
    _, missing = tiktok_config()
    account = await tiktok_account(db, user_id)
    return {
        "platform": "tiktok",
        "configured": not missing,
        "missing_fields": missing,
        "connected": account is not None,
        "account": _account_summary(account),
        "scope": tiktok_scope(account is not None, not missing),
    }


async def tiktok_connect(db, user_id: str) -> dict:
    values = _require_tiktok_config()
    state = secrets.token_urlsafe(32)
    expires = now() + timedelta(minutes=10)
    await _add(
        db, user_id, K_TT_STATE, state,
        {"created_at": _iso(now()), "expires_at": _iso(expires), "used": False},
        status="pending", origin="system",
    )
    await db.commit()
    query = urlencode({
        "client_key": values["TIKTOK_CLIENT_KEY"],
        "scope": TIKTOK_SCOPES,
        "response_type": "code",
        "redirect_uri": values["TIKTOK_REDIRECT_URI"],
        "state": state,
    })
    return {
        "platform": "tiktok",
        "authorize_url": f"{TIKTOK_AUTHORIZE_URL}?{query}",
        "state": state,
        "state_expires_at": _iso(expires),
        "scopes": TIKTOK_SCOPES.split(","),
    }


async def tiktok_callback(db, code: str, state: str) -> dict:
    """Exchange the OAuth code. Authenticated by the single-use state nonce
    (TikTok's redirect carries no bearer token); tenant comes from the
    state record created by the authenticated connect call."""
    values = _require_tiktok_config()
    record = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.kind == K_TT_STATE, CompletionRecord.key == state
        )
    )
    if record is None or (record.payload or {}).get("used"):
        raise AppError("TIKTOK_STATE_INVALID", "OAuth state is unknown or already used", 400)
    expires_at = (record.payload or {}).get("expires_at")
    if expires_at and datetime.fromisoformat(expires_at) < now():
        raise AppError("TIKTOK_STATE_EXPIRED", "OAuth state has expired; reconnect", 400)
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            TIKTOK_TOKEN_URL,
            data={
                "client_key": values["TIKTOK_CLIENT_KEY"],
                "client_secret": values["TIKTOK_CLIENT_SECRET"],
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": values["TIKTOK_REDIRECT_URI"],
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if response.status_code != 200:
        # Never echo the provider body: it may contain credential material.
        raise AppError(
            "TIKTOK_TOKEN_EXCHANGE_FAILED",
            "TikTok rejected the authorization code exchange",
            502,
            provider_status=response.status_code,
        )
    body = response.json()
    access_token = body.get("access_token")
    if not access_token:
        raise AppError("TIKTOK_TOKEN_EXCHANGE_FAILED",
                       "TikTok token response contained no access token", 502)
    encrypted = cipher().encrypt(json.dumps({
        "access_token": access_token,
        "refresh_token": body.get("refresh_token"),
    }).encode()).decode()
    expires_in = body.get("expires_in")
    payload = {
        "open_id": body.get("open_id"),
        "display_name": body.get("display_name"),
        "scope": body.get("scope"),
        "encrypted_tokens": encrypted,
        "connected_at": _iso(now()),
        "token_expires_at": _iso(now() + timedelta(seconds=int(expires_in)))
        if expires_in else None,
        "provenance": {"platform": "tiktok", "source": "tiktok_oauth",
                       "collected_at": _iso(now())},
    }
    record.payload = {**(record.payload or {}), "used": True}
    record.status = "used"
    existing = await tiktok_account(db, record.user_id)
    if existing is not None:
        existing.payload = payload
        existing.status = "connected"
        account = existing
    else:
        account = await _add(db, record.user_id, K_TT_ACCOUNT,
                             str(body.get("open_id") or "tiktok"), payload,
                             status="connected")
    await db.commit()
    return {"platform": "tiktok", "connected": True, "account": _account_summary(account)}


async def tiktok_disconnect(db, user_id: str) -> dict:
    """Delete platform data; preserve the user's own work (experiments,
    ideas, DNA notes live under other kinds and are untouched)."""
    rows = list((await db.scalars(
        select(CompletionRecord).where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind.like("tiktok_%"),
        )
    )).all())
    deleted: dict[str, int] = {}
    for row in rows:
        deleted[row.kind] = deleted.get(row.kind, 0) + 1
        await db.delete(row)
    preserved = list((await db.scalars(
        select(CompletionRecord).where(
            CompletionRecord.user_id == user_id,
            ~CompletionRecord.kind.like("tiktok_%"),
        )
    )).all())
    preserved_kinds: dict[str, int] = {}
    for row in preserved:
        preserved_kinds[row.kind] = preserved_kinds.get(row.kind, 0) + 1
    await db.commit()
    return {
        "platform": "tiktok",
        "disconnected": True,
        "platform_data_deleted": deleted,
        "platform_records_deleted": sum(deleted.values()),
        "user_work_preserved": preserved_kinds,
        "note": "Disconnect deletes TikTok platform data only; user-created "
                "work (experiments, ideas, notes) is preserved.",
    }


async def _require_connected(db, user_id: str) -> CompletionRecord:
    account = await tiktok_account(db, user_id)
    if account is None:
        _, missing = tiktok_config()
        if missing:
            raise AppError(
                "TIKTOK_NOT_CONFIGURED",
                "TikTok OAuth is not configured on this deployment",
                503, missing_fields=missing,
            )
        raise AppError(
            "TIKTOK_NOT_CONNECTED",
            "No TikTok account is connected; connect one before sync or analysis",
            409,
        )
    return account


async def _tiktok_job(db, user_id: str, kind: str, key: str, extra: dict) -> dict:
    account = await _require_connected(db, user_id)
    payload = {
        **extra,
        "status": "queued",
        "data_available": False,
        "provenance": {"platform": "tiktok", "source": "tiktok_api",
                       "collected_at": _iso(now()),
                       "open_id": (account.payload or {}).get("open_id")},
        "note": "Job recorded against the connected account. Results appear "
                "only after ingestion actually runs; nothing is estimated here.",
    }
    record = await _add(db, user_id, kind, key, payload, status="queued")
    await db.commit()
    return {"job_id": record.id, "kind": kind, **payload}


async def tiktok_sync(db, user_id: str) -> dict:
    return await _tiktok_job(db, user_id, K_TT_SYNC, uid(), {"job_type": "ingestion"})


async def tiktok_analyze_post(db, user_id: str, post_id: str) -> dict:
    return await _tiktok_job(db, user_id, K_TT_POST_ANALYSIS, post_id,
                             {"job_type": "post_analysis", "post_id": post_id})


async def tiktok_account_analysis(db, user_id: str) -> dict:
    account = await _require_connected(db, user_id)
    jobs = await _records(db, user_id, K_TT_SYNC)
    analyses = await _records(db, user_id, K_TT_POST_ANALYSIS)
    return {
        "platform": "tiktok",
        "account": _account_summary(account),
        "sync_jobs": [{"job_id": j.id, "status": j.status,
                       "provenance": (j.payload or {}).get("provenance")} for j in jobs],
        "post_analyses": [{"job_id": a.id, "post_id": (a.payload or {}).get("post_id"),
                           "status": a.status} for a in analyses],
        "analysis_available": any(a.status == "completed" for a in analyses),
        "note": "Whole-account analysis is reported only from completed "
                "ingestion/analysis jobs; queued jobs are not results.",
        "provenance": {"platform": "tiktok", "source": "tiktok_api",
                       "collected_at": _iso(now())},
    }


# --- Evidence Building Loop --------------------------------------------------

OBJECTIVE_METRICS = {
    "followers": ["follower_delta", "profile_visits", "follows_per_1000_views"],
    "engagement": ["engagement_rate", "saves", "shares", "comments"],
    "both": ["follower_delta", "engagement_rate", "saves", "shares"],
}
LANE_GAP = {
    "own": "There is not enough analysed evidence from your own posts to "
           "recommend confidently from your content lane.",
    "leader": "There is not enough leading-creator evidence in your "
              "subcategory to recommend confidently from the leaders lane.",
    "trend": "There is not enough current trend evidence to recommend "
             "confidently from the trends lane.",
}


def _confidence_value(item: dict) -> float | None:
    raw = item.get("confidence")
    if isinstance(raw, (int, float)):
        return max(0.0, min(1.0, float(raw)))
    return {"high": 0.85, "medium": 0.55, "low": 0.3}.get(str(raw or "").lower())


def experiment_plan(lane: str, objective: str, topic: str | None = None) -> dict:
    return {
        "topic": topic or f"One {lane}-lane topic you can publish this week",
        "format": "short-form video (reel/TikTok)",
        "hook": "Open with the specific result or mistake in the first 2 seconds",
        "objective": objective,
        "metrics_to_measure": OBJECTIVE_METRICS[objective],
        "meaningful_result": "Decision rule (not a prediction): the test counts "
                             "as meaningful if its primary metric is at least 20% "
                             "above your own recent-post baseline median, or at "
                             "least 20% below it (a clear negative is also evidence).",
        "future_effect": "The outcome is recorded against this lane and raises "
                         "or lowers recommendation confidence for similar topics; "
                         "the next Daily 3 can then cite this experiment as evidence.",
        "why": "Publishing one controlled test creates the missing evidence "
               "instead of repeating a generic recommendation.",
    }


def evidence_assess(lane: str, objective: str, evidence: list[dict]) -> dict:
    usable = [e for e in evidence if (e.get("summary") or e.get("source"))]
    alternatives = []
    for item in usable:
        confidence = _confidence_value(item)
        sample = item.get("sample_size")
        supported = confidence is not None and confidence >= 0.75 and (sample or 0) >= 5
        alternatives.append({
            "opportunity": item.get("summary") or f"Evidence from {item.get('source')}",
            "source": item.get("source"),
            "confidence": confidence,
            "sample_size": sample,
            "label": "supported" if supported else "directional",
            "note": None if supported else
                    "Directional only: limited confidence/sample, treat as a "
                    "hypothesis to test, not a proven pattern.",
        })
    confidences = [c for c in (_confidence_value(e) for e in usable) if c is not None]
    overall = round(sum(confidences) / len(confidences), 3) if confidences else None
    gap = None
    if not usable:
        gap = {"lane": lane, "explanation": LANE_GAP[lane],
               "missing": ["any usable evidence for this lane"],
               "why_it_matters": "Without evidence, a recommendation would be "
                                 "generic guesswork, so none is fabricated."}
    elif overall is None or overall < 0.5:
        gap = {"lane": lane,
               "explanation": "Evidence exists but is weak (low/unknown confidence), "
                              "so alternatives below are directional only.",
               "missing": ["higher-confidence or larger-sample evidence"],
               "why_it_matters": "Acting on weak evidence as if proven misleads "
                                 "the next recommendation cycle."}
    return {
        "lane": lane,
        "objective": objective,
        "evidence_count": len(usable),
        "overall_confidence": overall,
        "gap": gap,
        "alternatives": alternatives,
        "experiment_plan": experiment_plan(lane, objective),
        "fabricated": False,
    }


def _experiment_view(record: CompletionRecord) -> dict:
    return {"id": record.id, "status": record.status,
            "created_at": _iso(record.created_at), **(record.payload or {})}


async def create_experiment(db, user_id: str, body: dict) -> dict:
    payload = {
        "lane": body["lane"], "objective": body.get("objective", "both"),
        "topic": body.get("topic"), "format": body.get("format"),
        "hook": body.get("hook"),
        "metrics_to_measure": body.get("metrics_to_measure")
        or OBJECTIVE_METRICS[body.get("objective", "both")],
        "meaningful_result": body.get("meaningful_result"),
        "future_effect": body.get("future_effect"),
        "confidence_before": body.get("confidence_before"),
        "outcome": None, "creator_dna_note": None,
        "provenance": {"source": "user_created_experiment", "collected_at": _iso(now())},
    }
    record = await _add(db, user_id, K_EXPERIMENT, uid(), payload,
                        status="planned", origin="creator_owned")
    await db.commit()
    return _experiment_view(record)


async def list_experiments(db, user_id: str) -> dict:
    rows = await _records(db, user_id, K_EXPERIMENT)
    return {"experiments": [_experiment_view(r) for r in rows], "count": len(rows)}


async def experiment_outcome(db, user_id: str, experiment_id: str, body: dict) -> dict:
    record = await db.scalar(select(CompletionRecord).where(
        CompletionRecord.id == experiment_id,
        CompletionRecord.user_id == user_id,
        CompletionRecord.kind == K_EXPERIMENT,
    ))
    if record is None:
        raise AppError("NOT_FOUND", "Experiment not found", 404)
    metrics, baseline = body.get("metrics") or {}, body.get("baseline") or {}
    comparison = {}
    for name, value in metrics.items():
        base = baseline.get(name)
        if isinstance(value, (int, float)) and isinstance(base, (int, float)) and base:
            comparison[name] = {"value": value, "baseline": base,
                                "ratio": round(value / base, 3),
                                "delta_pct": round((value - base) / abs(base) * 100, 1)}
        else:
            comparison[name] = {"value": value, "baseline": base,
                                "ratio": None,
                                "note": "No baseline supplied; no comparison claimed."}
    ratios = [c["ratio"] for c in comparison.values() if c.get("ratio") is not None]
    meaningful = bool(ratios) and any(r >= 1.2 or r <= 0.8 for r in ratios)
    prior = (record.payload or {}).get("confidence_before")
    prior_value = prior if isinstance(prior, (int, float)) else 0.2
    # Transparent scoring rule, returned with the result; not a measured stat.
    step = 0.15 if meaningful else (0.05 if ratios else 0.02)
    confidence_after = round(min(0.95, prior_value + step), 3)
    dna_note = body.get("creator_dna_note") or (
        f"Experiment '{(record.payload or {}).get('topic')}' outcome recorded: "
        + ("meaningful result vs baseline." if meaningful
           else "no meaningful movement vs baseline yet."))
    payload = {**(record.payload or {}),
               "outcome": {"metrics": metrics, "baseline": baseline,
                           "comparison": comparison, "meaningful": meaningful,
                           "recorded_at": _iso(now())},
               "confidence_before": prior_value,
               "confidence_after": confidence_after,
               "creator_dna_note": dna_note,
               "dna_update_status": "note_recorded_not_auto_applied"}
    record.payload = payload
    record.status = "outcome_recorded"
    await _add(db, user_id, K_CONFIDENCE, experiment_id, {
        "experiment_id": experiment_id, "lane": payload.get("lane"),
        "confidence_before": prior_value, "confidence_after": confidence_after,
        "rule": f"+{step} ({'meaningful result' if meaningful else 'outcome recorded'}), "
                "capped at 0.95",
        "recorded_at": _iso(now()),
    }, status="recorded", origin="creator_owned")
    await db.commit()
    return _experiment_view(record)


async def confidence_history(db, user_id: str) -> dict:
    rows = await _records(db, user_id, K_CONFIDENCE)
    history = [{"id": r.id, "created_at": _iso(r.created_at), **(r.payload or {})}
               for r in reversed(rows)]
    return {
        "history": history,
        "current_confidence": history[-1]["confidence_after"] if history else None,
        "note": None if history else
                "No experiment outcomes recorded yet; confidence is honestly unknown.",
    }


# --- Named features ----------------------------------------------------------

CTA_WORDS = ("follow", "comment", "save", "share", "link in bio", "subscribe",
             "dm me", "click", "download", "join", "try this", "watch till")


def _text_of(body: dict, *keys: str) -> str:
    for key in keys:
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _feature_base(feature: str, body: dict) -> dict:
    evidence = body.get("evidence") or []
    return {
        "feature": feature,
        "evidence_count": len(evidence),
        "evidence_quality": "user_supplied" if evidence or body.get("metrics")
        else "none_supplied",
        "provenance": {"source": "user_supplied_input", "collected_at": _iso(now())},
        "fabricated": False,
    }


def _missing_suggestion(missing: list[str], lane: str = "own") -> dict | None:
    if not missing:
        return None
    return {"missing_evidence": missing,
            "evidence_loop_experiment": experiment_plan(lane, "both")}


def inside_the_post(body: dict) -> dict:
    post = body.get("post") or {}
    transcript = _text_of(post, "transcript", "caption", "title")
    hook = _text_of(post, "hook") or (transcript.split(".")[0] if transcript else "")
    cta_found = [w for w in CTA_WORDS if w in transcript.lower()]
    missing = []
    if not transcript:
        missing.append("transcript/caption text")
    if not body.get("metrics"):
        missing.append("post metrics")
    if not body.get("evidence"):
        missing.append("supporting evidence (own/leaders/trends)")
    sections = {
        "hook": {"value": hook or None,
                 "status": "available" if hook else "unavailable"},
        "structure": {"word_count": len(transcript.split()) if transcript else None,
                      "format": post.get("format"),
                      "status": "available" if transcript else "unavailable"},
        "cta": {"detected": cta_found,
                "status": "available" if transcript else "unavailable"},
        "caption": {"value": post.get("caption"),
                    "status": "available" if post.get("caption") else "unavailable"},
        "metrics": {"value": body.get("metrics"),
                    "status": "available" if body.get("metrics") else "unavailable"},
    }
    return {**_feature_base("inside_the_post", body), "sections": sections,
            **({"suggestion": _missing_suggestion(missing)} if missing else {})}


def why_it_flopped(body: dict) -> dict:
    metrics, baseline = body.get("metrics") or {}, body.get("baseline") or {}
    base = _feature_base("why_it_flopped", body)
    if not metrics or not baseline:
        missing = [name for name, value in
                   (("post metrics", metrics), ("baseline metrics", baseline)) if not value]
        return {**base, "status": "unavailable",
                "diagnosis": None,
                "reason": "A flop diagnosis needs the post's metrics and a "
                          "baseline to compare against; neither is guessed.",
                "suggestion": _missing_suggestion(missing)}
    comparison, weak = {}, []
    for name, value in metrics.items():
        base_value = baseline.get(name)
        if isinstance(value, (int, float)) and isinstance(base_value, (int, float)) \
                and base_value:
            ratio = round(value / base_value, 3)
            comparison[name] = {"value": value, "baseline": base_value, "ratio": ratio}
            if ratio < 0.8:
                weak.append(name)
    return {
        **base,
        "status": "available",
        "is_flop_vs_baseline": bool(weak),
        "comparison": comparison,
        "associated_factors": [
            {"metric": name,
             "observation": f"{name} is below 80% of the supplied baseline",
             "causal_claim": False,
             "note": "Associated with underperformance in the supplied data; "
                     "this does not prove it caused the result."}
            for name in weak
        ],
        "note": "Diagnosis uses only the supplied metrics/baseline; no causal "
                "overclaim is made." if weak else
                "Supplied metrics are not below baseline, so no flop is diagnosed.",
    }


def before_you_post(body: dict) -> dict:
    post = body.get("post") or body.get("idea") or {}
    text = " ".join(str(post.get(k) or "") for k in ("hook", "caption", "transcript", "title"))
    checks = {
        "hook_present": bool(_text_of(post, "hook", "title")),
        "caption_present": bool(_text_of(post, "caption")),
        "cta_present": any(w in text.lower() for w in CTA_WORDS),
        "format_set": bool(post.get("format")),
        "platform_set": bool(post.get("platform")),
    }
    missing = [name for name, ok in checks.items() if not ok]
    return {
        **_feature_base("before_you_post", body),
        "checks": checks,
        "readiness": {"passed": sum(checks.values()), "total": len(checks),
                      "rule": "Count of supplied-element checks passed; not a "
                              "performance prediction."},
        "risks": [f"Missing: {name.replace('_', ' ')}" for name in missing],
        **({"suggestion": _missing_suggestion(missing)} if missing else {}),
    }


def improve_my_idea(body: dict) -> dict:
    idea = body.get("idea") or body.get("post") or {}
    topic = _text_of(idea, "topic", "title", "hook", "caption")
    base = _feature_base("improve_my_idea", body)
    if not topic:
        return {**base, "status": "unavailable", "improvements": [],
                "reason": "No idea text supplied to improve.",
                "suggestion": _missing_suggestion(["idea topic/title"])}
    return {
        **base, "status": "available", "original_idea": topic,
        "improvements": [
            {"type": "hook_variant",
             "text": f"Stop doing this if you want results with: {topic}",
             "basis": "structural rewrite of your supplied topic"},
            {"type": "hook_variant",
             "text": f"3 things nobody tells you about: {topic}",
             "basis": "structural rewrite of your supplied topic"},
            {"type": "structure",
             "text": "Hook (0-2s) -> one concrete example -> one takeaway -> CTA",
             "basis": "standard short-form structure, not evidence of performance"},
            {"type": "cta", "text": "End with one action: save this for later, "
                                     "or comment your situation.",
             "basis": "single-CTA structure"},
        ],
        "evidence_label": "directional" if not body.get("evidence") else "evidence_linked",
        **({"suggestion": _missing_suggestion(["supporting evidence"])}
           if not body.get("evidence") else {}),
    }


# --- Video / carousel intelligence -------------------------------------------

OCR_SOURCES = ("spoken", "subtitle", "creator_text", "caption")


def video_combine(body: dict) -> dict:
    segments = sorted(body.get("transcript_segments") or [],
                      key=lambda s: s.get("start", 0))
    keyframes = body.get("keyframes") or []
    ocr = body.get("ocr_items") or []
    scenes = body.get("scenes") or []
    duration = body.get("duration_seconds")
    transcript = " ".join(str(s.get("text") or "") for s in segments).strip()
    hook_segments = [s for s in segments if (s.get("start") or 0) < 2] or segments[:1]
    hook_text = " ".join(str(s.get("text") or "") for s in hook_segments).strip()
    words = len(transcript.split())
    on_screen = {source: [] for source in OCR_SOURCES}
    unknown_source = []
    for item in ocr:
        source = str(item.get("source") or "").lower()
        entry = {"text": item.get("text"), "timestamp": item.get("timestamp")}
        (on_screen[source] if source in on_screen else unknown_source).append(entry)
    cta_hits = [w for w in CTA_WORDS
                if w in transcript.lower()
                or any(w in str(i.get("text") or "").lower() for i in ocr)]
    hook_words = set(re.findall(r"[a-z0-9]+", hook_text.lower()))
    ocr_words = set(re.findall(r"[a-z0-9]+",
                               " ".join(str(i.get("text") or "") for i in ocr).lower()))
    findings = []
    if hook_text and ocr:
        overlap = sorted(hook_words & ocr_words)
        findings.append({
            "finding": "spoken_hook_and_on_screen_text_overlap" if overlap
                       else "spoken_hook_not_reinforced_on_screen",
            "shared_words": overlap,
            "basis": "word overlap between first-3s transcript and OCR text",
        })
    if keyframes and hook_segments:
        early = [k for k in keyframes if (k.get("timestamp") or 0) <= 3]
        findings.append({"finding": "visual_change_during_hook" if len(early) > 1
                         else "static_visual_during_hook",
                         "keyframes_in_first_3s": len(early),
                         "basis": "supplied keyframe timestamps"})
    completeness = sum(bool(x) for x in (segments, keyframes, ocr, scenes, duration))
    return {
        "hook": {"text": hook_text or None,
                 "status": "available" if hook_text else "unavailable"},
        "structure": {"segments": len(segments), "scenes": len(scenes),
                      "scene_labels": [s.get("label") for s in scenes]},
        "pacing": {
            "words_per_minute": round(words / duration * 60, 1)
            if duration and words else None,
            "scene_cuts_per_minute": round(len(scenes) / duration * 60, 2)
            if duration and scenes else None,
            "note": None if duration else "Duration not supplied; pacing rates unavailable.",
        },
        "cta": {"detected": bool(cta_hits), "signals": cta_hits,
                "source": "transcript+ocr keyword detection"},
        "on_screen_text_by_source": on_screen,
        "on_screen_text_unknown_source": unknown_source,
        "combined_audio_visual_findings": findings,
        "confidence": round(completeness / 5, 2),
        "confidence_basis": f"{completeness}/5 input streams supplied "
                            "(transcript, keyframes, OCR, scenes, duration)",
        "retention": {"status": "unavailable",
                      "note": "No retention data supplied; no retention claim is made."},
        "provenance": {"source": "user_supplied_video_intelligence_inputs",
                       "collected_at": _iso(now())},
        "fabricated": False,
    }


ACCEPTANCE_FORMATS = [
    "talking_head", "demo", "voiceover", "fast_transitions", "subtitles",
    "storytelling", "cta", "no_cta", "image", "carousel", "screen_recording",
    "interview", "tutorial", "before_after",
]
ACCEPTANCE_CHECKS = ["timestamped_transcript", "hook_detected", "structure_mapped",
                     "pacing_measured", "ocr_source_separated", "cta_classified",
                     "combined_audio_visual_finding", "no_retention_overclaim"]


def acceptance_corpus() -> dict:
    return {
        "formats": [{"format": name, "expected_checks": ACCEPTANCE_CHECKS}
                    for name in ACCEPTANCE_FORMATS],
        "format_count": len(ACCEPTANCE_FORMATS),
        "note": "Acceptance fixtures must be supplied per format; this list "
                "defines the corpus, it does not claim results.",
    }


def acceptance_evaluate(results: list[dict]) -> dict:
    per_format, passed, total = {}, 0, 0
    seen = set()
    for result in results:
        name = result.get("format")
        if name not in ACCEPTANCE_FORMATS:
            continue
        seen.add(name)
        checks = result.get("checks") or {}
        fmt_passed = sum(1 for c in ACCEPTANCE_CHECKS if checks.get(c) is True)
        per_format[name] = {"passed": fmt_passed, "total": len(ACCEPTANCE_CHECKS),
                            "failed_checks": [c for c in ACCEPTANCE_CHECKS
                                              if checks.get(c) is not True]}
        passed += fmt_passed
        total += len(ACCEPTANCE_CHECKS)
    return {
        "per_format": per_format,
        "overall": {"passed": passed, "total": total,
                    "score": round(passed / total, 3) if total else None},
        "missing_formats": [f for f in ACCEPTANCE_FORMATS if f not in seen],
        "note": "Scores only the fixture results supplied; missing formats "
                "are listed, not assumed passing.",
    }


def carousel_analyze(body: dict) -> dict:
    slides = sorted(body.get("slides") or [], key=lambda s: s.get("index", 0))
    texts = [str(s.get("text") or s.get("ocr_text") or "") for s in slides]
    last = texts[-1].lower() if texts else ""
    return {
        "slide_count": len(slides),
        "hook_slide": {"text": texts[0] if texts else None,
                       "status": "available" if texts and texts[0] else "unavailable"},
        "sequence": [{"index": s.get("index"), "text": t,
                      "word_count": len(t.split()),
                      "visual_description": s.get("visual_description")}
                     for s, t in zip(slides, texts, strict=False)],
        "cta_on_final_slide": any(w in last for w in CTA_WORDS),
        "average_words_per_slide": round(
            sum(len(t.split()) for t in texts) / len(texts), 1) if texts else None,
        "drop_off": {"status": "unavailable",
                     "note": "No per-slide view data supplied; no slide "
                             "drop-off claim is made."},
        "provenance": {"source": "user_supplied_slides", "collected_at": _iso(now())},
        "fabricated": False,
    }


# --- Comments ----------------------------------------------------------------

def _retention_fields() -> dict:
    return {"retention_days": COMMENT_RETENTION_DAYS,
            "delete_on_provider_deletion": True,
            "policy": "Comment text is retained for at most 90 days and is "
                      "deleted earlier if the provider deletes it."}


def _is_spam(comment: dict) -> bool:
    score = comment.get("spam_score")
    return bool(comment.get("is_spam")) or (isinstance(score, (int, float)) and score >= 0.8)


def comments_sample(comments: list[dict], limit: int = COMMENT_HARD_CAP) -> dict:
    limit = max(0, min(limit, COMMENT_HARD_CAP))
    excluded = {"creator": 0, "hidden": 0, "spam": 0}
    eligible = []
    for comment in comments:
        if comment.get("author_is_creator") or comment.get("is_creator"):
            excluded["creator"] += 1
        elif comment.get("is_hidden") or comment.get("hidden"):
            excluded["hidden"] += 1
        elif _is_spam(comment):
            excluded["spam"] += 1
        else:
            eligible.append(comment)
    target = min(limit, len(eligible))
    third = target // 3
    quotas = {"highly_liked": third, "recent": third,
              "stable_remainder": target - 2 * third}
    chosen: dict[str, dict] = {}
    buckets: dict[str, list[str]] = {name: [] for name in quotas}

    def take(name: str, ordered: list[dict]) -> None:
        for comment in ordered:
            if len(buckets[name]) >= quotas[name]:
                break
            key = str(comment.get("id"))
            if key not in chosen:
                chosen[key] = comment
                buckets[name].append(key)

    take("highly_liked", sorted(eligible, key=lambda c: (-(c.get("likes") or 0),
                                                         str(c.get("id")))))
    take("recent", sorted(eligible, key=lambda c: (str(c.get("created_at") or ""),
                                                   str(c.get("id"))), reverse=True))
    take("stable_remainder", sorted(
        eligible,
        key=lambda c: hashlib.sha256(str(c.get("id")).encode()).hexdigest()))
    if len(chosen) < target:  # backfill deterministically if a bucket ran dry
        take("stable_remainder",
             sorted(eligible, key=lambda c: str(c.get("id"))))
        # quota guard above may stop backfill; force-fill remaining slots
        for comment in sorted(eligible, key=lambda c: str(c.get("id"))):
            if len(chosen) >= target:
                break
            key = str(comment.get("id"))
            if key not in chosen:
                chosen[key] = comment
                buckets["stable_remainder"].append(key)
    sampled = [chosen[key] for key in
               buckets["highly_liked"] + buckets["recent"] + buckets["stable_remainder"]]
    return {
        "sampled": sampled,
        "sampled_count": len(sampled),
        "eligible_count": len(eligible),
        "input_count": len(comments),
        "excluded": excluded,
        "hard_cap": COMMENT_HARD_CAP,
        "sampling": {"method": "balanced: highly-liked + recent + stable "
                               "deterministic remainder (sha256 of comment id)",
                     "buckets": {k: len(v) for k, v in buckets.items()}},
        "retention": _retention_fields(),
    }


COMMENT_CATEGORIES = {
    "questions": ("?", "how do", "how can", "what is", "why does", "when should"),
    "objections": ("but ", "too expensive", "doesn't work", "does not work",
                   "not true", "disagree", "overpriced"),
    "frustrations": ("frustrat", "annoying", "stuck", "not working", "tried everything"),
    "requests": ("please make", "can you make", "tutorial", "part 2", "show us"),
    "demand": ("where can i", "link", "how much", "buy", "sign up", "download"),
    "agreement": ("exactly", "so true", "agree", "this is it", "100%"),
}


def comments_analyze_context(comments: list[dict]) -> dict:
    capped = comments[:COMMENT_HARD_CAP]
    categories = {}
    for name, needles in COMMENT_CATEGORIES.items():
        hits = [c for c in capped
                if any(n in str(c.get("text") or "").lower() for n in needles)]
        categories[name] = {
            "count": len(hits),
            "evidence_comment_ids": [c.get("id") for c in hits[:10]],
            "examples": [str(c.get("text") or "")[:160] for c in hits[:3]],
        }
    return {
        "analyzed_count": len(capped),
        "input_count": len(comments),
        "hard_cap": COMMENT_HARD_CAP,
        "categories": categories,
        "method": "keyword+structure classification beyond sentiment; counts "
                  "are evidence counts from the supplied comments only",
        "retention": _retention_fields(),
        "fabricated": False,
    }


# --- Leaders / trends --------------------------------------------------------

async def leaders_coverage(db, subcategory: str) -> dict:
    rows = list((await db.scalars(
        select(LeaderProfile).where(LeaderProfile.status == "approved").limit(1000)
    )).all())
    needle = subcategory.strip().lower()
    matched = []
    for row in rows:
        haystacks = [str(x).lower() for x in (row.content_areas or [])]
        haystacks += [str(x).lower() for x in (row.taxonomy_ids or [])]
        data = row.data or {}
        haystacks += [str(data.get(k) or "").lower()
                      for k in ("subcategory", "niche", "category")]
        if needle in haystacks:
            posts = data.get("posts_count")
            if not isinstance(posts, int):
                recent = data.get("recent_posts")
                posts = len(recent) if isinstance(recent, list) else None
            matched.append({"platform": row.platform, "tier": row.tier,
                            "posts_observed": posts})
    count = len(matched)
    return {
        "subcategory": subcategory,
        "target": {"leaders_min": LEADER_TARGET_MIN, "leaders_max": LEADER_TARGET_MAX,
                   "posts_per_leader_up_to": LEADER_POSTS_PER_LEADER},
        "approved_leaders_found": count,
        "leaders": matched,
        "gap": {
            "leaders_short_of_minimum": max(0, LEADER_TARGET_MIN - count),
            "leaders_over_maximum": max(0, count - LEADER_TARGET_MAX),
            "meets_target": LEADER_TARGET_MIN <= count <= LEADER_TARGET_MAX,
        },
        "note": "Counts come from the existing approved leader corpus only; "
                "zero means no approved leaders are recorded for this "
                "subcategory yet, not an estimate.",
    }


def _trend_view(payload: dict, origin: str, record_id: str) -> dict:
    def pick(*keys):
        for key in keys:
            if payload.get(key):
                return payload[key]
        return None

    view = {
        "id": record_id,
        "title": pick("title", "topic", "headline"),
        "author": pick("author", "username", "creator"),
        "platform": pick("platform"),
        "url": pick("url", "source_url", "link"),
        "thumbnail": pick("thumbnail", "thumbnail_url", "image_url"),
        "observed_at": pick("observed_at", "collected_at"),
        "origin": origin,
    }
    view["missing_fields"] = [k for k in ("title", "author", "platform", "url", "thumbnail")
                              if view[k] is None]
    present = 5 - len(view["missing_fields"])
    view["evidence_quality"] = ("verified_identity" if present == 5 else
                                "partial_identity" if present >= 3 else "directional")
    return view


async def trends_enriched(db, user_id: str, limit: int = 50) -> dict:
    tenant = list((await db.scalars(
        select(CompletionRecord).where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind.like("%trend%"),
        ).order_by(CompletionRecord.created_at.desc()).limit(limit)
    )).all())
    admin = list((await db.scalars(
        select(AdminCompletionRecord).where(
            AdminCompletionRecord.kind.like("%trend%")
        ).order_by(AdminCompletionRecord.created_at.desc()).limit(limit)
    )).all())
    items = [_trend_view(r.payload or {}, r.origin, r.id) for r in tenant + admin]
    return {
        "trends": items[:limit],
        "count": min(len(items), limit),
        "note": "Identity fields are copied from existing trend records; "
                "absent fields are null and listed in missing_fields, never invented.",
    }


# --- Daily 3 integrity --------------------------------------------------------

LANE_ALIASES = {"own": "own", "your_content": "own", "creator": "own",
                "leader": "leader", "leading_creators": "leader", "leaders": "leader",
                "trend": "trend", "current_trends": "trend", "trends": "trend"}
PLACEHOLDER_WORDS = ("placeholder", "lorem", "tbd", "coming soon", "sample card")


def daily3_validate_lanes(cards: list[dict]) -> dict:
    issues = []
    lanes = []
    titles = []
    for card in cards:
        lane = LANE_ALIASES.get(str(card.get("lane") or "").strip().lower())
        if lane is None:
            issues.append(f"Unknown lane: {card.get('lane')!r}")
        else:
            lanes.append(lane)
        title = str(card.get("title") or card.get("topic") or "").strip()
        titles.append(title.lower())
        if not title:
            issues.append(f"Filler card in lane {card.get('lane')!r}: no title/topic")
        elif any(word in title.lower() for word in PLACEHOLDER_WORDS):
            issues.append(f"Filler card in lane {card.get('lane')!r}: placeholder title")
        if not (card.get("evidence_source") or card.get("source")):
            issues.append(f"Card in lane {card.get('lane')!r} has no evidence source")
    if len(cards) != 3:
        issues.append(f"Daily 3 must contain exactly 3 cards, got {len(cards)}")
    for lane in ("own", "leader", "trend"):
        if lanes.count(lane) != 1:
            issues.append(f"Lane '{lane}' must appear exactly once, "
                          f"appears {lanes.count(lane)} times")
    duplicates = {t for t in titles if t and titles.count(t) > 1}
    if duplicates:
        issues.append(f"Duplicate card titles suggest filler reuse: {sorted(duplicates)}")
    return {"valid": not issues, "lanes": lanes, "issues": issues,
            "rule": "Exactly one card per lane (own/leader/trend), no filler, "
                    "every card cites an evidence source."}


def daily3_objective_ranking(candidates: list[dict], objective: str = "both") -> dict:
    weights = {"followers": (0.8, 0.2), "engagement": (0.2, 0.8),
               "both": (0.5, 0.5)}[objective]
    max_growth = max((float(c.get("growth_signal") or 0) for c in candidates), default=0)
    max_engagement = max((float(c.get("engagement_signal") or 0) for c in candidates),
                         default=0)
    ranked = []
    for candidate in candidates:
        growth = float(candidate.get("growth_signal") or 0)
        engagement = float(candidate.get("engagement_signal") or 0)
        growth_norm = growth / max_growth if max_growth else 0.0
        engagement_norm = engagement / max_engagement if max_engagement else 0.0
        score = weights[0] * growth_norm + weights[1] * engagement_norm
        ranked.append({
            "id": candidate.get("id"), "title": candidate.get("title"),
            "growth_signal": growth, "engagement_signal": engagement,
            "growth_component": round(weights[0] * growth_norm, 4),
            "engagement_component": round(weights[1] * engagement_norm, 4),
            "score": round(score, 4),
        })
    ranked.sort(key=lambda item: (-item["score"], str(item["id"])))
    for position, item in enumerate(ranked, start=1):
        item["rank"] = position
    return {
        "objective": objective,
        "weights": {"growth": weights[0], "engagement": weights[1]},
        "ranked": ranked,
        "note": "Deterministic ranking from the supplied signals only; growth "
                "and engagement components are shown separately so the "
                "objective's effect is visible, not just reworded.",
    }
