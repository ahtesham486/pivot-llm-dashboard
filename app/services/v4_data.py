"""Pivot v4 slice E: data / calibration / seed completion.

Features: F045 derived conversion/retention segments, F073 second-model
premium recheck, F083 leader seed import tooling + LLM principle extraction,
F085 trend-index calibration, F119 cohort-prior computation/seeding,
F121 blind-comparison corpus builder + runner.

Honesty rules (same contract as the v3 completion slices):
* Nothing here invents data, metrics, evaluations or seed content. Every
  number is computed from recorded rows, carries its sample size ``n`` and
  a ``method``/``evidence_origin`` label, and is ``unavailable`` (with the
  counts that were found) when the recorded evidence is too thin.
* Derived F045 segments are labelled derived and are *not* platform
  retention: comment timing after publication and save/share conversion
  proxies describe attention decay/conversion, never within-video watch
  retention. Recorded platform/creator segments, when present, win.
* LLM paths (F073 second model, F083 principles) are env-gated and use the
  real provider client (``LLMClient.request`` for creator data so consent
  is enforced; direct provider call for the admin-curated leader corpus).
  Unconfigured/failed LLM => the existing deterministic path, labelled as
  a fallback. ``chat_fn`` injection exists for tests only.
* Cohort priors (F119) are computed only from creators who granted cohort
  consent for that platform, are platform-isolated, aggregate-only, and
  are not served below the privacy threshold (20 creators, matching
  ``CompletionReportsService.cohort_prior``).
* Blind-comparison runs (F121) report the actual pair/vote N. Synthetic
  pairs are rejected from the approved corpus import; a sub-200 run makes
  no evaluation claim (``passes=None``).

Persistence is the additive completion tables only
(``CompletionRecord`` tenant scope / ``AdminCompletionRecord`` admin scope);
existing tables are read, never mutated, except the F073 safeguard record
lifecycle (same record the v3 safeguard functions own) and F083
``LeaderProfile`` upserts via the existing ``import_corpus_seed``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from statistics import median

from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.completion import AdminCompletionRecord, CompletionRecord
from app.models.engine import CommentRecord, DailySet, IdeaVersion, Outcome, Publication
from app.models.entities import now
from app.models.platform import LeaderProfile
from app.services.completion_leaders import (
    HANDLE_RE,
    K_PRINCIPLES,
    _hashtags,
    _leader_evidence,
    _top_terms,
    corpus_coverage,
    extract_leader_principles,
    import_corpus_seed,
    leader_alias,
    trend_scores,
)
from app.services.completion_reports import CompletionReportsService, baseline_ref, bucket
from app.services.leaders import TIERS

NON_CAUSAL = "descriptive_observational_not_causal"

# Record kinds (v4.* namespace; F119/F083 deliberately reuse v3 kinds so the
# existing readers serve what this module computes/seeds).
K_DERIVED_SEGMENTS = "v4.derived_segments"
K_TREND_CALIBRATION = "v4.trend_calibration"
K_TREND_LINK = "v4.trend_outcome_link"
K_TREND_SCORE = "trend_score"  # written by completion_leaders.trend_scores
K_SAFEGUARD = "negative_safeguard"  # written by completion_audience
K_COHORT_PRIOR = "reports.cohort_prior"  # read by CompletionReportsService
K_COHORT_CONSENT = "reports.cohort_consent"
K_COHORT_ATTEMPT = "v4.cohort_compute_attempt"
K_BLIND_PAIRS = "v4.blind_pairs"
K_BLIND_RUN = "v4.blind_run"
K_BLIND_VOTE = "reports.blind_vote"

MIN_COHORT_CREATORS = 20  # privacy threshold; also enforced by the reader
BLIND_TARGET_PAIRS = 200


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def _f(value):
    return (
        float(value)
        if isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
        else None
    )


def _aware(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _hash(payload) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def unavailable(feature, reason, **extra):
    return {"feature": feature, "status": "unavailable", "reason": reason,
            "causal_claim": False, **extra}


def _summary(values):
    if not values:
        return {"n": 0, "median": None, "mean": None, "min": None, "max": None}
    return {"n": len(values), "median": median(values),
            "mean": sum(values) / len(values), "min": min(values), "max": max(values)}


def _percentile(sorted_values, q):
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return sorted_values[int(pos)]
    return sorted_values[lo] * (hi - pos) + sorted_values[hi] * (pos - lo)


def _env_flag(env, name):
    source = os.environ if env is None else env
    return str(source.get(name, "")).strip().lower() in {"1", "true", "yes", "on"}


async def _tenant_record(db, user_id, kind, key):
    return await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == kind,
            CompletionRecord.key == key,
        )
    )


async def _upsert_tenant(db, user_id, kind, key, *, status="active", origin="creator_owned",
                         payload=None, numeric=None):
    row = await _tenant_record(db, user_id, kind, key)
    if row is None:
        row = CompletionRecord(user_id=user_id, kind=kind, key=key[:200])
        db.add(row)
    row.status, row.origin = status, origin
    row.payload = payload or {}
    row.numeric_value = numeric
    await db.flush()
    return row


async def _admin_record(db, kind, key):
    return await db.scalar(
        select(AdminCompletionRecord).where(
            AdminCompletionRecord.kind == kind, AdminCompletionRecord.key == key
        )
    )


async def _upsert_admin(db, kind, key, *, status="active", origin="system", payload=None,
                        numeric=None):
    row = await _admin_record(db, kind, key)
    if row is None:
        row = AdminCompletionRecord(kind=kind, key=key[:200])
        db.add(row)
    row.status, row.origin = status, origin
    row.payload = payload or {}
    row.numeric_value = numeric
    await db.flush()
    return row


# --------------------------------------------------------------------------
# LLM plumbing (real provider client; chat_fn/http_client are test seams)
# --------------------------------------------------------------------------


def _provider_defaults(settings):
    """(api_key, base_url, default_model) from the existing LLM config."""
    if settings.llm_provider == "openai":
        return (settings.openai_api_key.get_secret_value(),
                settings.openai_base_url.rstrip("/"), settings.model_analysis)
    return (settings.openrouter_api_key.get_secret_value(),
            "https://openrouter.ai/api/v1", settings.model_analysis)


def second_model_config(env=None):
    """F073 second-model config. Env: SECOND_MODEL_ENABLED, SECOND_MODEL_NAME,
    optional SECOND_MODEL_API_KEY / SECOND_MODEL_BASE_URL (default: reuse the
    configured LLM provider credentials via LLMClient)."""
    env = env if env is not None else os.environ
    model = str(env.get("SECOND_MODEL_NAME") or "").strip()
    return {
        "enabled": _env_flag(env, "SECOND_MODEL_ENABLED") and bool(model),
        "model": model or None,
        "api_key": str(env.get("SECOND_MODEL_API_KEY") or "").strip() or None,
        "base_url": str(env.get("SECOND_MODEL_BASE_URL") or "").strip().rstrip("/") or None,
        "configured": bool(model),
    }


def principle_llm_config(env=None):
    """F083 principle-extraction LLM config. Env: PRINCIPLE_LLM_ENABLED
    (legacy COMPLETION_LEADERS_LLM_PRINCIPLES=1 also honoured),
    PRINCIPLE_LLM_MODEL / _API_KEY / _BASE_URL (defaults: provider config)."""
    env = env if env is not None else os.environ
    settings = get_settings()
    key, base, default_model = _provider_defaults(settings)
    return {
        "enabled": _env_flag(env, "PRINCIPLE_LLM_ENABLED")
        or _env_flag(env, "COMPLETION_LEADERS_LLM_PRINCIPLES"),
        "model": str(env.get("PRINCIPLE_LLM_MODEL") or "").strip() or default_model,
        "api_key": str(env.get("PRINCIPLE_LLM_API_KEY") or "").strip() or key or None,
        "base_url": str(env.get("PRINCIPLE_LLM_BASE_URL") or "").strip().rstrip("/") or base,
    }


async def _chat_json(db, user_id, *, model, system, user_payload, api_key=None,
                     base_url=None, chat_fn=None, http_client=None, max_tokens=1200):
    """One chat/completions JSON call; returns the parsed JSON object.

    Creator data (``user_id`` set, no custom key) goes through
    ``LLMClient.request`` so processing consent is enforced. A custom
    key/base (second model / admin corpus) calls the provider directly via
    the pooled HTTP client; creator consent is still checked first when a
    user_id is present. Raises AppError on any failure -- callers fall back
    to the deterministic path and label it.
    """
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False,
                                                   default=str)},
        ],
        "max_completion_tokens": max_tokens,
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    if chat_fn is not None:  # test seam: async callable(payload) -> provider dict
        response = await chat_fn(payload)
    elif api_key or base_url:
        if user_id:
            from app.services.foundation_controls import require_processing

            await require_processing(db, user_id)
        settings = get_settings()
        default_key, default_base, _ = _provider_defaults(settings)
        key, base = api_key or default_key, (base_url or default_base).rstrip("/")
        if not key:
            raise AppError("CONFIGURATION_ERROR", "No LLM API key configured", 503)
        client = http_client
        if client is None:
            from app.services.http_pool import get_http_client

            client = await get_http_client()
        resp = await client.post(
            base + "/chat/completions",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json=payload,
            timeout=settings.llm_timeout_seconds,
        )
        if resp.status_code >= 400:
            raise AppError("LLM_UNAVAILABLE",
                           f"Language model request failed (HTTP {resp.status_code})", 502)
        response = resp.json()
    else:
        from app.services.llm import LLMClient

        response = await LLMClient(db, user_id, client=http_client).request(
            "chat/completions", payload
        )
    try:
        content = response["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AppError("LLM_UNAVAILABLE", "Language model returned no message", 502) from exc
    from app.services.llm import extract_json_object

    try:
        parsed = json.loads(extract_json_object(content))
    except (ValueError, TypeError) as exc:
        raise AppError("LLM_UNAVAILABLE", "Language model returned invalid JSON", 502) from exc
    if not isinstance(parsed, dict):
        raise AppError("LLM_UNAVAILABLE", "Language model returned a non-object", 502)
    return parsed


# --------------------------------------------------------------------------
# F045 -- derived conversion / retention segments
# --------------------------------------------------------------------------

TIMING_BUCKETS = [(0, 1, "0_1h"), (1, 6, "1_6h"), (6, 24, "6_24h"),
                  (24, 72, "24_72h"), (72, None, "72h_plus")]


async def derived_segments(db, user_id, *, min_posts=3, min_comments=10):
    """F045: recorded platform/creator segments win; otherwise segments are
    *derived* from the creator's own tracked publications, mature outcomes
    and comment timing, and labelled derived with method + n.

    Derived segments are post-publication attention-decay buckets and
    save/share conversion proxies. They are explicitly not within-video
    retention (no platform retention source exists); a watch-ratio proxy is
    only reported when avg-watch-time + duration were actually recorded.
    """
    reports = CompletionReportsService(db, user_id)
    recorded = await reports.conversion_retention_segments()
    if recorded.get("status") == "available":
        return {**recorded, "derived": False, "platform_retention_used": True,
                "evidence_origin": "recorded_retention_segments"}

    pubs = list((await db.scalars(
        select(Publication).where(Publication.user_id == user_id)
        .order_by(Publication.published_at))).all())
    outcomes = {}
    for outcome in (await db.scalars(
            select(Outcome).where(Outcome.user_id == user_id))).all():
        data = outcome.data or {}
        if data.get("provenance") in {"meta", "apify"} and data.get("mature", True):
            outcomes.setdefault(outcome.publication_id, {})[outcome.checkpoint] = data
    comments = list((await db.scalars(
        select(CommentRecord).where(CommentRecord.user_id == user_id,
                                    CommentRecord.deleted.is_(False)))).all())
    by_post = defaultdict(list)
    for comment in comments:
        by_post[comment.post_id].append(comment)

    per_post, timing = [], {name: [] for _, _, name in TIMING_BUCKETS}
    usable_comments = 0
    for pub in pubs:
        published = _aware(pub.published_at)
        post_comments = by_post.get(pub.platform_post_id, []) + by_post.get(pub.id, [])
        offsets = []
        for comment in post_comments:
            hours = (_aware(comment.published_at) - published).total_seconds() / 3600
            if hours < 0:
                continue
            offsets.append((hours, comment))
            for low, high, name in TIMING_BUCKETS:
                if low <= hours and (high is None or hours < high):
                    timing[name].append(comment)
                    break
        usable_comments += len(offsets)
        checkpoint_data = outcomes.get(pub.id) or {}
        data = checkpoint_data.get("d7") or checkpoint_data.get("d28") or {}
        metrics = data.get("metrics") or {}
        views = _f(metrics.get("play_count")) or _f(metrics.get("view_count"))
        saves, shares = _f(metrics.get("saves_count")), _f(metrics.get("shares_count"))
        conversion_rate = (
            (saves + shares) / views
            if views and saves is not None and shares is not None else None
        )
        duration = _f((pub.data or {}).get("duration_seconds")) or _f(
            (pub.data or {}).get("duration"))
        watch = None
        for key in ("avg_watch_time_seconds", "average_watch_time_seconds",
                    "avg_watch_time", "average_watch_time"):
            watch = _f(metrics.get(key)) or _f(data.get(key))
            if watch is not None:
                break
        early = sum(1 for h, _ in offsets if h < 6)
        per_post.append({
            "publication_id": pub.id,
            "published_at": published.isoformat(),
            "comments_with_timing": len(offsets),
            "early_comment_share_6h": early / len(offsets) if offsets else None,
            "median_comment_delay_hours": median([h for h, _ in offsets]) if offsets else None,
            "views": views,
            "conversion_proxy_rate_saves_shares_per_view": conversion_rate,
            "watch_ratio_proxy": (watch / duration) if watch is not None and duration else None,
            "has_mature_outcome": bool(checkpoint_data),
        })

    posts_with_outcome = sum(1 for p in per_post if p["has_mature_outcome"])
    if posts_with_outcome < min_posts or usable_comments < min_comments:
        return unavailable(
            "F045", "insufficient_tracked_data_for_derived_segments",
            derived=True, platform_retention_used=False,
            posts=len(pubs), posts_with_mature_outcome=posts_with_outcome,
            comments_with_timing=usable_comments,
            required={"min_posts_with_mature_outcome": min_posts,
                      "min_comments_with_timing": min_comments},
            detail="No recorded platform retention segments, and too little "
                   "tracked publication/outcome/comment-timing data to derive "
                   "segments honestly. Nothing is inferred from transcripts.",
        )

    def bucket_view(rows):
        classified = [c.classification for c in rows
                      if c.classification and c.classification.get("sentiment") != "unclear"]
        n = len(classified)
        share = lambda pred: (sum(1 for c in classified if pred(c)) / n) if n else None  # noqa: E731
        return {
            "comments": len(rows),
            "share_of_timed_comments": len(rows) / usable_comments if usable_comments else None,
            "classified_n": n,
            "negative_creator_post_share": share(
                lambda c: c.get("sentiment") == "negative"
                and c.get("target") in {"creator", "post"}),
            "request_intent_share": share(lambda c: c.get("intent") == "request"),
        }

    # Conversion segments: posts split by early-comment share tercile.
    conv_posts = [p for p in per_post
                  if p["conversion_proxy_rate_saves_shares_per_view"] is not None
                  and p["early_comment_share_6h"] is not None]
    conversion_segments = []
    if len(conv_posts) >= 3:
        ordered = sorted(conv_posts, key=lambda p: p["early_comment_share_6h"])
        n = len(ordered)
        groups = [("low_early_attention", ordered[: n // 3]),
                  ("mid_early_attention", ordered[n // 3: 2 * n // 3]),
                  ("high_early_attention", ordered[2 * n // 3:])]
        for name, group in groups:
            if group:
                conversion_segments.append({
                    "segment": name,
                    "posts": len(group),
                    "early_comment_share_6h": _summary(
                        [p["early_comment_share_6h"] for p in group]),
                    "conversion_proxy_rate": _summary(
                        [p["conversion_proxy_rate_saves_shares_per_view"] for p in group]),
                })
    watch_ratios = [p["watch_ratio_proxy"] for p in per_post if p["watch_ratio_proxy"] is not None]
    result = {
        "feature": "F045",
        "status": "available",
        "derived": True,
        "platform_retention_used": False,
        "evidence_origin": "own_tracked_publications_outcomes_comment_timing",
        "method": "derived_v1: comment-timing attention-decay buckets after "
                  "publication + saves/shares-per-view conversion proxy grouped "
                  "by early (6h) comment-share tercile; watch-ratio proxy only "
                  "when avg watch time and duration were recorded",
        "interpretation": NON_CAUSAL,
        "causal_claim": False,
        "n": {"posts": len(pubs), "posts_with_mature_outcome": posts_with_outcome,
              "comments_with_timing": usable_comments,
              "posts_with_conversion_proxy": len(conv_posts),
              "posts_with_watch_ratio_proxy": len(watch_ratios)},
        "attention_decay_segments": {name: bucket_view(timing[name])
                                     for _, _, name in TIMING_BUCKETS},
        "conversion_segments": conversion_segments,
        "watch_ratio_proxy": (_summary(watch_ratios) if watch_ratios else
                              {"n": 0, "status": "unavailable",
                               "reason": "avg_watch_time_or_duration_not_recorded"}),
        "per_post": per_post,
        "limitations": [
            "Derived from comment timing and outcome metrics; this is not "
            "platform within-video retention and must not be presented as such.",
            "Conversion proxy is saves+shares per view from recorded outcome "
            "metrics, not tracked purchases/follows.",
        ],
        "computed_at": now().isoformat(),
    }
    await _upsert_tenant(db, user_id, K_DERIVED_SEGMENTS, "latest",
                         status="available", payload=result, numeric=usable_comments)
    await db.commit()
    return result


# --------------------------------------------------------------------------
# F073 -- second-model premium recheck (+ admin review queue)
# --------------------------------------------------------------------------

SECOND_MODEL_DISAGREE_DELTA = 0.15


async def second_model_recheck(db, user_id, post_id, *, is_premium, chat_fn=None,
                               http_client=None, env=None, sample_limit=100):
    """F073 premium recheck with an optional real second model.

    Env-gated (SECOND_MODEL_ENABLED + SECOND_MODEL_NAME). When configured,
    a bounded sample of the post's comments is classified by the second
    model; disagreement with the first-pass safeguard verdict (different
    side of the threshold, or share differing by >= 0.15) puts the record
    in ``admin_review_queue`` state instead of silently flipping it. When
    unconfigured or the model call fails, the existing deterministic
    strict-label recheck runs and is labelled as the fallback.
    """
    if not is_premium:
        raise AppError("PREMIUM_REQUIRED", "Premium recheck requires a premium entitlement", 403)
    from app.services.completion_audience import premium_recheck

    row = await _tenant_record(db, user_id, K_SAFEGUARD, post_id)
    if row is None:
        raise AppError("SAFEGUARD_NOT_EVALUATED", "Evaluate the safeguard for this post first", 409)
    config = second_model_config(env)
    if not config["enabled"]:
        result = await premium_recheck(db, user_id, post_id, is_premium=True)
        return {**result, "feature": "F073", "second_model_used": False,
                "fallback": "deterministic_strict_label_recheck",
                "fallback_reason": "second_model_not_configured"
                if not config["configured"] else "second_model_disabled"}
    comments = list((await db.scalars(
        select(CommentRecord).where(CommentRecord.user_id == user_id,
                                    CommentRecord.post_id == post_id,
                                    CommentRecord.deleted.is_(False))
        .order_by(CommentRecord.published_at).limit(sample_limit))).all())
    if not comments:
        result = await premium_recheck(db, user_id, post_id, is_premium=True)
        return {**result, "feature": "F073", "second_model_used": False,
                "fallback": "deterministic_strict_label_recheck",
                "fallback_reason": "no_comments_to_recheck"}
    threshold = (row.payload or {}).get("threshold_lower_ci", 0.20)
    first_ci = (row.payload or {}).get("negative_ci") or {}
    first_share = first_ci.get("estimate")
    first_triggered = bool((row.payload or {}).get("triggered"))
    try:
        parsed = await _chat_json(
            db, user_id, model=config["model"],
            system="You are an independent second reviewer. Classify each comment: "
                   "is it negative toward the creator or the post itself? Reply "
                   "with JSON only: {\"negative_count\": int, \"sample_size\": int, "
                   "\"rationale\": string}. Count only comments negative toward "
                   "creator/post, not negative about other topics.",
            user_payload={"comments": [c.text[:280] for c in comments],
                          "sample_size": len(comments)},
            api_key=config["api_key"], base_url=config["base_url"],
            chat_fn=chat_fn, http_client=http_client,
        )
        negative = parsed.get("negative_count")
        sample = parsed.get("sample_size", len(comments))
        if (not isinstance(negative, int) or isinstance(negative, bool)
                or not isinstance(sample, int) or sample != len(comments)
                or not 0 <= negative <= sample):
            raise AppError("LLM_UNAVAILABLE", "Second model returned invalid counts", 502)
    except AppError as exc:
        result = await premium_recheck(db, user_id, post_id, is_premium=True)
        return {**result, "feature": "F073", "second_model_used": False,
                "fallback": "deterministic_strict_label_recheck",
                "fallback_reason": f"second_model_failed:{exc.code}"}
    second_share = negative / sample
    second_triggered = second_share > threshold
    disagreement = second_triggered != first_triggered or (
        first_share is not None and abs(second_share - first_share) >= SECOND_MODEL_DISAGREE_DELTA
    )
    recheck = {
        "method": "second_model_recheck",
        "second_model_used": True,
        "model": config["model"],
        "sample_size": sample,
        "negative_count": negative,
        "negative_share": second_share,
        "first_pass_negative_share": first_share,
        "first_pass_triggered": first_triggered,
        "threshold": threshold,
        "agreement": not disagreement,
        "rationale": str(parsed.get("rationale") or "")[:500],
        "at": now().isoformat(),
    }
    row.payload = {
        **(row.payload or {}),
        "premium_recheck": recheck,
        "history": (row.payload or {}).get("history", []) + [
            {"event": "second_model_recheck", "agreement": not disagreement,
             "at": recheck["at"]}],
    }
    row.status = ("admin_review_queue" if disagreement
                  else "safeguard_triggered" if second_triggered else "recheck_cleared")
    await db.commit()
    return {"feature": "F073", "id": row.id, "status": row.status,
            "second_model_used": True, "premium_recheck": recheck,
            "admin_review_required": disagreement}


async def admin_review_queue(db):
    """F073 admin queue: safeguard records awaiting a human decision."""
    rows = (await db.scalars(
        select(CompletionRecord).where(CompletionRecord.kind == K_SAFEGUARD,
                                       CompletionRecord.status == "admin_review_queue")
        .order_by(CompletionRecord.created_at))).all()
    return {"feature": "F073", "queue": [
        {"record_id": r.id, "user_id": r.user_id, "post_id": r.key,
         "status": r.status, "premium_recheck": (r.payload or {}).get("premium_recheck"),
         "first_pass_negative_ci": (r.payload or {}).get("negative_ci")}
        for r in rows], "count": len(rows)}


async def resolve_admin_review(db, user_id, post_id, *, admin_actor, decision, note=""):
    """Resolve a queued (or triggered/cleared) safeguard from the admin side."""
    if decision not in {"uphold", "dismiss"}:
        raise AppError("INVALID_DECISION", "decision must be uphold or dismiss", 422)
    row = await _tenant_record(db, user_id, K_SAFEGUARD, post_id)
    if row is None:
        raise AppError("SAFEGUARD_NOT_EVALUATED", "Evaluate the safeguard for this post first", 409)
    if row.status not in {"admin_review_queue", "safeguard_triggered", "recheck_cleared",
                          "creator_overridden"}:
        raise AppError("SAFEGUARD_NOT_REVIEWABLE",
                       f"Safeguard is {row.status}; nothing to review", 409)
    row.status = "admin_upheld" if decision == "uphold" else "admin_dismissed"
    row.payload = {**(row.payload or {}),
                   "admin_review": {"actor": admin_actor, "decision": decision,
                                    "note": note, "at": now().isoformat()},
                   "history": (row.payload or {}).get("history", []) + [
                       {"event": "admin_review", "decision": decision,
                        "at": now().isoformat()}]}
    await db.commit()
    return {"feature": "F073", "id": row.id, "status": row.status,
            "admin_review": row.payload["admin_review"]}


# --------------------------------------------------------------------------
# F083 -- leader seed import tooling + LLM principle extraction
# --------------------------------------------------------------------------

SEED_PLATFORMS = {"instagram", "tiktok", "youtube", "facebook", "x", "linkedin",
                  "threads", "pinterest", "snapchat"}
SEED_FIELDS = {"username", "platform", "display_name", "tier", "country", "language",
               "source_url", "screening_notes", "content_areas", "taxonomy_ids",
               "followers", "evidence_urls", "data"}

LEADER_SEED_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Pivot leader corpus seed (F083) -- admin-supplied, never generated",
    "type": "object",
    "required": ["entries"],
    "properties": {
        "target_per_niche": {"type": "integer", "minimum": 1, "default": 50},
        "entries": {
            "type": "array", "maxItems": 5000,
            "items": {
                "type": "object",
                "required": ["username", "content_areas", "screening_notes"],
                "additionalProperties": False,
                "properties": {
                    "username": {"type": "string", "pattern": "^[A-Za-z0-9_.]{1,60}$",
                                 "description": "Handle without @; must be a real, "
                                                "admin-verified account."},
                    "platform": {"type": "string", "enum": sorted(SEED_PLATFORMS),
                                 "default": "instagram"},
                    "display_name": {"type": "string", "maxLength": 200},
                    "tier": {"type": "string", "enum": list(TIERS)},
                    "country": {"type": "string", "maxLength": 100},
                    "language": {"type": "string", "maxLength": 100},
                    "source_url": {"type": "string", "format": "uri",
                                   "description": "Where the admin verified this leader."},
                    "screening_notes": {"type": "string", "minLength": 1, "maxLength": 3000,
                                        "description": "Why this leader passed screening; "
                                                       "required -- unscreened seeds are rejected."},
                    "content_areas": {"type": "array", "minItems": 1, "maxItems": 10,
                                      "items": {"type": "string", "minLength": 1},
                                      "description": "Niches this leader counts toward "
                                                     "(coverage target ~50/niche)."},
                    "taxonomy_ids": {"type": "array", "items": {"type": "string"}},
                    "followers": {"type": "number", "minimum": 0,
                                  "description": "Recorded follower count at screening time."},
                    "evidence_urls": {"type": "array", "items": {"type": "string",
                                                                 "format": "uri"}},
                    "data": {"type": "object"},
                },
            },
        },
    },
}


def validate_leader_seed(entries, *, target_per_niche=50):
    """F083 pure validation + coverage report for an admin-supplied seed.

    Returns per-entry errors (invalid entries are never imported), warnings
    for unknown fields, duplicate detection, and per-niche coverage of the
    *valid* entries against the target. No seed content is created here.
    """
    errors, warnings, valid = [], [], []
    seen = {}
    if not isinstance(entries, list):
        return {"valid": False, "errors": [{"index": None, "field": "entries",
                                            "error": "entries_must_be_a_list"}],
                "warnings": [], "valid_entries": [], "coverage": {}}
    for idx, entry in enumerate(entries):
        entry_errors = []
        if not isinstance(entry, dict):
            errors.append({"index": idx, "field": None, "error": "entry_must_be_an_object"})
            continue
        for field in sorted(set(entry) - SEED_FIELDS):
            warnings.append({"index": idx, "field": field, "warning": "unknown_field_ignored"})
        username = str(entry.get("username") or "").strip().lstrip("@").lower()
        if not HANDLE_RE.match(username):
            entry_errors.append({"index": idx, "field": "username",
                                 "error": "username_missing_or_invalid_handle"})
        platform = str(entry.get("platform") or "instagram").lower()
        if platform not in SEED_PLATFORMS:
            entry_errors.append({"index": idx, "field": "platform",
                                 "error": f"platform_must_be_one_of_{sorted(SEED_PLATFORMS)}"})
        areas = entry.get("content_areas")
        if (not isinstance(areas, list) or not areas
                or any(not isinstance(a, str) or not a.strip() for a in areas)):
            entry_errors.append({"index": idx, "field": "content_areas",
                                 "error": "at_least_one_nonempty_content_area_required"})
        if not str(entry.get("screening_notes") or "").strip():
            entry_errors.append({"index": idx, "field": "screening_notes",
                                 "error": "screening_notes_required_unscreened_seed_rejected"})
        if entry.get("tier") is not None and entry["tier"] not in TIERS:
            entry_errors.append({"index": idx, "field": "tier",
                                 "error": f"tier_must_be_one_of_{list(TIERS)}"})
        for field in ("source_url",):
            value = entry.get(field)
            if value and not str(value).startswith(("http://", "https://")):
                entry_errors.append({"index": idx, "field": field,
                                     "error": "must_be_http_url"})
        evidence_urls = entry.get("evidence_urls") or []
        if not isinstance(evidence_urls, list) or any(
                not str(u).startswith(("http://", "https://")) for u in evidence_urls):
            entry_errors.append({"index": idx, "field": "evidence_urls",
                                 "error": "must_be_list_of_http_urls"})
        if entry.get("followers") is not None and _f(entry["followers"]) is None:
            entry_errors.append({"index": idx, "field": "followers",
                                 "error": "followers_must_be_nonnegative_number"})
        if isinstance(areas, list) and len(areas) > 10:
            entry_errors.append({"index": idx, "field": "content_areas",
                                 "error": "at_most_10_content_areas"})
        if entry.get("taxonomy_ids") is not None and not isinstance(
                entry["taxonomy_ids"], list):
            entry_errors.append({"index": idx, "field": "taxonomy_ids",
                                 "error": "taxonomy_ids_must_be_a_list"})
        if entry.get("data") is not None and not isinstance(entry["data"], dict):
            entry_errors.append({"index": idx, "field": "data", "error": "data_must_be_object"})
        key = (platform, username)
        if username and key in seen:
            entry_errors.append({"index": idx, "field": "username",
                                 "error": f"duplicate_of_entry_{seen[key]}"})
        elif username:
            seen[key] = idx
        if entry_errors:
            errors.extend(entry_errors)
        else:
            valid.append({**entry, "username": username, "platform": platform})
    per_niche = Counter()
    for entry in valid:
        for area in entry["content_areas"]:
            per_niche[str(area)] += 1
    coverage = {niche: {"valid_seed_entries": count, "target_per_niche": target_per_niche,
                        "shortfall": max(0, target_per_niche - count)}
                for niche, count in sorted(per_niche.items())}
    return {
        "feature": "F083",
        "valid": not errors,
        "entries_received": len(entries),
        "valid_count": len(valid),
        "invalid_count": len(entries) - len(valid),
        "errors": errors,
        "warnings": warnings,
        "coverage_of_valid_seed": coverage,
        "target_per_niche": target_per_niche,
        "valid_entries": valid,
        "seed_content_origin": "admin_supplied_only_nothing_generated",
    }


async def import_leader_seed(db, entries, *, actor="admin", target_per_niche=50,
                             dry_run=False):
    """F083 admin import: validate, then import valid entries through the
    existing corpus import (candidate/screening only, never auto-approved).
    ``dry_run`` returns the validation/coverage report with no writes."""
    report = validate_leader_seed(entries, target_per_niche=target_per_niche)
    valid_entries = report.pop("valid_entries")
    if dry_run:
        return {**report, "dry_run": True, "imported": None,
                "corpus_coverage": await corpus_coverage(db, target_per_niche=target_per_niche)}
    if not valid_entries:
        return {**report, "dry_run": False, "imported": None,
                "reason": "no_valid_entries_nothing_imported",
                "corpus_coverage": await corpus_coverage(db, target_per_niche=target_per_niche)}
    imported = await import_corpus_seed(db, valid_entries, actor=actor,
                                        target_per_niche=target_per_niche)
    return {**report, "dry_run": False, "imported": imported,
            "corpus_coverage": imported["coverage"]}


async def extract_principles_llm(db, leader_id, *, chat_fn=None, http_client=None,
                                 env=None, min_support=2):
    """F083 principle extraction wired to the real LLM client, env-gated
    (PRINCIPLE_LLM_ENABLED). Principles must cite stored evidence ids or
    they are discarded. Unconfigured/failed/uncited => deterministic
    extraction, labelled as fallback. No evidence => no principles."""
    leader = await db.get(LeaderProfile, leader_id)
    if leader is None:
        raise AppError("NOT_FOUND", "Leader not found", 404)
    config = principle_llm_config(env)
    if not config["enabled"] or not config["api_key"]:
        result = await extract_leader_principles(db, leader_id, min_support=min_support)
        return {**result, "llm_used": False,
                "fallback": "deterministic_pattern_extraction_v1",
                "fallback_reason": "principle_llm_disabled" if not config["enabled"]
                else "principle_llm_no_api_key"}
    items = await _leader_evidence(db, leader)
    if not items:
        result = await extract_leader_principles(db, leader_id, min_support=min_support)
        return {**result, "llm_used": False,
                "fallback": "deterministic_pattern_extraction_v1",
                "fallback_reason": "no_stored_evidence_for_leader"}
    try:
        parsed = await _chat_json(
            db, None, model=config["model"],
            system="Extract recurring content principles from the stored evidence "
                   "posts only. Reply with JSON only: {\"principles\": [{\"principle\": "
                   "string, \"kind\": string, \"evidence_ids\": [string]}]}. Every "
                   "principle must cite the evidence ids that support it; do not "
                   "invent facts, metrics or posts that are not in the evidence.",
            user_payload={"evidence": [{"id": i["id"], "format": i["format"],
                                        "text": i["text"][:600]} for i in items[:40]]},
            api_key=config["api_key"], base_url=config["base_url"],
            chat_fn=chat_fn, http_client=http_client, max_tokens=2000,
        )
    except AppError as exc:
        result = await extract_leader_principles(db, leader_id, min_support=min_support)
        return {**result, "llm_used": False,
                "fallback": "deterministic_pattern_extraction_v1",
                "fallback_reason": f"principle_llm_failed:{exc.code}"}
    valid_ids = {i["id"] for i in items}
    principles = []
    for entry in parsed.get("principles") or []:
        if not isinstance(entry, dict):
            continue
        cited = [c for c in entry.get("evidence_ids", []) if c in valid_ids]
        if cited and entry.get("principle"):
            principles.append({
                "principle": str(entry["principle"])[:500],
                "kind": str(entry.get("kind") or "llm_extracted")[:80],
                "support_count": len(cited),
                "sample_count": len(items),
                "evidence_ids": cited,
                "method": "llm_env_gated_citation_checked",
            })
    if not principles:
        result = await extract_leader_principles(db, leader_id, min_support=min_support)
        return {**result, "llm_used": False,
                "fallback": "deterministic_pattern_extraction_v1",
                "fallback_reason": "llm_principles_uncited_or_empty_discarded"}
    texts = [i["text"] for i in items]
    result = {
        "leader_alias": leader_alias(leader.id),
        "tier": leader.tier,
        "content_areas": list(leader.content_areas or []),
        "evidence_sample_count": len(items),
        "screening_notes_included": bool(leader.screening_notes),
        "top_terms": _top_terms(texts),
        "hashtags": _hashtags(texts),
        "principles": principles,
        "method": "llm_env_gated_citation_checked",
        "llm_requested": True,
        "llm_used": True,
        "model": config["model"],
        "confidence_calibrated": False,
        "limitations": ["Principles describe stored evidence only; no performance "
                        "causality claimed."],
        "evidence_origin": "admin_curated_leader_corpus",
    }
    await _upsert_admin(db, K_PRINCIPLES, leader.id, status="completed",
                        origin="leader_corpus", payload=result)
    await db.commit()
    return result


# --------------------------------------------------------------------------
# F085 -- trend-index calibration from stored outcomes
# --------------------------------------------------------------------------


async def record_trend_outcome_link(db, user_id, *, topic, publication_id,
                                    composite_index=None):
    """Record an exact prediction->publication link for F085 calibration.

    The composite index is taken from the stored trend-score record when not
    supplied; it is never invented -- no stored score and no supplied index
    is an error.
    """
    topic = str(topic or "").strip().casefold()
    if not topic:
        raise AppError("TREND_LINK_INVALID", "topic is required", 422)
    pub = await db.scalar(select(Publication).where(
        Publication.id == publication_id, Publication.user_id == user_id))
    if pub is None:
        raise AppError("NOT_FOUND", "Publication not found", 404)
    if composite_index is None:
        record = await _tenant_record(db, user_id, K_TREND_SCORE, topic[:200])
        composite_index = (record.payload or {}).get("composite_index") if record else None
    if _f(composite_index) is None or composite_index > 100:
        raise AppError("TREND_LINK_INVALID",
                       "No stored composite index for this topic; compute trend "
                       "scores first or supply the recorded index", 422)
    payload = {"topic": topic, "publication_id": publication_id,
               "composite_index_at_prediction": float(composite_index),
               "predicted_at": now().isoformat(),
               "evidence_origin": "recorded_trend_score_link"}
    await _upsert_tenant(db, user_id, K_TREND_LINK, f"{topic}:{publication_id}"[:200],
                         origin="trend", payload=payload, numeric=float(composite_index))
    await db.commit()
    return {"feature": "F085", "status": "recorded", **payload}


def _calibration_bins(pairs):
    """pairs: [(predicted_probability, outcome_0_1)] -> quartile bins + scores."""
    bins = []
    for low in (0.0, 0.25, 0.5, 0.75):
        members = [(p, y) for p, y in pairs
                   if low <= p < low + 0.25 or (low == 0.75 and p == 1.0)]
        bins.append({
            "bin": [low, low + 0.25],
            "n": len(members),
            "mean_predicted": sum(p for p, _ in members) / len(members) if members else None,
            "observed_rate": sum(y for _, y in members) / len(members) if members else None,
        })
    n = len(pairs)
    return {
        "bins": bins,
        "brier_score": sum((p - y) ** 2 for p, y in pairs) / n if n else None,
        "expected_calibration_error": (
            sum(b["n"] / n * abs(b["mean_predicted"] - b["observed_rate"])
                for b in bins if b["n"]) if n else None),
    }


async def _trend_calibration_pairs(db, user_id, checkpoint="d7", metric="play_count"):
    """(predicted_probability, beat_baseline, topic, linkage) from stored facts.

    Exact links (v4.trend_outcome_link) are preferred; otherwise a stored
    trend score is matched to publications whose recorded data names the
    topic/hashtag. Outcomes are mature, provenance-checked ratios vs the
    frozen baseline (CompletionReportsService._mature).
    """
    reports = CompletionReportsService(db, user_id)
    rows, _excluded = await reports._mature(checkpoint, metric)
    ratio_by_pub = {r["publication_id"]: r["ratio"] for r in rows if r["ratio"] is not None}
    topic_by_pub = {}
    for r in rows:
        data = r["pub_data"] or {}
        topics = {str(data.get(k)).casefold() for k in ("trend_topic", "topic", "hashtag")
                  if data.get(k)}
        topics |= {str(t).casefold().lstrip("#") for t in data.get("hashtags") or []}
        topic_by_pub[r["publication_id"]] = topics
    pairs, seen = [], set()
    links = (await db.scalars(select(CompletionRecord).where(
        CompletionRecord.user_id == user_id, CompletionRecord.kind == K_TREND_LINK))).all()
    for link in links:
        payload = link.payload or {}
        pub_id, index = payload.get("publication_id"), _f(
            payload.get("composite_index_at_prediction"))
        if pub_id in ratio_by_pub and index is not None and pub_id not in seen:
            seen.add(pub_id)
            pairs.append((min(1.0, index / 100), 1.0 if ratio_by_pub[pub_id] > 1 else 0.0,
                          payload.get("topic"), "explicit_link"))
    scores = (await db.scalars(select(CompletionRecord).where(
        CompletionRecord.user_id == user_id, CompletionRecord.kind == K_TREND_SCORE))).all()
    for score in scores:
        topic = str((score.payload or {}).get("topic") or score.key).casefold()
        index = _f((score.payload or {}).get("composite_index"))
        if index is None:
            continue
        for pub_id, ratio in ratio_by_pub.items():
            if pub_id in seen or topic.lstrip("#") not in topic_by_pub.get(pub_id, set()):
                continue
            seen.add(pub_id)
            pairs.append((min(1.0, index / 100), 1.0 if ratio > 1 else 0.0,
                          topic, "topic_match_recorded_publication_data"))
    return pairs


async def calibrate_trend_indices(db, user_id, *, min_n=8, checkpoint="d7",
                                  metric="play_count", persist=True):
    """F085 calibration: reliability bins + Brier/ECE of composite/100 as a
    beat-baseline probability, over stored outcomes. Below ``min_n`` the
    indices stay labelled uncalibrated -- bins are shown with their n but
    no calibrated probability is served."""
    pairs = await _trend_calibration_pairs(db, user_id, checkpoint, metric)
    n = len(pairs)
    calibrated = n >= min_n
    stats = _calibration_bins([(p, y) for p, y, _t, _l in pairs])
    result = {
        "feature": "F085",
        "status": "calibrated" if calibrated else "uncalibrated",
        "calibrated": calibrated,
        "n": n,
        "min_n": min_n,
        "checkpoint": checkpoint,
        "metric": metric,
        "method": "composite_index/100 as predicted P(outcome ratio > frozen "
                  "baseline); quartile reliability bins, Brier score and ECE "
                  "over mature provenance-checked outcomes (F143 pattern)",
        "linkage_counts": dict(Counter(linkage for _p, _y, _t, linkage in pairs)),
        "topics": sorted({t for _p, _y, t, _l in pairs if t}),
        **stats,
        "reason": None if calibrated else
        "insufficient_stored_outcomes_linked_to_trend_scores",
        "causal_claim": False,
        "computed_at": now().isoformat(),
    }
    if persist:
        await _upsert_tenant(db, user_id, K_TREND_CALIBRATION, "latest",
                             status=result["status"], origin="trend", payload=result,
                             numeric=result["brier_score"])
        await db.commit()
    return result


async def recalibrate_all_trend_indices(db, *, user_ids=None, min_n=8):
    """Job-callable recalibration for every creator with stored trend scores
    (coordinator may schedule this; it is a plain async function)."""
    if user_ids is None:
        user_ids = list((await db.scalars(
            select(CompletionRecord.user_id).where(
                CompletionRecord.kind == K_TREND_SCORE).distinct())).all())
    results = {}
    for user_id in user_ids:
        result = await calibrate_trend_indices(db, user_id, min_n=min_n)
        results[user_id] = {"status": result["status"], "n": result["n"],
                            "brier_score": result["brier_score"]}
    return {"feature": "F085", "recalibrated_users": len(results), "results": results,
            "computed_at": now().isoformat()}


async def trend_scores_calibrated(db, user_id, *, topic=None, niche_terms=None,
                                  instant=None, min_n=8):
    """F085 trend scores with calibration labelling: each topic carries
    calibrated/uncalibrated + calibration n, and a bin-mapped calibrated
    probability only when calibration is available and its bin has n>=3."""
    scores = await trend_scores(db, user_id, topic=topic, niche_terms=niche_terms,
                                instant=instant, persist=True)
    calibration = await calibrate_trend_indices(db, user_id, min_n=min_n)
    topics = []
    for entry in scores["topics"]:
        composite = entry.get("composite_index")
        calibrated_probability = None
        if calibration["calibrated"] and composite is not None:
            p = min(1.0, composite / 100)
            for b in calibration["bins"]:
                if b["bin"][0] <= p < b["bin"][1] or (b["bin"][1] == 1.0 and p == 1.0):
                    if b["n"] >= 3:
                        calibrated_probability = b["observed_rate"]
                    break
        topics.append({**entry,
                       "calibration_status": calibration["status"],
                       "calibrated": calibration["calibrated"],
                       "calibration_n": calibration["n"],
                       "calibrated_probability_beat_baseline": calibrated_probability})
    return {"feature": "F085", "topics": topics,
            "eligible_count": scores["eligible_count"],
            "computed_at": scores["computed_at"],
            "calibration": {k: calibration[k] for k in
                            ("status", "calibrated", "n", "min_n", "bins",
                             "brier_score", "expected_calibration_error", "method")}}


# --------------------------------------------------------------------------
# F119 -- cohort prior computation / seeding / ranking blend
# --------------------------------------------------------------------------


async def compute_cohort_prior(db, *, platform="instagram", content_format="reel",
                               metric="play_count", checkpoint="d7", actor="admin",
                               min_creators=MIN_COHORT_CREATORS, expires_days=90):
    """F119: compute the cohort prior from real consenting creators only.

    Platform-isolated (consent is per platform; publications recorded for
    another platform are excluded), aggregate-only (per-creator median
    ratios, then cohort median + breakpoints; no peer rows stored/served),
    and unavailable below the privacy threshold. The result is stored in
    the exact shape ``CompletionReportsService.cohort_prior`` serves.
    """
    if min_creators < 5:
        raise AppError("COHORT_THRESHOLD_INVALID",
                       "min_creators privacy floor is 5 (serving requires 20)", 422)
    consent_rows = (await db.scalars(select(CompletionRecord).where(
        CompletionRecord.kind == K_COHORT_CONSENT,
        CompletionRecord.key == platform))).all()
    consenting = {r.user_id for r in consent_rows if (r.payload or {}).get("granted")}
    ratios_by_creator = defaultdict(list)
    if consenting:
        pairs = (await db.execute(
            select(Outcome, Publication)
            .join(Publication, Publication.id == Outcome.publication_id)
            .where(Outcome.user_id.in_(consenting),
                   Publication.user_id.in_(consenting),
                   Outcome.checkpoint == checkpoint))).all()
        for outcome, pub in pairs:
            if outcome.user_id != pub.user_id:
                continue
            data = outcome.data or {}
            if data.get("provenance") not in {"meta", "apify"} or not data.get("mature", True):
                continue
            pub_data = pub.data or {}
            if str(pub_data.get("platform") or "instagram").lower() != platform.lower():
                continue
            ref = baseline_ref(pub, checkpoint)
            fmt = pub_data.get("format") or ref.get("format")
            if content_format and fmt != content_format:
                continue
            value = _f((data.get("metrics") or {}).get(metric))
            base = _f(((ref.get("metrics") or {}).get(metric) or {}).get("median"))
            if value is None or not base:
                continue
            ratios_by_creator[pub.user_id].append(value / base)
    creator_medians = sorted(median(v) for v in ratios_by_creator.values() if v)
    creators = len(creator_medians)
    publications = sum(len(v) for v in ratios_by_creator.values())
    key = f"{platform}:{content_format}:{metric}"
    if creators < min_creators:
        await _upsert_admin(db, K_COHORT_ATTEMPT, key, status="unavailable",
                            payload={"platform": platform, "format": content_format,
                                     "metric": metric, "creators": creators,
                                     "consenting_creators": len(consenting),
                                     "publications": publications,
                                     "min_creators": min_creators, "actor": actor,
                                     "at": now().isoformat()})
        await db.commit()
        return unavailable(
            "F119", "cohort_too_small_for_privacy_threshold", platform=platform,
            format=content_format, metric=metric, creators=creators,
            consenting_creators=len(consenting), publications=publications,
            min_creators=min_creators, platform_isolated=True,
            raw_peer_rows_exposed=False,
            detail="Prior is computed only from consenting creators and is not "
                   "stored or served below the privacy threshold.")
    payload = {
        "platform": platform,
        "format": content_format,
        "metric": metric,
        "checkpoint": checkpoint,
        "creators": creators,
        "publications": publications,
        "median_ratio": median(creator_medians),
        "breakpoints": {f"p{int(q * 100)}": _percentile(creator_medians, q)
                        for q in (0.10, 0.25, 0.50, 0.75, 0.90)},
        "provenance": "computed_from_consenting_cohort_v4",
        "method": "per-creator median mature outcome/frozen-baseline ratio, "
                  "then cohort median + breakpoints; consenting creators only",
        "computed_by": actor,
        "computed_at": now().isoformat(),
        "expires_at": (now() + timedelta(days=expires_days)).isoformat(),
    }
    # New row each computation: the existing reader serves the latest.
    db.add(AdminCompletionRecord(kind=K_COHORT_PRIOR, key=key, status="available",
                                 origin="system", numeric_value=payload["median_ratio"],
                                 payload=payload))
    await db.commit()
    return {"feature": "F119", "status": "available", **payload,
            "platform_isolated": True, "raw_peer_rows_exposed": False,
            "serving_blocked_until_20_creators": creators < MIN_COHORT_CREATORS,
            "causal_claim": False}


async def seed_cohort_prior(db, *, platform, content_format, metric, median_ratio,
                            breakpoints, creators, provenance, actor="admin",
                            expires_days=90):
    """F119 admin seed of an aggregate prior computed outside the system.
    Provenance is mandatory and the aggregate is labelled admin-seeded,
    never presented as computed from the in-system cohort."""
    if not str(provenance or "").strip():
        raise AppError("COHORT_SEED_INVALID",
                       "provenance is required: state where this aggregate came from", 422)
    if creators < MIN_COHORT_CREATORS:
        raise AppError("COHORT_SEED_INVALID",
                       f"creators must be >= {MIN_COHORT_CREATORS} (privacy threshold)", 422)
    if _f(median_ratio) is None or median_ratio <= 0:
        raise AppError("COHORT_SEED_INVALID", "median_ratio must be a positive number", 422)
    if not isinstance(breakpoints, dict) or not breakpoints:
        raise AppError("COHORT_SEED_INVALID", "breakpoints object is required", 422)
    values = []
    for name in sorted(breakpoints):
        value = _f(breakpoints[name])
        if value is None:
            raise AppError("COHORT_SEED_INVALID", f"breakpoint {name} is not a number", 422)
        values.append(value)
    if values != sorted(values):
        raise AppError("COHORT_SEED_INVALID", "breakpoints must be non-decreasing", 422)
    key = f"{platform}:{content_format}:{metric}"
    payload = {
        "platform": platform, "format": content_format, "metric": metric,
        "creators": int(creators), "median_ratio": float(median_ratio),
        "breakpoints": {k: float(v) for k, v in breakpoints.items()},
        "provenance": f"admin_seeded_aggregate:{str(provenance).strip()[:300]}",
        "seeded_by": actor, "computed_at": now().isoformat(),
        "expires_at": (now() + timedelta(days=expires_days)).isoformat(),
    }
    db.add(AdminCompletionRecord(kind=K_COHORT_PRIOR, key=key, status="available",
                                 origin="system", numeric_value=float(median_ratio),
                                 payload=payload))
    await db.commit()
    return {"feature": "F119", "status": "available", **payload,
            "platform_isolated": True, "raw_peer_rows_exposed": False,
            "causal_claim": False}


async def apply_cohort_priors_v4(db, user_id, candidates, *, platform="instagram",
                                 content_format="reel", metric="play_count",
                                 prior_weight=0.25):
    """F119 ranking blend consuming the computed/seeded prior (existing
    bounded blend), annotated with the prior's provenance and cohort n."""
    reports = CompletionReportsService(db, user_id)
    prior = await reports.cohort_prior(platform, content_format, metric)
    ranked = await reports.apply_cohort_priors(
        candidates, platform=platform, content_format=content_format,
        metric=metric, prior_weight=prior_weight)
    return {**ranked,
            "prior_provenance": prior.get("provenance"),
            "prior_creators": prior.get("creators"),
            "prior_median_ratio": prior.get("median_ratio")}


# --------------------------------------------------------------------------
# F121 -- blind comparison corpus builder + runner
# --------------------------------------------------------------------------

_SYNTHETIC_MARKERS = ("synthetic", "fixture", "fabricated", "made_up", "made-up")


def _validate_blind_pair(pair):
    errors = []
    if not isinstance(pair, dict):
        return ["pair_must_be_an_object"]
    for field in ("pair_id", "engine_ref", "generic_ref", "source", "approved_by"):
        if not str(pair.get(field) or "").strip():
            errors.append(f"{field}_required")
    if pair.get("engine_ref") and pair.get("engine_ref") == pair.get("generic_ref"):
        errors.append("engine_and_generic_refs_must_differ")
    blob = f"{pair.get('source', '')} {pair.get('approved_by', '')}".casefold()
    if any(marker in blob for marker in _SYNTHETIC_MARKERS):
        errors.append("synthetic_pairs_rejected_from_approved_corpus")
    return errors


async def import_approved_pairs(db, pairs, *, corpus_name="default", actor="admin"):
    """F121 admin import of approved real pairs. Every pair needs refs, a
    source/provenance and an approver; synthetic pairs are rejected.
    Merges by pair_id into the named corpus and reports N vs the 200 target."""
    if not isinstance(pairs, list) or not pairs:
        raise AppError("BLIND_PAIRS_INVALID", "At least one pair is required", 422)
    row = await _admin_record(db, K_BLIND_PAIRS, corpus_name)
    existing = {p["pair_id"]: p for p in (row.payload or {}).get("pairs", [])} if row else {}
    imported = skipped = 0
    errors = []
    for idx, pair in enumerate(pairs):
        pair_errors = _validate_blind_pair(pair)
        if pair_errors:
            errors.append({"index": idx, "pair_id": (pair or {}).get("pair_id"),
                            "errors": pair_errors})
            skipped += 1
            continue
        if pair["pair_id"] in existing:
            skipped += 1
            continue
        existing[pair["pair_id"]] = {
            "pair_id": str(pair["pair_id"]),
            "engine_ref": str(pair["engine_ref"]),
            "generic_ref": str(pair["generic_ref"]),
            "source": str(pair["source"])[:300],
            "approved_by": str(pair["approved_by"])[:120],
            "approved_at": pair.get("approved_at") or now().isoformat(),
            "origin": "admin_approved_import",
        }
        imported += 1
    payload = {"corpus_name": corpus_name, "pairs": sorted(existing.values(),
                                                           key=lambda p: p["pair_id"]),
               "updated_by": actor, "updated_at": now().isoformat()}
    await _upsert_admin(db, K_BLIND_PAIRS, corpus_name, status="active",
                        payload=payload, numeric=len(existing))
    await db.commit()
    return {"feature": "F121", "corpus_name": corpus_name, "imported": imported,
            "skipped": skipped, "errors": errors, "pairs_total": len(existing),
            "target_pairs": BLIND_TARGET_PAIRS,
            "shortfall": max(0, BLIND_TARGET_PAIRS - len(existing))}


async def build_blind_corpus(db, *, corpus_name="default"):
    """F121 corpus from real stored evidence only: admin-approved imported
    pairs plus stored idea/daily-card records that explicitly record both an
    engine ref and a generic ref. Nothing is paired up speculatively."""
    pairs = {}
    row = await _admin_record(db, K_BLIND_PAIRS, corpus_name)
    for pair in (row.payload or {}).get("pairs", []) if row else []:
        pairs[pair["pair_id"]] = pair
    discovered = 0
    versions = (await db.scalars(select(IdeaVersion))).all()
    for version in versions:
        generic_ref = (version.data or {}).get("generic_ref")
        if generic_ref:
            pair_id = f"idea_version:{version.id}"
            if pair_id not in pairs:
                pairs[pair_id] = {"pair_id": pair_id, "engine_ref": f"idea_version:{version.id}",
                                  "generic_ref": str(generic_ref),
                                  "source": "stored_idea_version_generic_ref",
                                  "approved_by": None, "origin": "stored_evidence"}
                discovered += 1
    for daily in (await db.scalars(select(DailySet))).all():
        for card in (daily.data or {}).get("cards") or []:
            if isinstance(card, dict) and card.get("generic_ref") and card.get("idea_id"):
                pair_id = f"daily_card:{daily.id}:{card['idea_id']}"
                if pair_id not in pairs:
                    pairs[pair_id] = {"pair_id": pair_id,
                                      "engine_ref": f"idea:{card['idea_id']}",
                                      "generic_ref": str(card["generic_ref"]),
                                      "source": "stored_daily_card_generic_ref",
                                      "approved_by": None, "origin": "stored_evidence"}
                    discovered += 1
    ordered = [pairs[k] for k in sorted(pairs)]
    return {"feature": "F121", "corpus_name": corpus_name, "pairs": ordered,
            "pairs_total": len(ordered), "discovered_from_stored_evidence": discovered,
            "target_pairs": BLIND_TARGET_PAIRS,
            "shortfall": max(0, BLIND_TARGET_PAIRS - len(ordered)),
            "evidence_origin": "admin_approved_import_plus_stored_evidence_refs_only"}


def blind_presentation(pairs, *, corpus_name="default"):
    """Anonymized A/B presentation (deterministic hash order, refs only)."""
    presentation = []
    for pair in pairs:
        engine_first = bucket("blind-a", corpus_name, pair["pair_id"]) < 0.5
        presentation.append({
            "pair_id": pair["pair_id"],
            "A_ref": pair["engine_ref"] if engine_first else pair["generic_ref"],
            "B_ref": pair["generic_ref"] if engine_first else pair["engine_ref"],
        })
    return presentation


async def run_blind_comparison(db, *, corpus_name="default", actor="admin"):
    """F121 runner: build the real corpus, collect recorded blind votes for
    its pairs, and report with the actual N. Below 200 votes there is no
    pass/fail and no evaluation claim -- only interim counts."""
    corpus = await build_blind_corpus(db, corpus_name=corpus_name)
    pair_ids = {p["pair_id"] for p in corpus["pairs"]}
    votes, seen_voters = [], set()
    for row in (await db.scalars(select(CompletionRecord).where(
            CompletionRecord.kind == K_BLIND_VOTE))).all():
        payload = row.payload or {}
        if payload.get("pair_id") not in pair_ids or payload.get("winner") not in {
                "engine", "generic", "tie"}:
            continue
        voter_key = row.key
        if voter_key in seen_voters:
            continue
        seen_voters.add(voter_key)
        votes.append(payload["winner"])
    report = {
        "feature": "F121",
        "corpus_name": corpus_name,
        "pairs": corpus["pairs_total"],
        "target_pairs": BLIND_TARGET_PAIRS,
        "pair_shortfall": corpus["shortfall"],
        "votes": len(votes),
        "interim_counts": dict(Counter(votes)),
        "run_by": actor,
        "run_at": now().isoformat(),
        "evidence_origin": corpus["evidence_origin"],
    }
    if len(votes) < BLIND_TARGET_PAIRS:
        report.update({
            "status": "unavailable",
            "reason": "approved_200_pair_corpus_not_reached",
            "required_votes": BLIND_TARGET_PAIRS,
            "passes": None,
            "evaluation_claim": False,
            "detail": f"Runner executed on the real corpus: {corpus['pairs_total']} "
                      f"pairs, {len(votes)} recorded votes. No win-rate claim is "
                      "made below 200 votes.",
        })
    else:
        from app.services.evaluation import blind_preference_test

        report.update({"status": "available", "evaluation_claim": True,
                       **blind_preference_test(votes)})
    run_key = f"{corpus_name}:{_hash({'pairs': sorted(pair_ids), 'votes': len(votes), 'at': report['run_at']})[:24]}"
    await _upsert_admin(db, K_BLIND_RUN, run_key, status=report["status"],
                        payload=report, numeric=len(votes))
    await db.commit()
    return {**report, "run_id": run_key,
            "presentation": blind_presentation(corpus["pairs"], corpus_name=corpus_name)}
