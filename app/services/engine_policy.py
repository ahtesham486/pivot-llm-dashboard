"""Pure, deterministic decisions. Models never own quotas, scores or eligibility."""

import hashlib
import json
import math
import re
from datetime import UTC, date, datetime, timedelta
from difflib import SequenceMatcher

from app.core.errors import AppError

POLICY_VERSION = "creator-2026-11-03.1"
FORMATS = {"reel", "carousel", "static", "story"}
OBJECTIVES = {
    "reach",
    "followers",
    "saves",
    "shares",
    "comments",
    "profile_visits",
    "authority",
    "conversion",
}
SUITABILITY = {"strong": 100, "acceptable": 70, "weak": 35, "invalid": None}
# Format/objective affinity (policy prior, not a performance prediction):
# reels discover new followers, carousels/statics invite saves/comments,
# reach ("both") is balanced. Kept small so supplied suitability dominates.
OBJECTIVE_FORMAT_AFFINITY = {
    "followers": {"reel": 6, "carousel": 2, "static": 0, "story": 2},
    "comments": {"reel": 2, "carousel": 6, "static": 4, "story": 4},
    "reach": {"reel": 4, "carousel": 3, "static": 2, "story": 2},
    "saves": {"reel": 2, "carousel": 6, "static": 4, "story": 0},
    "shares": {"reel": 6, "carousel": 3, "static": 2, "story": 2},
    "profile_visits": {"reel": 4, "carousel": 3, "static": 2, "story": 4},
    "authority": {"reel": 3, "carousel": 5, "static": 4, "story": 1},
    "conversion": {"reel": 3, "carousel": 4, "static": 4, "story": 3},
}
CHIPS = {
    "hook": [
        "shorter",
        "more_specific",
        "question",
        "stronger_curiosity",
        "less_clickbait",
        "more_direct",
    ],
    "script": [
        "shorter",
        "more_educational",
        "more_examples",
        "simpler",
        "faster_payoff",
        "less_promotional",
    ],
    "caption": [
        "shorter",
        "more_context",
        "more_conversational",
        "less_promotional",
        "stronger_cta",
        "simpler",
    ],
    "cta": ["follow", "save", "share", "comment", "less_promotional", "more_direct"],
}


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode()
    ).hexdigest()


def aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def slot_dates(start: date, end: date, weekdays: list[int]):
    return [
        start + timedelta(days=i)
        for i in range((end - start).days + 1)
        if (start + timedelta(days=i)).weekday() in weekdays
    ]


def distribute(quantities: dict[str, int]):
    """Largest remaining proportional deficit; deterministic and interleaved."""
    total = sum(quantities.values())
    used = dict.fromkeys(quantities, 0)
    result = []
    for position in range(total):
        options = [key for key in sorted(quantities) if used[key] < quantities[key]]
        key = max(options, key=lambda k: (position + 1) * quantities[k] / total - used[k])
        result.append(key)
        used[key] += 1
    return result


def validate_plan(start, end, weekdays, quantities, trend_formats):
    dates = slot_dates(start, end, weekdays)
    if not dates:
        raise AppError("EMPTY_PLAN", "No selected publishing days occur in this period", 422)
    if len(trend_formats) > len(dates) // 5:
        raise AppError("TREND_SLOT_LIMIT", "Trend slots cannot exceed floor(20% of slots)", 422)
    if any(n < 0 for n in quantities.values()) or sum(quantities.values()) != len(dates) - len(
        trend_formats
    ):
        raise AppError("FORMAT_TOTAL", "Format quantities must equal immediate slots", 422)
    return dates


def semantic_text(data):
    return " ".join(str(data.get(k, "")) for k in ("title", "angle", "hook", "caption")).lower()


def similarity(a, b):
    return SequenceMatcher(
        None, re.sub(r"\W+", " ", a.lower()), re.sub(r"\W+", " ", b.lower())
    ).ratio()


def freshness(candidate, prior):
    text = semantic_text(candidate)
    conflicts = [
        {
            "idea_id": item["id"],
            "similarity": round(similarity(text, semantic_text(item["data"])), 3),
        }
        for item in prior
        if similarity(text, semantic_text(item["data"])) >= 0.85
    ]
    return {
        "eligible": not conflicts,
        "conflicts": conflicts,
        "method": "lexical_sequence_v1",
        "limitations": ["Lexical comparison is not calibrated semantic duplicate detection."],
        "policy_version": POLICY_VERSION,
    }


def format_scores(fits, objective, personal=None, niche=None, mature_posts=0, streaks=None):
    if objective not in OBJECTIVES:
        raise AppError("INVALID_OBJECTIVE", "Unknown format objective", 422)
    # Transition counts remain unconfirmed. Personal weight is disabled rather than guessed.
    personal = personal or {}
    niche = niche or {}
    streaks = streaks or {}
    results = []
    for fmt in sorted(FORMATS):
        fit = fits.get(fmt, "invalid")
        if fit not in SUITABILITY:
            raise AppError("INVALID_FIT", "Use strong/acceptable/weak/invalid", 422)
        if fit == "invalid":
            continue
        fit_score = SUITABILITY[fit]
        if fit_score is None:
            continue
        # Missing priors are omitted and weights renormalized, never invented as observations.
        weighted = [(float(fit_score), 0.35)]
        if fmt in niche:
            if not 0 <= niche[fmt] <= 100:
                raise AppError("INVALID_PRIOR", "Prior scores must be 0 to 100", 422)
            weighted.append((niche[fmt], 0.20))
        base = sum(v * w for v, w in weighted) / sum(w for _, w in weighted)
        affinity = OBJECTIVE_FORMAT_AFFINITY.get(objective, {}).get(fmt, 0)
        base = 0.94 * base + affinity  # stays within 0..100
        penalty = [0, 2, 5, 9, 14][min(max(streaks.get(fmt, 0), 0), 4)]
        results.append(
            {
                "format": fmt,
                "fit": fit,
                "score": round(max(0, base - penalty), 2),
                "objective_affinity": affinity,
                "personal_weight": 0,
                "confidence": "low",
            }
        )
    results.sort(key=lambda x: (-x["score"], x["format"]))
    return {
        "objective": objective,
        "scores": results,
        "reframe_required": not results,
        "winner": results[0]["format"] if results else None,
        "limitations": [
            "Personal-weight transition counts await confirmation; personal contribution disabled.",
            "Scores measure supplied suitability, not predicted audience performance.",
        ],
        "policy_version": POLICY_VERSION,
    }


def trend_identity_fields(data):
    """Identity fields for a trend item, from source data only.

    Returns title/author/platform/url/thumbnail (value or None) plus
    ``missing_fields`` naming every field the source did not carry.
    Nothing is invented: platform is taken from the record or derived
    from the source URL host; title falls back to the stored caption.
    """
    data = data or {}
    url = data.get("url") or data.get("source_url") or data.get("permalink")
    platform = data.get("platform")
    if not platform and url:
        host = re.sub(r"^https?://(www\.)?", "", str(url)).split("/")[0].lower()
        platform = {"instagram.com": "instagram", "tiktok.com": "tiktok"}.get(host)
    title = data.get("title") or (str(data["caption"]).strip()[:120] if data.get("caption") else None)
    author = (
        data.get("author")
        or data.get("username")
        or data.get("owner_username")
        or (str(data["owner_id"]) if data.get("owner_id") else None)
    )
    thumbnail = (
        data.get("thumbnail")
        or data.get("thumbnail_url")
        or data.get("display_url")
        or data.get("image_url")
    )
    fields = {
        "title": title or None,
        "author": author or None,
        "platform": platform or None,
        "url": url or None,
        "thumbnail": thumbnail or None,
    }
    fields["missing_fields"] = [k for k, v in fields.items() if v is None]
    return fields


def qualify_trend(data, observed_at, expires_at, clock):
    metrics = data.get("metrics", {})
    views = metrics.get("views", metrics.get("play_count"))
    previous = data.get("previous_views")
    prev_time = data.get("previous_observed_at")
    if not data.get("authorized") or not expires_at or aware(expires_at) <= clock:
        return {"eligible": False, "reason": "missing_authorization_or_expired"}
    if data.get("support_accounts", 0) < 3 or views is None or previous is None or not prev_time:
        return {"eligible": False, "reason": "insufficient_independent_support_or_velocity"}
    if isinstance(prev_time, str):
        prev_time = datetime.fromisoformat(prev_time)
    hours = (aware(observed_at) - aware(prev_time)).total_seconds() / 3600
    if hours <= 0 or views <= previous:
        return {"eligible": False, "reason": "no_positive_measured_momentum"}
    return {
        "eligible": True,
        "views_per_hour": round((views - previous) / hours, 3),
        "reason": "measured_velocity_and_independent_support",
        "limitations": ["Saturation and niche relevance still require explicit qualification."],
    }


def sample_comments(comments, seed):
    eligible = [c for c in comments if not any(c.get(k) for k in ("creator", "hidden", "spam"))]
    by_id = {str(c["id"]): c for c in eligible}
    items = list(by_id.values())

    def stable(c):
        return hashlib.sha256(f"{seed}:{c['id']}".encode()).hexdigest()

    if len(items) <= 400:
        return sorted(items, key=stable)
    if not all(c.get("likes") is not None for c in items):
        return sorted(items, key=stable)[:400]
    liked = sorted(items, key=lambda c: (-c["likes"], str(c["id"])))[:150]
    selected = {str(c["id"]) for c in liked}
    recent = sorted(
        [c for c in items if str(c["id"]) not in selected],
        key=lambda c: (c.get("created_at", ""), str(c["id"])),
        reverse=True,
    )[:100]
    selected.update(str(c["id"]) for c in recent)
    remainder = sorted([c for c in items if str(c["id"]) not in selected], key=stable)[:150]
    return liked + recent + remainder


def metric_value(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise AppError("INVALID_METRIC", "Metrics must be finite nonnegative numbers", 422)
    return value


def validate_references(data, evidence):
    """Resolve typed citations and exact metric claims. Free-form numbers are not trusted."""
    registry = {item["id"]: item for item in evidence}
    citations = data.get("evidence", [])
    if not citations:
        raise AppError("UNGROUNDED_OUTPUT", "At least one typed evidence citation is required", 502)
    for citation in citations:
        source = registry.get(citation["source_id"])
        if source is None:
            raise AppError(
                "UNKNOWN_EVIDENCE",
                f"Model referenced evidence outside frozen brief: {citation['source_id']}",
                502,
            )
        metric = citation.get("metric")
        if metric:
            actual = source.get("metrics", {}).get(metric)
            claimed = citation.get("value")
            if actual is None or claimed is None or metric_value(actual) != metric_value(claimed):
                raise AppError(
                    "METRIC_MISMATCH", "Model metric differs from source observation", 502
                )
    rationale = data.get("rationale", "")
    if data.get("negative_reframe"):
        rationale += "\n" + data["negative_reframe"].get("mechanism_explanation", "")
    if rationale:
        cited = {
            float(c["value"]) for c in citations if c.get("metric") and c.get("value") is not None
        }
        for number in re.findall(r"(?<!\w)\d+(?:\.\d+)?", rationale.replace(",", "")):
            if float(number) not in cited:
                raise AppError(
                    "UNVERIFIED_NUMERIC_CLAIM",
                    "Rationale contains a number without an exact metric citation",
                    502,
                )
    return True
