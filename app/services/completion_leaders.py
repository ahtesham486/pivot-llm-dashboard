"""Slice F completion: leaders / taxonomy / influencer / tracked / profile.

Features: F036 human-review marketplace, F046 premium tracked-accounts lane,
F144 user-initiated profile analysis, F028 leader tier segmentation with
niche-fingerprint integration, F043 monthly leader rotation, F044 scheduled
niche-fingerprint/tone refresh, F083 deep principle extraction + corpus
seed/import + corpus-based assign fix, F084 influencer fingerprints and
qualified gap comparisons, F085 trend velocity/recency/support/relevance/
saturation scoring, F086 hidden leader identity enforcement.

Contract: persistence only via CompletionRecord (tenant scope) and
AdminCompletionRecord (admin scope); reads LeaderProfile / TaxonomyNode /
SourceEvidence / Influencer / PlatformAccount / IngestedPost. No fabricated
metrics: unavailable evidence is an explicit marker, scores are documented
deterministic indices over recorded evidence, and leader identity never
appears in creator-facing outputs from this module (redaction layer below).
User-supplied handles (premium tracked lane F046, profile analysis F144) are
the creator's own input and are labelled as such; curated leader-corpus
identity is never returned to creators.
"""

import hashlib
import math
import os
import re
from collections import Counter
from datetime import timedelta
from statistics import median

from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.completion import AdminCompletionRecord, CompletionRecord
from app.models.engine import IngestedPost, SourceEvidence
from app.models.entities import Influencer, Reel, now, uid
from app.models.platform import LeaderProfile, PlatformAccount, TaxonomyNode
from app.services.engine_policy import aware
from app.services.leaders import TIERS, tier_distance

# CompletionRecord kinds (tenant scope)
K_REVIEW_REQUEST = "human_review_request"
K_TRACKED = "tracked_account"
K_PROFILE_ANALYSIS = "profile_analysis"
K_FINGERPRINT_STATE = "fingerprint_refresh_state"
K_TREND_SCORE = "trend_score"
K_INFLUENCER_FP = "influencer_fingerprint"
# AdminCompletionRecord kinds (admin scope)
K_REVIEWER = "human_reviewer"
K_ROTATION = "leader_rotation_run"
K_PRINCIPLES = "leader_principles"
K_CORPUS_IMPORT = "leader_corpus_import"

HANDLE_RE = re.compile(r"^[A-Za-z0-9_.]{1,60}$")
# Follower-count tier thresholds (recorded counts only; documented, not a
# performance claim): micro <100k, mid 100k-500k, macro 500k-1M, mega >=1M.
TIER_FOLLOWER_FLOOR = {"micro": 0, "mid": 100_000, "macro": 500_000, "mega": 1_000_000}

STOPWORDS = {
    "the",
    "and",
    "for",
    "you",
    "your",
    "with",
    "this",
    "that",
    "are",
    "how",
    "what",
    "when",
    "from",
    "have",
    "will",
    "just",
    "into",
    "more",
    "than",
    "then",
    "them",
    "they",
    "been",
    "were",
    "also",
    "over",
    "under",
    "about",
}


def _iso(value):
    return aware(value).isoformat() if value else None


def _parse_dt(value):
    if not value:
        return None
    if isinstance(value, str):
        try:
            from datetime import datetime

            return aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return aware(value)


def leader_alias(seed: str) -> str:
    """Stable non-identifying alias for a leader in creator outputs."""
    return "leader_" + hashlib.sha256(str(seed).encode()).hexdigest()[:12]


def classify_tier(followers) -> dict:
    """F028: tier from a *recorded* follower count; unknown stays unknown."""
    if not isinstance(followers, (int, float)) or isinstance(followers, bool) or followers < 0:
        return {"tier": None, "basis": "follower_count_unavailable", "followers": None}
    tier = "micro"
    for name in TIERS:
        if followers >= TIER_FOLLOWER_FLOOR[name]:
            tier = name
    return {
        "tier": tier,
        "basis": "recorded_follower_count_thresholds_v1",
        "followers": followers,
        "thresholds": dict(TIER_FOLLOWER_FLOOR),
        "nano_below_10k_folded_into_micro": followers < 10_000,
    }


# --------------------------------------------------------------------------
# F086 hidden leader identity: redaction layer + payload audit
# --------------------------------------------------------------------------

_IDENTITY_KEYS = {
    "username",
    "display_name",
    "owner_username",
    "owner_id",
    "ownerId",
    "source_url",
    "profile_url",
    "tagged_users",
    "coauthors",
    "shortcode",
}


async def leader_identities(db, user_id=None) -> dict:
    """All strings that must never reach a creator: corpus usernames/display
    names/source URLs, the creator's assigned influencer handles/names, and
    influencer reel shortcodes."""
    names, urls, codes = set(), set(), set()
    leaders = (await db.scalars(select(LeaderProfile))).all()
    for row in leaders:
        if row.username:
            names.add(row.username)
        if row.display_name:
            names.add(row.display_name)
        if row.source_url:
            urls.add(row.source_url)
    if user_id:
        influencers = (
            await db.scalars(select(Influencer).where(Influencer.user_id == user_id))
        ).all()
        for row in influencers:
            names.add(row.username)
            profile = row.profile or {}
            for field in ("name", "full_name", "display_name", "username"):
                if profile.get(field):
                    names.add(str(profile[field]))
        reels = (
            await db.scalars(
                select(Reel).where(Reel.user_id == user_id, Reel.owner_type == "influencer")
            )
        ).all()
        codes.update(r.shortcode for r in reels if r.shortcode)
    return {"names": {n for n in names if n}, "urls": urls, "shortcodes": codes}


def _redact_value(value, identities):
    names = sorted(identities["names"], key=len, reverse=True)
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if (
                key in _IDENTITY_KEYS
                and isinstance(item, str)
                and (
                    item.casefold() in {n.casefold() for n in names}
                    or item in identities["urls"]
                    or item in identities["shortcodes"]
                    or any(n.casefold() in item.casefold() for n in names)
                )
            ):
                out[key] = "[leading creator]"
            elif key in {"tagged_users", "coauthors"}:
                continue
            else:
                out[key] = _redact_value(item, identities)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact_value(v, identities) for v in value]
    if not isinstance(value, str):
        return value
    result = value
    for url in identities["urls"]:
        result = result.replace(url, "[leading creator profile]")
    for code in identities["shortcodes"]:
        result = re.sub(
            r"https?://(?:www\.)?instagram\.com/(?:reel|p)/" + re.escape(code) + r"/?",
            "source:" + leader_alias(code),
            result,
        )
        result = re.sub(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", leader_alias(code), result)
    for name in names:
        result = re.sub(
            r"https?://(?:www\.)?instagram\.com/" + re.escape(name) + r"/?(?:\?[^\s]*)?",
            "[leading creator profile]",
            result,
            flags=re.IGNORECASE,
        )
        result = re.sub(
            r"(?<!\w)@?" + re.escape(name) + r"(?!\w)",
            "[leading creator]",
            result,
            flags=re.IGNORECASE,
        )
    return result


async def redact_creator_payload(db, user_id, payload):
    """F086 redaction layer for any creator-facing payload (superset of
    app.services.redaction.hide_leaders: also covers LeaderProfile corpus
    identity, which hide_leaders does not know about)."""
    return _redact_value(payload, await leader_identities(db, user_id))


async def audit_creator_payload(db, user_id, payload) -> dict:
    """F086 audit: scan a creator-facing payload for leader identity leaks.
    Violations report path + kind + a hashed ref, never the identity itself."""
    identities = await leader_identities(db, user_id)
    names_cf = {n.casefold(): n for n in identities["names"]}
    violations = []

    def scan(value, path):
        if isinstance(value, dict):
            for key, item in value.items():
                scan(item, f"{path}.{key}" if path else str(key))
        elif isinstance(value, (list, tuple)):
            for i, item in enumerate(value):
                scan(item, f"{path}[{i}]")
        elif isinstance(value, str):
            lowered = value.casefold()
            for cf, original in names_cf.items():
                if re.search(r"(?<!\w)@?" + re.escape(cf) + r"(?!\w)", lowered):
                    violations.append(
                        {
                            "path": path,
                            "kind": "leader_name_or_handle",
                            "ref": leader_alias(original),
                        }
                    )
            for url in identities["urls"]:
                if url and url in value:
                    violations.append(
                        {"path": path, "kind": "leader_source_url", "ref": leader_alias(url)}
                    )
            for code in identities["shortcodes"]:
                if re.search(r"(?<![\w-])" + re.escape(code) + r"(?![\w-])", value):
                    violations.append(
                        {"path": path, "kind": "leader_reel_shortcode", "ref": leader_alias(code)}
                    )

    scan(payload, "")
    return {
        "clean": not violations,
        "violations": violations,
        "identities_checked": len(identities["names"])
        + len(identities["urls"])
        + len(identities["shortcodes"]),
        "policy": "leader_identity_never_in_creator_outputs",
    }


# --------------------------------------------------------------------------
# F028 tier segmentation + niche-fingerprint integration
# --------------------------------------------------------------------------


async def _taxonomy_names(db, ids):
    if not ids:
        return []
    rows = (await db.scalars(select(TaxonomyNode).where(TaxonomyNode.id.in_(list(ids))))).all()
    by_id = {r.id: r for r in rows}
    return [
        {"id": i, "name": by_id[i].name, "slug": by_id[i].slug, "kind": by_id[i].kind}
        for i in ids
        if i in by_id
    ]


async def leader_tier_segmentation(
    db, *, niche_weights=None, preferred_tier=None, include_identity=False, instant=None
):
    """F028: approved corpus segmented mega/macro/mid/micro, scored against
    the creator's niche fingerprint (category -> share_percent weights, as
    produced by identity.leader_profile / niches.latest_mix) and taxonomy.
    Creator view (default) is alias-only; identity requires admin caller."""
    instant = instant or now()
    weights = {
        str(k).casefold(): float(v)
        for k, v in (niche_weights or {}).items()
        if isinstance(v, (int, float))
    }
    rows = (
        await db.scalars(
            select(LeaderProfile)
            .where(LeaderProfile.status == "approved")
            .order_by(LeaderProfile.assign_count, LeaderProfile.username)
        )
    ).all()
    segments = {
        tier: {"tier": tier, "count": 0, "matched_count": 0, "leaders": []} for tier in TIERS
    }
    expired = 0
    for row in rows:
        if row.expires_at and aware(row.expires_at) <= instant:
            expired += 1
            continue
        tier = row.tier if row.tier in TIERS else "micro"
        areas = [str(a) for a in (row.content_areas or [])]
        matched = [a for a in areas if a.casefold() in weights]
        fingerprint_share = (
            round(sum(weights[a.casefold()] for a in matched), 2) if weights else None
        )
        followers = (row.data or {}).get("followers_count") or (row.data or {}).get("followers")
        entry = {
            "alias": leader_alias(row.id),
            "tier": tier,
            "tier_distance_from_preferred": tier_distance(preferred_tier, tier),
            "content_areas": areas,
            "matched_niches": matched,
            "niche_fingerprint_matched_share_percent": fingerprint_share,
            "taxonomy": await _taxonomy_names(db, row.taxonomy_ids or []),
            "country": row.country or None,
            "language": row.language or None,
            "recorded_tier_check": classify_tier(followers),
            "evidence_origin": "admin_curated_leader_corpus",
        }
        if include_identity:
            entry.update(
                {
                    "id": row.id,
                    "username": row.username,
                    "display_name": row.display_name,
                    "source_url": row.source_url,
                }
            )
        seg = segments[tier]
        seg["count"] += 1
        seg["matched_count"] += int(bool(matched))
        seg["leaders"].append(entry)
    for seg in segments.values():
        seg["leaders"].sort(
            key=lambda e: (
                e["tier_distance_from_preferred"]
                if e["tier_distance_from_preferred"] is not None
                else 99,
                -(e["niche_fingerprint_matched_share_percent"] or 0),
                e["alias"],
            )
        )
    return {
        "segments": [segments[t] for t in TIERS],
        "preferred_tier": preferred_tier if preferred_tier in TIERS else None,
        "niche_fingerprint_applied": bool(weights),
        "expired_approved_excluded": expired,
        "identity_included": include_identity,
        "ranking_policy": "tier_distance_then_niche_fingerprint_share_v1",
        "calibrated_score": None,
    }


# --------------------------------------------------------------------------
# F043 monthly leader rotation (coordinator wires the cron)
# --------------------------------------------------------------------------


async def rotation_due(db, *, cadence_days=30, instant=None):
    instant = instant or now()
    last = await db.scalar(
        select(AdminCompletionRecord)
        .where(AdminCompletionRecord.kind == K_ROTATION)
        .order_by(AdminCompletionRecord.created_at.desc())
        .limit(1)
    )
    if last is None:
        return {
            "due": True,
            "reason": "never_rotated",
            "last_run_at": None,
            "next_due_at": _iso(instant),
            "cadence_days": cadence_days,
        }
    last_at = _parse_dt((last.payload or {}).get("ran_at")) or aware(last.created_at)
    next_due = last_at + timedelta(days=cadence_days)
    return {
        "due": instant >= next_due,
        "reason": "cadence_elapsed" if instant >= next_due else "within_cadence",
        "last_run_at": _iso(last_at),
        "next_due_at": _iso(next_due),
        "cadence_days": cadence_days,
    }


async def run_monthly_rotation(
    db,
    *,
    actor="system",
    cadence_days=30,
    stale_days=90,
    max_assignments=50,
    force=False,
    instant=None,
):
    """F043 rotation flow. Expired approvals expire; over-assigned stale
    approvals rotate out; screened candidates with recorded screening notes
    + content areas advance to 'screening' (never auto-approved: approval
    stays a human admin decision). No-op honest result when not due."""
    instant = instant or now()
    due = await rotation_due(db, cadence_days=cadence_days, instant=instant)
    if not due["due"] and not force:
        return {"ran": False, **due}
    rows = (await db.scalars(select(LeaderProfile))).all()
    cutoff = instant - timedelta(days=stale_days)
    expired = rotated = advanced = 0
    for row in rows:
        changed = False
        if row.status == "approved" and row.expires_at and aware(row.expires_at) <= instant:
            row.status, expired, changed = "expired", expired + 1, True
        elif (
            row.status == "approved"
            and row.assign_count >= max_assignments
            and (row.last_assigned_at is None or aware(row.last_assigned_at) <= cutoff)
        ):
            row.status, rotated, changed = "rotated_out", rotated + 1, True
        elif row.status == "candidate" and row.screening_notes and row.content_areas:
            row.status, advanced, changed = "screening", advanced + 1, True
        if changed:
            row.updated_at = instant
    approved_remaining = sum(1 for r in rows if r.status == "approved")
    payload = {
        "ran_at": _iso(instant),
        "actor": str(actor),
        "forced": force,
        "cadence_days": cadence_days,
        "expired": expired,
        "rotated_out": rotated,
        "advanced_to_screening": advanced,
        "approved_remaining": approved_remaining,
        "next_due_at": _iso(instant + timedelta(days=cadence_days)),
        "auto_approval": False,
    }
    db.add(
        AdminCompletionRecord(
            kind=K_ROTATION,
            key=_iso(instant)[:10],
            status="completed",
            origin="system",
            payload=payload,
        )
    )
    await db.commit()
    return {"ran": True, "due": True, **payload}


# --------------------------------------------------------------------------
# F083 corpus seed/import + coverage + corpus-based assign fix
# --------------------------------------------------------------------------


async def corpus_coverage(db, *, target_per_niche=50):
    rows = (await db.scalars(select(LeaderProfile))).all()
    per_niche = {}
    for row in rows:
        for area in row.content_areas or []:
            bucket = per_niche.setdefault(
                str(area), {"niche": str(area), "total": 0, "approved": 0}
            )
            bucket["total"] += 1
            bucket["approved"] += int(row.status == "approved")
    niches = []
    for bucket in sorted(per_niche.values(), key=lambda b: b["niche"].casefold()):
        bucket = {
            **bucket,
            "target_per_niche": target_per_niche,
            "approved_shortfall": max(0, target_per_niche - bucket["approved"]),
        }
        niches.append(bucket)
    return {
        "niches": niches,
        "target_per_niche": target_per_niche,
        "corpus_total": len(rows),
        "approved_total": sum(1 for r in rows if r.status == "approved"),
    }


async def import_corpus_seed(db, entries, *, actor="admin", target_per_niche=50):
    """F083 seed/import: admin-supplied entries only (never invented
    accounts). Upserts LeaderProfile rows as candidate/screening; approval
    is never automatic. Returns coverage incl. honest shortfall vs target."""
    created = updated = skipped = 0
    for entry in entries or []:
        username = str(entry.get("username", "")).strip().lstrip("@").lower()
        if not HANDLE_RE.match(username):
            skipped += 1
            continue
        platform = str(entry.get("platform") or "instagram")
        row = await db.scalar(
            select(LeaderProfile).where(
                LeaderProfile.platform == platform, LeaderProfile.username == username
            )
        )
        areas = [str(a) for a in (entry.get("content_areas") or [])][:10]
        notes = str(entry.get("screening_notes") or "")[:3000]
        tier = entry.get("tier") if entry.get("tier") in TIERS else "micro"
        if row is None:
            row = LeaderProfile(platform=platform, username=username, status="candidate")
            db.add(row)
            created += 1
        else:
            updated += 1
        row.display_name = str(entry.get("display_name") or row.display_name or "")
        row.tier = tier
        row.country = str(entry.get("country") or row.country or "")
        row.language = str(entry.get("language") or row.language or "")
        row.source_url = str(entry.get("source_url") or row.source_url or "")
        if notes:
            row.screening_notes = notes
        if areas:
            row.content_areas = areas
        if entry.get("taxonomy_ids"):
            row.taxonomy_ids = list(entry["taxonomy_ids"])
        if isinstance(entry.get("data"), dict):
            row.data = {**(row.data or {}), **entry["data"]}
        if row.status == "candidate" and row.screening_notes and row.content_areas:
            row.status = "screening"
        row.updated_at = now()
    await db.flush()
    coverage = await corpus_coverage(db, target_per_niche=target_per_niche)
    db.add(
        AdminCompletionRecord(
            kind=K_CORPUS_IMPORT,
            key=uid(),
            status="completed",
            origin="system",
            payload={
                "actor": str(actor),
                "created": created,
                "updated": updated,
                "skipped_invalid": skipped,
                "target_per_niche": target_per_niche,
            },
        )
    )
    await db.commit()
    return {
        "created": created,
        "updated": updated,
        "skipped_invalid": skipped,
        "auto_approved": 0,
        "coverage": coverage,
    }


async def assign_from_corpus(db, user_id, *, profile=None, limit=3, instant=None):
    """F083 assign fix: assignment reads approved LeaderProfile corpus rows
    (the legacy assign_curated_leaders reads the leader_catalogue config
    blob). Internal Influencer rows keep the handle for evidence jobs; the
    return value is alias-only creator-safe output."""
    instant = instant or now()
    if profile is None:
        try:
            from app.services.identity import leader_profile

            profile = await leader_profile(db, user_id)
        except Exception:
            profile = {}
    weights = {
        str(k).casefold(): float(v)
        for k, v in (profile.get("niche_weights") or {}).items()
        if isinstance(v, (int, float))
    }
    areas = {str(a).casefold() for a in profile.get("content_areas", [])} | set(weights)
    preferred = profile.get("leader_tier")
    rows = (await db.scalars(select(LeaderProfile).where(LeaderProfile.status == "approved"))).all()
    scored = []
    for row in rows:
        if row.expires_at and aware(row.expires_at) <= instant:
            continue
        overlap = areas & {str(a).casefold() for a in (row.content_areas or [])}
        if areas and not overlap:
            continue
        distance = tier_distance(preferred, row.tier)
        key = (
            distance if distance is not None else 1,
            -sum(weights.get(a, 0) for a in overlap),
            row.assign_count,
            leader_alias(row.id),
        )
        scored.append((key, row, sorted(overlap)))
    chosen = sorted(scored, key=lambda item: item[0])[: max(1, min(limit, 10))]
    assigned = []
    for _, row, overlap in chosen:
        record = await db.scalar(
            select(Influencer).where(
                Influencer.user_id == user_id, Influencer.username == row.username.lower()
            )
        )
        curation = {
            "source": "leader_profile_corpus",
            "leader_profile_id": row.id,
            "tier": row.tier,
            "matched_niches": overlap,
            "assigned_at": _iso(instant),
        }
        if record is None:
            record = Influencer(
                user_id=user_id,
                username=row.username.lower(),
                profile={"_pivot_active": True, "curation": curation},
            )
            db.add(record)
        else:
            record.profile = {**(record.profile or {}), "_pivot_active": True, "curation": curation}
        row.assign_count = (row.assign_count or 0) + 1
        row.last_assigned_at = instant
        row.updated_at = instant
        assigned.append(
            {
                "alias": leader_alias(row.id),
                "tier": row.tier,
                "matched_niches": overlap,
                "niche_fingerprint_matched_share_percent": round(
                    sum(weights.get(a, 0) for a in overlap), 2
                )
                if weights
                else None,
                "evidence_origin": "admin_curated_leader_corpus",
            }
        )
    await db.commit()
    result = {
        "assigned": assigned,
        "selected": len(assigned),
        "source": "leader_profile_corpus",
        "status": "selected" if assigned else "no_approved_corpus_match",
    }
    return await redact_creator_payload(db, user_id, result)


# --------------------------------------------------------------------------
# Evidence text helpers (F083/F084/F044/F144 share these)
# --------------------------------------------------------------------------

_HOOK_PATTERNS = {
    "question_hook": re.compile(r"\?"),
    "how_to_hook": re.compile(r"\bhow (to|i|you)\b", re.I),
    "number_list_hook": re.compile(r"(^|\n)\s*(\d+[.)]|[-•])\s", re.M),
    "mistake_myth_hook": re.compile(r"\b(mistake|myth|stop|never|wrong|avoid)\b", re.I),
    "story_hook": re.compile(r"\b(i (was|used to|remember)|story|journey|years ago)\b", re.I),
    "direct_address_hook": re.compile(r"\byou(r)?\b", re.I),
}
_CTA_PATTERNS = {
    "comment_cta": re.compile(r"\bcomment\b", re.I),
    "save_cta": re.compile(r"\bsave (this|it|for)\b", re.I),
    "share_cta": re.compile(r"\bshare (this|it|with)\b", re.I),
    "follow_cta": re.compile(r"\bfollow\b", re.I),
    "link_cta": re.compile(r"\blink in (bio|profile)\b", re.I),
}
_TONE_LEXICON = {
    "educational": {"learn", "teach", "guide", "tips", "how", "step", "explain"},
    "motivational": {"believe", "dream", "never", "give", "up", "strong", "keep"},
    "humorous": {"lol", "funny", "joke", "haha", "😂", "🤣"},
    "personal_story": {"i", "my", "me", "story", "journey", "felt"},
    "promotional": {"buy", "shop", "discount", "offer", "sale", "link"},
}


def _evidence_text(data: dict) -> str:
    parts = []
    for key in ("caption", "transcript", "text", "hook", "cta", "title", "description"):
        value = (data or {}).get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    return "\n".join(parts)


def _pattern_counts(texts, patterns):
    counts = Counter()
    support = {name: [] for name in patterns}
    for idx, text in enumerate(texts):
        for name, pattern in patterns.items():
            if pattern.search(text or ""):
                counts[name] += 1
                support[name].append(idx)
    return counts, support


def _top_terms(texts, limit=12):
    counts = Counter()
    for text in texts:
        for word in re.findall(r"[a-z][a-z'-]{2,}", (text or "").casefold()):
            if word not in STOPWORDS:
                counts[word] += 1
    return [
        {"term": term, "count": count} for term, count in counts.most_common(limit) if count >= 2
    ]


def _hashtags(texts):
    counts = Counter()
    for text in texts:
        counts.update(h.casefold() for h in re.findall(r"#(\w+)", text or ""))
    return [{"hashtag": h, "count": c} for h, c in counts.most_common(12)]


async def _leader_evidence(db, leader: LeaderProfile):
    """Stored evidence rows whose recorded owner matches this leader.
    Returns (items, source_counts); items are plain dicts, identity-free
    except internal id/owner matching which never leaves the service."""
    rows = (await db.scalars(select(SourceEvidence))).all()
    items = []
    for row in rows:
        data = row.data or {}
        owner = str(data.get("owner_username") or data.get("username") or "").casefold()
        if owner != leader.username.casefold():
            continue
        text = _evidence_text(data)
        if not text:
            continue
        items.append(
            {
                "id": row.id,
                "external_id": row.external_id,
                "lane": row.lane,
                "format": row.format,
                "text": text,
                "published_at": data.get("published_at"),
                "observed_at": _iso(row.observed_at),
                "metrics": data.get("metrics") or {},
            }
        )
    return items


async def extract_leader_principles(db, leader_id, *, llm_fn=None, min_support=2):
    """F083 deep principle extraction from stored leader evidence ONLY.

    Deterministic keyword/pattern extraction (labelled) by default. An LLM
    path is env-gated (COMPLETION_LEADERS_LLM_PRINCIPLES=1) and only runs
    when the coordinator injects llm_fn; its principles must cite stored
    evidence ids or they are discarded. No evidence => no principles."""
    leader = await db.get(LeaderProfile, leader_id)
    if leader is None:
        raise AppError("NOT_FOUND", "Leader not found", 404)
    items = await _leader_evidence(db, leader)
    texts = [i["text"] for i in items]
    corpus_texts = texts + ([leader.screening_notes] if leader.screening_notes else [])
    principles = []
    method = "deterministic_pattern_extraction_v1"
    llm_requested = os.environ.get("COMPLETION_LEADERS_LLM_PRINCIPLES") == "1"
    if llm_requested and llm_fn is not None and items:
        try:
            produced = llm_fn(items)
            if hasattr(produced, "__await__"):
                produced = await produced
            valid_ids = {i["id"] for i in items}
            for entry in produced or []:
                cited = [c for c in entry.get("evidence_ids", []) if c in valid_ids]
                if cited and entry.get("principle"):
                    principles.append(
                        {
                            "principle": str(entry["principle"])[:500],
                            "kind": str(entry.get("kind") or "llm_extracted"),
                            "support_count": len(cited),
                            "sample_count": len(items),
                            "evidence_ids": cited,
                            "method": "llm_env_gated_citation_checked",
                        }
                    )
            if principles:
                method = "llm_env_gated_citation_checked"
        except Exception:
            principles = []
    if not principles and items:
        hooks, hook_support = _pattern_counts(texts, _HOOK_PATTERNS)
        ctas, cta_support = _pattern_counts(texts, _CTA_PATTERNS)
        labels = {
            "question_hook": "Opens/frames posts with a question",
            "how_to_hook": "Uses how-to instructional framing",
            "number_list_hook": "Structures posts as numbered/bulleted lists",
            "mistake_myth_hook": "Uses mistake/myth-correction framing",
            "story_hook": "Uses first-person story framing",
            "direct_address_hook": "Addresses the viewer directly (you/your)",
            "comment_cta": "Asks viewers to comment",
            "save_cta": "Asks viewers to save the post",
            "share_cta": "Asks viewers to share the post",
            "follow_cta": "Asks viewers to follow",
            "link_cta": "Directs viewers to a profile link",
        }
        for counts, support in ((hooks, hook_support), (ctas, cta_support)):
            for name, count in counts.most_common():
                if count < min_support:
                    continue
                principles.append(
                    {
                        "principle": f"{labels[name]} in {count}/{len(items)} stored posts",
                        "kind": name,
                        "support_count": count,
                        "sample_count": len(items),
                        "support_share_percent": round(100 * count / len(items), 1),
                        "evidence_ids": [items[i]["id"] for i in support[name]],
                        "method": method,
                    }
                )
        formats = Counter(i["format"] for i in items)
        for fmt, count in formats.most_common():
            if count >= min_support:
                principles.append(
                    {
                        "principle": f"Publishes {fmt} format in {count}/{len(items)} stored posts",
                        "kind": f"format_{fmt}",
                        "support_count": count,
                        "sample_count": len(items),
                        "support_share_percent": round(100 * count / len(items), 1),
                        "evidence_ids": [i["id"] for i in items if i["format"] == fmt],
                        "method": method,
                    }
                )
    result = {
        "leader_alias": leader_alias(leader.id),
        "tier": leader.tier,
        "content_areas": list(leader.content_areas or []),
        "evidence_sample_count": len(items),
        "screening_notes_included": bool(leader.screening_notes),
        "top_terms": _top_terms(corpus_texts),
        "hashtags": _hashtags(texts),
        "principles": principles,
        "method": method,
        "llm_requested": llm_requested,
        "llm_used": method.startswith("llm_"),
        "confidence_calibrated": False,
        "limitations": [
            "Principles describe stored evidence only; no performance causality claimed.",
            "Support counts are recorded-sample counts, not population estimates.",
        ]
        if items
        else ["No stored evidence text for this leader; no principles extracted."],
        "evidence_origin": "admin_curated_leader_corpus",
    }
    existing = await db.scalar(
        select(AdminCompletionRecord).where(
            AdminCompletionRecord.kind == K_PRINCIPLES, AdminCompletionRecord.key == leader.id
        )
    )
    if existing is None:
        db.add(
            AdminCompletionRecord(
                kind=K_PRINCIPLES,
                key=leader.id,
                status="completed",
                origin="leader_corpus",
                payload=result,
            )
        )
    else:
        existing.payload = result
        existing.status = "completed"
    await db.commit()
    return result


# --------------------------------------------------------------------------
# F084 influencer fingerprints + qualified gap comparisons
# --------------------------------------------------------------------------


def build_fingerprint(items, *, origin):
    """Structured fingerprint from recorded evidence items
    [{id, format, text, published_at}]. Pure/deterministic."""
    texts = [i.get("text") or "" for i in items]
    hooks, _ = _pattern_counts(texts, _HOOK_PATTERNS)
    ctas, _ = _pattern_counts(texts, _CTA_PATTERNS)
    formats = Counter(i.get("format") or "unknown" for i in items)
    total = len(items)
    lengths = [len(t) for t in texts if t]
    stamps = sorted(t for t in (_parse_dt(i.get("published_at")) for i in items) if t)
    cadence = (
        median([(b - a).total_seconds() / 86400 for a, b in zip(stamps, stamps[1:])])
        if len(stamps) > 1
        else None
    )

    def shares(counter):
        return {
            k: {"count": v, "share_percent": round(100 * v / total, 1) if total else None}
            for k, v in counter.most_common()
        }

    tone = {}
    lowered = [" " + t.casefold() + " " for t in texts]
    for name, words in _TONE_LEXICON.items():
        hits = sum(1 for t in lowered if any(f" {w} " in t or f" {w}" in t for w in words))
        if hits:
            tone[name] = {
                "posts": hits,
                "share_percent": round(100 * hits / total, 1) if total else None,
            }
    return {
        "sample_count": total,
        "origin": origin,
        "format_mix": shares(formats),
        "hook_mix": shares(hooks),
        "cta_mix": shares(ctas),
        "tone_markers": tone,
        "tone_method": "deterministic_lexicon_v1",
        "median_caption_chars": median(lengths) if lengths else None,
        "hashtag_rate_percent": round(100 * sum(1 for t in texts if "#" in t) / total, 1)
        if total
        else None,
        "top_terms": _top_terms(texts),
        "hashtags": _hashtags(texts),
        "median_interval_days": cadence,
        "window": {
            "first_published_at": _iso(stamps[0]) if stamps else None,
            "last_published_at": _iso(stamps[-1]) if stamps else None,
            "dated_posts": len(stamps),
        },
        "confidence_calibrated": False,
    }


async def _own_items(db, user_id):
    rows = (
        await db.scalars(
            select(SourceEvidence).where(
                SourceEvidence.user_id == user_id, SourceEvidence.lane == "own"
            )
        )
    ).all()
    items = [
        {
            "id": r.id,
            "format": r.format,
            "text": _evidence_text(r.data or {}),
            "published_at": (r.data or {}).get("published_at"),
        }
        for r in rows
    ]
    items = [i for i in items if i["text"]]
    if not items:
        posts = (
            await db.scalars(select(IngestedPost).where(IngestedPost.user_id == user_id))
        ).all()
        items = [
            {
                "id": p.id,
                "format": p.format,
                "text": _evidence_text(p.data or {}),
                "published_at": _iso(p.published_at),
            }
            for p in posts
        ]
        items = [i for i in items if i["text"]]
    return items


async def _influencer_items(db, user_id, username):
    rows = (await db.scalars(select(SourceEvidence).where(SourceEvidence.user_id == user_id))).all()
    items = []
    for row in rows:
        data = row.data or {}
        owner = str(data.get("owner_username") or data.get("username") or "").casefold()
        if owner != username.casefold() or row.lane == "own":
            continue
        text = _evidence_text(data)
        if text:
            items.append(
                {
                    "id": row.id,
                    "format": row.format,
                    "text": text,
                    "published_at": data.get("published_at"),
                }
            )
    reels = (
        await db.scalars(
            select(Reel).where(Reel.user_id == user_id, Reel.owner_type == "influencer")
        )
    ).all()
    for reel in reels:
        data = reel.data or {}
        owner = str(data.get("owner_username") or data.get("username") or "").casefold()
        if owner != username.casefold():
            continue
        text = _evidence_text(data)
        if text:
            items.append(
                {
                    "id": reel.id,
                    "format": data.get("format") or "reel",
                    "text": text,
                    "published_at": data.get("published_at"),
                }
            )
    return items


async def influencer_fingerprint(db, user_id, influencer_id):
    """F084: fingerprint of one assigned influencer from stored evidence.
    Creator-safe: alias only, never the handle."""
    row = await db.scalar(
        select(Influencer).where(Influencer.id == influencer_id, Influencer.user_id == user_id)
    )
    if row is None:
        raise AppError("NOT_FOUND", "Influencer not found", 404)
    items = await _influencer_items(db, user_id, row.username)
    fp = build_fingerprint(items, origin="leader_corpus")
    result = {"alias": leader_alias(row.id), "fingerprint": fp, "evidence_origin": "leader_corpus"}
    existing = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == K_INFLUENCER_FP,
            CompletionRecord.key == row.id,
        )
    )
    if existing is None:
        db.add(
            CompletionRecord(
                user_id=user_id,
                kind=K_INFLUENCER_FP,
                key=row.id,
                status="completed",
                origin="leader_corpus",
                payload=result,
            )
        )
    else:
        existing.payload = result
    await db.commit()
    return await redact_creator_payload(db, user_id, result)


async def qualified_gap_comparison(db, user_id, influencer_id, *, min_sample=5, window_days=90):
    """F084: own-vs-influencer fingerprint gaps, returned only when both
    samples meet min_sample and dated windows overlap within window_days
    (compatible-window rule). Otherwise qualified=False with reasons and
    no gap claims."""
    row = await db.scalar(
        select(Influencer).where(Influencer.id == influencer_id, Influencer.user_id == user_id)
    )
    if row is None:
        raise AppError("NOT_FOUND", "Influencer not found", 404)
    own = build_fingerprint(await _own_items(db, user_id), origin="creator_owned")
    other = build_fingerprint(
        await _influencer_items(db, user_id, row.username), origin="leader_corpus"
    )
    reasons = []
    if own["sample_count"] < min_sample:
        reasons.append(f"own_sample_{own['sample_count']}_below_{min_sample}")
    if other["sample_count"] < min_sample:
        reasons.append(f"influencer_sample_{other['sample_count']}_below_{min_sample}")
    own_last = _parse_dt(own["window"]["last_published_at"])
    other_last = _parse_dt(other["window"]["last_published_at"])
    if own_last and other_last:
        if abs((own_last - other_last).days) > window_days:
            reasons.append("evidence_windows_not_compatible")
    elif own["sample_count"] and other["sample_count"]:
        reasons.append("dated_window_unavailable_for_compatibility_check")
    qualified = not reasons
    gaps = []
    if qualified:
        for section in ("format_mix", "hook_mix", "cta_mix"):
            keys = set(own[section]) | set(other[section])
            for key in sorted(keys):
                own_share = (own[section].get(key) or {}).get("share_percent") or 0.0
                other_share = (other[section].get(key) or {}).get("share_percent") or 0.0
                gaps.append(
                    {
                        "dimension": section,
                        "key": key,
                        "own_share_percent": own_share,
                        "influencer_share_percent": other_share,
                        "gap_percentage_points": round(other_share - own_share, 1),
                    }
                )
        gaps.sort(key=lambda g: -abs(g["gap_percentage_points"]))
    result = {
        "alias": leader_alias(row.id),
        "qualified": qualified,
        "reasons": reasons,
        "min_sample": min_sample,
        "window_days": window_days,
        "own_fingerprint": own,
        "influencer_fingerprint": other,
        "gaps": gaps,
        "basis": "recorded_evidence_distributions_only",
        "calibrated_score": None,
    }
    return await redact_creator_payload(db, user_id, result)


# --------------------------------------------------------------------------
# F085 trend velocity / recency / support / relevance / saturation
# --------------------------------------------------------------------------
# Formulas (all over recorded SourceEvidence lane='trend' rows for a topic):
#   velocity_views_per_hour = sum(max(0, views - previous_views)) /
#                             sum(hours between previous_observed_at and
#                             observed_at)   [rows with both observations]
#   velocity_index  = 100 * min(1, log1p(vph) / log1p(10000))  (uncalibrated)
#   support         = distinct recorded owner accounts; support_index =
#                     100 * min(1, support / 10)
#   recency_index   = 100 * exp(-median_age_hours / 72)
#   relevance       = share of rows whose topic/caption matches a niche term
#                     (None when no niche terms supplied)
#   saturation      = min(1, (posts_last_7d / max(1, support)) / 10) when
#                     support known, else None; high = repetitive supply
#   composite_index = mean(velocity, support, recency, relevance*100,
#                     (1-saturation)*100) over available components, ONLY
#                     when eligible; otherwise None.
# Eligible requires: >=3 distinct support accounts, measured positive
# velocity, median age <= 7 days, authorized rows only, and relevance
# >= 0.2 when niche terms are supplied. Insufficient support => honest
# eligible=False with reasons; indices are still shown as recorded facts.


async def trend_scores(db, user_id, *, topic=None, niche_terms=None, instant=None, persist=True):
    instant = instant or now()
    rows = (
        await db.scalars(
            select(SourceEvidence).where(
                SourceEvidence.user_id == user_id, SourceEvidence.lane == "trend"
            )
        )
    ).all()
    groups = {}
    for row in rows:
        data = row.data or {}
        key = str(data.get("topic") or data.get("hashtag") or "untopiced").casefold()
        if topic and key != topic.casefold():
            continue
        groups.setdefault(key, []).append(row)
    terms = [str(t).casefold() for t in (niche_terms or []) if str(t).strip()]
    results = []
    for key, group in sorted(groups.items()):
        owners = set()
        ages_hours, delta_views, delta_hours = [], 0.0, 0.0
        velocity_rows = authorized = relevant = posts_7d = 0
        owner_posts = Counter()
        for row in group:
            data = row.data or {}
            owner = data.get("owner_id") or data.get("owner_username")
            if owner:
                owners.add(str(owner))
                owner_posts[str(owner)] += 1
            age_h = max(0.0, (instant - aware(row.observed_at)).total_seconds() / 3600)
            ages_hours.append(age_h)
            posts_7d += int(age_h <= 24 * 7)
            authorized += int(bool(data.get("authorized")))
            metrics = data.get("metrics") or {}
            views = metrics.get("views", metrics.get("play_count", metrics.get("view_count")))
            previous = (data.get("previous_metrics") or {}).get(
                "views", (data.get("previous_metrics") or {}).get("play_count")
            )
            if previous is None:
                previous = data.get("previous_views")
            prev_at = _parse_dt(data.get("previous_observed_at"))
            if isinstance(views, (int, float)) and isinstance(previous, (int, float)) and prev_at:
                hours = (aware(row.observed_at) - prev_at).total_seconds() / 3600
                if hours > 0:
                    velocity_rows += 1
                    delta_views += max(0.0, views - previous)
                    delta_hours += hours
            haystack = f"{key} {_evidence_text(data)}".casefold()
            relevant += int(any(t in haystack for t in terms)) if terms else 0
        support = len(owners) if owners else None
        vph = round(delta_views / delta_hours, 3) if delta_hours > 0 else None
        median_age = median(ages_hours) if ages_hours else None
        relevance = round(relevant / len(group), 3) if terms and group else None
        saturation = round(min(1.0, (posts_7d / max(1, support)) / 10), 3) if support else None
        indices = {
            "velocity_index": round(100 * min(1.0, math.log1p(vph) / math.log1p(10000)), 1)
            if vph is not None
            else None,
            "support_index": round(100 * min(1.0, support / 10), 1) if support else None,
            "recency_index": round(100 * math.exp(-median_age / 72), 1)
            if median_age is not None
            else None,
            "relevance_index": round(100 * relevance, 1) if relevance is not None else None,
            "saturation_index": round(100 * saturation, 1) if saturation is not None else None,
        }
        reasons = []
        if not support or support < 3:
            reasons.append("insufficient_independent_support")
        if vph is None or vph <= 0:
            reasons.append("no_measured_positive_velocity")
        if median_age is None or median_age > 24 * 7:
            reasons.append("evidence_too_old")
        if authorized < len(group):
            reasons.append("unauthorized_rows_present")
        if terms and (relevance is None or relevance < 0.2):
            reasons.append("low_niche_relevance")
        eligible = not reasons
        components = [indices["velocity_index"], indices["support_index"], indices["recency_index"]]
        if indices["relevance_index"] is not None:
            components.append(indices["relevance_index"])
        if indices["saturation_index"] is not None:
            components.append(100 - indices["saturation_index"])
        composite = (
            round(
                sum(c for c in components if c is not None)
                / len([c for c in components if c is not None]),
                1,
            )
            if eligible and any(c is not None for c in components)
            else None
        )
        entry = {
            "topic": key,
            "eligible": eligible,
            "reasons": reasons,
            "observations": len(group),
            "support_accounts": support,
            "velocity_views_per_hour": vph,
            "velocity_observations": velocity_rows,
            "median_age_hours": round(median_age, 1) if median_age is not None else None,
            "relevance_share": relevance,
            "saturation": saturation,
            "posts_last_7d": posts_7d,
            "top_account_share": round(max(owner_posts.values()) / len(group), 3)
            if owner_posts
            else None,
            **indices,
            "composite_index": composite,
            "index_basis": "deterministic_uncalibrated_index_v1_see_module_formulas",
            "evidence_origin": "trend",
        }
        results.append(entry)
        if persist:
            existing = await db.scalar(
                select(CompletionRecord).where(
                    CompletionRecord.user_id == user_id,
                    CompletionRecord.kind == K_TREND_SCORE,
                    CompletionRecord.key == key[:200],
                )
            )
            if existing is None:
                db.add(
                    CompletionRecord(
                        user_id=user_id,
                        kind=K_TREND_SCORE,
                        key=key[:200],
                        status="eligible" if eligible else "ineligible",
                        origin="trend",
                        numeric_value=composite,
                        payload=entry,
                    )
                )
            else:
                existing.payload = entry
                existing.status = "eligible" if eligible else "ineligible"
                existing.numeric_value = composite
    if persist:
        await db.commit()
    return {
        "topics": results,
        "computed_at": _iso(instant),
        "eligible_count": sum(1 for r in results if r["eligible"]),
    }


# --------------------------------------------------------------------------
# F044 scheduled niche-fingerprint / tone refresh
# --------------------------------------------------------------------------


async def _fingerprint_state(db, user_id):
    return await db.scalar(
        select(CompletionRecord)
        .where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == K_FINGERPRINT_STATE,
            CompletionRecord.key == "niche_tone",
        )
        .order_by(CompletionRecord.created_at.desc())
        .limit(1)
    )


async def fingerprint_refresh_due(
    db, user_id, *, cadence_days=30, new_post_threshold=10, instant=None
):
    """F044 due-check: monthly cadence OR new-post-count trigger since the
    last recorded refresh. Coordinator cron calls refresh_fingerprint_if_due
    with the existing identity.refresh as refresh_fn."""
    instant = instant or now()
    state = await _fingerprint_state(db, user_id)
    last_at = _parse_dt((state.payload or {}).get("refreshed_at")) if state else None
    posts = (await db.scalars(select(IngestedPost).where(IngestedPost.user_id == user_id))).all()
    new_posts = sum(1 for p in posts if last_at is None or aware(p.created_at) > last_at)
    if last_at is None:
        due, reason = True, "never_refreshed"
    elif instant >= last_at + timedelta(days=cadence_days):
        due, reason = True, "cadence_elapsed"
    elif new_posts >= new_post_threshold:
        due, reason = True, "new_post_threshold_reached"
    else:
        due, reason = False, "within_cadence_and_below_new_post_threshold"
    return {
        "due": due,
        "reason": reason,
        "last_refreshed_at": _iso(last_at),
        "next_cadence_due_at": _iso(last_at + timedelta(days=cadence_days))
        if last_at
        else _iso(instant),
        "new_posts_since_refresh": new_posts,
        "cadence_days": cadence_days,
        "new_post_threshold": new_post_threshold,
        "tone_profile_confirmed": bool(state and (state.payload or {}).get("tone_confirmed")),
    }


async def record_fingerprint_refresh(
    db,
    user_id,
    *,
    fingerprint_hash=None,
    tone_profile=None,
    tone_confirmed=False,
    source="scheduled_refresh",
    instant=None,
):
    instant = instant or now()
    if tone_profile is None:
        own = await _own_items(db, user_id)
        fp = build_fingerprint(own, origin="creator_owned")
        tone_profile = {
            "tone_markers": fp["tone_markers"],
            "tone_method": fp["tone_method"],
            "sample_count": fp["sample_count"],
        }
    payload = {
        "refreshed_at": _iso(instant),
        "fingerprint_hash": fingerprint_hash,
        "tone_profile": tone_profile,
        "tone_confirmed": bool(tone_confirmed),
        "source": source,
    }
    state = await _fingerprint_state(db, user_id)
    if state is None:
        db.add(
            CompletionRecord(
                user_id=user_id,
                kind=K_FINGERPRINT_STATE,
                key="niche_tone",
                status="active",
                origin="creator_owned",
                payload=payload,
            )
        )
    else:
        state.payload = payload
    await db.commit()
    return payload


async def refresh_fingerprint_if_due(
    db, user_id, *, refresh_fn=None, cadence_days=30, new_post_threshold=10, instant=None
):
    due = await fingerprint_refresh_due(
        db,
        user_id,
        cadence_days=cadence_days,
        new_post_threshold=new_post_threshold,
        instant=instant,
    )
    if not due["due"]:
        return {"refreshed": False, **due}
    if refresh_fn is None:
        return {
            "refreshed": False,
            "action_required": "coordinator_must_supply_identity_refresh_fn",
            **due,
        }
    result = refresh_fn(db, user_id)
    if hasattr(result, "__await__"):
        result = await result
    fingerprint_hash = None
    if isinstance(result, dict):
        fingerprint_hash = result.get("fingerprint") or result.get("source_fingerprint")
    recorded = await record_fingerprint_refresh(
        db, user_id, fingerprint_hash=fingerprint_hash, instant=instant
    )
    return {"refreshed": True, **due, "recorded": recorded}


# --------------------------------------------------------------------------
# F036 optional human-review marketplace
# --------------------------------------------------------------------------
# Reviewer registry + request/assign/complete workflow. Ratings aggregate
# ONLY recorded creator ratings of completed reviews. Payment is external:
# states are recorded facts (invoice/paid references supplied by admin),
# payment_processed_in_app reflects Stripe Connect payout state (v4 marketplace);
# external-payment workflow remains labelled False until a payout completes.

PAYMENT_STATES = ("unpaid_external", "invoice_sent_external", "paid_external", "waived")


async def _reviewer_rows(db):
    return (
        await db.scalars(
            select(AdminCompletionRecord).where(AdminCompletionRecord.kind == K_REVIEWER)
        )
    ).all()


async def _completed_reviews(db):
    return (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.kind == K_REVIEW_REQUEST, CompletionRecord.status == "completed"
            )
        )
    ).all()


def _reviewer_rating(reviewer_id, completed):
    ratings = [
        (r.payload or {}).get("creator_rating")
        for r in completed
        if (r.payload or {}).get("reviewer_id") == reviewer_id
    ]
    ratings = [r for r in ratings if isinstance(r, (int, float))]
    return {
        "rating_average": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "rating_count": len(ratings),
        "completed_reviews": sum(
            1 for r in completed if (r.payload or {}).get("reviewer_id") == reviewer_id
        ),
    }


async def register_reviewer(
    db,
    *,
    display_name,
    expertise,
    languages=None,
    rate_minor=None,
    currency="GBP",
    capacity=3,
    payout_ref_external="",
    actor="admin",
):
    if not str(display_name).strip() or not expertise:
        raise AppError("REVIEWER_INVALID", "Reviewer needs a name and expertise", 422)
    reviewer_id = uid()
    payload = {
        "reviewer_id": reviewer_id,
        "display_name": str(display_name)[:200],
        "expertise": [str(e).casefold() for e in expertise][:20],
        "languages": [str(lang).casefold() for lang in (languages or [])][:10],
        "rate_minor": rate_minor,
        "currency": currency,
        "capacity": max(1, int(capacity)),
        "payout_ref_external": str(payout_ref_external)[:200],
        "registered_by": str(actor),
        "registered_at": _iso(now()),
        "payment_processed_in_app": False,
    }
    db.add(
        AdminCompletionRecord(
            kind=K_REVIEWER, key=reviewer_id, status="active", origin="system", payload=payload
        )
    )
    await db.commit()
    return {
        **payload,
        "status": "active",
        **_reviewer_rating(reviewer_id, await _completed_reviews(db)),
    }


async def set_reviewer_status(db, reviewer_id, status):
    if status not in {"active", "suspended"}:
        raise AppError("REVIEWER_STATUS_INVALID", "Status must be active|suspended", 422)
    row = await db.scalar(
        select(AdminCompletionRecord).where(
            AdminCompletionRecord.kind == K_REVIEWER, AdminCompletionRecord.key == reviewer_id
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Reviewer not found", 404)
    row.status = status
    await db.commit()
    return {"reviewer_id": reviewer_id, "status": status}


async def list_reviewers(db, *, niche=None, language=None, include_suspended=False):
    completed = await _completed_reviews(db)
    open_rows = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.kind == K_REVIEW_REQUEST,
                CompletionRecord.status.in_(["assigned", "in_progress"]),
            )
        )
    ).all()
    load = Counter((r.payload or {}).get("reviewer_id") for r in open_rows)
    out = []
    for row in await _reviewer_rows(db):
        payload = row.payload or {}
        if row.status != "active" and not include_suspended:
            continue
        if niche and niche.casefold() not in payload.get("expertise", []):
            continue
        if language and language.casefold() not in payload.get("languages", []):
            continue
        out.append(
            {
                "reviewer_id": payload.get("reviewer_id"),
                "display_name": payload.get("display_name"),
                "expertise": payload.get("expertise", []),
                "languages": payload.get("languages", []),
                "rate_minor": payload.get("rate_minor"),
                "currency": payload.get("currency"),
                "capacity": payload.get("capacity"),
                "open_assignments": load.get(payload.get("reviewer_id"), 0),
                "status": row.status,
                **_reviewer_rating(payload.get("reviewer_id"), completed),
                "payment_processed_in_app": False,
            }
        )
    out.sort(key=lambda r: (-(r["rating_average"] or 0), -r["rating_count"], r["open_assignments"]))
    return {"reviewers": out, "ratings_basis": "recorded_creator_ratings_only"}


def _review_view(row):
    payload = row.payload or {}
    return {
        "request_id": row.id,
        "status": row.status,
        **payload,
        "payment_processed_in_app": bool((row.payload or {}).get("payout_completed")),
    }


async def create_review_request(
    db, user_id, *, topic, content_ref="", niche="", language="", notes=""
):
    if not str(topic).strip():
        raise AppError("REVIEW_TOPIC_REQUIRED", "Describe what needs human review", 422)
    row = CompletionRecord(
        user_id=user_id,
        kind=K_REVIEW_REQUEST,
        key=uid(),
        status="requested",
        origin="creator_owned",
        payload={
            "topic": str(topic)[:500],
            "content_ref": str(content_ref)[:200],
            "niche": str(niche).casefold(),
            "language": str(language).casefold(),
            "notes": str(notes)[:2000],
            "reviewer_id": None,
            "payment_state": "unpaid_external",
            "payment_ref_external": "",
            "feedback": None,
            "creator_rating": None,
            "requested_at": _iso(now()),
        },
    )
    db.add(row)
    await db.commit()
    return _review_view(row)


async def assign_review(db, request_id, *, reviewer_id=None, actor="admin"):
    """Assign explicitly, or auto-match: active reviewer with niche (and
    language when specified) match, under capacity, best recorded rating,
    then lowest open load. No match => honest 409, request stays requested."""
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == request_id, CompletionRecord.kind == K_REVIEW_REQUEST
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Review request not found", 404)
    if row.status not in {"requested", "assigned"}:
        raise AppError("REVIEW_NOT_ASSIGNABLE", f"Request is {row.status}", 409)
    payload = row.payload or {}
    candidates = (await list_reviewers(db))["reviewers"]
    if reviewer_id:
        chosen = next((c for c in candidates if c["reviewer_id"] == reviewer_id), None)
        if chosen is None:
            raise AppError("REVIEWER_UNAVAILABLE", "Reviewer not active/registered", 409)
    else:
        matched = [
            c
            for c in candidates
            if (not payload.get("niche") or payload["niche"] in c["expertise"])
            and (not payload.get("language") or payload["language"] in c["languages"])
            and c["open_assignments"] < (c["capacity"] or 1)
            and c["reviewer_id"] not in (payload.get("declined_reviewer_ids") or [])
        ]
        if not matched:
            raise AppError(
                "NO_REVIEWER_MATCH", "No active reviewer matches niche/language/capacity", 409
            )
        chosen = matched[0]
    if (
        chosen["open_assignments"] >= (chosen["capacity"] or 1)
        and payload.get("reviewer_id") != chosen["reviewer_id"]
    ):
        raise AppError("REVIEWER_AT_CAPACITY", "Reviewer is at capacity", 409)
    row.payload = {
        **payload,
        "reviewer_id": chosen["reviewer_id"],
        "reviewer_display_name": chosen["display_name"],
        "assigned_at": _iso(now()),
        "assigned_by": str(actor),
        "rate_minor": chosen["rate_minor"],
        "currency": chosen["currency"],
    }
    row.status = "assigned"
    await db.commit()
    return _review_view(row)


async def complete_review(db, request_id, *, feedback, score=None, actor="admin"):
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == request_id, CompletionRecord.kind == K_REVIEW_REQUEST
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Review request not found", 404)
    if row.status not in {"assigned", "in_progress"}:
        raise AppError("REVIEW_NOT_COMPLETABLE", f"Request is {row.status}", 409)
    if not str(feedback).strip():
        raise AppError("REVIEW_FEEDBACK_REQUIRED", "Recorded feedback is required", 422)
    row.payload = {
        **(row.payload or {}),
        "feedback": str(feedback)[:8000],
        "reviewer_score": score,
        "completed_at": _iso(now()),
        "completed_by": str(actor),
    }
    row.status = "completed"
    await db.commit()
    return _review_view(row)


async def rate_review(db, user_id, request_id, *, rating):
    if not isinstance(rating, (int, float)) or not 1 <= rating <= 5:
        raise AppError("RATING_INVALID", "Rating must be 1-5", 422)
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == request_id,
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == K_REVIEW_REQUEST,
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Review request not found", 404)
    if row.status != "completed":
        raise AppError("REVIEW_NOT_COMPLETED", "Only completed reviews can be rated", 409)
    row.payload = {**(row.payload or {}), "creator_rating": rating, "rated_at": _iso(now())}
    row.numeric_value = float(rating)
    await db.commit()
    return _review_view(row)


async def set_review_payment_state(
    db, request_id, *, payment_state, payment_ref_external="", actor="admin"
):
    """Record an external payment fact; never processes payment in-app."""
    if payment_state not in PAYMENT_STATES:
        raise AppError("PAYMENT_STATE_INVALID", f"State must be one of {PAYMENT_STATES}", 422)
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == request_id, CompletionRecord.kind == K_REVIEW_REQUEST
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Review request not found", 404)
    row.payload = {
        **(row.payload or {}),
        "payment_state": payment_state,
        "payment_ref_external": str(payment_ref_external)[:200],
        "payment_recorded_by": str(actor),
        "payment_recorded_at": _iso(now()),
    }
    await db.commit()
    return _review_view(row)


async def cancel_review_request(db, user_id, request_id):
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == request_id,
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == K_REVIEW_REQUEST,
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Review request not found", 404)
    if row.status == "completed":
        raise AppError("REVIEW_COMPLETED", "Completed reviews cannot be cancelled", 409)
    row.status = "cancelled"
    await db.commit()
    return _review_view(row)


async def list_review_requests(db, user_id):
    rows = (
        await db.scalars(
            select(CompletionRecord)
            .where(CompletionRecord.user_id == user_id, CompletionRecord.kind == K_REVIEW_REQUEST)
            .order_by(CompletionRecord.created_at.desc())
        )
    ).all()
    return {"requests": [_review_view(r) for r in rows]}


# --------------------------------------------------------------------------
# F046 premium tracked-accounts lane (distinct from leader selection)
# --------------------------------------------------------------------------
# Entitlement: existing entitlements service (effective_entitlement). The
# lane is entitled when the plan/entitlement carries feature
# 'tracked_accounts' (or 'premium_tracked_accounts') or a positive
# tracked-accounts quota. NOTE for coordinator: feature_catalogue.FEATURES
# does not yet list 'tracked_accounts', so admin plans cannot select it
# until that catalogue entry is added; quota keys tracked_accounts_max /
# tracked_accounts_swaps_per_month work through entitlement data today.

TRACKED_FEATURES = {"tracked_accounts", "premium_tracked_accounts"}
DEFAULT_TRACKED_MAX = 5
DEFAULT_SWAPS_PER_MONTH = 3
DEFAULT_REFRESH_CADENCE_HOURS = 24


async def tracked_entitlement(db, user_id):
    from app.services.entitlements import effective_entitlement

    eff = await effective_entitlement(db, user_id)
    features = set(eff.get("features") or [])
    quotas = eff.get("quotas") or {}
    max_tracked = quotas.get("tracked_accounts_max", quotas.get("tracked_accounts"))
    entitled = bool(features & TRACKED_FEATURES) or (
        isinstance(max_tracked, int) and max_tracked > 0
    )
    return {
        "entitled": entitled,
        "plan": eff.get("plan"),
        "source": eff.get("source"),
        "expired": bool(eff.get("expired")),
        "max_tracked": max_tracked
        if isinstance(max_tracked, int) and max_tracked > 0
        else (DEFAULT_TRACKED_MAX if entitled else 0),
        "swaps_per_month": quotas.get("tracked_accounts_swaps_per_month", DEFAULT_SWAPS_PER_MONTH),
        "refresh_cadence_hours": quotas.get(
            "tracked_refresh_cadence_hours", DEFAULT_REFRESH_CADENCE_HOURS
        ),
        "required_feature": "tracked_accounts",
    }


async def _require_tracked(db, user_id):
    ent = await tracked_entitlement(db, user_id)
    if ent["expired"]:
        raise AppError("ENTITLEMENT_EXPIRED", "Subscription/entitlement has expired", 403)
    if not ent["entitled"]:
        raise AppError(
            "FEATURE_NOT_INCLUDED",
            "Premium tracked-accounts lane is not in the current plan",
            403,
            feature="tracked_accounts",
            plan=ent["plan"],
        )
    return ent


async def _tracked_rows(db, user_id, statuses=("active",)):
    return (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.user_id == user_id,
                CompletionRecord.kind == K_TRACKED,
                CompletionRecord.status.in_(list(statuses)),
            )
        )
    ).all()


def _tracked_view(row):
    payload = row.payload or {}
    return {
        "tracked_id": row.id,
        "status": row.status,
        "username": payload.get("username"),  # user-supplied handle (F046)
        "username_origin": "user_supplied",
        "platform": payload.get("platform", "instagram"),
        "lane": "premium_tracked",
        "added_at": payload.get("added_at"),
        "last_refreshed_at": payload.get("last_refreshed_at"),
        "next_refresh_at": payload.get("next_refresh_at"),
        "refresh_cadence_hours": payload.get("refresh_cadence_hours"),
        "last_evidence_origin": payload.get("last_evidence_origin"),
        "last_evidence_summary": payload.get("last_evidence_summary"),
    }


async def _swaps_used_this_month(db, user_id, instant):
    rows = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.user_id == user_id, CompletionRecord.kind == K_TRACKED
            )
        )
    ).all()
    month = instant.strftime("%Y-%m")
    return sum(
        1 for r in rows if str((r.payload or {}).get("swapped_in_at") or "").startswith(month)
    )


async def add_tracked_account(
    db, user_id, *, username, platform="instagram", instant=None, via_swap=False
):
    instant = instant or now()
    ent = await _require_tracked(db, user_id)
    handle = str(username).strip().lstrip("@").lower()
    if not HANDLE_RE.match(handle):
        raise AppError("HANDLE_INVALID", "Invalid account handle", 422)
    active = await _tracked_rows(db, user_id)
    if any((r.payload or {}).get("username") == handle for r in active):
        raise AppError("TRACKED_EXISTS", "Account is already tracked", 409)
    if len(active) >= ent["max_tracked"]:
        raise AppError(
            "TRACKED_LIMIT_REACHED",
            f"Tracked-accounts limit reached ({len(active)}/{ent['max_tracked']}); "
            "swap an account or upgrade",
            403,
            limit=ent["max_tracked"],
            used=len(active),
        )
    cadence = ent["refresh_cadence_hours"]
    row = CompletionRecord(
        user_id=user_id,
        kind=K_TRACKED,
        key=handle,
        status="active",
        origin="creator_owned",
        payload={
            "username": handle,
            "platform": platform,
            "lane": "premium_tracked",
            "added_at": _iso(instant),
            "last_refreshed_at": None,
            "next_refresh_at": _iso(instant),  # due immediately
            "refresh_cadence_hours": cadence,
            "swapped_in_at": _iso(instant) if via_swap else None,
            "last_evidence_origin": None,
            "last_evidence_summary": None,
        },
    )
    db.add(row)
    await db.commit()
    return {**_tracked_view(row), "entitlement": ent}


async def remove_tracked_account(db, user_id, tracked_id):
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == tracked_id,
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == K_TRACKED,
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Tracked account not found", 404)
    row.status = "removed"
    row.payload = {**(row.payload or {}), "removed_at": _iso(now())}
    await db.commit()
    return _tracked_view(row)


async def swap_tracked_account(db, user_id, tracked_id, *, new_username, instant=None):
    """Swap counts against the monthly swap limit; plain add/remove do not."""
    instant = instant or now()
    ent = await _require_tracked(db, user_id)
    used = await _swaps_used_this_month(db, user_id, instant)
    if used >= ent["swaps_per_month"]:
        raise AppError(
            "TRACKED_SWAP_LIMIT_REACHED",
            f"Monthly swap limit reached ({used}/{ent['swaps_per_month']})",
            403,
            limit=ent["swaps_per_month"],
            used=used,
        )
    await remove_tracked_account(db, user_id, tracked_id)
    result = await add_tracked_account(
        db, user_id, username=new_username, instant=instant, via_swap=True
    )
    result["swaps_used_this_month"] = used + 1
    result["swaps_per_month"] = ent["swaps_per_month"]
    return result


async def list_tracked_accounts(db, user_id, *, instant=None):
    instant = instant or now()
    ent = await tracked_entitlement(db, user_id)
    rows = await _tracked_rows(db, user_id)
    return {
        "tracked": [_tracked_view(r) for r in rows],
        "entitlement": ent,
        "swaps_used_this_month": await _swaps_used_this_month(db, user_id, instant),
        "lane": "premium_tracked",
        "distinct_from": "curated_leader_selection",
    }


async def due_tracked_refreshes(db, user_id=None, *, instant=None):
    """Refresh scheduling: active tracked rows whose next_refresh_at passed.
    Coordinator/worker fetches evidence (official/Apify gated elsewhere) and
    calls record_tracked_refresh with the recorded summary."""
    instant = instant or now()
    query = select(CompletionRecord).where(
        CompletionRecord.kind == K_TRACKED, CompletionRecord.status == "active"
    )
    if user_id:
        query = query.where(CompletionRecord.user_id == user_id)
    rows = (await db.scalars(query)).all()
    due = []
    for row in rows:
        next_at = _parse_dt((row.payload or {}).get("next_refresh_at"))
        if next_at is None or next_at <= instant:
            due.append({**_tracked_view(row), "user_id": row.user_id})
    return {"due": due, "due_count": len(due), "checked_at": _iso(instant)}


async def record_tracked_refresh(
    db, user_id, tracked_id, *, evidence_origin, evidence_summary=None, instant=None
):
    instant = instant or now()
    if evidence_origin not in {"official", "apify", "stored_evidence", "manual"}:
        raise AppError(
            "EVIDENCE_ORIGIN_INVALID", "Origin must be official|apify|stored_evidence|manual", 422
        )
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == tracked_id,
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == K_TRACKED,
            CompletionRecord.status == "active",
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Tracked account not found", 404)
    cadence = (row.payload or {}).get("refresh_cadence_hours") or DEFAULT_REFRESH_CADENCE_HOURS
    row.payload = {
        **(row.payload or {}),
        "last_refreshed_at": _iso(instant),
        "next_refresh_at": _iso(instant + timedelta(hours=cadence)),
        "last_evidence_origin": evidence_origin,
        "last_evidence_summary": evidence_summary,
    }
    await db.commit()
    return _tracked_view(row)


# --------------------------------------------------------------------------
# F144 optional user-initiated profile analysis
# --------------------------------------------------------------------------
# Consent-recorded, origin-labelled, rate-limited. Analysis is computed
# only from stored evidence / official PlatformAccount metadata; when a
# live fetch would be needed it is gated (Apify effective or official) and
# reported as queued/blocked — never fabricated.

PROFILE_ANALYSIS_DAILY_LIMIT = 3


async def request_profile_analysis(
    db,
    user_id,
    *,
    username,
    consent,
    consent_text_version="",
    purpose="",
    source_path="stored_evidence",
    instant=None,
    daily_limit=PROFILE_ANALYSIS_DAILY_LIMIT,
):
    instant = instant or now()
    handle = str(username).strip().lstrip("@").lower()
    if not HANDLE_RE.match(handle):
        raise AppError("HANDLE_INVALID", "Invalid profile handle", 422)
    if consent is not True:
        raise AppError("CONSENT_REQUIRED", "Explicit consent is required for profile analysis", 422)
    if source_path not in {"stored_evidence", "official", "apify"}:
        raise AppError("SOURCE_PATH_INVALID", "Source must be stored_evidence|official|apify", 422)
    recent = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.user_id == user_id, CompletionRecord.kind == K_PROFILE_ANALYSIS
            )
        )
    ).all()
    used = sum(
        1
        for r in recent
        if aware(r.created_at) >= instant - timedelta(hours=24) and r.status != "consent_withdrawn"
    )
    if used >= daily_limit:
        raise AppError(
            "RATE_LIMITED",
            f"Profile analysis limit reached ({used}/{daily_limit} per 24h)",
            429,
            limit=daily_limit,
            used=used,
        )
    settings = get_settings()
    analysis, status, origin = None, "completed", source_path
    items = await _influencer_items(db, user_id, handle)
    if items:
        analysis = {
            "fingerprint": build_fingerprint(items, origin="stored_evidence"),
            "basis": "stored_evidence_only",
        }
        origin = "stored_evidence"
    elif source_path == "official":
        account = await db.scalar(
            select(PlatformAccount).where(
                PlatformAccount.user_id == user_id, PlatformAccount.username == handle
            )
        )
        if account is not None:
            analysis = {
                "platform": account.platform,
                "status": account.status,
                "coverage": account.coverage,
                "basis": "official_account_metadata_only",
                "metrics": None,
            }
        else:
            status, analysis = (
                "blocked",
                {"reason": "no_official_account_connection_for_handle", "metrics": None},
            )
    elif source_path == "apify":
        if settings.apify_effective:
            status, analysis = (
                "queued_external_fetch",
                {
                    "reason": "apify_fetch_requires_worker_job",
                    "apify_enabled": True,
                    "metrics": None,
                },
            )
        else:
            status, analysis = (
                "blocked",
                {"reason": "apify_disabled_or_unconfigured", "metrics": None},
            )
    else:
        status, analysis = "blocked", {"reason": "no_stored_evidence_for_handle", "metrics": None}
    payload = {
        "username": handle,
        "username_origin": "user_supplied",
        "consent": {
            "granted": True,
            "consent_text_version": consent_text_version,
            "purpose": str(purpose)[:500],
            "recorded_at": _iso(instant),
        },
        "requested_source_path": source_path,
        "evidence_origin": origin,
        "analysis": analysis,
        "requested_at": _iso(instant),
        "rate_limit": {"limit_per_24h": daily_limit, "used_including_this": used + 1},
    }
    row = CompletionRecord(
        user_id=user_id,
        kind=K_PROFILE_ANALYSIS,
        key=handle,
        status=status,
        origin=origin,
        payload=payload,
    )
    db.add(row)
    await db.commit()
    return {"analysis_id": row.id, "status": status, **payload}


async def list_profile_analyses(db, user_id):
    rows = (
        await db.scalars(
            select(CompletionRecord)
            .where(CompletionRecord.user_id == user_id, CompletionRecord.kind == K_PROFILE_ANALYSIS)
            .order_by(CompletionRecord.created_at.desc())
        )
    ).all()
    return {
        "analyses": [{"analysis_id": r.id, "status": r.status, **(r.payload or {})} for r in rows]
    }


async def withdraw_profile_analysis_consent(db, user_id, analysis_id):
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == analysis_id,
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == K_PROFILE_ANALYSIS,
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Profile analysis not found", 404)
    payload = {
        **(row.payload or {}),
        "analysis": None,
        "consent": {
            **((row.payload or {}).get("consent") or {}),
            "granted": False,
            "withdrawn_at": _iso(now()),
        },
    }
    row.payload = payload
    row.status = "consent_withdrawn"
    await db.commit()
    return {"analysis_id": row.id, "status": row.status, "analysis_purged": True}
