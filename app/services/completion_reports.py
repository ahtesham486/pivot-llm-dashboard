"""Slice C: prediction / reports / experiments / learning completion.

Evidence-only statistics over already-recorded facts (Outcome, Publication,
DailySet, IdeaVersion, IssuedReport, Reel, IngestedPost, EngineEvent,
DraftReview, CommentRecord, commercial rows).  Nothing here invents a
metric, probability or causal claim:

* lift is a descriptive ratio of matched mature outcomes to the frozen
  pre-publication baseline, always labelled non-causal, with n + method;
* forecasts are empirical rates from the user's own recorded history
  (Laplace-smoothed) and are ``unavailable`` below a minimum history --
  never a fabricated probability;
* experiments use deterministic hash assignment; shadow scores are stored
  with ``served=False`` and never returned as a serving decision;
* issued period reports are immutable hash-stamped snapshots; late
  finishers land in a separate addendum, never a rewrite.

Persistence is the additive completion tables only
(``app.models.completion``); existing tables are read, never mutated
(except mirroring an issued snapshot into ``IssuedReport`` when absent).
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from statistics import median

from sqlalchemy import select

from app.core.errors import AppError
from app.models.completion import AdminCompletionRecord, CompletionRecord
from app.models.engine import (
    BrandLead,
    Campaign,
    CommentRecord,
    DailySet,
    DraftReview,
    IdeaState,
    IdeaVersion,
    IngestedPost,
    Invoice,
    IssuedReport,
    Outcome,
    PaymentEvent,
    Publication,
)
from app.models.entities import Reel, now

NON_CAUSAL = "descriptive_observational_not_causal"
METRICS = {
    "play_count",
    "view_count",
    "reach",
    "impressions",
    "likes_count",
    "comments_count",
    "saves_count",
    "shares_count",
}
ENGINE_ORIGINS = {"daily3_untouched", "daily3_edited"}
ORIGINAL_ORIGINS = {"creator_original", "creator_refined"}
MIN_FORECAST_HISTORY = 8
MIN_PATTERN_N = 3


# ---------------------------------------------------------------- helpers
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
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _hash(payload) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(raw).hexdigest()


def bucket(*parts) -> float:
    """Deterministic hash bucket in [0, 1) -- experiment assignment."""
    digest = hashlib.sha256(":".join(str(p) for p in parts).encode()).hexdigest()
    return int(digest[:12], 16) / 16**12


def unavailable(feature, reason, **extra):
    return {
        "feature": feature,
        "status": "unavailable",
        "reason": reason,
        "causal_claim": False,
        **extra,
    }


def bootstrap_ci(values, seed=0, iterations=2000):
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    n = len(values)
    draws = sorted(median(rng.choices(values, k=n)) for _ in range(iterations))
    return [draws[int(0.025 * (iterations - 1))], draws[int(0.975 * (iterations - 1))]]


def spearman(xs, ys):
    if len(xs) < 3 or len(xs) != len(ys):
        return None

    def ranks(values):
        order = sorted(range(len(values)), key=lambda i: values[i])
        out = [0.0] * len(values)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
                j += 1
            for k in range(i, j + 1):
                out[order[k]] = (i + j) / 2 + 1
            i = j + 1
        return out

    rx, ry = ranks(xs), ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return num / den if den else None


def _summary(values):
    if not values:
        return {"n": 0, "median": None, "mean": None, "min": None, "max": None}
    return {
        "n": len(values),
        "median": median(values),
        "mean": sum(values) / len(values),
        "min": min(values),
        "max": max(values),
    }


def baseline_ref(publication, checkpoint):
    base = publication.baseline or {}
    ref = (base.get("references") or {}).get(checkpoint, base)
    return ref if isinstance(ref, dict) else {}


class CompletionReportsService:
    def __init__(self, db, user_id):
        self.db, self.user_id = db, user_id

    # ------------------------------------------------------------ records
    async def _records(self, kind, key=None):
        query = select(CompletionRecord).where(
            CompletionRecord.user_id == self.user_id, CompletionRecord.kind == kind
        )
        if key is not None:
            query = query.where(CompletionRecord.key == key)
        rows = (await self.db.scalars(query.order_by(CompletionRecord.created_at))).all()
        return list(rows)

    async def _find(self, kind, key):
        rows = await self._records(kind, key)
        return rows[0] if rows else None

    async def _add(self, kind, key, payload, status="active", origin="creator_owned", numeric=None):
        row = CompletionRecord(
            user_id=self.user_id,
            kind=kind,
            key=key[:200],
            status=status,
            origin=origin,
            numeric_value=numeric,
            payload=payload,
        )
        self.db.add(row)
        await self.db.flush()
        return row

    # ------------------------------------------------------- mature rows
    async def _mature(self, checkpoint="d7", metric="play_count", start=None, end=None):
        """Matched mature outcome rows + exclusion counts (evidence only)."""
        if checkpoint not in {"d7", "d28"}:
            raise AppError("CHECKPOINT_INVALID", "checkpoint must be d7 or d28", 422)
        if metric not in METRICS:
            raise AppError("METRIC_INVALID", f"metric must be one of {sorted(METRICS)}", 422)
        pairs = (
            await self.db.execute(
                select(Outcome, Publication)
                .join(Publication, Publication.id == Outcome.publication_id)
                .where(
                    Outcome.user_id == self.user_id,
                    Publication.user_id == self.user_id,
                    Outcome.checkpoint == checkpoint,
                )
                .order_by(Publication.published_at)
            )
        ).all()
        rows, excluded = [], Counter()
        for outcome, pub in pairs:
            published = _aware(pub.published_at).date()
            if start and not start <= published <= end:
                continue
            data = outcome.data or {}
            if data.get("provenance") not in {"meta", "apify"} or not data.get("mature", True):
                excluded["unverified_or_immature_provenance"] += 1
                continue
            if (pub.data or {}).get("availability") == "removed":
                excluded["removed_post"] += 1
                continue
            value = _f((data.get("metrics") or {}).get(metric))
            if value is None:
                excluded["metric_missing"] += 1
                continue
            ref = baseline_ref(pub, checkpoint)
            base = _f(((ref.get("metrics") or {}).get(metric) or {}).get("median"))
            ratio = value / base if base else None
            if ratio is None:
                excluded["no_frozen_baseline_for_metric"] += 1
            rows.append(
                {
                    "publication_id": pub.id,
                    "idea_id": pub.idea_id,
                    "version": pub.version,
                    "origin": pub.origin,
                    "verified": pub.verified,
                    "format": (pub.data or {}).get("format") or ref.get("format"),
                    "published_at": _aware(pub.published_at).isoformat(),
                    "observed_at": _aware(outcome.observed_at).isoformat(),
                    "value": value,
                    "baseline_median": base,
                    "ratio": ratio,
                    "baseline_sample_count": ((ref.get("metrics") or {}).get(metric) or {}).get(
                        "sample_count"
                    ),
                    "pub_data": pub.data or {},
                    "metrics": data.get("metrics") or {},
                }
            )
        return rows, dict(excluded)

    async def _publications(self, start=None, end=None):
        rows = (
            await self.db.scalars(
                select(Publication)
                .where(Publication.user_id == self.user_id)
                .order_by(Publication.published_at)
            )
        ).all()
        if start:
            rows = [p for p in rows if start <= _aware(p.published_at).date() <= end]
        return list(rows)

    # ------------------------------------------------------------- F041
    async def baseline_lift(self, checkpoint="d7", metric="play_count", start=None, end=None):
        rows, excluded = await self._mature(checkpoint, metric, start, end)
        matched = [r for r in rows if r["ratio"] is not None]
        if not matched:
            return unavailable(
                "F041",
                "no_matched_mature_outcome_against_frozen_baseline",
                checkpoint=checkpoint,
                metric=metric,
                n=0,
                excluded=excluded,
            )
        ratios = [r["ratio"] for r in matched]
        # Decision-to-outcome: link DailySet cards to the published idea.
        cards = await self._daily_cards()
        decisions = []
        for r in matched:
            card = cards.get(r["idea_id"])
            if card:
                decisions.append(
                    {
                        **{k: r[k] for k in ("publication_id", "idea_id", "origin", "ratio")},
                        "decision_day": card["day"],
                        "lane": card.get("lane"),
                        "published_at": r["published_at"],
                        "observed_at": r["observed_at"],
                    }
                )
        by = {}
        for field in ("origin", "format"):
            groups = defaultdict(list)
            for r in matched:
                groups[str(r[field])].append(r["ratio"])
            by[field] = {
                k: {**_summary(v), "median_lift": median(v) - 1} for k, v in sorted(groups.items())
            }
        return {
            "feature": "F041",
            "status": "available",
            "checkpoint": checkpoint,
            "metric": metric,
            "n": len(matched),
            "method": "median_of_matched_outcome_divided_by_frozen_prepublication_"
            "baseline_median_same_checkpoint_same_metric",
            "interpretation": NON_CAUSAL,
            "causal_claim": False,
            "median_ratio": median(ratios),
            "median_lift": median(ratios) - 1,
            "mean_ratio": sum(ratios) / len(ratios),
            "bootstrap_95_ci_median_ratio": bootstrap_ci(ratios),
            "share_above_baseline": sum(r > 1 for r in ratios) / len(ratios),
            "by_origin": by["origin"],
            "by_format": by["format"],
            "decision_to_outcome": decisions,
            "excluded": excluded,
            "limitations": [
                "Frozen baseline is a descriptive reference, not a "
                "randomized control; lift is not causal uplift."
            ],
        }

    async def _daily_cards(self):
        sets = (
            await self.db.scalars(select(DailySet).where(DailySet.user_id == self.user_id))
        ).all()
        cards = {}
        for daily in sets:
            for card in (daily.data or {}).get("cards") or []:
                if isinstance(card, dict) and card.get("idea_id"):
                    cards.setdefault(card["idea_id"], {**card, "day": str(daily.day)})
        return cards

    # ------------------------------------------------------------- F045
    async def record_retention_segments(self, publication_id, segments, source):
        """Store creator/platform-recorded segment facts; never inferred."""
        pub = await self.db.scalar(
            select(Publication).where(
                Publication.id == publication_id, Publication.user_id == self.user_id
            )
        )
        if not pub:
            raise AppError("NOT_FOUND", "Publication not found", 404)
        cleaned = []
        for seg in segments:
            start, end = _f(seg.get("start_seconds")), _f(seg.get("end_seconds"))
            if start is None or end is None or end <= start:
                raise AppError("SEGMENT_INVALID", "Segments need end > start >= 0", 422)
            retention = seg.get("retention_rate")
            if retention is not None and not (0 <= retention <= 1):
                raise AppError("SEGMENT_INVALID", "retention_rate must be within 0..1", 422)
            cleaned.append(
                {
                    "start_seconds": start,
                    "end_seconds": end,
                    "retention_rate": retention,
                    "conversions": _f(seg.get("conversions")),
                    "label": seg.get("label"),
                }
            )
        if not cleaned:
            raise AppError("SEGMENT_INVALID", "At least one segment is required", 422)
        key = publication_id
        existing = await self._find("reports.retention_segments", key)
        payload = {
            "publication_id": publication_id,
            "segments": cleaned,
            "source": source,
            "recorded_at": now().isoformat(),
        }
        if existing:  # recorded facts may be corrected; keep one current record
            existing.payload = payload
            await self.db.flush()
            return payload
        await self._add("reports.retention_segments", key, payload)
        return payload

    async def _segment_sources(self):
        sources = {}
        for row in await self._records("reports.retention_segments"):
            sources[row.payload["publication_id"]] = row.payload["segments"]
        posts = (
            await self.db.scalars(select(IngestedPost).where(IngestedPost.user_id == self.user_id))
        ).all()
        for post in posts:
            segments = (post.data or {}).get("retention_segments")
            if segments:
                sources.setdefault(post.media_id, segments)
        return sources

    async def conversion_retention_segments(self):
        sources = await self._segment_sources()
        if not sources:
            return unavailable(
                "F045",
                "no_recorded_retention_or_conversion_segments",
                detail="Platform retention curves are not in recorded facts; "
                "record segments via POST /retention-segments first. "
                "Nothing is inferred from transcripts.",
            )
        per_post, buckets = [], defaultdict(lambda: {"retention": [], "conversions": []})
        for subject, segments in sorted(sources.items()):
            ordered = sorted(segments, key=lambda s: s["start_seconds"])
            duration = max(s["end_seconds"] for s in ordered) or 1
            drops, best_conversion = [], None
            for prev, cur in zip(ordered, ordered[1:]):
                if prev.get("retention_rate") is not None and cur.get("retention_rate") is not None:
                    drops.append(
                        {
                            "at_seconds": cur["start_seconds"],
                            "drop": prev["retention_rate"] - cur["retention_rate"],
                        }
                    )
            for seg in ordered:
                position = seg["start_seconds"] / duration
                name = "early" if position < 1 / 3 else "mid" if position < 2 / 3 else "late"
                if seg.get("retention_rate") is not None:
                    buckets[name]["retention"].append(seg["retention_rate"])
                if seg.get("conversions") is not None:
                    buckets[name]["conversions"].append(seg["conversions"])
                    rate = (
                        seg["conversions"] / seg["retention_rate"]
                        if seg.get("retention_rate")
                        else None
                    )
                    if rate is not None and (
                        best_conversion is None or rate > best_conversion["per_retained"]
                    ):
                        best_conversion = {
                            "start_seconds": seg["start_seconds"],
                            "end_seconds": seg["end_seconds"],
                            "conversions": seg["conversions"],
                            "per_retained": rate,
                            "label": seg.get("label"),
                        }
            per_post.append(
                {
                    "subject_id": subject,
                    "segments": len(ordered),
                    "largest_retention_drop": max(drops, key=lambda d: d["drop"], default=None),
                    "conversion_moment": best_conversion,
                }
            )
        return {
            "feature": "F045",
            "status": "available",
            "posts": len(per_post),
            "per_post": per_post,
            "interpretation": NON_CAUSAL,
            "causal_claim": False,
            "position_buckets": {
                k: {
                    "retention": _summary(v["retention"]),
                    "conversions": _summary(v["conversions"]),
                }
                for k, v in sorted(buckets.items())
            },
            "method": "recorded_segments_only_normalized_position_thirds",
        }

    # ------------------------------------------------------------- F013
    async def draft_vs_published(self, checkpoint="d7", metric="play_count"):
        reviews = (
            await self.db.scalars(select(DraftReview).where(DraftReview.user_id == self.user_id))
        ).all()
        rows, _ = await self._mature(checkpoint, metric)
        by_idea = {(r["idea_id"], r["version"]): r for r in rows}
        paired, unpaired = [], 0
        for review in reviews:
            alignment = (review.data or {}).get("alignment") or []
            verdicts = Counter(a.get("verdict") for a in alignment if isinstance(a, dict))
            total = sum(verdicts.values())
            score = verdicts.get("kept", 0) / total if total else None
            outcome = by_idea.get((review.idea_id, review.version))
            if score is None or outcome is None or outcome["ratio"] is None:
                unpaired += 1
                continue
            paired.append(
                {
                    "review_id": review.id,
                    "idea_id": review.idea_id,
                    "version": review.version,
                    "alignment_score": score,
                    "verdicts": dict(verdicts),
                    "publication_id": outcome["publication_id"],
                    "outcome_ratio": outcome["ratio"],
                }
            )
        if not paired:
            return unavailable(
                "F013",
                "no_draft_review_paired_with_mature_outcome",
                reviews=len(reviews),
                unpaired=unpaired,
            )
        corr = (
            spearman([p["alignment_score"] for p in paired], [p["outcome_ratio"] for p in paired])
            if len(paired) >= 5
            else None
        )
        return {
            "feature": "F013",
            "status": "available",
            "n": len(paired),
            "unpaired_reviews": unpaired,
            "paired": paired,
            "spearman_alignment_vs_ratio": corr,
            "correlation_status": "available" if corr is not None else "unavailable_below_5_pairs",
            "interpretation": NON_CAUSAL,
            "causal_claim": False,
            "visual_execution_verified": False,
            "method": "kept_share_of_quoted_alignment_verdicts_vs_mature_ratio",
        }

    # ------------------------------------------------------------- F079
    async def personal_patterns(
        self,
        checkpoint="d7",
        metric="play_count",
        features=("format", "origin", "category", "objective"),
    ):
        rows, excluded = await self._mature(checkpoint, metric)
        matched = [r for r in rows if r["ratio"] is not None]
        versions = {}
        idea_ids = [r["idea_id"] for r in matched if r["idea_id"]]
        if idea_ids:
            for v in (
                await self.db.scalars(
                    select(IdeaVersion).where(
                        IdeaVersion.user_id == self.user_id, IdeaVersion.idea_id.in_(idea_ids)
                    )
                )
            ).all():
                versions[(v.idea_id, v.number)] = v.data or {}
        patterns = []
        for feature in features:
            groups = defaultdict(list)
            for r in matched:
                value = (
                    r.get(feature)
                    or r["pub_data"].get(feature)
                    or versions.get((r["idea_id"], r["version"]), {}).get(feature)
                )
                if value is not None:
                    groups[str(value)].append(r)
            for value, group in sorted(groups.items()):
                ratios = [g["ratio"] for g in group]
                independent = len({g["publication_id"] for g in group})
                med = median(ratios)
                above = sum(x > 1 for x in ratios) / len(ratios)
                if independent >= MIN_PATTERN_N and med >= 1.2 and above >= 2 / 3:
                    qualification, evidence = "qualified_positive", "Eligible"
                elif independent >= MIN_PATTERN_N and med <= 0.8 and above <= 1 / 3:
                    qualification, evidence = "qualified_negative", "Proven-negative"
                elif independent >= MIN_PATTERN_N:
                    qualification, evidence = "unproven", "Unproven"
                else:
                    qualification, evidence = "unproven", "Ineligible"
                patterns.append(
                    {
                        "feature": feature,
                        "value": value,
                        "n": len(group),
                        "independent_examples": independent,
                        "median_ratio": med,
                        "share_above_baseline": above,
                        "qualification": qualification,
                        "evidence_class": evidence,
                        "source_publication_ids": [g["publication_id"] for g in group],
                        "confidence": "qualified_observational_not_causal"
                        if qualification.startswith("qualified")
                        else "unproven",
                    }
                )
        qualified = [p for p in patterns if p["qualification"].startswith("qualified")]
        return {
            "feature": "F079",
            "status": "available" if matched else "unavailable",
            "reason": None if matched else "no_matched_mature_outcomes",
            "checkpoint": checkpoint,
            "metric": metric,
            "n": len(matched),
            "patterns": patterns,
            "qualified_count": len(qualified),
            "rule": f"n>={MIN_PATTERN_N} independent, median ratio >=1.2 (positive) "
            "or <=0.8 (negative) with consistent share vs frozen baseline",
            "interpretation": NON_CAUSAL,
            "causal_claim": False,
            "excluded": excluded,
        }

    # ------------------------------------------------------------- F080
    async def cold_start_state(self, persist=True):
        rows, _ = await self._mature()
        matched = [r for r in rows if r["ratio"] is not None]
        patterns = await self.personal_patterns()
        qualified = patterns["qualified_count"]
        pubs = await self._publications()
        reels = (
            await self.db.scalars(
                select(Reel).where(Reel.user_id == self.user_id, Reel.owner_type == "self")
            )
        ).all()
        history_days = 0
        if pubs:
            span = (_aware(pubs[-1].published_at) - _aware(pubs[0].published_at)).days
            history_days = max(0, span)
        previous = await self._find("reports.cold_start_mode", "mode")
        prev_mode = previous.payload.get("mode") if previous else None
        # Hysteresis: enter own_led at >=5 qualified, leave below 3;
        # enter blended at >=2 qualified or >=8 matched, leave below 1/5.
        if qualified >= 5 or (prev_mode == "own_led" and qualified >= 3):
            mode = "own_led"
        elif (
            qualified >= 2
            or len(matched) >= 8
            or (prev_mode in {"blended", "own_led"} and (qualified >= 1 or len(matched) >= 5))
        ):
            mode = "blended"
        else:
            mode = "peer_led"
        weak = len(matched) < 8 or qualified < 2
        state = {
            "feature": "F080",
            "status": "available",
            "mode": mode,
            "previous_mode": prev_mode,
            "cold_start": len(matched) == 0,
            "weak_history": weak,
            "matched_mature_outcomes": len(matched),
            "qualified_patterns": qualified,
            "recorded_posts": len(pubs),
            "own_reels_recorded": len(reels),
            "history_span_days": history_days,
            "evidence_classes": {
                "own_mature_outcomes": "Eligible" if matched else "Ineligible",
                "qualified_personal_patterns": "Eligible" if qualified else "Unproven",
                "peer_cohort": "Unproven_until_consent_and_permitted_cohort",
                "leader_trend_evidence": "Unproven_not_performance_proof",
            },
            "prior_weight_own": {"peer_led": 0.0, "blended": 0.4, "own_led": 0.75}[mode],
            "hysteresis": "own enter>=5 qualified exit<3; blended enter>=2 qualified "
            "or >=8 matched exit<1 and <5",
            "causal_claim": False,
        }
        if persist and mode != prev_mode:
            payload = {
                "mode": mode,
                "at": now().isoformat(),
                "matched": len(matched),
                "qualified": qualified,
            }
            if previous:
                previous.payload = payload
                await self.db.flush()
            else:
                await self._add("reports.cold_start_mode", "mode", payload)
        return state

    # ------------------------------------------------------------- F062
    async def single_post_diagnosis(self, publication_id, checkpoint="d7", metric="play_count"):
        rows, _ = await self._mature(checkpoint, metric)
        target = next((r for r in rows if r["publication_id"] == publication_id), None)
        if target is None:
            return unavailable(
                "F062",
                "publication_has_no_mature_outcome_for_checkpoint",
                publication_id=publication_id,
                checkpoint=checkpoint,
            )
        peers = [r["value"] for r in rows if r["format"] == target["format"]] or [
            r["value"] for r in rows
        ]
        percentile = (
            100
            * (
                sum(v < target["value"] for v in peers)
                + 0.5 * sum(v == target["value"] for v in peers)
            )
            / len(peers)
        )
        patterns = (await self.personal_patterns(checkpoint, metric))["patterns"]
        matched_patterns, contradicted = [], []
        for pattern in patterns:
            value = target.get(pattern["feature"]) or target["pub_data"].get(pattern["feature"])
            if value is None or str(value) != pattern["value"]:
                continue
            if pattern["qualification"] == "qualified_positive":
                (
                    matched_patterns if target["ratio"] and target["ratio"] > 1 else contradicted
                ).append(pattern)
            elif pattern["qualification"] == "qualified_negative":
                contradicted.append(pattern)
        return {
            "feature": "F062",
            "status": "available",
            "publication_id": publication_id,
            "checkpoint": checkpoint,
            "metric": metric,
            "value": target["value"],
            "baseline_median": target["baseline_median"],
            "ratio": target["ratio"],
            "own_format_percentile": percentile,
            "peer_n": len(peers),
            "qualified_patterns_consistent": matched_patterns,
            "qualified_patterns_contradicted": contradicted,
            "diagnosis_basis": "qualified_personal_patterns_and_own_distribution_only",
            "interpretation": NON_CAUSAL,
            "causal_claim": False,
        }

    # ------------------------------------------------------------- F116
    async def refine_effects(self, checkpoint="d7", metric="play_count"):
        rows, _ = await self._mature(checkpoint, metric)
        matched = [r for r in rows if r["ratio"] is not None and r["idea_id"]]
        if not matched:
            return unavailable("F116", "no_published_refined_idea_with_mature_outcome")
        versions = defaultdict(list)
        for v in (
            await self.db.scalars(
                select(IdeaVersion)
                .where(
                    IdeaVersion.user_id == self.user_id,
                    IdeaVersion.idea_id.in_([r["idea_id"] for r in matched]),
                )
                .order_by(IdeaVersion.number)
            )
        ).all():
            versions[v.idea_id].append(v)
        per_post, by_field, by_kind = [], defaultdict(list), defaultdict(list)
        for r in matched:
            chain = [
                v
                for v in versions.get(r["idea_id"], [])
                if r["version"] is None or v.number <= r["version"]
            ]
            if len(chain) < 2:
                continue
            published = chain[-1].data or {}
            refine_kinds = {"model_iteration", "refine_original", "refined"}
            changed_fields, last_change = set(), {}
            for v in chain[1:]:
                for field, change in (v.changes or {}).items():
                    after = change.get("after") if isinstance(change, dict) else None
                    last_change[field] = (v.kind, after)
                    if v.kind in refine_kinds:
                        changed_fields.add(field)
                    by_field[field].append(r["ratio"])
                by_kind[v.kind].append(r["ratio"])
            # A refine edit is retained only if no later edit overwrote it
            # and the published version still carries its exact value.
            retained = [
                field
                for field in sorted(changed_fields)
                if last_change[field][0] in refine_kinds
                and published.get(field) == last_change[field][1]
            ]
            retention = len(retained) / len(changed_fields) if changed_fields else None
            # Assisted credit is a transparent accounting split, not causality:
            # retained-edit share of the descriptive lift above baseline.
            lift = r["ratio"] - 1
            per_post.append(
                {
                    "publication_id": r["publication_id"],
                    "idea_id": r["idea_id"],
                    "origin": r["origin"],
                    "versions": len(chain),
                    "changed_fields": sorted(changed_fields),
                    "retained_fields": retained,
                    "retained_edit_rate": retention,
                    "outcome_ratio": r["ratio"],
                    "assisted_credit": {
                        "rule": "retained_edit_rate_share_of_descriptive_lift",
                        "refine_share": retention,
                        "assisted_lift_points": lift * retention if retention is not None else None,
                        "original_lift_points": lift * (1 - retention)
                        if retention is not None
                        else None,
                        "causal_claim": False,
                    },
                }
            )
        if not per_post:
            return unavailable(
                "F116", "no_multi_version_published_idea_with_mature_outcome", matched=len(matched)
            )
        rates = [p["retained_edit_rate"] for p in per_post if p["retained_edit_rate"] is not None]
        return {
            "feature": "F116",
            "status": "available",
            "n": len(per_post),
            "median_retained_edit_rate": median(rates) if rates else None,
            "per_post": per_post,
            "change_type_effects": {
                "by_field": {
                    k: {**_summary(v), "median_lift": median(v) - 1}
                    for k, v in sorted(by_field.items())
                },
                "by_version_kind": {
                    k: {**_summary(v), "median_lift": median(v) - 1}
                    for k, v in sorted(by_kind.items())
                },
            },
            "interpretation": NON_CAUSAL,
            "causal_claim": False,
        }

    # ------------------------------------------------------------- F123
    async def engine_vs_original(self, checkpoint="d7", metric="play_count", start=None, end=None):
        rows, excluded = await self._mature(checkpoint, metric, start, end)
        matched = [r for r in rows if r["ratio"] is not None]
        engine = [r["ratio"] for r in matched if r["origin"] in ENGINE_ORIGINS]
        original = [r["ratio"] for r in matched if r["origin"] in ORIGINAL_ORIGINS]
        comparison = None
        if engine and original:
            comparison = {
                "median_ratio_difference_engine_minus_original": median(engine) - median(original),
                "bootstrap_95_ci_engine_median": bootstrap_ci(engine),
                "bootstrap_95_ci_original_median": bootstrap_ci(original, seed=1),
            }
        # Recommendation use from DailySet cards vs recorded publications.
        cards = await self._daily_cards()
        if start:
            cards = {i: c for i, c in cards.items() if start <= date.fromisoformat(c["day"]) <= end}
        pubs = await self._publications(start, end)
        published_ideas = {p.idea_id for p in pubs if p.idea_id}
        states = {}
        if cards:
            for s in (
                await self.db.scalars(
                    select(IdeaState).where(
                        IdeaState.user_id == self.user_id, IdeaState.idea_id.in_(list(cards))
                    )
                )
            ).all():
                states[s.idea_id] = s
        by_lane = {}
        for lane in sorted({str(c.get("lane")) for c in cards.values()}):
            lane_cards = {i: c for i, c in cards.items() if str(c.get("lane")) == lane}
            used = sum(i in published_ideas for i in lane_cards)
            by_lane[lane] = {
                "recommended": len(lane_cards),
                "published": used,
                "use_rate": used / len(lane_cards) if lane_cards else None,
            }
        used = sum(i in published_ideas for i in cards)
        edited = sum(1 for s in states.values() if s.current_version > 1)
        use = {
            "recommended_cards": len(cards),
            "published": used,
            "use_rate": used / len(cards) if cards else None,
            "edited_before_or_after": edited,
            "by_lane": by_lane,
            "ignored_or_pending": len(cards) - used,
        }
        if not matched and not cards:
            return unavailable(
                "F123", "no_mature_outcomes_or_recommendations_recorded", recommendation_use=use
            )
        return {
            "feature": "F123",
            "status": "available",
            "checkpoint": checkpoint,
            "metric": metric,
            "engine": {**_summary(engine), "median_lift": median(engine) - 1 if engine else None},
            "original": {
                **_summary(original),
                "median_lift": median(original) - 1 if original else None,
            },
            "comparison": comparison,
            "comparison_status": "available"
            if comparison
            else "unavailable_one_side_has_no_mature_outcomes",
            "recommendation_use": use,
            "excluded": excluded,
            "interpretation": NON_CAUSAL,
            "causal_claim": False,
            "limitations": [
                "Origins are recorded attribution, not randomized "
                "assignment; difference is not causal."
            ],
        }

    # ------------------------------------------------------------- F113
    async def create_shadow_experiment(self, name, control_weights, variant_weights):
        for label, weights in (("control", control_weights), ("variant", variant_weights)):
            if not weights or any(_f(w) is None for w in weights.values()):
                raise AppError("EXPERIMENT_INVALID", f"{label} weights must be finite >= 0", 422)
            if abs(sum(weights.values()) - 1) > 1e-6:
                raise AppError("EXPERIMENT_INVALID", f"{label} weights must sum to 1", 422)
        key = "shadow:" + _hash({"name": name, "c": control_weights, "v": variant_weights})[:32]
        existing = await self._find("reports.shadow_experiment", key)
        if existing:
            return {**existing.payload, "experiment_id": existing.id}
        payload = {
            "feature": "F113",
            "name": name,
            "control_weights": control_weights,
            "variant_weights": variant_weights,
            "mode": "shadow",
            "served": False,
            "created_at": now().isoformat(),
        }
        row = await self._add("reports.shadow_experiment", key, payload, status="shadow")
        return {**payload, "experiment_id": row.id}

    async def shadow_score(self, experiment_id, subject_id, features, publication_id=None):
        experiment = await self.db.scalar(
            select(CompletionRecord).where(
                CompletionRecord.id == experiment_id,
                CompletionRecord.user_id == self.user_id,
                CompletionRecord.kind == "reports.shadow_experiment",
            )
        )
        if not experiment:
            raise AppError("NOT_FOUND", "Shadow experiment not found", 404)
        scores = {}
        for arm in ("control", "variant"):
            weights = experiment.payload[f"{arm}_weights"]
            missing = [k for k in weights if _f(features.get(k)) is None or features[k] > 1]
            if missing:
                return unavailable(
                    "F113", "recorded_normalized_features_missing", missing=missing, served=False
                )
            scores[arm] = sum(weights[k] * features[k] for k in weights)
        payload = {
            "experiment_id": experiment_id,
            "subject_id": subject_id,
            "publication_id": publication_id,
            "features": features,
            "control_score": scores["control"],
            "variant_score": scores["variant"],
            "alignment_delta": scores["variant"] - scores["control"],
            "assignment_bucket": bucket("shadow", experiment_id, subject_id),
            "served": False,
            "scored_at": now().isoformat(),
        }
        await self._add(
            "reports.shadow_score",
            f"{experiment_id}:{subject_id}"[:200],
            payload,
            status="shadow",
            numeric=scores["variant"],
        )
        return {"feature": "F113", "status": "scored_shadow_only", **payload}

    async def shadow_evaluation(self, experiment_id, checkpoint="d7", metric="play_count"):
        scores = [
            r.payload
            for r in await self._records("reports.shadow_score")
            if r.payload.get("experiment_id") == experiment_id
        ]
        rows, _ = await self._mature(checkpoint, metric)
        ratios = {r["publication_id"]: r["ratio"] for r in rows if r["ratio"] is not None}
        paired = [s for s in scores if s.get("publication_id") in ratios]
        if len(paired) < 5:
            return unavailable(
                "F113",
                "fewer_than_5_shadow_scores_with_mature_outcomes",
                scored=len(scores),
                paired=len(paired),
                served=False,
            )
        outcome = [ratios[s["publication_id"]] for s in paired]
        return {
            "feature": "F113",
            "status": "available",
            "n": len(paired),
            "served": False,
            "spearman_control_vs_outcome": spearman([s["control_score"] for s in paired], outcome),
            "spearman_variant_vs_outcome": spearman([s["variant_score"] for s in paired], outcome),
            "method": "shadow_scores_never_served_rank_correlation_vs_mature_ratio",
            "interpretation": NON_CAUSAL,
            "causal_claim": False,
        }

    # ------------------------------------------------------------- F119
    async def set_cohort_consent(self, platform, granted):
        payload = {"platform": platform, "granted": bool(granted), "at": now().isoformat()}
        existing = await self._find("reports.cohort_consent", platform)
        if existing:
            existing.payload = payload
            await self.db.flush()
        else:
            await self._add("reports.cohort_consent", platform, payload)
        return {"feature": "F119", **payload}

    async def cohort_prior(self, platform="instagram", content_format="reel", metric="play_count"):
        consent = await self._find("reports.cohort_consent", platform)
        if not consent or not consent.payload.get("granted"):
            return unavailable("F119", "cohort_consent_not_granted", platform=platform)
        key = f"{platform}:{content_format}:{metric}"
        row = await self.db.scalar(
            select(AdminCompletionRecord)
            .where(
                AdminCompletionRecord.kind == "reports.cohort_prior",
                AdminCompletionRecord.key == key,
            )
            .order_by(AdminCompletionRecord.created_at.desc())
            .limit(1)
        )
        if not row:
            return unavailable("F119", "no_permitted_cohort_prior_recorded", key=key)
        payload = row.payload or {}
        expires = payload.get("expires_at")
        if expires and _aware(expires) <= now():
            return unavailable("F119", "cohort_prior_expired", key=key)
        if payload.get("platform") != platform or (payload.get("creators") or 0) < 20:
            return unavailable(
                "F119",
                "cohort_prior_platform_mismatch_or_too_small",
                key=key,
                creators=payload.get("creators"),
            )
        # Aggregate only: breakpoints/median, never another creator's rows.
        return {
            "feature": "F119",
            "status": "available",
            "platform": platform,
            "format": content_format,
            "metric": metric,
            "creators": payload["creators"],
            "median_ratio": payload.get("median_ratio"),
            "breakpoints": payload.get("breakpoints"),
            "provenance": payload.get("provenance", "admin_recorded_aggregate"),
            "platform_isolated": True,
            "raw_peer_rows_exposed": False,
            "causal_claim": False,
        }

    async def apply_cohort_priors(
        self,
        candidates,
        platform="instagram",
        content_format="reel",
        metric="play_count",
        prior_weight=0.25,
    ):
        """Blend a permitted cohort prior into ranking scores (bounded)."""
        if not 0 <= prior_weight <= 0.5:
            raise AppError("PRIOR_WEIGHT_INVALID", "prior_weight must be within 0..0.5", 422)
        prior = await self.cohort_prior(platform, content_format, metric)
        ranked = []
        for candidate in candidates:
            score = _f(candidate.get("score"))
            adjusted = score
            if (
                prior["status"] == "available"
                and score is not None
                and candidate.get("platform", platform) == platform
                and prior.get("median_ratio") is not None
            ):
                # Prior is a ratio centred on 1; map to a bounded score nudge.
                nudge = max(-0.5, min(0.5, prior["median_ratio"] - 1))
                adjusted = score * (1 + prior_weight * nudge)
            ranked.append(
                {**candidate, "adjusted_score": adjusted, "prior_applied": adjusted != score}
            )
        ranked.sort(key=lambda c: -(c["adjusted_score"] or 0))
        return {
            "feature": "F119",
            "status": prior["status"],
            "reason": prior.get("reason"),
            "prior_weight": prior_weight,
            "ranked": ranked,
            "causal_claim": False,
        }

    # ------------------------------------------------------------- F120
    async def exploration_brake(self, checkpoint="d7", metric="play_count"):
        decisions = [r.payload for r in await self._records("reports.exploration")]
        rows, _ = await self._mature(checkpoint, metric)
        ratios = {r["publication_id"]: r["ratio"] for r in rows if r["ratio"] is not None}
        explored = [
            ratios[d["publication_id"]]
            for d in decisions
            if d.get("explored") and d.get("publication_id") in ratios
        ]
        brake = len(explored) >= 3 and median(explored[-5:]) < 0.7
        return {
            "brake_on": brake,
            "explored_with_outcomes": len(explored),
            "recent_median_ratio": median(explored[-5:]) if explored else None,
            "rule": "brake when >=3 explored outcomes and recent-5 median ratio < 0.7",
        }

    async def exploration_choice(
        self, day, candidates, epsilon=0.2, checkpoint="d7", metric="play_count"
    ):
        brake = await self.exploration_brake(checkpoint, metric)
        eligible = [
            c
            for c in candidates
            if c.get("untested")
            and c.get("negative_evidence_checked")
            and not c.get("known_negative")
            and c.get("lane") in {"leader", "trend"}
            and _f(c.get("score")) is not None
        ]
        draw = bucket("exploration", self.user_id, day)
        chosen = None
        if eligible and not brake["brake_on"] and draw < epsilon:
            chosen = min(eligible, key=lambda c: bucket("explore-pick", day, c["id"]))
        payload = {
            "day": str(day),
            "explored": chosen is not None,
            "candidate_id": chosen["id"] if chosen else None,
            "lane": chosen.get("lane") if chosen else None,
            "source_preserved": bool(chosen and chosen.get("source_id")),
            "source_id": chosen.get("source_id") if chosen else None,
            "publication_id": chosen.get("publication_id") if chosen else None,
            "draw": draw,
            "epsilon": epsilon,
            "brake": brake,
            "at": now().isoformat(),
        }
        await self._add(
            "reports.exploration",
            f"{day}:{payload['candidate_id']}",
            payload,
            status="explored" if chosen else "exploited",
        )
        return {
            "feature": "F120",
            "status": "available",
            **payload,
            "eligible": len(eligible),
            "causal_claim": False,
        }

    # ------------------------------------------------------------- F121
    async def create_blind_test(self, name, pairs):
        """Test A: anonymized A/B order per pair, deterministic by hash."""
        if not pairs:
            raise AppError("BLIND_TEST_INVALID", "At least one pair is required", 422)
        blinded = []
        for pair in pairs:
            engine_first = bucket("blind-a", name, pair["pair_id"]) < 0.5
            blinded.append(
                {
                    "pair_id": pair["pair_id"],
                    "A": "engine" if engine_first else "generic",
                    "B": "generic" if engine_first else "engine",
                    "engine_ref": pair.get("engine_ref"),
                    "generic_ref": pair.get("generic_ref"),
                }
            )
        key = "blind:" + _hash({"name": name, "pairs": [p["pair_id"] for p in pairs]})[:32]
        existing = await self._find("reports.blind_test_a", key)
        if existing:
            return {
                "feature": "F121",
                "test_id": existing.id,
                "pairs": len(existing.payload["pairs"]),
                "blinded": True,
            }
        row = await self._add(
            "reports.blind_test_a",
            key,
            {"name": name, "pairs": blinded, "created_at": now().isoformat()},
        )
        return {
            "feature": "F121",
            "test_id": row.id,
            "pairs": len(blinded),
            "blinded": True,
            "presentation": [
                {
                    "pair_id": p["pair_id"],
                    "A_ref": p["engine_ref"] if p["A"] == "engine" else p["generic_ref"],
                    "B_ref": p["generic_ref"] if p["A"] == "engine" else p["engine_ref"],
                }
                for p in blinded
            ],
        }

    async def record_blind_vote(self, test_id, pair_id, choice, voter_key):
        test = await self.db.scalar(
            select(CompletionRecord).where(
                CompletionRecord.id == test_id,
                CompletionRecord.user_id == self.user_id,
                CompletionRecord.kind == "reports.blind_test_a",
            )
        )
        if not test:
            raise AppError("NOT_FOUND", "Blind test not found", 404)
        pair = next((p for p in test.payload["pairs"] if p["pair_id"] == pair_id), None)
        if not pair or choice not in {"A", "B", "tie"}:
            raise AppError("BLIND_VOTE_INVALID", "Unknown pair or choice", 422)
        key = f"{test_id}:{pair_id}:{voter_key}"[:200]
        if await self._find("reports.blind_vote", key):
            raise AppError("BLIND_VOTE_DUPLICATE", "Voter already voted on this pair", 409)
        winner = "tie" if choice == "tie" else pair[choice]
        await self._add(
            "reports.blind_vote",
            key,
            {
                "test_id": test_id,
                "pair_id": pair_id,
                "choice": choice,
                "winner": winner,
                "at": now().isoformat(),
            },
        )
        return {"feature": "F121", "recorded": True, "pair_id": pair_id}

    async def blind_test_analysis(self, test_id):
        votes = [
            r.payload["winner"]
            for r in await self._records("reports.blind_vote")
            if r.payload.get("test_id") == test_id
        ]
        if len(votes) < 200:
            return unavailable(
                "F121",
                "approved_200_pair_corpus_not_reached",
                votes=len(votes),
                required=200,
                interim_counts=dict(Counter(votes)),
                passes=None,
            )
        from app.services.evaluation import blind_preference_test

        result = blind_preference_test(votes)
        return {"feature": "F121", "status": "available", **result}

    # ------------------------------------------------------------- F122
    async def live_test_assign(
        self,
        experiment,
        subject_id,
        lane="leader",
        generic_share=0.05,
        authorized=False,
        publication_id=None,
    ):
        if lane not in {"leader", "trend"}:
            raise AppError("LIVE_TEST_LANE", "lane must be leader or trend", 422)
        if not 0 < generic_share < 0.5:
            raise AppError("LIVE_TEST_SHARE", "generic_share must be within (0, 0.5)", 422)
        if not authorized:
            return {
                "feature": "F122",
                "status": "unavailable",
                "reason": "live_test_off_until_authorized",
                "assigned": False,
            }
        key = f"{experiment}:{subject_id}"[:200]
        existing = await self._find("reports.live_test_b", key)
        if existing:  # allocation is sticky: re-serving never re-randomizes
            return {"feature": "F122", "status": "available", **existing.payload, "reused": True}
        draw = bucket("live-test-b", experiment, subject_id, lane)
        payload = {
            "experiment": experiment,
            "subject_id": subject_id,
            "lane": lane,
            "arm": "generic" if draw < generic_share else "engine",
            "generic_share": generic_share,
            "draw": draw,
            "publication_id": publication_id,
            "used": None,
            "assigned_at": now().isoformat(),
            "itt_captured": True,
        }
        await self._add("reports.live_test_b", key, payload, status=payload["arm"])
        return {"feature": "F122", "status": "available", **payload, "reused": False}

    async def live_test_record_use(self, experiment, subject_id, used, publication_id=None):
        row = await self._find("reports.live_test_b", f"{experiment}:{subject_id}"[:200])
        if not row:
            raise AppError("NOT_FOUND", "Assignment not found", 404)
        row.payload = {
            **row.payload,
            "used": bool(used),
            "publication_id": publication_id or row.payload.get("publication_id"),
        }
        await self.db.flush()
        return {"feature": "F122", **row.payload}

    async def live_test_itt(self, experiment, checkpoint="d7", metric="play_count"):
        assignments = [
            r.payload
            for r in await self._records("reports.live_test_b")
            if r.payload.get("experiment") == experiment
        ]
        if not assignments:
            return unavailable("F122", "no_assignments_recorded", experiment=experiment)
        rows, _ = await self._mature(checkpoint, metric)
        ratios = {r["publication_id"]: r["ratio"] for r in rows if r["ratio"] is not None}
        arms = {}
        for arm in ("engine", "generic"):
            members = [a for a in assignments if a["arm"] == arm]
            # ITT: everyone stays in their assigned arm, used or not.
            values = [
                ratios[a["publication_id"]] for a in members if a.get("publication_id") in ratios
            ]
            arms[arm] = {
                "assigned": len(members),
                "with_mature_outcome": len(values),
                "used": sum(a.get("used") is True for a in members),
                **_summary(values),
            }
        diff = None
        if arms["engine"]["median"] is not None and arms["generic"]["median"] is not None:
            diff = arms["engine"]["median"] - arms["generic"]["median"]
        return {
            "feature": "F122",
            "status": "available",
            "experiment": experiment,
            "analysis": "intention_to_treat_by_assigned_arm_regardless_of_use",
            "arms": arms,
            "median_ratio_difference_engine_minus_generic": diff,
            "missing_outcomes": sum(
                a["assigned"] - a["with_mature_outcome"] for a in arms.values()
            ),
            "causal_claim": diff is not None
            and min(a["with_mature_outcome"] for a in arms.values()) >= 10,
            "limitations": [
                "Causal reading requires adequate mature outcomes "
                "in both arms; small-n differences are descriptive."
            ],
        }

    # ------------------------------------------------------------- F143
    async def _calibration(self):
        forecasts = [r.payload for r in await self._records("reports.forecast")]
        rows, _ = await self._mature()
        ratios = {r["publication_id"]: r["ratio"] for r in rows if r["ratio"] is not None}
        resolved = [
            (
                f["probability"],
                1.0 if ratios[f["publication_id"]] > f.get("threshold_ratio", 1.0) else 0.0,
            )
            for f in forecasts
            if f.get("publication_id") in ratios and f.get("probability") is not None
        ]
        if not resolved:
            return {
                "resolved": 0,
                "bins": [],
                "brier_score": None,
                "status": "unavailable_no_resolved_forecasts",
            }
        bins = []
        for low in (0.0, 0.25, 0.5, 0.75):
            members = [
                (p, y) for p, y in resolved if low <= p < low + 0.25 or (low == 0.75 and p == 1.0)
            ]
            if members:
                bins.append(
                    {
                        "bin": [low, low + 0.25],
                        "n": len(members),
                        "mean_predicted": sum(p for p, _ in members) / len(members),
                        "observed_rate": sum(y for _, y in members) / len(members),
                    }
                )
        return {
            "resolved": len(resolved),
            "bins": bins,
            "status": "available",
            "brier_score": sum((p - y) ** 2 for p, y in resolved) / len(resolved),
        }

    async def forecast(
        self,
        kind="beat_baseline",
        checkpoint="d7",
        metric="play_count",
        content_format=None,
        publication_id=None,
        threshold_ratio=1.0,
        amount_minor=None,
    ):
        if kind == "beat_baseline":
            rows, _ = await self._mature(checkpoint, metric)
            history = [
                r["ratio"]
                for r in rows
                if r["ratio"] is not None
                and r["publication_id"] != publication_id
                and (content_format is None or r["format"] == content_format)
            ]
            successes = sum(r > threshold_ratio for r in history)
            basis = f"own_mature_{checkpoint}_{metric}_ratios_vs_frozen_baseline"
        elif kind == "brand_response":
            leads = (
                await self.db.scalars(select(BrandLead).where(BrandLead.user_id == self.user_id))
            ).all()
            sent = responded = 0
            for lead in leads:
                events = (lead.data or {}).get("outreach") or []
                sent += sum(e.get("kind") == "sent" for e in events)
                responded += sum(e.get("kind") == "response" for e in events)
            history_n, successes = sent, min(responded, sent)
            history = [1.0] * successes + [0.0] * max(0, sent - successes)
            basis = "own_recorded_brand_outreach_sent_vs_response"
        elif kind == "invoice_paid":
            invoices = (
                await self.db.scalars(select(Invoice).where(Invoice.user_id == self.user_id))
            ).all()
            issued = [i for i in invoices if i.status not in {"draft", "cancelled"}]
            paid_ids = set()
            if issued:
                events = (
                    await self.db.scalars(
                        select(PaymentEvent).where(
                            PaymentEvent.user_id == self.user_id, PaymentEvent.kind == "payment"
                        )
                    )
                ).all()
                paid_by_invoice = defaultdict(int)
                for e in events:
                    paid_by_invoice[e.invoice_id] += e.amount_minor
                paid_ids = {
                    i.id for i in issued if paid_by_invoice.get(i.id, 0) >= i.total_minor > 0
                }
            history_n, successes = len(issued), len(paid_ids)
            history = [1.0] * successes + [0.0] * max(0, history_n - successes)
            basis = "own_issued_invoices_fully_paid"
        else:
            raise AppError("FORECAST_KIND", "Unknown forecast kind", 422)
        n = len(history)
        if n < MIN_FORECAST_HISTORY:
            return unavailable(
                "F143",
                "insufficient_recorded_history_for_calibration",
                kind=kind,
                n=n,
                required=MIN_FORECAST_HISTORY,
                probability=None,
                basis=basis,
            )
        probability = (successes + 1) / (n + 2)  # Laplace smoothing
        result = {
            "feature": "F143",
            "status": "available",
            "kind": kind,
            "probability": probability,
            "empirical_rate": successes / n,
            "successes": successes,
            "n": n,
            "basis": basis,
            "method": "empirical_rate_laplace_smoothed_(k+1)/(n+2)",
            "threshold_ratio": threshold_ratio if kind == "beat_baseline" else None,
            "calibration": await self._calibration(),
            "causal_claim": False,
        }
        if kind == "invoice_paid" and amount_minor is not None:
            result["expected_value_minor"] = probability * amount_minor
        if publication_id and kind == "beat_baseline":
            rows, _ = await self._mature(checkpoint, metric)
            if any(r["publication_id"] == publication_id and r["ratio"] is not None for r in rows):
                result["persisted"] = False
                result["persist_reason"] = "outcome_already_known_no_retrospective_forecast"
            else:
                key = f"{publication_id}:{checkpoint}:{metric}"[:200]
                if not await self._find("reports.forecast", key):
                    await self._add(
                        "reports.forecast",
                        key,
                        {
                            **result,
                            "publication_id": publication_id,
                            "checkpoint": checkpoint,
                            "metric": metric,
                            "issued_at": now().isoformat(),
                        },
                        numeric=probability,
                    )
                result["persisted"] = True
        return result

    # ------------------------------------------------------- F126 / F127
    async def audience_summary(self, start, end):
        comments = (
            await self.db.scalars(
                select(CommentRecord).where(
                    CommentRecord.user_id == self.user_id, CommentRecord.deleted.is_(False)
                )
            )
        ).all()
        in_period = [c for c in comments if start <= _aware(c.published_at).date() <= end]
        people = {c.account_pseudonym for c in in_period}
        if len(people) < 5:
            return {
                "status": "suppressed_below_5_distinct_commenters",
                "comments": len(in_period),
                "distinct_commenters": len(people),
            }
        sentiment, intent = Counter(), Counter()
        for c in in_period:
            classification = c.classification or {}
            if classification.get("sentiment"):
                sentiment[classification["sentiment"]] += 1
            if classification.get("intent"):
                intent[classification["intent"]] += 1
        return {
            "status": "available",
            "comments": len(in_period),
            "distinct_commenters": len(people),
            "sentiment_counts": dict(sentiment),
            "intent_counts": dict(intent),
            "population_estimate": None,
            "limitation": "recorded_sample_counts_only_not_population_estimate",
        }

    async def brand_period_summary(self, start, end):
        leads = (
            await self.db.scalars(select(BrandLead).where(BrandLead.user_id == self.user_id))
        ).all()
        stage_moves, sent, responses, new_leads = Counter(), 0, 0, 0
        for lead in leads:
            if start <= _aware(lead.created_at).date() <= end:
                new_leads += 1
            for move in (lead.data or {}).get("history") or []:
                try:
                    when = _aware(move["at"]).date()
                except (KeyError, ValueError, TypeError):
                    continue
                if start <= when <= end:
                    stage_moves[move.get("to", "unknown")] += 1
            for event in (lead.data or {}).get("outreach") or []:
                occurred = event.get("occurred_on")
                try:
                    when = date.fromisoformat(occurred) if occurred else None
                except ValueError:
                    when = None
                if when and start <= when <= end:
                    sent += event.get("kind") == "sent"
                    responses += event.get("kind") == "response"
        campaigns = (
            await self.db.scalars(select(Campaign).where(Campaign.user_id == self.user_id))
        ).all()
        invoices = (
            await self.db.scalars(select(Invoice).where(Invoice.user_id == self.user_id))
        ).all()
        payments = (
            await self.db.scalars(select(PaymentEvent).where(PaymentEvent.user_id == self.user_id))
        ).all()
        by_currency = defaultdict(
            lambda: {
                "invoiced_minor": 0,
                "received_minor": 0,
                "refunded_minor": 0,
                "invoices_issued": 0,
            }
        )
        invoice_currency = {i.id: i.currency for i in invoices}
        for invoice in invoices:
            if (
                invoice.issued_at
                and start <= _aware(invoice.issued_at).date() <= end
                and invoice.status not in {"draft", "cancelled"}
            ):
                group = by_currency[invoice.currency]
                group["invoiced_minor"] += invoice.total_minor
                group["invoices_issued"] += 1
        for payment in payments:
            if start <= _aware(payment.created_at).date() <= end:
                currency = invoice_currency.get(payment.invoice_id, "unknown")
                if payment.kind == "payment":
                    by_currency[currency]["received_minor"] += payment.amount_minor
                elif payment.kind == "refund":
                    by_currency[currency]["refunded_minor"] += payment.amount_minor
        return {
            "feature": "F127",
            "status": "available",
            "period": [str(start), str(end)],
            "new_leads": new_leads,
            "stage_moves": dict(stage_moves),
            "outreach_sent": sent,
            "responses": responses,
            "campaigns_created": sum(
                start <= _aware(c.created_at).date() <= end for c in campaigns
            ),
            "revenue_by_currency": dict(by_currency),
            "exchange_rates_applied": False,
            "source": "recorded_facts_only",
        }

    async def period_summaries(self, start, end, checkpoint="d7", metric="play_count"):
        pubs = await self._publications(start, end)
        patterns = await self.personal_patterns(checkpoint, metric)
        peer = await self.cohort_prior(content_format="reel", metric=metric)
        days = (end - start).days + 1
        posted_days = {_aware(p.published_at).date() for p in pubs}
        no_post_days = [
            str(start + timedelta(days=i))
            for i in range(days)
            if start + timedelta(days=i) not in posted_days
        ]
        return {
            "feature": "F126",
            "status": "available",
            "period": [str(start), str(end)],
            "origin_counts": dict(Counter(p.origin for p in pubs)),
            "recorded_posts": len(pubs),
            "no_post_period": not pubs,
            "no_post_days": no_post_days,
            "pattern_summary": {
                "qualified": [
                    p for p in patterns["patterns"] if p["qualification"].startswith("qualified")
                ],
                "qualified_count": patterns["qualified_count"],
                "status": patterns["status"],
            },
            "peer_summary": peer,
            "audience_summary": await self.audience_summary(start, end),
            "causal_claim": False,
        }

    # ------------------------------------------------- F124 / F125 reports
    async def build_period_report(self, kind, start, end, metric="play_count"):
        if kind not in {"weekly", "monthly"} or start > end:
            raise AppError("REPORT_PERIOD", "kind weekly|monthly and start <= end", 422)
        checkpoint = "d7" if kind == "weekly" else "d28"
        prefix = "W" if kind == "weekly" else "M"
        pubs = await self._publications(start, end)
        rows, excluded = await self._mature(checkpoint, metric, start, end)
        lift = await self.baseline_lift(checkpoint, metric, start, end)
        engine = await self.engine_vs_original(checkpoint, metric, start, end)
        summaries = await self.period_summaries(start, end, checkpoint, metric)
        brand = await self.brand_period_summary(start, end)
        cold = await self.cold_start_state(persist=False)
        mature_due = end + timedelta(days=7 if kind == "weekly" else 28)
        sections = {
            f"{prefix}1_activity": {
                "recorded_posts": len(pubs),
                "verified_posts": sum(p.verified for p in pubs),
                "no_post_period": not pubs,
                "no_post_days": summaries["no_post_days"],
            },
            f"{prefix}2_outcomes": {
                "checkpoint": checkpoint,
                "metric": metric,
                "mature_outcomes": len(rows),
                "values": _summary([r["value"] for r in rows]),
                "excluded": excluded,
            },
            f"{prefix}3_baseline_lift": lift,
            f"{prefix}4_engine_vs_original": engine,
            f"{prefix}5_patterns": summaries["pattern_summary"],
            f"{prefix}6_audience_peer": {
                "audience": summaries["audience_summary"],
                "peer": summaries["peer_summary"],
            },
            f"{prefix}7_brand_revenue": brand,
            f"{prefix}8_decisions": {
                "learning_mode": cold["mode"],
                "weak_history": cold["weak_history"],
                "qualified_patterns_to_reuse": summaries["pattern_summary"]["qualified"],
                "unavailable_blocks": [
                    name
                    for name, block in (("lift", lift), ("peer", summaries["peer_summary"]))
                    if block.get("status") == "unavailable"
                ],
                "rule": "only qualified recorded evidence becomes a decision input",
            },
        }
        facts = {
            "feature": "F124",
            "kind": kind,
            "period_start": str(start),
            "period_end": str(end),
            "checkpoint": checkpoint,
            "metric": metric,
            "sections": sections,
            "maturity": {
                "mature_due_date": str(mature_due),
                "mature_as_of_today": now().date() >= mature_due,
                "expected_outcomes": len(pubs),
                "received_mature_outcomes": len(rows),
                "missing_outcomes": max(0, len(pubs) - len(rows)),
            },
            "origin_counts": summaries["origin_counts"],
            "generated_from": "recorded_facts_only",
            "causal_claim": False,
        }
        facts["fingerprint"] = _hash(facts)
        return facts

    async def issue_period_report(self, kind, start, end, metric="play_count"):
        """Immutable issued snapshot; re-issuing returns the original (F125)."""
        key = f"{kind}:{start}:{end}:{metric}"
        existing = await self._find("reports.issued_snapshot", key)
        if existing:
            return {**existing.payload, "immutable": True, "reused": True}
        facts = await self.build_period_report(kind, start, end, metric)
        payload = {
            **facts,
            "issued_at": now().isoformat(),
            "immutable": True,
            "late_finisher_policy": "outcomes_arriving_after_issue_go_to_"
            "addendum_snapshot_never_rewritten",
        }
        payload["snapshot_hash"] = _hash(payload)
        row = await self._add("reports.issued_snapshot", key, payload, status="issued")
        mirror_kind = f"{kind}_completion"
        if not await self.db.scalar(
            select(IssuedReport).where(
                IssuedReport.user_id == self.user_id,
                IssuedReport.kind == mirror_kind,
                IssuedReport.period_start == start,
                IssuedReport.period_end == end,
            )
        ):
            self.db.add(
                IssuedReport(
                    user_id=self.user_id,
                    kind=mirror_kind,
                    period_start=start,
                    period_end=end,
                    facts=payload,
                    fingerprint=payload["snapshot_hash"],
                )
            )
            await self.db.flush()
        return {**payload, "snapshot_id": row.id, "reused": False}

    async def report_maturity(self, kind, start, end, metric="play_count"):
        key = f"{kind}:{start}:{end}:{metric}"
        snapshot = await self._find("reports.issued_snapshot", key)
        pubs = await self._publications(start, end)
        checkpoint = "d7" if kind == "weekly" else "d28"
        outcomes = []
        if pubs:
            outcomes = (
                await self.db.scalars(
                    select(Outcome).where(
                        Outcome.user_id == self.user_id,
                        Outcome.publication_id.in_([p.id for p in pubs]),
                        Outcome.checkpoint == checkpoint,
                    )
                )
            ).all()
        issued_at = _aware(snapshot.payload["issued_at"]) if snapshot else None
        late = [
            {"publication_id": o.publication_id, "observed_at": _aware(o.observed_at).isoformat()}
            for o in outcomes
            if issued_at and _aware(o.created_at) > issued_at
        ]
        addendum = None
        if snapshot and late:
            add_key = key + ":addendum"
            existing = await self._find("reports.report_addendum", add_key)
            payload = {
                "snapshot_hash": snapshot.payload["snapshot_hash"],
                "late_finishers": late,
                "recorded_at": now().isoformat(),
                "snapshot_rewritten": False,
            }
            if existing:
                if existing.payload.get("late_finishers") != late:
                    existing.payload = payload
                    await self.db.flush()
            else:
                await self._add("reports.report_addendum", add_key, payload, status="addendum")
            addendum = payload
        due = end + timedelta(days=7 if kind == "weekly" else 28)
        return {
            "feature": "F125",
            "kind": kind,
            "period": [str(start), str(end)],
            "issued": snapshot is not None,
            "snapshot_hash": snapshot.payload.get("snapshot_hash") if snapshot else None,
            "immutable": True,
            "mature_due_date": str(due),
            "mature_as_of_today": now().date() >= due,
            "expected_outcomes": len(pubs),
            "received_outcomes": len(outcomes),
            "missing_outcomes": max(0, len(pubs) - len(outcomes)),
            "late_finishers": late,
            "addendum": addendum,
            "late_finisher_policy": "addendum_only_snapshot_never_rewritten",
        }

    @staticmethod
    def due_periods(today):
        """Scheduler calendar: last completed week (Mon-Sun) + month."""
        last_sunday = today - timedelta(days=today.weekday() + 1)
        weekly = (last_sunday - timedelta(days=6), last_sunday)
        first = today.replace(day=1)
        last_month_end = first - timedelta(days=1)
        monthly = (last_month_end.replace(day=1), last_month_end)
        return {"weekly": weekly, "monthly": monthly}

    async def run_scheduled_reports(self, today=None, metric="play_count"):
        """Scheduler entry point (coordinator wires the cron/worker call)."""
        today = today or now().date()
        issued = {}
        for kind, (start, end) in self.due_periods(today).items():
            report = await self.issue_period_report(kind, start, end, metric)
            issued[kind] = {
                "period": [str(start), str(end)],
                "snapshot_hash": report["snapshot_hash"],
                "reused": report["reused"],
            }
        return {
            "feature": "F124",
            "scheduler": "due_periods_issued_idempotently",
            "today": str(today),
            "issued": issued,
        }
