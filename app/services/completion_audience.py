"""Audience / comments / Reignite completion (Slice D).

Covers F034, F072, F073 (missing) and F010, F030, F069, F071, F074-F077
(partial). All new state persists in ``CompletionRecord``; existing tables
(Reel, IngestedPost, Outcome/Publication, EngineEvent, SourceEvidence,
CommentRecord, AudienceRequest, IdeaState) are read, with AudienceRequest
status mirrored for the F075 lifecycle and CommentRecord tombstoned for
F076 deletion (same semantics as app/api/audience.py).

Honesty rules enforced here:
- No scraping is performed by this module. Collection is *planned /
  dispatched as job descriptors* only, and only when the Apify gate
  (``settings.apify_effective`` = apify_enabled AND token present) is on;
  otherwise the state is ``unavailable`` / ``metadata_only``.
- Statistics are labelled sample vs population. Population estimates are
  produced only with an explicit population size and stated assumptions,
  always with a Wilson confidence interval and the sample size shown.
- Commenter identity is never stored raw: pseudonyms are HMAC hashes
  (same scheme as CommentService.pseudonym). Brand-facing views contain
  aggregates only, with small-cell suppression, and are machine-checked
  by :func:`assert_brand_safe` before return.
- A viral-spike proposal is never auto-sent or auto-generated; it waits
  for creator approval, and only exists at all with recorded consent.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import statistics
from datetime import timedelta

from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.completion import CompletionRecord
from app.models.engine import (
    AudienceRequest,
    CommentRecord,
    EngineEvent,
    IdeaState,
    IngestedPost,
    Outcome,
    Publication,
    SourceEvidence,
)
from app.models.entities import ContentIdea, Reel, now

# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

Z95 = 1.959963984540054
MIN_BASELINE_POSTS = 5
MIN_USABLE_LABELS = 30
MIN_DISTINCT_SUPPORTERS = 5
BRAND_MIN_CELL = 5
FORBIDDEN_BRAND_KEYS = {
    "account_id",
    "account_pseudonym",
    "pseudonym",
    "external_id",
    "username",
    "commenter",
    "comment_id",
    "comment_ids",
    "text",
    "support_ids",
    "profile_url",
}


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def wilson_interval(successes: int, n: int, z: float = Z95, population: int | None = None):
    """Wilson score interval for a proportion, optional FPC width shrink.

    Returns dict with point estimate and bounds, or None when n == 0.
    The finite-population correction is applied to the half-width only and
    is labelled as an approximation by callers.
    """
    if n <= 0:
        return None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = (z / denom) * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    fpc = None
    if population and population > n > 0:
        fpc = math.sqrt((population - n) / (population - 1)) if population > 1 else 0.0
        half *= fpc
    return {
        "estimate": p,
        "ci_low": max(0.0, centre - half),
        "ci_high": min(1.0, centre + half),
        "confidence_level": 0.95,
        "method": "wilson_score" + ("+finite_population_correction" if fpc is not None else ""),
        "successes": successes,
        "sample_size": n,
    }


def pseudonymise_commenter(user_id: str, account_id: str) -> str:
    """Account-scoped HMAC pseudonym; identical scheme to CommentService."""
    secret = get_settings().app_secret_key.get_secret_value().encode()
    return hmac.new(secret, f"{user_id}:{account_id}".encode(), hashlib.sha256).hexdigest()


def assert_brand_safe(payload, path: str = "$") -> None:
    """Raise if a brand-facing payload leaks commenter identity anywhere."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            if str(key).lower() in FORBIDDEN_BRAND_KEYS:
                raise AppError(
                    "BRAND_BOUNDARY_VIOLATION",
                    f"Brand view must not contain '{key}' ({path})",
                    500,
                )
            assert_brand_safe(value, f"{path}.{key}")
    elif isinstance(payload, (list, tuple)):
        for i, value in enumerate(payload):
            assert_brand_safe(value, f"{path}[{i}]")


def apify_state(settings=None) -> dict:
    settings = settings or get_settings()
    effective = bool(getattr(settings, "apify_effective", False))
    return {
        "apify_enabled": bool(getattr(settings, "apify_enabled", False)),
        "apify_token_present": bool(
            getattr(settings, "apify_token", None)
            and settings.apify_token.get_secret_value().strip()
        ),
        "apify_effective": effective,
        "collection_mode": "apify_gated_dispatch" if effective else "metadata_only",
        "scraping_performed_by_this_service": False,
    }


async def _record(db, user_id, kind, key):
    return await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == kind,
            CompletionRecord.key == key,
        )
    )


async def _upsert(
    db,
    user_id,
    kind,
    key,
    *,
    status="active",
    origin="creator_owned",
    payload=None,
    numeric_value=None,
):
    row = await _record(db, user_id, kind, key)
    if row is None:
        row = CompletionRecord(user_id=user_id, kind=kind, key=key)
        db.add(row)
    row.status, row.origin = status, origin
    row.payload = payload or {}
    row.numeric_value = numeric_value
    await db.flush()
    return row


def _view(row: CompletionRecord) -> dict:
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


def _metric(reel: Reel, metric: str):
    data = reel.data or {}
    for name in (metric, "view_count", "play_count", "likes_count"):
        value = data.get(name)
        if _finite(value) and value >= 0:
            return float(value), name
    return None, None


def _published(reel: Reel):
    from datetime import datetime

    raw = (reel.data or {}).get("timestamp")
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        from datetime import UTC

        ts = ts.replace(tzinfo=UTC)
    return ts


async def _own_reels(db, user_id):
    return (
        await db.scalars(select(Reel).where(Reel.user_id == user_id, Reel.owner_type == "self"))
    ).all()


async def _comments(db, user_id, post_id=None):
    stmt = select(CommentRecord).where(
        CommentRecord.user_id == user_id, CommentRecord.deleted.is_(False)
    )
    if post_id:
        stmt = stmt.where(CommentRecord.post_id == post_id)
    return (await db.scalars(stmt)).all()


# --------------------------------------------------------------------------
# F034 — viral-spike auto-Reignite trigger (proposal only, consent-gated)
# --------------------------------------------------------------------------

CONSENT_KIND = "reignite_spike_consent"
PROPOSAL_KIND = "viral_spike_proposal"


async def set_spike_consent(
    db,
    user_id,
    *,
    enabled: bool,
    threshold_multiple: float = 3.0,
    min_views: float = 1000.0,
    metric: str = "view_count",
):
    if threshold_multiple < 1.5:
        raise AppError("SPIKE_THRESHOLD_TOO_LOW", "threshold_multiple must be >= 1.5", 422)
    payload = {
        "enabled": bool(enabled),
        "threshold_multiple": threshold_multiple,
        "min_views": min_views,
        "metric": metric,
        "auto_send": False,
        "auto_generate": False,
        "consent_recorded_at": now().isoformat(),
        "note": "Consent covers creating a proposal only; generation always "
        "requires explicit creator approval.",
    }
    row = await _upsert(
        db,
        user_id,
        CONSENT_KIND,
        "settings",
        status="enabled" if enabled else "disabled",
        payload=payload,
    )
    await db.commit()
    return _view(row)


async def get_spike_consent(db, user_id):
    row = await _record(db, user_id, CONSENT_KIND, "settings")
    if row is None:
        return {
            "enabled": False,
            "state": "consent_not_recorded",
            "threshold_multiple": 3.0,
            "min_views": 1000.0,
            "metric": "view_count",
            "auto_send": False,
        }
    return {**row.payload, "state": row.status}


async def detect_viral_spikes(db, user_id, *, metric=None, threshold_multiple=None, min_views=None):
    """Detect spikes vs the creator's own baseline (median of other posts).

    Pure detection: creates nothing. Baseline excludes the candidate post.
    """
    consent = await get_spike_consent(db, user_id)
    metric = metric or consent.get("metric", "view_count")
    multiple = threshold_multiple or consent.get("threshold_multiple", 3.0)
    floor = min_views if min_views is not None else consent.get("min_views", 1000.0)
    reels = await _own_reels(db, user_id)
    valued = []
    for reel in reels:
        value, used = _metric(reel, metric)
        if value is not None:
            valued.append((reel, value, used))
    spikes, evaluated = [], 0
    for reel, value, used in valued:
        others = [v for r, v, _ in valued if r.id != reel.id]
        if len(others) < MIN_BASELINE_POSTS:
            continue
        evaluated += 1
        baseline = statistics.median(others)
        mad = statistics.median([abs(v - baseline) for v in others]) or None
        robust_z = (0.6745 * (value - baseline) / mad) if mad else None
        if baseline > 0 and value >= multiple * baseline and value >= floor:
            spikes.append(
                {
                    "reel_id": reel.id,
                    "shortcode": reel.shortcode,
                    "metric": used,
                    "value": value,
                    "baseline_median": baseline,
                    "baseline_posts": len(others),
                    "multiple_of_baseline": value / baseline,
                    "robust_z_mad": robust_z,
                    "published_at": (_published(reel).isoformat() if _published(reel) else None),
                    "evidence_class": "recorded_counter_vs_own_median_baseline",
                }
            )
    return {
        "metric": metric,
        "threshold_multiple": multiple,
        "min_views": floor,
        "own_posts_with_metric": len(valued),
        "posts_evaluated": evaluated,
        "min_baseline_posts_required": MIN_BASELINE_POSTS,
        "spikes": sorted(spikes, key=lambda s: -s["multiple_of_baseline"]),
        "limitations": [
            "Cumulative counters at different post ages; a spike is a "
            "relative-to-own-baseline signal, not proof of virality cause.",
            "Detection only — no proposal exists without recorded consent.",
        ],
    }


async def run_spike_proposal_job(db, user_id):
    """Proposal job function (worker-callable). Never sends or generates."""
    consent = await get_spike_consent(db, user_id)
    detection = await detect_viral_spikes(db, user_id)
    if not consent.get("enabled"):
        return {
            "status": "consent_off",
            "proposals_created": [],
            "spikes_detected": len(detection["spikes"]),
            "auto_send": False,
            "note": "Spikes detected but no proposal created: consent is off.",
        }
    created = []
    for spike in detection["spikes"]:
        existing = await _record(db, user_id, PROPOSAL_KIND, spike["reel_id"])
        if existing and existing.status in {"proposed", "approved"}:
            continue
        payload = {
            **spike,
            "auto_send": False,
            "auto_generate": False,
            "requires_creator_approval": True,
            "proposed_action": "reignite_variations",
            "proposed_at": now().isoformat(),
        }
        row = await _upsert(
            db,
            user_id,
            PROPOSAL_KIND,
            spike["reel_id"],
            status="proposed",
            payload=payload,
            numeric_value=spike["multiple_of_baseline"],
        )
        created.append(_view(row))
    await db.commit()
    return {
        "status": "proposals_ready",
        "proposals_created": created,
        "spikes_detected": len(detection["spikes"]),
        "auto_send": False,
    }


async def decide_spike_proposal(db, user_id, reel_id, *, approve: bool):
    row = await _record(db, user_id, PROPOSAL_KIND, reel_id)
    if row is None:
        raise AppError("PROPOSAL_NOT_FOUND", "No spike proposal for this post", 404)
    if row.status != "proposed":
        raise AppError("PROPOSAL_ALREADY_DECIDED", f"Proposal is {row.status}", 409)
    row.status = "approved" if approve else "dismissed"
    row.payload = {
        **row.payload,
        "decided_at": now().isoformat(),
        "next_step": "creator_calls_reignite_generate" if approve else None,
        "auto_send": False,
    }
    await db.commit()
    return _view(row)


# --------------------------------------------------------------------------
# F010 — Reignite calibrated scoring from recorded outcomes
# --------------------------------------------------------------------------


def _outcome_metric(data: dict):
    for name in ("view_count", "views", "play_count", "plays", "likes_count", "likes"):
        value = (data or {}).get(name)
        if _finite(value) and value > 0:
            return float(value), name
    return None, None


async def reignite_calibrated_scoring(db, user_id, *, min_outcomes: int = 3):
    """Shrinkage-calibrated score from Reignite publications' outcomes.

    Log-ratio of each outcome vs the creator's own median baseline,
    shrunk toward 0 by n/(n+5); mapped to 0-100 only when enough
    outcomes exist. Below ``min_outcomes`` the score stays None.
    """
    reels = await _own_reels(db, user_id)
    baseline_values = [v for r in reels if (v := _metric(r, "view_count")[0])]
    baseline = (
        statistics.median(baseline_values) if len(baseline_values) >= MIN_BASELINE_POSTS else None
    )
    pubs = (await db.scalars(select(Publication).where(Publication.user_id == user_id))).all()
    reignite_pubs = [
        p
        for p in pubs
        if "reignite" in str(p.origin or "").lower()
        or (p.data or {}).get("artifact_type") == "reignite"
        or (p.data or {}).get("winner_reel_id")
    ]
    ratios, per_winner = [], {}
    if baseline:
        for pub in reignite_pubs:
            outcomes = (
                await db.scalars(select(Outcome).where(Outcome.publication_id == pub.id))
            ).all()
            best = None
            for outcome in outcomes:
                value, _ = _outcome_metric(outcome.data or {})
                if value and (best is None or value > best):
                    best = value
            if best:
                ratio = best / baseline
                ratios.append(math.log(ratio))
                winner = (pub.data or {}).get("winner_reel_id") or "unknown"
                per_winner.setdefault(winner, []).append(ratio)
    n = len(ratios)
    result = {
        "baseline_median": baseline,
        "baseline_posts": len(baseline_values),
        "reignite_publications": len(reignite_pubs),
        "outcomes_used": n,
        "min_outcomes_required": min_outcomes,
        "calibrated_score": None,
        "score_ci": None,
        "state": "insufficient_outcomes",
        "per_winner_median_ratio": {k: statistics.median(v) for k, v in per_winner.items()},
        "method": "log_ratio_vs_own_median, shrinkage n/(n+5), logistic 0-100",
        "limitations": [
            "Observational outcomes only; no causal claim about Reignite.",
            "Score is withheld below the minimum outcome count.",
        ],
    }
    if baseline and n >= min_outcomes:
        mean_log = statistics.fmean(ratios)
        shrink = n / (n + 5)
        shrunk = mean_log * shrink
        score = 100 / (1 + math.exp(-shrunk))
        if n >= 2:
            se = statistics.stdev(ratios) / math.sqrt(n) * shrink
            result["score_ci"] = [
                100 / (1 + math.exp(-(shrunk - Z95 * se))),
                100 / (1 + math.exp(-(shrunk + Z95 * se))),
            ]
        result.update(
            calibrated_score=score,
            state="calibrated_from_outcomes",
            mean_log_ratio=mean_log,
            shrinkage_factor=shrink,
            median_ratio=math.exp(statistics.median(ratios)),
        )
    row = await _upsert(
        db,
        user_id,
        "reignite_calibration",
        "latest",
        status=result["state"],
        payload=result,
        numeric_value=result["calibrated_score"],
    )
    await db.commit()
    return {**result, "record_id": row.id}


# --------------------------------------------------------------------------
# F030 — variation packaging extras export
# --------------------------------------------------------------------------


async def export_variation_package(db, user_id, idea_id):
    state = await db.scalar(
        select(IdeaState).where(IdeaState.user_id == user_id, IdeaState.idea_id == idea_id)
    )
    if state is None:
        raise AppError("IDEA_NOT_FOUND", "Idea not found", 404)
    meta = state.metadata_json or {}
    if meta.get("artifact_type") != "reignite" or not meta.get("variation_extras"):
        raise AppError(
            "NOT_A_REIGNITE_VARIATION", "Only Reignite variations carry packaging extras", 422
        )
    idea = await db.get(ContentIdea, idea_id)
    extras = meta["variation_extras"]
    package = {
        "idea_id": idea_id,
        "winner_reel_id": meta.get("winner_reel_id"),
        "core_concept": meta.get("core_concept"),
        "target": meta.get("target"),
        "packaging_extras": {
            k: extras.get(k)
            for k in (
                "title",
                "angle",
                "change_axis",
                "difference",
                "thumbnail_text",
                "editing_style",
                "sound_type",
            )
        },
        "content": idea.data if idea else None,
        "trial_publishing": "manual_export_only",
        "trial_api_verified": False,
        "exported_at": now().isoformat(),
    }
    lines = [
        f"# Reignite variation — {extras.get('title', '')}",
        f"Core concept: {meta.get('core_concept', '')}",
        f"Angle: {extras.get('angle', '')}",
        f"Change axis: {extras.get('change_axis', '')} — {extras.get('difference', '')}",
        f"Thumbnail text: {extras.get('thumbnail_text', '')}",
        f"Editing style: {extras.get('editing_style', '')}",
        f"Sound: {extras.get('sound_type', '')}",
        "Publishing: manual export only (trial API not verified).",
    ]
    package["markdown"] = "\n".join(lines)
    package["checksum_sha256"] = hashlib.sha256(package["markdown"].encode()).hexdigest()
    row = await _upsert(
        db,
        user_id,
        "variation_export",
        idea_id,
        status="exported",
        payload={k: v for k, v in package.items() if k != "content"},
    )
    await db.commit()
    return {**package, "record_id": row.id}


# --------------------------------------------------------------------------
# F069 — baseline-50 / new-post comment collection scheduling
# --------------------------------------------------------------------------


async def plan_comment_collection(
    db, user_id, *, baseline_size: int = 50, new_post_days: int = 7, settings=None
):
    """Plan (never execute) collection for baseline-50 + new own posts."""
    gate = apify_state(settings)
    reels = await _own_reels(db, user_id)
    dated = sorted(
        ((r, _published(r)) for r in reels),
        key=lambda pair: pair[1] or now(),
        reverse=True,
    )
    baseline = dated[:baseline_size]
    cutoff = now() - timedelta(days=new_post_days)
    collected_keys = {
        e.subject_id
        for e in (
            await db.scalars(
                select(EngineEvent).where(
                    EngineEvent.user_id == user_id, EngineEvent.kind == "comments_collected"
                )
            )
        ).all()
    }
    entries, seen = [], set()
    for reel, published in baseline:
        seen.add(reel.shortcode)
        entries.append(_collection_entry(reel, published, "baseline_50", collected_keys, gate))
    for reel, published in dated:
        if reel.shortcode in seen:
            continue
        if published and published >= cutoff:
            entries.append(_collection_entry(reel, published, "new_post", collected_keys, gate))
            seen.add(reel.shortcode)
    # New posts known via official ingestion but not yet acquired as Reels.
    ingested = (
        await db.scalars(
            select(IngestedPost).where(
                IngestedPost.user_id == user_id, IngestedPost.published_at >= cutoff
            )
        )
    ).all()
    for post in ingested:
        shortcode = (post.data or {}).get("shortcode") or post.media_id
        if shortcode in seen:
            continue
        seen.add(shortcode)
        published = post.published_at
        if published is not None and published.tzinfo is None:
            from datetime import UTC

            published = published.replace(tzinfo=UTC)
        entries.append(
            {
                "post_id": shortcode,
                "reel_id": None,
                "reason": "new_post_ingested",
                "published_at": published.isoformat() if published else None,
                "previously_collected": shortcode in collected_keys,
                "status": "scheduled" if gate["apify_effective"] else "unavailable_apify_disabled",
                "job": (
                    {"function": "comments_collect", "payload": {"post_id": shortcode}}
                    if gate["apify_effective"]
                    else None
                ),
            }
        )
    plan = {
        "baseline_size_requested": baseline_size,
        "baseline_posts_available": len(baseline),
        "new_post_window_days": new_post_days,
        "entries": entries,
        "dispatchable": sum(e["status"] == "scheduled" for e in entries),
        **gate,
        "planned_at": now().isoformat(),
        "note": "Plan/dispatch descriptors only; execution stays with the "
        "existing worker collect path. Nothing was scraped here.",
    }
    row = await _upsert(
        db,
        user_id,
        "comment_collection_plan",
        "latest",
        status="planned" if gate["apify_effective"] else "metadata_only",
        payload=plan,
    )
    await db.commit()
    return {**plan, "record_id": row.id}


def _collection_entry(reel, published, reason, collected_keys, gate):
    frozen = bool(
        published and published < now() - timedelta(days=30) and reel.shortcode in collected_keys
    )
    if frozen:
        status = "frozen_older_than_30_days"
    elif not gate["apify_effective"]:
        status = "unavailable_apify_disabled"
    else:
        status = "scheduled"
    return {
        "post_id": reel.shortcode,
        "reel_id": reel.id,
        "reason": reason,
        "published_at": published.isoformat() if published else None,
        "previously_collected": reel.shortcode in collected_keys,
        "status": status,
        "job": (
            {"function": "comments_collect", "payload": {"post_id": reel.shortcode}}
            if status == "scheduled"
            else None
        ),
    }


async def dispatch_comment_collection(db, user_id, *, settings=None):
    """Return job descriptors for the worker; honest when Apify is off."""
    plan = await plan_comment_collection(db, user_id, settings=settings)
    jobs = [e["job"] for e in plan["entries"] if e["job"]]
    return {
        "status": "jobs_ready"
        if jobs
        else ("unavailable" if not plan["apify_effective"] else "nothing_to_collect"),
        "collection_mode": plan["collection_mode"],
        "jobs": jobs,
        "job_count": len(jobs),
        "scraping_performed": False,
        "note": "Descriptors for the existing worker queue; this service does not scrape."
        if jobs
        else "Apify gate is off (disabled or no token): metadata-only, no collection dispatched.",
    }


# --------------------------------------------------------------------------
# F072 — audience estimate, sampling confidence, attention insights
# --------------------------------------------------------------------------


async def audience_estimate(db, user_id, post_id=None, *, population_size=None):
    rows = await _comments(db, user_id, post_id)
    classified = [r for r in rows if r.classification]
    usable = [r for r in classified if r.classification.get("sentiment") != "unclear"]
    n = len(usable)

    def share(predicate):
        return wilson_interval(
            sum(1 for r in usable if predicate(r.classification)), n, population=population_size
        )

    proportions = {
        "negative_creator_post": share(
            lambda c: c.get("sentiment") == "negative" and c.get("target") in {"creator", "post"}
        ),
        "positive": share(lambda c: c.get("sentiment") == "positive"),
        "request_intent": share(lambda c: c.get("intent") == "request"),
    }
    likes = sorted(r.likes for r in rows if r.likes is not None)
    total_likes = sum(likes)
    top_decile = likes[int(len(likes) * 0.9) :] if likes else []
    pseudonyms = [r.account_pseudonym for r in rows]
    distinct = len(set(pseudonyms))
    stamps = sorted(r.published_at for r in rows if r.published_at)
    attention = {
        "comments_with_likes": len(likes),
        "median_likes": statistics.median(likes) if likes else None,
        "p90_likes": likes[min(len(likes) - 1, int(len(likes) * 0.9))] if likes else None,
        "top_decile_like_share": (sum(top_decile) / total_likes) if total_likes else None,
        "distinct_commenters_pseudonymised": distinct,
        "repeat_commenter_share": (1 - distinct / len(pseudonyms)) if pseudonyms else None,
        "comment_span_hours": (
            (stamps[-1] - stamps[0]).total_seconds() / 3600 if len(stamps) >= 2 else None
        ),
        "note": "Likes measure attention, not agreement.",
    }
    population_estimate = None
    if population_size and proportions["negative_creator_post"]:
        ci = proportions["negative_creator_post"]
        population_estimate = {
            "population_size": population_size,
            "estimated_negative_creator_post_comments": ci["estimate"] * population_size,
            "ci_count_low": ci["ci_low"] * population_size,
            "ci_count_high": ci["ci_high"] * population_size,
            "assumptions": [
                "Classified usable comments are treated as a simple random "
                "sample of the stated population.",
                "Classifier labels are taken at face value; see F071 "
                "gold-set calibration for label accuracy.",
                "Unclear/sarcasm-uncertain labels are excluded from the base.",
            ],
        }
    result = {
        "post_id": post_id,
        "scope": "post" if post_id else "all_own_posts",
        "eligible_comments": len(rows),
        "classified": len(classified),
        "usable_labels": n,
        "classification_coverage": (n / len(classified)) if classified else None,
        "proportions": proportions,
        "sampling_confidence": {
            "sample_size": n,
            "margin_of_error_95_worst_case": (Z95 * 0.5 / math.sqrt(n)) if n else None,
            "min_sample_for_5pct_margin": math.ceil((Z95 * 0.5 / 0.05) ** 2),
            "adequate_for_safeguard": n >= MIN_USABLE_LABELS,
            "label": "sample_estimate_with_wilson_ci",
        },
        "population_estimate": population_estimate,
        "attention_insights": attention,
        "limitations": [
            "Proportions describe the classified sample; population counts "
            "appear only with an explicit population size + assumptions.",
            "Sampling in classify() is stratified (liked/recent/random), so "
            "unweighted proportions may over-represent liked comments.",
        ],
    }
    row = await _upsert(
        db,
        user_id,
        "audience_estimate",
        post_id or "all",
        status="estimated" if n else "insufficient_sample",
        payload=result,
        numeric_value=(proportions["negative_creator_post"] or {}).get("estimate"),
    )
    await db.commit()
    return {**result, "record_id": row.id}


# --------------------------------------------------------------------------
# F073 — negative-engagement safeguard + premium recheck + admin + override
# --------------------------------------------------------------------------

SAFEGUARD_KIND = "negative_safeguard"


async def evaluate_negative_safeguard(
    db, user_id, post_id, *, threshold: float = 0.20, population_size=None
):
    estimate = await audience_estimate(db, user_id, post_id, population_size=population_size)
    ci = estimate["proportions"]["negative_creator_post"]
    n = estimate["usable_labels"]
    if not ci or n < MIN_USABLE_LABELS:
        status, triggered = "insufficient_sample", False
    elif ci["ci_low"] > threshold:
        status, triggered = "safeguard_triggered", True
    else:
        status, triggered = "not_triggered", False
    existing = await _record(db, user_id, SAFEGUARD_KIND, post_id)
    history = (existing.payload or {}).get("history", []) if existing else []
    payload = {
        "post_id": post_id,
        "threshold_lower_ci": threshold,
        "negative_ci": ci,
        "usable_labels": n,
        "min_usable_labels": MIN_USABLE_LABELS,
        "triggered": triggered,
        "history": history + [{"event": "evaluated", "status": status, "at": now().isoformat()}],
        "rule": "Triggers only when the Wilson lower bound exceeds the "
        "threshold on >= minimum usable labels (conservative).",
    }
    row = await _upsert(
        db,
        user_id,
        SAFEGUARD_KIND,
        post_id,
        status=status,
        payload=payload,
        numeric_value=ci["estimate"] if ci else None,
    )
    await db.commit()
    return {**_view(row), **payload}


async def _safeguard_row(db, user_id, post_id):
    row = await _record(db, user_id, SAFEGUARD_KIND, post_id)
    if row is None:
        raise AppError("SAFEGUARD_NOT_EVALUATED", "Evaluate the safeguard for this post first", 409)
    return row


async def premium_recheck(db, user_id, post_id, *, is_premium: bool):
    """Stricter deterministic second pass (premium-gated).

    Honest scope: this re-derives the estimate from high-confidence,
    non-sarcasm-uncertain labels only. It is not a second model; a true
    second-model recheck requires an LLM job and is not claimed here.
    """
    if not is_premium:
        raise AppError("PREMIUM_REQUIRED", "Premium recheck requires a premium entitlement", 403)
    row = await _safeguard_row(db, user_id, post_id)
    rows = await _comments(db, user_id, post_id)
    strict = [
        r
        for r in rows
        if r.classification.get("sentiment") not in (None, "unclear")
        and r.classification.get("confidence", 0) >= 0.85
        and not r.classification.get("sarcasm_uncertain")
    ]
    negative = sum(
        r.classification.get("sentiment") == "negative"
        and r.classification.get("target") in {"creator", "post"}
        for r in strict
    )
    ci = wilson_interval(negative, len(strict))
    still = bool(
        ci
        and len(strict) >= MIN_USABLE_LABELS
        and ci["ci_low"] > row.payload.get("threshold_lower_ci", 0.20)
    )
    row.payload = {
        **row.payload,
        "premium_recheck": {
            "method": "deterministic_strict_label_recheck",
            "second_model_used": False,
            "strict_sample_size": len(strict),
            "negative_ci": ci,
            "still_triggered": still,
            "at": now().isoformat(),
        },
        "history": row.payload.get("history", [])
        + [{"event": "premium_recheck", "still_triggered": still, "at": now().isoformat()}],
    }
    row.status = "safeguard_triggered" if still else "recheck_cleared"
    await db.commit()
    return {**_view(row), **row.payload}


async def admin_review_safeguard(
    db, user_id, post_id, *, admin_actor: str, decision: str, note: str = ""
):
    if decision not in {"uphold", "dismiss"}:
        raise AppError("INVALID_DECISION", "decision must be uphold or dismiss", 422)
    row = await _safeguard_row(db, user_id, post_id)
    if row.status not in {"safeguard_triggered", "recheck_cleared", "creator_overridden"}:
        raise AppError(
            "SAFEGUARD_NOT_REVIEWABLE", f"Safeguard is {row.status}; nothing to review", 409
        )
    row.status = "admin_upheld" if decision == "uphold" else "admin_dismissed"
    row.payload = {
        **row.payload,
        "admin_review": {
            "actor": admin_actor,
            "decision": decision,
            "note": note,
            "at": now().isoformat(),
        },
        "history": row.payload.get("history", [])
        + [{"event": "admin_review", "decision": decision, "at": now().isoformat()}],
    }
    await db.commit()
    return {**_view(row), **row.payload}


async def creator_override_safeguard(db, user_id, post_id, *, reason: str):
    if not reason or len(reason.strip()) < 10:
        raise AppError("OVERRIDE_REASON_REQUIRED", "Give a reason of at least 10 characters", 422)
    row = await _safeguard_row(db, user_id, post_id)
    if row.status not in {"safeguard_triggered", "admin_upheld"}:
        raise AppError(
            "SAFEGUARD_NOT_OVERRIDABLE", f"Safeguard is {row.status}; override not applicable", 409
        )
    row.status = "creator_overridden"
    row.payload = {
        **row.payload,
        "creator_override": {
            "reason": reason.strip(),
            "at": now().isoformat(),
            "data_deleted": False,
        },
        "history": row.payload.get("history", [])
        + [{"event": "creator_override", "at": now().isoformat()}],
    }
    await db.commit()
    return {**_view(row), **row.payload}


# --------------------------------------------------------------------------
# F071 — classifier calibration gold-set evaluation
# --------------------------------------------------------------------------

GOLD_KIND = "classifier_gold_label"


async def add_gold_labels(db, user_id, items):
    """items: [{comment_id, sentiment, target?, intent?}] — human gold."""
    saved = []
    for item in items:
        comment = await db.scalar(
            select(CommentRecord).where(
                CommentRecord.id == item["comment_id"], CommentRecord.user_id == user_id
            )
        )
        if comment is None:
            raise AppError("COMMENT_NOT_FOUND", f"Comment {item['comment_id']} not found", 404)
        payload = {
            "comment_id": comment.id,
            "post_id": comment.post_id,
            "gold": {k: item.get(k) for k in ("sentiment", "target", "intent") if item.get(k)},
            "labelled_at": now().isoformat(),
        }
        row = await _upsert(db, user_id, GOLD_KIND, comment.id, payload=payload)
        saved.append(_view(row))
    await db.commit()
    return {"saved": len(saved), "items": saved}


async def evaluate_classifier_calibration(db, user_id):
    gold_rows = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.user_id == user_id, CompletionRecord.kind == GOLD_KIND
            )
        )
    ).all()
    pairs = []
    for row in gold_rows:
        comment = await db.get(CommentRecord, row.key)
        if comment is None or comment.deleted or not comment.classification:
            continue
        pairs.append((row.payload["gold"], comment.classification))
    n = len(pairs)
    result = {
        "gold_labels": len(gold_rows),
        "evaluated": n,
        "state": "insufficient_gold_set" if n < 10 else "evaluated",
        "min_recommended_gold": 50,
        "fields": {},
        "calibration": None,
    }
    for field in ("sentiment", "target", "intent"):
        field_pairs = [(g[field], c.get(field)) for g, c in pairs if g.get(field)]
        if not field_pairs:
            continue
        labels = sorted({g for g, _ in field_pairs} | {p for _, p in field_pairs if p})
        confusion = {g: {p: 0 for p in labels} for g in labels}
        correct = 0
        for gold, pred in field_pairs:
            if pred in confusion[gold]:
                confusion[gold][pred] += 1
            correct += gold == pred
        per_class = {}
        for label in labels:
            tp = confusion[label][label]
            fp = sum(confusion[g][label] for g in labels if g != label)
            fn = sum(confusion[label][p] for p in labels if p != label)
            precision = tp / (tp + fp) if tp + fp else None
            recall = tp / (tp + fn) if tp + fn else None
            per_class[label] = {
                "precision": precision,
                "recall": recall,
                "f1": (
                    2 * precision * recall / (precision + recall) if precision and recall else None
                ),
                "support": tp + fn,
            }
        result["fields"][field] = {
            "n": len(field_pairs),
            "accuracy": correct / len(field_pairs),
            "accuracy_ci": wilson_interval(correct, len(field_pairs)),
            "per_class": per_class,
            "confusion": confusion,
        }
    # Expected calibration error on sentiment correctness vs confidence.
    bins = [[] for _ in range(5)]
    for gold, pred in pairs:
        if not gold.get("sentiment"):
            continue
        conf = pred.get("confidence")
        if not _finite(conf):
            continue
        bins[min(4, int(conf * 5))].append((conf, gold["sentiment"] == pred.get("sentiment")))
    total = sum(len(b) for b in bins)
    if total:
        ece = sum(
            len(b)
            / total
            * abs(statistics.fmean(c for c, _ in b) - statistics.fmean(ok for _, ok in b))
            for b in bins
            if b
        )
        result["calibration"] = {
            "expected_calibration_error": ece,
            "n": total,
            "bins": [
                {
                    "range": [i / 5, (i + 1) / 5],
                    "n": len(b),
                    "mean_confidence": statistics.fmean(c for c, _ in b) if b else None,
                    "accuracy": statistics.fmean(ok for _, ok in b) if b else None,
                }
                for i, b in enumerate(bins)
            ],
            "note": "ECE on sentiment correctness; small gold sets give noisy ECE.",
        }
    row = await _upsert(
        db,
        user_id,
        "classifier_calibration",
        "latest",
        status=result["state"],
        payload=result,
        numeric_value=(result["fields"].get("sentiment") or {}).get("accuracy"),
    )
    await db.commit()
    return {**result, "record_id": row.id}


# --------------------------------------------------------------------------
# F074 — top-three eligible audience-request themes
# --------------------------------------------------------------------------


async def _eligible_support(db, user_id, support_ids):
    if not support_ids:
        return 0
    rows = (
        await db.scalars(
            select(CommentRecord).where(
                CommentRecord.id.in_(support_ids),
                CommentRecord.user_id == user_id,
                CommentRecord.deleted.is_(False),
            )
        )
    ).all()
    return len({r.account_pseudonym for r in rows})


async def top_request_themes(db, user_id, *, limit: int = 3):
    requests = (
        await db.scalars(select(AudienceRequest).where(AudienceRequest.user_id == user_id))
    ).all()
    eligible, excluded = [], []
    for req in requests:
        distinct = await _eligible_support(db, user_id, req.support_ids or [])
        entry = {
            "id": req.id,
            "topic": req.topic,
            "status": req.status,
            "distinct_supporters": distinct,
            "created_at": req.created_at.isoformat() if req.created_at else None,
        }
        if req.status in {"open", "reopened"} and distinct >= MIN_DISTINCT_SUPPORTERS:
            eligible.append(entry)
        else:
            excluded.append(
                {
                    **entry,
                    "reason": "insufficient_distinct_supporters"
                    if distinct < MIN_DISTINCT_SUPPORTERS
                    else f"status_{req.status}",
                }
            )
    source = "audience_requests"
    if not requests:
        # Deterministic fallback: exact normalised request_summary groups.
        source = "comment_request_summaries_exact_grouping"
        groups: dict[str, dict] = {}
        for comment in await _comments(db, user_id):
            c = comment.classification or {}
            if c.get("intent") != "request" or c.get("confidence", 0) < 0.70:
                continue
            summary = re.sub(r"\s+", " ", (c.get("request_summary") or "").strip().lower())
            if not summary:
                continue
            group = groups.setdefault(summary, {"topic": summary, "pseudonyms": set()})
            group["pseudonyms"].add(comment.account_pseudonym)
        for group in groups.values():
            entry = {
                "id": None,
                "topic": group["topic"],
                "status": "derived",
                "distinct_supporters": len(group["pseudonyms"]),
            }
            (
                eligible if entry["distinct_supporters"] >= MIN_DISTINCT_SUPPORTERS else excluded
            ).append(
                entry
                if entry["distinct_supporters"] >= MIN_DISTINCT_SUPPORTERS
                else {**entry, "reason": "insufficient_distinct_supporters"}
            )
    eligible.sort(key=lambda e: (-e["distinct_supporters"], e.get("created_at") or ""))
    return {
        "source": source,
        "top_themes": eligible[:limit],
        "eligible_total": len(eligible),
        "excluded": excluded,
        "eligibility_rule": f"open/reopened and >= {MIN_DISTINCT_SUPPORTERS} "
        "distinct pseudonymised supporters (recomputed "
        "from live, non-deleted comments)",
    }


# --------------------------------------------------------------------------
# F075 — answer verification / manual / undo / reopen / expiry lifecycle
# --------------------------------------------------------------------------

LIFECYCLE_KIND = "request_lifecycle"
# action -> (allowed_from, new_status)
_TRANSITIONS = {
    "answer_manual": ({"open", "reopened"}, "answered"),
    "verify_answer": ({"answered"}, "verified"),
    "undo": ({"answered", "verified"}, "open"),
    "reopen": ({"answered", "verified", "expired"}, "reopened"),
    "expire": ({"open", "reopened"}, "expired"),
}


async def transition_request(
    db,
    user_id,
    request_id,
    *,
    action: str,
    answer_idea_id=None,
    concept=None,
    verification_method=None,
    evidence_comment_ids=None,
    note="",
):
    req = await db.scalar(
        select(AudienceRequest).where(
            AudienceRequest.id == request_id, AudienceRequest.user_id == user_id
        )
    )
    if req is None:
        raise AppError("REQUEST_NOT_FOUND", "Audience request not found", 404)
    if action not in _TRANSITIONS:
        raise AppError("INVALID_ACTION", f"Unknown action {action}", 422)
    row = await _record(db, user_id, LIFECYCLE_KIND, request_id)
    history = (row.payload or {}).get("history", []) if row else []
    current = row.status if row else req.status
    if current == "insufficient_support":
        current = "open"
    allowed, new_status = _TRANSITIONS[action]
    if current not in allowed:
        raise AppError("INVALID_TRANSITION", f"Cannot {action} a request in state {current}", 409)
    detail = {
        "action": action,
        "from": current,
        "to": new_status,
        "at": now().isoformat(),
        "note": note,
    }
    if action == "answer_manual":
        if not answer_idea_id and not concept:
            raise AppError(
                "ANSWER_REQUIRED", "Provide answer_idea_id or a concept description", 422
            )
        if answer_idea_id:
            idea = await db.scalar(select(ContentIdea).where(ContentIdea.id == answer_idea_id))
            state = await db.scalar(
                select(IdeaState).where(
                    IdeaState.idea_id == answer_idea_id, IdeaState.user_id == user_id
                )
            )
            if idea is None or state is None:
                raise AppError("ANSWER_IDEA_NOT_FOUND", "Answer idea not owned", 404)
        detail.update(
            answer_idea_id=answer_idea_id, concept=concept, method="manual_creator_answer"
        )
    if action == "verify_answer":
        if verification_method not in {
            "creator_confirmation",
            "comment_evidence",
            "outcome_evidence",
        }:
            raise AppError(
                "VERIFICATION_METHOD_REQUIRED",
                "verification_method must be creator_confirmation, "
                "comment_evidence or outcome_evidence",
                422,
            )
        if verification_method == "comment_evidence":
            ids = evidence_comment_ids or []
            found = (
                (
                    await db.scalars(
                        select(CommentRecord).where(
                            CommentRecord.id.in_(ids),
                            CommentRecord.user_id == user_id,
                            CommentRecord.deleted.is_(False),
                        )
                    )
                ).all()
                if ids
                else []
            )
            if len(found) != len(set(ids)) or not ids:
                raise AppError(
                    "EVIDENCE_NOT_FOUND", "All evidence comments must exist and be owned", 422
                )
            detail["evidence_comment_count"] = len(found)
        detail["verification_method"] = verification_method
    history = history + [detail]
    row = await _upsert(
        db,
        user_id,
        LIFECYCLE_KIND,
        request_id,
        status=new_status,
        payload={
            "request_id": request_id,
            "topic": req.topic,
            "history": history,
            "expires_after_days": 90,
        },
    )
    req.status = new_status  # mirror for existing /audience/requests readers
    req.data = {
        **(req.data or {}),
        "answer_events": (req.data or {}).get("answer_events", []) + [detail],
    }
    await db.commit()
    return {"id": request_id, "status": new_status, "history": history, "record_id": row.id}


async def sweep_expired_requests(db, user_id, *, expiry_days: int = 90):
    cutoff = now() - timedelta(days=expiry_days)
    requests = (
        await db.scalars(
            select(AudienceRequest).where(
                AudienceRequest.user_id == user_id, AudienceRequest.status.in_(["open", "reopened"])
            )
        )
    ).all()
    expired = []
    for req in requests:
        created = req.created_at
        if created is not None and created.tzinfo is None:
            from datetime import UTC

            created = created.replace(tzinfo=UTC)
        if created and created < cutoff:
            expired.append(
                (
                    await transition_request(
                        db,
                        user_id,
                        req.id,
                        action="expire",
                        note=f"auto-expired after {expiry_days} days open",
                    )
                )["id"]
            )
    return {"expired": expired, "expiry_days": expiry_days}


# --------------------------------------------------------------------------
# F076 — deletion, pseudonyms, brand non-profiling boundary
# --------------------------------------------------------------------------


async def delete_comment_with_audit(db, user_id, comment_id):
    comment = await db.scalar(
        select(CommentRecord).where(
            CommentRecord.id == comment_id, CommentRecord.user_id == user_id
        )
    )
    if comment is None:
        raise AppError("COMMENT_NOT_FOUND", "Comment not found", 404)
    # Audit stores only a truncated hash of the pseudonym — never text/identity.
    audit_ref = hashlib.sha256(comment.account_pseudonym.encode()).hexdigest()[:16]
    comment.deleted, comment.text, comment.classification = True, "", {}
    demoted = []
    groups = (
        await db.scalars(select(AudienceRequest).where(AudienceRequest.user_id == user_id))
    ).all()
    for group in groups:
        if comment_id not in (group.support_ids or []):
            continue
        group.support_ids = [i for i in group.support_ids if i != comment_id]
        distinct = await _eligible_support(db, user_id, group.support_ids)
        group.data = {**(group.data or {}), "distinct_accounts": distinct}
        if distinct < MIN_DISTINCT_SUPPORTERS and group.status in {"open", "reopened"}:
            group.status = "insufficient_support"
            demoted.append(group.id)
    row = await _upsert(
        db,
        user_id,
        "comment_deletion_audit",
        comment_id,
        status="deleted",
        payload={
            "comment_ref": audit_ref,
            "post_id": comment.post_id,
            "text_purged": True,
            "classification_purged": True,
            "demoted_request_ids": demoted,
            "deleted_at": now().isoformat(),
        },
    )
    await db.commit()
    return {
        "deleted": True,
        "propagated": True,
        "demoted_request_ids": demoted,
        "audit_record_id": row.id,
    }


async def retention_audit(db, user_id):
    rows = (await db.scalars(select(CommentRecord).where(CommentRecord.user_id == user_id))).all()
    deleted = [r for r in rows if r.deleted]
    return {
        "total_comments": len(rows),
        "deleted_comments": len(deleted),
        "deleted_with_text_remaining": sum(1 for r in deleted if r.text),
        "deleted_with_classification_remaining": sum(1 for r in deleted if r.classification),
        "identity_storage": "account_scoped_hmac_pseudonyms_only",
        "raw_account_ids_stored": False,
        "brand_profiling": "aggregates_only_min_cell_5_enforced",
    }


async def brand_audience_view(db, user_id, post_id=None):
    """Aggregate-only brand view; identity keys are machine-checked absent."""
    estimate = await audience_estimate(db, user_id, post_id)
    n = estimate["usable_labels"]
    suppressed = n < BRAND_MIN_CELL
    view = {
        "scope": estimate["scope"],
        "post_id": post_id,
        "sample_size": n,
        "suppressed": suppressed,
        "suppression_reason": (
            f"usable sample below minimum cell {BRAND_MIN_CELL}" if suppressed else None
        ),
        "proportions": None
        if suppressed
        else {
            k: (
                {
                    "estimate": v["estimate"],
                    "ci_low": v["ci_low"],
                    "ci_high": v["ci_high"],
                    "sample_size": v["sample_size"],
                }
                if v
                else None
            )
            for k, v in estimate["proportions"].items()
        },
        "attention": None
        if suppressed
        else {
            k: estimate["attention_insights"][k]
            for k in ("median_likes", "p90_likes", "top_decile_like_share")
        },
        "identity_exposed": False,
        "profiling": "none_aggregates_only",
    }
    assert_brand_safe(view)
    return view


# --------------------------------------------------------------------------
# F077 — leader/trend comment evidence path (origin-separated, cost ledger)
# --------------------------------------------------------------------------

EXTERNAL_KIND = "external_comment_evidence"
LEDGER_KIND = "comment_evidence_cost_ledger"


async def plan_external_comment_evidence(
    db,
    user_id,
    *,
    origin: str,
    external_post_id: str,
    source_evidence_id=None,
    comment_limit: int = 100,
    estimated_unit_cost_usd: float = 0.0,
    settings=None,
):
    if origin not in {"leader", "trend"}:
        raise AppError("INVALID_ORIGIN", "origin must be leader or trend", 422)
    if source_evidence_id:
        evidence = await db.scalar(
            select(SourceEvidence).where(
                SourceEvidence.id == source_evidence_id, SourceEvidence.user_id == user_id
            )
        )
        if evidence is None:
            raise AppError("EVIDENCE_NOT_FOUND", "Source evidence not found", 404)
        lane = (evidence.lane or "").lower()
        if origin not in lane and lane not in {"leader", "trend", "leaders", "trends"}:
            raise AppError(
                "ORIGIN_LANE_MISMATCH",
                f"Evidence lane '{evidence.lane}' does not match {origin}",
                422,
            )
    gate = apify_state(settings)
    record_origin = "leader_corpus" if origin == "leader" else "trend"
    key = f"{origin}:{external_post_id}"
    status = "queued_for_worker" if gate["apify_effective"] else "unavailable_metadata_only"
    payload = {
        "origin": origin,
        "external_post_id": external_post_id,
        "source_evidence_id": source_evidence_id,
        "comment_limit": comment_limit,
        "estimated_cost_usd": round(comment_limit * estimated_unit_cost_usd, 6),
        "cost_basis": "estimate_only_not_billed",
        "job": (
            {
                "function": "external_comments_collect",
                "payload": {"origin": origin, "post_id": external_post_id, "limit": comment_limit},
            }
            if gate["apify_effective"]
            else None
        ),
        **gate,
        "planned_at": now().isoformat(),
        "note": "Origin-separated from creator-owned comments; execution is "
        "a worker job descriptor — no scraping performed here. "
        "Existing CommentService.collect remains own-post only.",
    }
    row = await _upsert(
        db,
        user_id,
        EXTERNAL_KIND,
        key,
        status=status,
        origin=record_origin,
        payload=payload,
        numeric_value=payload["estimated_cost_usd"],
    )
    await _upsert(
        db,
        user_id,
        LEDGER_KIND,
        key + ":estimate",
        status="estimated",
        origin=record_origin,
        payload={
            "origin": origin,
            "external_post_id": external_post_id,
            "estimated_cost_usd": payload["estimated_cost_usd"],
            "actual_cost_usd": None,
            "comments_collected": None,
        },
        numeric_value=payload["estimated_cost_usd"],
    )
    await db.commit()
    return {**_view(row), **payload, "record_origin": row.origin}


async def record_external_evidence_result(
    db,
    user_id,
    *,
    origin: str,
    external_post_id: str,
    comments_collected: int,
    actual_cost_usd: float,
):
    key = f"{origin}:{external_post_id}"
    row = await _record(db, user_id, EXTERNAL_KIND, key)
    if row is None:
        raise AppError("EVIDENCE_PLAN_NOT_FOUND", "Plan this evidence first", 404)
    row.status = "collected"
    row.payload = {
        **row.payload,
        "comments_collected": comments_collected,
        "actual_cost_usd": actual_cost_usd,
        "collected_at": now().isoformat(),
    }
    await _upsert(
        db,
        user_id,
        LEDGER_KIND,
        key + ":actual",
        status="actual",
        origin=row.origin,
        payload={
            "origin": origin,
            "external_post_id": external_post_id,
            "estimated_cost_usd": row.payload.get("estimated_cost_usd"),
            "actual_cost_usd": actual_cost_usd,
            "comments_collected": comments_collected,
        },
        numeric_value=actual_cost_usd,
    )
    await db.commit()
    return {**_view(row), **row.payload, "record_origin": row.origin}


async def cost_ledger(db, user_id):
    rows = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.user_id == user_id, CompletionRecord.kind == LEDGER_KIND
            )
        )
    ).all()
    by_origin: dict[str, dict] = {}
    for row in rows:
        bucket = by_origin.setdefault(
            row.origin,
            {"estimated_usd": 0.0, "actual_usd": 0.0, "entries": 0, "comments_collected": 0},
        )
        bucket["entries"] += 1
        if row.status == "estimated":
            bucket["estimated_usd"] += row.numeric_value or 0.0
        if row.status == "actual":
            bucket["actual_usd"] += row.numeric_value or 0.0
            bucket["comments_collected"] += row.payload.get("comments_collected") or 0
    return {
        "by_origin": by_origin,
        "entries": [_view(r) for r in rows],
        "note": "Estimates are labelled estimates; actuals only from recorded worker results.",
    }
