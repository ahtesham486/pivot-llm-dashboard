"""Engine/Daily3/steering completion slice (v3).

Covers F024, F026, F027, F037, F039, F040, F090-F094, F097-F104 and the
code-side completion of F001, F003, F005, F007, F008, F012, F017, F018, F029.

Rules honoured throughout:
- Persistence is ``app.models.completion.CompletionRecord`` (kind/key/status/
  origin/numeric_value/payload) plus reads of existing engine tables.
- Nothing is fabricated: predictions come only from the creator's own
  historical metrics, placeholder/starter evidence is never counted as real
  evidence, and missing evidence returns ``available: False`` with a reason.
- Embeddings are used when stored vectors exist for the tenant; otherwise a
  lexical fallback is used and labelled as such.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from difflib import SequenceMatcher

import structlog
from sqlalchemy import event as _sa_event
from sqlalchemy import select
from sqlalchemy.orm import Session as _SyncSession
from sqlalchemy.orm.attributes import NO_VALUE

from app.core.errors import AppError
from app.models.completion import CompletionRecord
from app.models.engine import (
    DailySet,
    EngineEvent,
    IdeaState,
    IdeaVersion,
    IngestedPost,
    IntelligenceBrief,
    Outcome,
    Publication,
    SourceEvidence,
)
from app.models.entities import ContentIdea, Reel, now, uid

try:  # embeddings are an accelerator, never a failure source
    from app.services.embeddings import _cosine as _emb_cosine
except Exception:  # pragma: no cover
    _emb_cosine = None

LANES = ("own", "leader", "trend")
LANE_ORIGIN = {"own": "creator_owned", "leader": "leader_corpus", "trend": "trend"}
FORMATS = ("reel", "carousel", "static", "story")
POLICY = "engine_completion_v1"

STOPWORDS = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "to",
    "of",
    "for",
    "in",
    "on",
    "with",
    "your",
    "you",
    "how",
    "why",
    "what",
    "this",
    "that",
    "it",
    "is",
    "are",
    "be",
    "my",
    "i",
    "we",
    "ka",
    "ki",
    "ke",
    "hai",
    "hain",
    "mein",
    "par",
    "se",
    "ko",
    "bhi",
    "aur",
    "ek",
    "yeh",
    "woh",
    "karo",
    "karna",
}
SYNONYMS = {
    "grow": "growth",
    "growing": "growth",
    "followers": "follower",
    "reels": "reel",
    "videos": "video",
    "tips": "tip",
    "tricks": "tip",
    "mistakes": "mistake",
    "errors": "mistake",
    "beginners": "beginner",
    "newbies": "beginner",
    "money": "income",
    "earning": "income",
    "earn": "income",
    "clients": "client",
    "customers": "client",
    "sales": "sale",
    "selling": "sale",
    "quick": "fast",
    "quickly": "fast",
    "easy": "simple",
    "easily": "simple",
    "bara": "big",
    "chota": "small",
    "zyada": "more",
    "kam": "less",
    "behtar": "better",
    "acha": "good",
}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _aware(value):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _iso(value):
    value = _aware(value)
    return value.isoformat() if value else None


def _ok(feature, origin="creator_owned", **extra):
    return {
        "feature": feature,
        "available": True,
        "reason": None,
        "origin": origin,
        "policy_version": POLICY,
        **extra,
    }


def _unavailable(feature, reason, origin="creator_owned", **extra):
    return {
        "feature": feature,
        "available": False,
        "reason": reason,
        "origin": origin,
        "policy_version": POLICY,
        **extra,
    }


def _tokens(text):
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    return [SYNONYMS.get(w, w) for w in words if w not in STOPWORDS and len(w) > 1]


def canonical_subject(text):
    """F101: order-independent canonical subject key from free text."""
    return " ".join(sorted(set(_tokens(text))))


def _text_of(data):
    if not isinstance(data, dict):
        return str(data or "")
    parts = []
    for key in (
        "title",
        "angle",
        "hook",
        "caption",
        "topic",
        "subject",
        "description",
        "transcript",
        "category",
        "family_key",
    ):
        if data.get(key):
            parts.append(str(data[key]))
    script = data.get("script")
    if isinstance(script, list):
        parts += [str(b.get("text", "")) for b in script if isinstance(b, dict)]
    elif script:
        parts.append(str(script))
    return " ".join(parts)


def lexical_similarity(a, b):
    ta, tb = set(_tokens(a)), set(_tokens(b))
    if not ta or not tb:
        return 0.0
    jaccard = len(ta & tb) / len(ta | tb)
    ratio = SequenceMatcher(None, " ".join(sorted(ta)), " ".join(sorted(tb))).ratio()
    return round(max(jaccard, ratio * 0.9), 4)


def _cosine(a, b):
    if _emb_cosine is not None:
        return _emb_cosine(a, b)
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


async def _stored_embeddings(db, user_id):
    try:
        from app.models.platform import ContentEmbedding

        rows = (
            await db.scalars(
                select(ContentEmbedding)
                .where(
                    ContentEmbedding.scope == "user",
                    ContentEmbedding.owner_key == user_id,
                    ContentEmbedding.embedding.is_not(None),
                )
                .limit(500)
            )
        ).all()
        return {r.ref_id: r.embedding for r in rows if r.embedding}
    except Exception:
        return {}


async def semantic_similarity(
    db,
    user_id,
    candidate_text,
    prior_items,
    candidate_embedding=None,
    llm=None,
    stored_embeddings=None,
):
    """Embedding similarity when tenant vectors exist, else labelled lexical.

    prior_items: [{id, text, embedding?}]. Returns (method, [{id, similarity}]).

    F039/F101: when no candidate vector is supplied but the tenant has
    stored vectors (written on-write / by backfill_embeddings) and an
    llm client is passed, the candidate is embedded on demand so the
    semantic path is real whenever a provider key is present. With no
    key, no stored vectors, or a provider failure, the lexical fallback
    is used and labelled ``lexical_fallback_no_embedding``.
    """
    stored = (
        stored_embeddings if stored_embeddings is not None else await _stored_embeddings(db, user_id)
    )
    if candidate_embedding is None and llm is not None and stored and candidate_text:
        try:
            from app.services.embeddings import embeddings_available

            if embeddings_available():
                candidate_embedding = await asyncio.wait_for(
                    llm.embed(str(candidate_text)[:4000]), timeout=20
                )
        except Exception:
            candidate_embedding = None  # labelled lexical fallback below
    if candidate_embedding and (stored or any(p.get("embedding") for p in prior_items)):
        scored = []
        for item in prior_items:
            vector = item.get("embedding") or stored.get(item.get("id"))
            if vector:
                scored.append(
                    {
                        "id": item.get("id"),
                        "similarity": round(_cosine(candidate_embedding, vector), 4),
                    }
                )
        if scored:
            return "embedding_cosine_tenant_scoped", sorted(scored, key=lambda r: -r["similarity"])
    scored = [
        {
            "id": item.get("id"),
            "similarity": lexical_similarity(candidate_text, item.get("text", "")),
        }
        for item in prior_items
    ]
    return "lexical_fallback_no_embedding", sorted(scored, key=lambda r: -r["similarity"])


def _percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (pct / 100) * (len(ordered) - 1)
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return float(ordered[int(rank)])
    return float(ordered[low] + (ordered[high] - ordered[low]) * (rank - low))


def _median(values):
    return _percentile(values, 50)


def _fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode()
    ).hexdigest()


# --------------------------------------------------------------------------
# F091 below-service brief immutability guard.
#
# An IntelligenceBrief is frozen at creation. The guard is registered on
# the mapper/session, not in any one service, so every code path that
# loads a brief is bound by it:
# - attribute ``set`` events reject reassigning data/fingerprint/owner/
#   account/expiry on a persistent brief immediately;
# - a load/refresh snapshot fingerprint + ``before_flush`` identity-map
#   scan catches in-place JSON mutation (plain JSON columns are not
#   dirty-tracked, so ``before_update`` alone would miss the old
#   ``brief.data["evidence"][lane] = ...`` refill);
# - deletion stays allowed (privacy erasure deletes briefs; it never
#   updates them).
# Refilling a lane therefore creates a NEW brief version
# (create_brief_version below); the frozen row is never mutated. A true
# database trigger still needs migration 0009 (DDL in the v4 report);
# this guard is the app-level enforcement until then.
# --------------------------------------------------------------------------
_BRIEF_GUARDED_FIELDS = ("data", "fingerprint", "user_id", "account_id", "expires_at")
_BRIEF_SNAPSHOT_ATTR = "_pivot_frozen_brief_fp"


def _brief_immutable_error(brief_id=None):
    return AppError(
        "BRIEF_IMMUTABLE",
        "Intelligence brief is frozen; create a new brief version instead "
        "of mutating or refilling it in place",
        409,
        brief_id=brief_id,
    )


class FrozenBriefDict(dict):
    """Read-only dict for frozen brief data (JSON-serialisable)."""

    def _blocked(self, *_args, **_kwargs):
        raise _brief_immutable_error()

    __setitem__ = _blocked
    __delitem__ = _blocked
    clear = _blocked
    pop = _blocked
    popitem = _blocked
    setdefault = _blocked
    update = _blocked


class FrozenBriefList(list):
    """Read-only list for frozen brief data (JSON-serialisable)."""

    def _blocked(self, *_args, **_kwargs):
        raise _brief_immutable_error()

    __setitem__ = _blocked
    __delitem__ = _blocked
    append = _blocked
    clear = _blocked
    extend = _blocked
    insert = _blocked
    pop = _blocked
    remove = _blocked
    reverse = _blocked
    sort = _blocked
    __iadd__ = _blocked


def _freeze_brief_value(value):
    if isinstance(value, dict):
        return FrozenBriefDict(
            {key: _freeze_brief_value(item) for key, item in value.items()}
        )
    if isinstance(value, list):
        return FrozenBriefList(_freeze_brief_value(item) for item in value)
    return value


def _brief_snapshot(target):
    try:
        target.__dict__[_BRIEF_SNAPSHOT_ATTR] = _fingerprint(target.data)
        if isinstance(target.data, dict) and not isinstance(target.data, FrozenBriefDict):
            # Bypass the attribute-set guard: same value, frozen wrapper.
            target.__dict__["data"] = _freeze_brief_value(target.data)
    except Exception:
        target.__dict__.pop(_BRIEF_SNAPSHOT_ATTR, None)


@_sa_event.listens_for(IntelligenceBrief, "load")
def _brief_on_load(target, _context):
    _brief_snapshot(target)


@_sa_event.listens_for(IntelligenceBrief, "refresh")
def _brief_on_refresh(target, _context, _attrs):
    _brief_snapshot(target)


@_sa_event.listens_for(IntelligenceBrief, "after_insert")
def _brief_after_insert(_mapper, _connection, target):
    _brief_snapshot(target)


def _brief_field_set(target, value, oldvalue, _initiator):
    if oldvalue is NO_VALUE or value == oldvalue:
        return value
    from sqlalchemy import inspect as _sa_inspect

    if _sa_inspect(target).persistent:
        raise AppError(
            "BRIEF_IMMUTABLE",
            "Intelligence brief is frozen; create a new brief version instead "
            "of mutating or refilling it in place",
            409,
            brief_id=getattr(target, "id", None),
        )
    return value


for _field in _BRIEF_GUARDED_FIELDS:
    _sa_event.listen(getattr(IntelligenceBrief, _field), "set", _brief_field_set, retval=True)
del _field


@_sa_event.listens_for(_SyncSession, "before_flush")
def _brief_before_flush(session, _flush_context, _instances):
    from sqlalchemy import inspect as _sa_inspect

    for target in list(session.identity_map.values()):
        if not isinstance(target, IntelligenceBrief):
            continue
        snapshot = target.__dict__.get(_BRIEF_SNAPSHOT_ATTR)
        if snapshot is None or target in session.deleted:
            continue
        state = _sa_inspect(target)
        if "data" in state.expired_attributes or "data" in state.unloaded:
            # Never trigger a lazy load inside flush; the frozen wrapper
            # already prevented in-place mutation of the loaded value.
            continue
        if _fingerprint(target.__dict__.get("data")) != snapshot:
            raise _brief_immutable_error(target.__dict__.get("id"))


async def _upsert(
    db, user_id, kind, key, payload, status="active", origin="creator_owned", numeric_value=None
):
    row = await db.scalar(
        select(CompletionRecord)
        .where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == kind,
            CompletionRecord.key == str(key)[:200],
        )
        .order_by(CompletionRecord.created_at.desc())
    )
    if row is None:
        row = CompletionRecord(user_id=user_id, kind=kind, key=str(key)[:200])
        db.add(row)
    row.status, row.origin = status, origin
    row.numeric_value = numeric_value
    row.payload = deepcopy(payload)
    await db.flush()
    return row


async def _append(
    db, user_id, kind, key, payload, status="active", origin="creator_owned", numeric_value=None
):
    row = CompletionRecord(
        user_id=user_id,
        kind=kind,
        key=str(key)[:200],
        status=status,
        origin=origin,
        numeric_value=numeric_value,
        payload=deepcopy(payload),
    )
    db.add(row)
    await db.flush()
    return row


async def _records(db, user_id, kind, status=None, limit=500):
    query = select(CompletionRecord).where(
        CompletionRecord.user_id == user_id, CompletionRecord.kind == kind
    )
    if status:
        query = query.where(CompletionRecord.status == status)
    rows = (await db.scalars(query.order_by(CompletionRecord.created_at.desc()).limit(limit))).all()
    # Latest record per key wins for registry-style kinds.
    seen, out = set(), []
    for row in rows:
        if row.key in seen:
            continue
        seen.add(row.key)
        out.append(row)
    return out


async def _get_record(db, user_id, kind, key):
    return await db.scalar(
        select(CompletionRecord)
        .where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == kind,
            CompletionRecord.key == str(key)[:200],
        )
        .order_by(CompletionRecord.created_at.desc())
    )


async def _idea_and_state(db, user_id, idea_id):
    idea = await db.scalar(
        select(ContentIdea).where(ContentIdea.id == idea_id, ContentIdea.user_id == user_id)
    )
    if idea is None:
        raise AppError("NOT_FOUND", "Resource not found", 404)
    state = await db.scalar(
        select(IdeaState).where(IdeaState.idea_id == idea_id, IdeaState.user_id == user_id)
    )
    return idea, state


async def _recent_ideas(db, user_id, days=90):
    cutoff = now() - timedelta(days=days)
    ideas = (
        await db.scalars(
            select(ContentIdea)
            .where(ContentIdea.user_id == user_id, ContentIdea.created_at >= cutoff)
            .order_by(ContentIdea.created_at.desc())
            .limit(300)
        )
    ).all()
    states = {
        s.idea_id: s
        for s in (await db.scalars(select(IdeaState).where(IdeaState.user_id == user_id))).all()
    }
    return ideas, states


def _is_placeholder(data):
    if not isinstance(data, dict):
        return True
    qualification = str(data.get("qualification") or "")
    return bool(
        data.get("starter_lane")
        or data.get("starter")
        or "starter_placeholder" in qualification
        or str(data.get("id") or "").startswith("starter:")
        or qualification in {"placeholder", "synthetic"}
    )


def _metric_value(data, metric):
    if not isinstance(data, dict):
        return None
    aliases = {
        "views": ("views", "view_count", "play_count", "plays"),
        "likes": ("likes", "likes_count", "like_count"),
        "comments": ("comments", "comments_count", "comment_count"),
        "shares": ("shares", "shares_count", "share_count"),
        "saves": ("saves", "saves_count", "saved_count"),
        "reach": ("reach",),
    }
    keys = aliases.get(metric, (metric,))
    for container in (data, data.get("metrics") or {}, data.get("data") or {}):
        if isinstance(container, dict):
            for key in keys:
                value = container.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return float(value)
    return None


# --------------------------------------------------------------------------
# F001 directed iteration three-tier contract
# --------------------------------------------------------------------------
async def directed_iteration_contract(db, user_id, idea_id=None):
    """F001: explicit tier contracts (guided / directed / advanced-manual)."""
    fields, locks, version, regenerations = [], [], None, 0
    if idea_id:
        idea, state = await _idea_and_state(db, user_id, idea_id)
        fields = sorted(idea.data.keys())
        if state:
            locks, version = list(state.locks or []), state.current_version
            regenerations = state.regenerations or 0
    tiers = [
        {
            "tier": 1,
            "name": "guided_chips",
            "inputs": ["chips"],
            "model_regeneration": True,
            "counts_toward_shared_limit": True,
            "locked_fields_respected": True,
            "contract": "Single-element chip direction; clarification never charged.",
        },
        {
            "tier": 2,
            "name": "directed_free_text",
            "inputs": ["fields", "instruction", "voice_transcript"],
            "model_regeneration": True,
            "counts_toward_shared_limit": True,
            "locked_fields_respected": True,
            "contract": "Named fields plus instruction; semantic ambiguity "
            "clarification (F005) runs before any model spend.",
        },
        {
            "tier": 3,
            "name": "advanced_manual",
            "inputs": ["manual_edit", "merge", "restore", "undo", "per_element_acceptance"],
            "model_regeneration": False,
            "counts_toward_shared_limit": False,
            "locked_fields_respected": True,
            "contract": "Unlimited manual edits; merge/restore/undo create new "
            "immutable versions, never rewrite history.",
        },
    ]
    result = _ok(
        "F001",
        idea_id=idea_id,
        fields=fields,
        locks=locks,
        current_version=version,
        tiers=tiers,
        shared_model_regenerations={
            "limit": 3,
            "used": regenerations,
            "remaining": max(0, 3 - regenerations),
        },
        manual_edits_unlimited=True,
    )
    await _upsert(db, user_id, "engine_directed_tier_contract", idea_id or "default", result)
    await db.commit()
    return result


# --------------------------------------------------------------------------
# F003 context-aware steering chips (semantic brief context)
# --------------------------------------------------------------------------
CHIP_CONTEXT = {
    "shorter": ("short", "brief", "concise", "quick", "mukhtasar", "chota"),
    "more_specific": ("specific", "exact", "number", "example", "detail"),
    "question": ("question", "ask", "curious", "sawal"),
    "stronger_curiosity": ("curiosity", "hook", "scroll", "stop"),
    "less_clickbait": ("honest", "trust", "clickbait", "overpromise"),
    "more_direct": ("direct", "seedha", "plain", "clear"),
    "more_educational": ("teach", "learn", "educational", "explain", "guide"),
    "more_examples": ("example", "misal", "case", "story"),
    "simpler": ("simple", "asaan", "easy", "beginner"),
    "faster_payoff": ("payoff", "fast", "result", "jaldi"),
    "less_promotional": ("promotional", "salesy", "sell", "pitch"),
    "follow": ("follow", "follower", "growth"),
    "save": ("save", "bookmark", "checklist"),
    "share": ("share", "send", "forward"),
    "comment": ("comment", "reply", "discussion"),
}


async def context_aware_chips(db, user_id, element, idea_id=None, brief_text=""):
    """F003: chips ranked by observed use + semantic brief context + locks."""
    from app.services.engine_policy import CHIPS
    from app.services.steering import direction_counts, steering_history

    if element not in CHIPS:
        raise AppError("UNKNOWN_ELEMENT", "Choose an element from the steering catalogue", 422)
    available, reason = True, None
    idea_text = ""
    if idea_id:
        idea, state = await _idea_and_state(db, user_id, idea_id)
        idea_text = _text_of(idea.data)
        if element not in idea.data:
            available, reason = False, "element_not_in_this_format"
        elif state and element in (state.locks or []):
            available, reason = False, "explicit_unlock_required"
    counts = direction_counts(await steering_history(db, user_id))
    context_tokens = set(_tokens(brief_text)) | set(_tokens(idea_text))
    options = []
    for index, chip in enumerate(CHIPS[element]):
        matched = [w for w in CHIP_CONTEXT.get(chip, ()) if w in context_tokens]
        observed = counts[(element, chip)]
        score = observed * 2 + len(matched) * 3 - index * 0.01
        options.append(
            {
                "chip": chip,
                "observed_uses": observed,
                "context_matches": matched,
                "rank_score": round(score, 3),
                "reason": ("brief_context:" + ",".join(matched))
                if matched
                else ("observed_use" if observed else "catalogue_order"),
            }
        )
    options.sort(key=lambda o: -o["rank_score"])
    return _ok(
        "F003",
        element=element,
        idea_id=idea_id,
        available=available,
        reason=reason,
        chips=[o["chip"] for o in options] if available else [],
        options=options if available else [],
        ranking_basis="observed_use_plus_semantic_brief_context",
        performance_evidence=False,
    )


# --------------------------------------------------------------------------
# F005 semantic ambiguity clarification
# --------------------------------------------------------------------------
CONTRADICTIONS = [
    ({"shorter", "shorten", "chota"}, {"longer", "expand", "lamba", "detailed"}),
    ({"funny", "humorous"}, {"serious", "professional", "formal"}),
    ({"promotional", "salesy", "sell"}, {"less promotional", "not promotional", "non promotional"}),
    ({"simple", "simpler", "asaan"}, {"advanced", "technical", "complex"}),
    ({"question"}, {"statement", "no question"}),
]
VAGUE_TERMS = {
    "better",
    "good",
    "nice",
    "improve",
    "improved",
    "amazing",
    "viral",
    "engaging",
    "behtar",
    "acha",
    "best",
    "perfect",
    "different",
    "change",
    "fix",
    "something",
    "anything",
}
DIRECTION_TERMS = {
    "shorter",
    "longer",
    "simpler",
    "specific",
    "question",
    "educational",
    "examples",
    "promotional",
    "conversational",
    "professional",
    "funny",
    "save",
    "share",
    "follow",
    "comment",
    "direct",
    "curiosity",
    "payoff",
    "chota",
    "lamba",
    "asaan",
    "seedha",
    "misal",
    "mukhtasar",
    "add",
    "remove",
    "replace",
    "keep",
    "hook",
    "caption",
    "cta",
    "script",
}


async def semantic_ambiguity(db, user_id, instruction, fields=None, chips=None):
    """F005: broader semantic ambiguity detection before iteration."""
    text = " ".join(str(instruction or "").lower().split())
    words = re.findall(r"[a-z']+", text)
    word_set = set(words)
    issues = []
    for left, right in CONTRADICTIONS:
        hit_l = [w for w in left if w in text]
        hit_r = [w for w in right if w in text]
        if hit_l and hit_r:
            issues.append(
                {"kind": "contradictory_directions", "detail": f"{hit_l} conflicts with {hit_r}"}
            )
    vague = sorted(word_set & VAGUE_TERMS)
    has_direction = bool(word_set & DIRECTION_TERMS) or bool(re.search(r"\d", text))
    if vague and not has_direction and not chips:
        issues.append(
            {"kind": "underspecified_quality", "detail": f"vague terms {vague} name no direction"}
        )
    if re.search(r"\b(more|less|zyada|kam)\b", text) and not (word_set & DIRECTION_TERMS):
        issues.append(
            {"kind": "comparative_without_dimension", "detail": "more/less without saying of what"}
        )
    if (
        re.search(r"\b(it|this|that|isko|usko)\b", text)
        and not fields
        and not (word_set & {"hook", "caption", "cta", "script", "title"})
    ):
        issues.append(
            {"kind": "missing_target_element", "detail": "pronoun target with no named element"}
        )
    if len(words) <= 3 and not chips and not has_direction:
        issues.append(
            {"kind": "too_short_to_direct", "detail": "instruction carries no concrete direction"}
        )
    if re.search(r"\b(not|no|never|nahi|mat)\b.{0,30}\b(but|lekin)\b", text):
        issues.append(
            {
                "kind": "negation_scope_unclear",
                "detail": "negation followed by contrast; scope unclear",
            }
        )
    score = round(min(1.0, 0.34 * len(issues)), 3)
    required = bool(issues) and not chips
    result = _ok(
        "F005",
        clarification_required=required,
        ambiguity_score=score,
        issues=issues,
        charged=False,
        classifier="semantic_rules_v1",
        question=("Which direction should the change take?" if required else None),
        options=(
            ["Stronger hook", "Shorter script", "Different tone", "Clearer CTA"] if required else []
        ),
    )
    await _append(
        db,
        user_id,
        "engine_ambiguity_check",
        _fingerprint(text)[:32],
        result,
        status="clarification_required" if required else "clear",
        numeric_value=score,
    )
    await db.commit()
    return result


# --------------------------------------------------------------------------
# F007 steering-pattern detection / voice-preference learning
# --------------------------------------------------------------------------
STEERING_LEXICON = {
    "shorter": ("shorter", "shorten", "chota", "mukhtasar", "concise", "brief kar"),
    "longer": ("longer", "expand", "lamba", "detail mein", "more detail"),
    "simpler": ("simpler", "simplify", "asaan", "easy words", "simple karo"),
    "more_specific": ("more specific", "zyada specific", "exact", "numbers do"),
    "more_examples": ("more examples", "examples do", "misal", "misaal", "case study"),
    "more_educational": ("more educational", "teach", "sikhayo", "explain karo"),
    "more_conversational": ("conversational", "dostana", "friendly tone", "casual"),
    "more_direct": ("more direct", "seedha", "to the point", "ghumao mat"),
    "less_promotional": ("less promotional", "kam promotional", "salesy nahi", "sell mat"),
    "stronger_curiosity": ("curiosity", "hook strong", "scroll stop"),
    "question": ("question", "sawal", "poochho"),
    "faster_payoff": ("payoff jaldi", "faster payoff", "result pehle"),
    "save": ("save karwayen", "bookmark", "save worthy"),
    "share": ("share karwayen", "forward"),
    "comment": ("comment karwayen", "replies"),
    "follow": ("follow karwayen", "followers"),
}


def _semantic_directions(text):
    lowered = " " + " ".join(str(text or "").lower().split()) + " "
    found = []
    for direction, phrases in STEERING_LEXICON.items():
        for phrase in phrases:
            idx = lowered.find(phrase)
            if idx < 0:
                continue
            window = lowered[max(0, idx - 24) : idx]
            if re.search(r"\b(not|no|never|nahi|nahin|mat|don't|dont)\b", window):
                continue  # negated direction: abstain
            found.append(direction)
            break
    return sorted(set(found))


async def record_steering_observation(
    db, user_id, instruction="", chips=None, elements=None, input_mode="text"
):
    directions = _semantic_directions(instruction)
    payload = {
        "directions": directions,
        "chips": chips or [],
        "elements": elements or ["whole_idea"],
        "input_mode": input_mode,
        "performance_evidence": False,
    }
    await _append(db, user_id, "engine_steering_observation", uid(), payload)
    await db.commit()
    return _ok("F007", **payload)


async def steering_pattern_detection(db, user_id, window_days=90):
    """F007: semantic free-text + voice steering pattern detection."""
    cutoff = now() - timedelta(days=window_days)
    events = (
        await db.scalars(
            select(EngineEvent).where(
                EngineEvent.user_id == user_id,
                EngineEvent.kind == "steering",
                EngineEvent.created_at >= cutoff,
            )
        )
    ).all()
    observations = await _records(db, user_id, "engine_steering_observation")
    counts: Counter = Counter()
    modes: Counter = Counter()
    total = 0
    for event in events:
        data = event.data or {}
        total += 1
        modes["voice" if data.get("voice_transcript") else "text"] += 1
        directions = set(data.get("chips") or [])
        for values in (data.get("text_directions") or {}).values():
            directions.update(values)
        directions.update(
            _semantic_directions(data.get("instruction") or data.get("voice_transcript") or "")
        )
        for direction in directions:
            counts[direction] += 1
    for row in observations:
        if _aware(row.created_at) and _aware(row.created_at) < cutoff:
            continue
        total += 1
        modes[row.payload.get("input_mode", "text")] += 1
        for direction in set(row.payload.get("directions") or []) | set(
            row.payload.get("chips") or []
        ):
            counts[direction] += 1
    suggestions = []
    for direction, count in counts.most_common():
        share = count / total if total else 0
        if count >= 5 or (count >= 2 and share > 0.20):
            suggestions.append(
                {
                    "direction": direction,
                    "occurrences": count,
                    "iterations": total,
                    "share": round(share, 4),
                    "requires_opt_in": True,
                    "performance_evidence": False,
                }
            )
    if not total:
        return _unavailable(
            "F007", "no_steering_history_in_window", window_days=window_days, suggestions=[]
        )
    return _ok(
        "F007",
        window_days=window_days,
        iterations=total,
        direction_counts=dict(counts),
        input_modes=dict(modes),
        voice_share=round(modes.get("voice", 0) / total, 4),
        suggestions=suggestions,
        automatic_preference_changes=False,
        performance_evidence=False,
    )


# --------------------------------------------------------------------------
# F008 tier feasibility calibration from recorded durations
# --------------------------------------------------------------------------
TIER_MINIMUMS = {"quick": 5, "standard": 30, "pro": 120}


async def record_effort_duration(db, user_id, tier, actual_minutes, format=None):
    if tier not in TIER_MINIMUMS:
        raise AppError("INVALID_TIER", "Tier must be quick/standard/pro", 422)
    if not 1 <= float(actual_minutes) <= 480:
        raise AppError("INVALID_DURATION", "actual_minutes must be 1..480", 422)
    payload = {
        "tier": tier,
        "actual_minutes": float(actual_minutes),
        "format": format,
        "basis": "creator_reported_not_measured",
    }
    await _append(
        db, user_id, "engine_effort_duration", tier, payload, numeric_value=float(actual_minutes)
    )
    await db.commit()
    return _ok("F008", **payload)


async def tier_feasibility(db, user_id, available_minutes, format=None):
    """F008: feasibility calibrated from the creator's recorded durations."""
    events = (
        await db.scalars(
            select(EngineEvent).where(
                EngineEvent.user_id == user_id, EngineEvent.kind == "creator_effort_feedback"
            )
        )
    ).all()
    durations = defaultdict(list)
    for event in events:
        data = event.data or {}
        if data.get("tier") in TIER_MINIMUMS and isinstance(
            data.get("actual_minutes"), (int, float)
        ):
            if format and data.get("format") not in (None, format):
                continue
            durations[data["tier"]].append(float(data["actual_minutes"]))
    raw = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.user_id == user_id,
                CompletionRecord.kind == "engine_effort_duration",
            )
        )
    ).all()
    for row in raw:
        if format and row.payload.get("format") not in (None, format):
            continue
        durations[row.payload["tier"]].append(float(row.payload["actual_minutes"]))
    tiers = {}
    for tier, minimum in TIER_MINIMUMS.items():
        values = durations.get(tier, [])
        if values:
            median, p75 = _median(values), _percentile(values, 75)
            required = max(minimum, p75 if len(values) >= 3 else median)
            tiers[tier] = {
                "sample_size": len(values),
                "median_minutes": round(median, 1),
                "p75_minutes": round(p75, 1),
                "required_minutes": round(required, 1),
                "feasible": available_minutes >= required,
                "calibration": "recorded_durations_p75"
                if len(values) >= 3
                else "recorded_durations_median_low_sample",
            }
        else:
            tiers[tier] = {
                "sample_size": 0,
                "median_minutes": None,
                "p75_minutes": None,
                "required_minutes": minimum,
                "feasible": available_minutes >= minimum,
                "calibration": "unavailable_no_recorded_durations",
            }
    feasible = [t for t in TIER_MINIMUMS if tiers[t]["feasible"]]
    return _ok(
        "F008",
        available_minutes=available_minutes,
        format=format,
        tiers=tiers,
        feasible_tiers=feasible,
        recommended_tier=feasible[-1] if feasible else None,
        effort_slider={"minutes": available_minutes, "tier": feasible[-1] if feasible else "quick"},
        calibration_available=any(v["sample_size"] for v in tiers.values()),
        basis="creator_reported_not_measured",
    )


# --------------------------------------------------------------------------
# F012 pattern-level suppression registry + Why-Not
# --------------------------------------------------------------------------
async def register_pattern_suppression(
    db, user_id, pattern_key, reason, scope="daily3", expires_days=30, evidence_ids=None
):
    if not pattern_key or not reason:
        raise AppError("INVALID_SUPPRESSION", "pattern_key and reason required", 422)
    payload = {
        "pattern_key": pattern_key,
        "reason": reason,
        "scope": scope,
        "evidence_ids": evidence_ids or [],
        "expires_at": _iso(now() + timedelta(days=expires_days)),
    }
    await _upsert(
        db, user_id, "engine_pattern_suppression", pattern_key, payload, status="suppressed"
    )
    await db.commit()
    return _ok("F012", **payload)


async def list_pattern_suppressions(db, user_id, active_only=True):
    rows = await _records(db, user_id, "engine_pattern_suppression")
    out = []
    for row in rows:
        expired = (
            _aware(row.payload.get("expires_at")) and _aware(row.payload["expires_at"]) <= now()
        )
        if active_only and (expired or row.status != "suppressed"):
            continue
        out.append({**row.payload, "status": row.status, "expired": bool(expired)})
    return _ok("F012", suppressions=out, count=len(out))


async def why_not_explanation(db, user_id, candidate):
    """F012: qualified pattern-level Why-Not for a rejected candidate."""
    candidate = candidate or {}
    reasons = []
    pattern_key = candidate.get("pattern_key") or candidate.get("family_key")
    suppressions = (await list_pattern_suppressions(db, user_id))["suppressions"]
    for item in suppressions:
        if pattern_key and item["pattern_key"] == pattern_key:
            reasons.append(
                {
                    "code": "pattern_suppressed",
                    "detail": item["reason"],
                    "evidence_ids": item.get("evidence_ids", []),
                    "expires_at": item.get("expires_at"),
                }
            )
    if _is_placeholder(candidate):
        reasons.append(
            {
                "code": "placeholder_not_evidence",
                "detail": "Starter/placeholder material is not evidence.",
            }
        )
    if candidate.get("lane") in LANES and candidate.get("eligible") is False:
        reasons.append(
            {
                "code": "lane_evidence_ineligible",
                "detail": f"{candidate['lane']} lane evidence not eligible.",
            }
        )
    freshness = await freshness_dedupe(db, user_id, candidate)
    if freshness.get("blocked"):
        reasons.append(
            {
                "code": "freshness_duplicate",
                "detail": "Too similar to a recent/saved idea (90-day window).",
                "conflicts": freshness.get("conflicts", []),
            }
        )
    family = candidate.get("family_key")
    if family:
        status = await family_overuse_status(db, user_id, family)
        if status.get("frequency_blocked"):
            reasons.append({"code": "family_frequency_control", "detail": status.get("reason")})
    return _ok(
        "F012",
        candidate_key=candidate.get("id") or pattern_key,
        recommended=not reasons,
        why_not=reasons,
        origin=LANE_ORIGIN.get(candidate.get("lane"), "creator_owned"),
    )


# --------------------------------------------------------------------------
# F017 layered pattern / framework / execution entities
# --------------------------------------------------------------------------
LAYERS = ("pattern", "framework", "execution")
LAYER_PARENT = {"pattern": None, "framework": "pattern", "execution": "framework"}


async def upsert_layer_entity(
    db,
    user_id,
    layer,
    key,
    name,
    definition="",
    parent_key=None,
    evidence_ids=None,
    attributes=None,
    origin="creator_owned",
):
    """F017: separate Pattern/Framework/Execution entities with lineage."""
    if layer not in LAYERS:
        raise AppError("INVALID_LAYER", f"layer must be one of {LAYERS}", 422)
    expected_parent = LAYER_PARENT[layer]
    if expected_parent:
        if not parent_key:
            raise AppError(
                "PARENT_REQUIRED", f"{layer} requires a {expected_parent} parent_key", 422
            )
        parent = await _get_record(db, user_id, f"engine_layer_{expected_parent}", parent_key)
        if parent is None:
            raise AppError("PARENT_NOT_FOUND", f"No {expected_parent} entity {parent_key}", 404)
    payload = {
        "layer": layer,
        "key": key,
        "name": name,
        "definition": definition,
        "parent_key": parent_key,
        "parent_layer": expected_parent,
        "evidence_ids": evidence_ids or [],
        "attributes": attributes or {},
        "evidence_backed": bool(evidence_ids),
    }
    await _upsert(db, user_id, f"engine_layer_{layer}", key, payload, origin=origin)
    await db.commit()
    return _ok("F017", origin=origin, **payload)


async def list_layer_entities(db, user_id, layer=None):
    layers = [layer] if layer else list(LAYERS)
    entities = []
    for name in layers:
        if name not in LAYERS:
            raise AppError("INVALID_LAYER", f"layer must be one of {LAYERS}", 422)
        for row in await _records(db, user_id, f"engine_layer_{name}"):
            entities.append({**row.payload, "origin": row.origin})
    return _ok("F017", entities=entities, count=len(entities))


async def layer_lineage(db, user_id, layer, key):
    chain, current_layer, current_key = [], layer, key
    while current_layer:
        row = await _get_record(db, user_id, f"engine_layer_{current_layer}", current_key)
        if row is None:
            return _unavailable("F017", f"{current_layer}_entity_not_found", lineage=chain)
        chain.append({**row.payload, "origin": row.origin})
        current_key = row.payload.get("parent_key")
        current_layer = row.payload.get("parent_layer")
    return _ok("F017", lineage=list(reversed(chain)))


# --------------------------------------------------------------------------
# F018 negative-pattern registry with maturity + safeguard policy
# --------------------------------------------------------------------------
async def register_negative_pattern(
    db,
    user_id,
    pattern_key,
    description,
    evidence_ids=None,
    sample_size=0,
    safeguard_acknowledged=False,
    reframe_guidance="",
):
    evidence_ids = sorted(set(evidence_ids or []))
    mature = len(evidence_ids) >= 3 and sample_size >= 10
    qualified = bool(mature and safeguard_acknowledged)
    maturity = "qualified" if qualified else ("mature_unacknowledged" if mature else "candidate")
    payload = {
        "pattern_key": pattern_key,
        "description": description,
        "evidence_ids": evidence_ids,
        "sample_size": sample_size,
        "safeguard_acknowledged": safeguard_acknowledged,
        "reframe_guidance": reframe_guidance,
        "maturity": maturity,
        "qualified": qualified,
        "safeguard_policy": "Negative items may appear in Daily 3 only "
        "when qualified, always with a constructive "
        "reframe, never as shame/blame framing.",
    }
    await _upsert(
        db,
        user_id,
        "engine_negative_pattern",
        pattern_key,
        payload,
        status=maturity,
        numeric_value=float(sample_size),
    )
    await db.commit()
    return _ok("F018", **payload)


async def list_negative_patterns(db, user_id, qualified_only=False):
    rows = await _records(db, user_id, "engine_negative_pattern")
    items = [row.payload for row in rows if not qualified_only or row.payload.get("qualified")]
    return _ok("F018", negative_patterns=items, count=len(items))


async def check_negative_pattern(db, user_id, pattern_key):
    row = await _get_record(db, user_id, "engine_negative_pattern", pattern_key)
    if row is None:
        return _unavailable(
            "F018",
            "negative_pattern_not_registered",
            pattern_key=pattern_key,
            usable_in_daily3=False,
        )
    payload = row.payload
    return _ok(
        "F018",
        **payload,
        usable_in_daily3=bool(payload.get("qualified")),
        reason=None if payload.get("qualified") else "not_qualified_maturity_or_safeguard",
    )


# --------------------------------------------------------------------------
# F024 steering-vs-pattern tradeoff flags
# --------------------------------------------------------------------------
TRADEOFF_AXES = {
    "shorter": ("length", "short"),
    "longer": ("length", "long"),
    "simpler": ("complexity", "simple"),
    "more_educational": ("complexity", "deep"),
    "more_direct": ("tone", "direct"),
    "more_conversational": ("tone", "casual"),
    "less_promotional": ("promotion", "low"),
    "question": ("hook_form", "question"),
    "stronger_curiosity": ("hook_form", "curiosity"),
    "faster_payoff": ("payoff_timing", "early"),
    "more_examples": ("evidence_style", "examples"),
    "more_specific": ("specificity", "high"),
}


async def steering_pattern_tradeoff(
    db, user_id, steering_directions, pattern_key=None, proven_pattern=None, idea_id=None
):
    """F024: structured flags where steering fights a proven pattern."""
    pattern = proven_pattern or {}
    evidence_ids = list(pattern.get("evidence_ids") or [])
    attributes = dict(pattern.get("attributes") or {})
    if pattern_key and not attributes:
        for layer in LAYERS:
            row = await _get_record(db, user_id, f"engine_layer_{layer}", pattern_key)
            if row is not None:
                attributes = dict(row.payload.get("attributes") or {})
                evidence_ids = evidence_ids or list(row.payload.get("evidence_ids") or [])
                break
    if not evidence_ids:
        return _unavailable(
            "F024",
            "no_evidence_backed_pattern_to_trade_off_against",
            pattern_key=pattern_key,
            flags=[],
            note="Steering is applied as-is; no proven pattern is claimed.",
        )
    flags = []
    for direction in steering_directions or []:
        axis = TRADEOFF_AXES.get(direction)
        if not axis:
            flags.append(
                {
                    "direction": direction,
                    "flag": "unknown_axis",
                    "severity": "info",
                    "detail": "No pattern attribute maps to this direction.",
                }
            )
            continue
        name, wanted = axis
        proven = attributes.get(name)
        if proven is None:
            flags.append(
                {
                    "direction": direction,
                    "axis": name,
                    "flag": "no_pattern_data",
                    "severity": "info",
                    "proven_value": None,
                    "steering_value": wanted,
                }
            )
        elif str(proven) == wanted:
            flags.append(
                {
                    "direction": direction,
                    "axis": name,
                    "flag": "aligned",
                    "severity": "none",
                    "proven_value": proven,
                    "steering_value": wanted,
                }
            )
        else:
            flags.append(
                {
                    "direction": direction,
                    "axis": name,
                    "flag": "conflict",
                    "severity": "high",
                    "proven_value": proven,
                    "steering_value": wanted,
                    "detail": f"Proven pattern uses {name}={proven}; steering asks for {wanted}.",
                }
            )
    conflicts = [f for f in flags if f["flag"] == "conflict"]
    result = _ok(
        "F024",
        idea_id=idea_id,
        pattern_key=pattern_key,
        evidence_ids=evidence_ids,
        flags=flags,
        conflict_count=len(conflicts),
        requires_creator_choice=bool(conflicts),
        recommendation=("creator_choice_required" if conflicts else "apply_steering"),
    )
    await _append(
        db,
        user_id,
        "engine_tradeoff_flag",
        pattern_key or idea_id or "adhoc",
        result,
        status="conflict" if conflicts else "aligned",
        numeric_value=float(len(conflicts)),
    )
    await db.commit()
    return result


# --------------------------------------------------------------------------
# F026 predicted performance range from own history only
# --------------------------------------------------------------------------
async def _own_metric_history(db, user_id, metric, format=None, platform="instagram"):
    samples = []  # (value, observed_at, source, format)
    if (platform or "instagram") != "instagram":
        # F049: a non-Instagram range comes only from that platform's own
        # recorded content; Instagram history is never substituted.
        from app.models.platform import PlatformContent

        rows = (
            await db.scalars(
                select(PlatformContent).where(
                    PlatformContent.user_id == user_id,
                    PlatformContent.platform == platform,
                    PlatformContent.lane == "own",
                )
            )
        ).all()
        for row in rows:
            value = _metric_value(row.data, metric)
            if value is None or (format and row.format not in (None, format)):
                continue
            samples.append(
                (value, _aware(row.published_at or row.created_at), "platform_content", row.format)
            )
        return samples
    outcomes = (await db.scalars(select(Outcome).where(Outcome.user_id == user_id))).all()
    publications = {
        p.id: p
        for p in (await db.scalars(select(Publication).where(Publication.user_id == user_id))).all()
    }
    for outcome in outcomes:
        value = _metric_value(outcome.data, metric)
        if value is None:
            continue
        pub = publications.get(outcome.publication_id)
        fmt = (pub.data or {}).get("format") if pub else None
        if format and fmt not in (None, format):
            continue
        samples.append((value, _aware(outcome.observed_at), "outcome", fmt))
    if len(samples) < 5:  # supplement with own ingested posts / reels
        posts = (
            await db.scalars(select(IngestedPost).where(IngestedPost.user_id == user_id))
        ).all()
        for post in posts:
            value = _metric_value(post.data, metric)
            if value is None or (format and post.format != format):
                continue
            samples.append((value, _aware(post.published_at), "ingested_post", post.format))
        reels = (
            await db.scalars(select(Reel).where(Reel.user_id == user_id, Reel.owner_type == "self"))
        ).all()
        for reel in reels:
            value = _metric_value(reel.data, metric)
            if value is None:
                continue
            fmt = (reel.data or {}).get("format")
            if format and fmt not in (None, format):
                continue
            samples.append((value, _aware(reel.created_at), "own_reel", fmt))
    return samples


async def predicted_performance_range(
    db, user_id, metric="views", format=None, lane=None, platform="instagram", persist=True
):
    """F026: percentile range from the creator's OWN historical metrics.

    ``persist=False`` is the Daily3 card path: attaching a range to a
    card must not append a record/commit inside generation.
    """
    platform = (platform or "instagram").lower()
    samples = await _own_metric_history(db, user_id, metric, format, platform)
    values = [s[0] for s in samples]
    if len(values) < 5:
        return _unavailable(
            "F026",
            "insufficient_own_historical_metrics",
            metric=metric,
            format=format,
            lane=lane,
            platform=platform,
            evidence_origin="creator_owned",
            sample_size=len(values),
            minimum_sample=5,
            predicted_range=None,
            note="No range is shown rather than inventing one.",
        )
    p25, p50, p75 = (_percentile(values, p) for p in (25, 50, 75))
    dispersion = (p75 - p25) / p50 if p50 else 1.0
    if len(values) >= 30 and dispersion <= 1.0:
        confidence = "high"
    elif len(values) >= 12 and dispersion <= 2.0:
        confidence = "medium"
    else:
        confidence = "low"
    dates = [s[1] for s in samples if s[1]]
    result = _ok(
        "F026",
        metric=metric,
        format=format,
        lane=lane,
        platform=platform,
        evidence_origin="creator_owned",
        predicted_range={
            "p25": round(p25, 2),
            "median": round(p50, 2),
            "p75": round(p75, 2),
            "p10": round(_percentile(values, 10), 2) if len(values) >= 10 else None,
            "p90": round(_percentile(values, 90), 2) if len(values) >= 10 else None,
        },
        sample_size=len(values),
        sources=sorted({s[2] for s in samples}),
        window={
            "from": _iso(min(dates)) if dates else None,
            "to": _iso(max(dates)) if dates else None,
        },
        method="own_history_percentiles_v1",
        confidence=confidence,
        dispersion_iqr_over_median=round(dispersion, 3),
        calibrated=False,
        note="Historical percentile band of own posts; not a guarantee and "
        "not adjusted by unproven pattern claims.",
    )
    if persist:
        await _append(
            db,
            user_id,
            "engine_prediction_range",
            f"{metric}:{format or 'any'}:{lane or 'any'}:{platform}",
            result,
            numeric_value=float(p50),
        )
        await db.commit()
    return result


async def attach_predicted_ranges(db, user_id, cards, platform="instagram"):
    """F026: attach an own-history predicted range to Daily3 cards.

    One query per distinct card format, ``persist=False`` (no record or
    commit inside generation). Cards that already carry a range (e.g. a
    labelled previous-day package reuse) keep theirs. Insufficient own
    history attaches the honest unavailable envelope, never a number.
    Non-fatal: a lookup failure labels the card unavailable instead of
    failing Daily3.
    """
    platform = (platform or "instagram").lower()
    by_format = {}
    for card in cards or []:
        if not isinstance(card, dict) or card.get("predicted_range") is not None:
            continue
        fmt = card.get("format") if card.get("format") in FORMATS else None
        if fmt not in by_format:
            try:
                by_format[fmt] = await predicted_performance_range(
                    db,
                    user_id,
                    "views",
                    fmt,
                    card.get("lane"),
                    platform=platform,
                    persist=False,
                )
            except Exception:
                by_format[fmt] = _unavailable(
                    "F026",
                    "predicted_range_lookup_failed",
                    metric="views",
                    format=fmt,
                    lane=card.get("lane"),
                    platform=platform,
                    evidence_origin="creator_owned",
                    sample_size=None,
                    minimum_sample=5,
                    predicted_range=None,
                    note="No range is shown rather than inventing one.",
                )
        # Lane differs per card; the range itself is format-scoped own
        # history, so relabel the lane without recomputing.
        card["predicted_range"] = {**by_format[fmt], "lane": card.get("lane")}
    return cards


# --------------------------------------------------------------------------
# F029 idea-family overuse / ignore counters + frequency control
# --------------------------------------------------------------------------
FAMILY_EVENTS = ("shown", "used", "accepted", "ignored", "posted", "saved")


async def record_family_event(db, user_id, family_key, event):
    if event not in FAMILY_EVENTS:
        raise AppError("INVALID_FAMILY_EVENT", f"event must be one of {FAMILY_EVENTS}", 422)
    row = await _get_record(db, user_id, "engine_family_counter", family_key)
    payload = (
        deepcopy(row.payload) if row else {"family_key": family_key, "counts": {}, "events": []}
    )
    payload["counts"][event] = payload["counts"].get(event, 0) + 1
    payload["events"] = (payload.get("events") or [])[-99:] + [{"event": event, "at": _iso(now())}]
    payload["last_event_at"] = _iso(now())
    await _upsert(db, user_id, "engine_family_counter", family_key, payload)
    await db.commit()
    return await family_overuse_status(db, user_id, family_key)


async def family_overuse_status(db, user_id, family_key=None):
    """F029: counters + frequency control (ignore cooldown, use cap)."""
    rows = await _records(db, user_id, "engine_family_counter")
    if family_key:
        rows = [r for r in rows if r.key == family_key]
        if not rows:
            return _ok(
                "F029", family_key=family_key, counts={}, frequency_blocked=False, reason=None
            )
    families = []
    for row in rows:
        counts = row.payload.get("counts") or {}
        recent = [
            e
            for e in row.payload.get("events") or []
            if _aware(e.get("at")) and _aware(e["at"]) >= now() - timedelta(days=30)
        ]
        recent_ignored = sum(1 for e in recent if e["event"] == "ignored")
        recent_used = sum(1 for e in recent if e["event"] in {"used", "posted"})
        blocked, reason = False, None
        if recent_ignored >= 3:
            blocked, reason = True, "ignored_3_plus_times_in_30d_cooldown"
        elif recent_used >= 6:
            blocked, reason = True, "family_used_6_plus_times_in_30d_overuse_cap"
        families.append(
            {
                "family_key": row.key,
                "counts": counts,
                "recent_30d": {"ignored": recent_ignored, "used": recent_used},
                "frequency_blocked": blocked,
                "reason": reason,
            }
        )
    if family_key:
        return _ok("F029", **families[0])
    return _ok("F029", families=families, count=len(families))


# --------------------------------------------------------------------------
# F027 top-10 freshness-gated candidate pool + joint Daily3 selection
# --------------------------------------------------------------------------
async def build_candidate_pool(
    db,
    user_id,
    lanes=None,
    limit_per_lane=10,
    brief_id=None,
    platform="instagram",
    llm=None,
    persist=True,
):
    """F027: up-to-10/lane freshness-gated pool with gate reasons.

    Sources: SourceEvidence rows plus CompletionRecord kind
    ``engine_candidate`` records. Placeholder/starter material, expired or
    ineligible evidence, suppressed patterns, unqualified negative patterns,
    90-day freshness duplicates and within-pool canonical duplicates are
    gated out with explicit reasons. Ranking is source-local and labelled
    uncalibrated; joint selection picks one per distinct lane with a
    diversity penalty.

    F049: evidence is filtered to ``platform`` (default instagram, the
    back-compatible behaviour); another platform's rows never enter the
    pool. ``persist=False`` is the orchestrator path (no record/commit
    inside Daily3 generation). ``llm`` enables the semantic freshness
    gate when tenant vectors exist (F039/F101).
    """
    platform = (platform or "instagram").lower()
    lanes = [lane for lane in (lanes or LANES) if lane in LANES]
    limit_per_lane = max(1, min(10, int(limit_per_lane)))
    evidence_rows = (
        await db.scalars(
            select(SourceEvidence)
            .where(
                SourceEvidence.user_id == user_id,
                SourceEvidence.lane.in_(lanes),
                SourceEvidence.platform == platform,
            )
            .order_by(SourceEvidence.observed_at.desc())
            .limit(300)
        )
    ).all()
    candidate_records = await _records(db, user_id, "engine_candidate")
    suppressions = {
        s["pattern_key"] for s in (await list_pattern_suppressions(db, user_id))["suppressions"]
    }
    ideas, _states = await _recent_ideas(db, user_id, days=90)
    prior_items = [{"id": idea.id, "text": _text_of(idea.data)} for idea in ideas]

    raw = []
    for row in evidence_rows:
        data = dict(row.data or {})
        raw.append(
            {
                "id": row.id,
                "external_id": row.external_id,
                "lane": row.lane,
                "format": row.format,
                "data": data,
                "observed_at": row.observed_at,
                "expires_at": row.expires_at,
                "eligible": row.eligible,
                "source": "source_evidence",
            }
        )
    for row in candidate_records:
        payload = row.payload or {}
        if payload.get("lane") not in lanes:
            continue
        if str(payload.get("platform") or "instagram").lower() != platform:
            continue
        raw.append(
            {
                "id": payload.get("id") or row.id,
                "external_id": payload.get("external_id") or row.key,
                "lane": payload["lane"],
                "format": payload.get("format", "reel"),
                "data": payload,
                "observed_at": _aware(payload.get("observed_at")),
                "expires_at": _aware(payload.get("expires_at")),
                "eligible": payload.get("eligible", True),
                "source": "candidate_record",
            }
        )

    pool, rejected = {lane: [] for lane in lanes}, []
    seen_subjects = set()
    stored_embeddings = await _stored_embeddings(db, user_id)
    # Metric percentiles are computed within lane from real values only.
    lane_metrics = defaultdict(list)
    for item in raw:
        value = _metric_value(item["data"], "views")
        if value is not None and not _is_placeholder(item["data"]):
            lane_metrics[item["lane"]].append(value)

    # The semantic freshness gate may need an embedding for the first twelve
    # observations.  Running those calls one-by-one made a candidate-pool
    # build wait up to 12 * the provider timeout before the actual Daily 3
    # lanes could start.  Keep the same semantic method and timeout, but run
    # a small bounded batch so a provider slowdown cannot serialize the whole
    # engine step.  ``return_exceptions`` is intentional: one failed embed is
    # already handled by semantic_similarity as a labelled lexical fallback.
    semantic_results = {}
    if llm is not None and raw:
        semantic_sem = asyncio.Semaphore(4)

        async def _semantic_batch_item(index, candidate):
            async with semantic_sem:
                # ``LLMClient.embed`` also reads/writes its provider cache.
                # Give each concurrent embedding its own AsyncSession; sharing
                # the lane's session would make SQLAlchemy reject overlapping
                # operations and silently turn the whole batch into lexical
                # fallback.
                from app.db.session import Session
                from app.services.llm import LLMClient

                async with Session() as semantic_db:
                    semantic_llm = LLMClient(
                        semantic_db,
                        user_id,
                        run_id=getattr(llm, "run_id", None),
                        client=getattr(llm, "client", None),
                        redis=getattr(llm, "redis", None),
                    )
                    return index, await semantic_similarity(
                        semantic_db,
                        user_id,
                        _text_of(candidate["data"]),
                        prior_items,
                        llm=semantic_llm if index < 12 else None,
                        stored_embeddings=stored_embeddings,
                    )

        batch_tasks = [
            _semantic_batch_item(index, candidate)
            for index, candidate in enumerate(raw[:12])
        ]
        try:
            batch = await asyncio.wait_for(
                asyncio.gather(*batch_tasks, return_exceptions=True),
                timeout=35,
            )
        except TimeoutError:
            # Semantic freshness is an accelerator, never a reason to hold
            # the Daily 3 job for several provider/DB timeouts.  Cancel the
            # remaining embedding calls and continue with the labelled lexical
            # gate for this run.
            structlog.get_logger().warning(
                "candidate_pool_semantic_timeout",
                user_id=user_id,
                attempted=min(len(batch_tasks), 12),
                timeout_seconds=35,
            )
            batch = []
        for item_result in batch:
            if isinstance(item_result, Exception):
                continue
            index, result = item_result
            semantic_results[index] = result

    for item_index, item in enumerate(raw):
        data = item["data"]
        gates = []
        if _is_placeholder(data):
            gates.append("placeholder_not_evidence")
        if not item["eligible"]:
            gates.append("evidence_not_eligible")
        if item["expires_at"] and _aware(item["expires_at"]) <= now():
            gates.append("evidence_expired")
        pattern_key = data.get("pattern_key") or data.get("family_key")
        if pattern_key and pattern_key in suppressions:
            gates.append("pattern_suppressed")
        if data.get("negative_pattern_key"):
            check = await check_negative_pattern(db, user_id, data["negative_pattern_key"])
            if not check.get("usable_in_daily3"):
                gates.append("negative_pattern_not_qualified")
        text = _text_of(data)
        subject = canonical_subject(data.get("subject") or text)
        if subject and subject in seen_subjects:
            gates.append("canonical_subject_duplicate_in_pool")
        # Semantic gate is bounded: at most 12 candidate embeddings per
        # pool build (Daily3 latency); beyond that the labelled lexical
        # method is used.
        if item_index in semantic_results:
            method, scored = semantic_results[item_index]
        else:
            method, scored = await semantic_similarity(
                db,
                user_id,
                text,
                prior_items,
                llm=None,
                stored_embeddings=stored_embeddings,
            )
        conflicts = [s for s in scored if s["similarity"] >= 0.85]
        if conflicts:
            gates.append("freshness_duplicate_90d")
        family = data.get("family_key")
        if family:
            status = await family_overuse_status(db, user_id, family)
            if status.get("frequency_blocked"):
                gates.append("family_frequency_control")
        entry = {
            "id": item["id"],
            "external_id": item["external_id"],
            "lane": item["lane"],
            "format": item["format"],
            "origin": LANE_ORIGIN[item["lane"]],
            "source": item["source"],
            "subject": data.get("subject") or data.get("title"),
            "canonical_subject": subject,
            "category": data.get("category"),
            "family_key": family,
            "pattern_key": pattern_key,
            "observed_at": _iso(item["observed_at"]),
            "gate_reasons": gates,
            "freshness_method": method,
            "freshness_conflicts": conflicts[:3],
        }
        if gates:
            rejected.append(entry)
            continue
        if subject:
            seen_subjects.add(subject)
        # Source-local ranking components (uncalibrated, fully exposed).
        age_days = (
            (now() - _aware(item["observed_at"])).total_seconds() / 86400
            if item["observed_at"]
            else 30.0
        )
        recency = max(0.0, 1.0 - min(age_days, 30.0) / 30.0)
        views = _metric_value(data, "views")
        metric_component, metric_basis = 0.0, "no_metric_recorded"
        peers = lane_metrics[item["lane"]]
        if views is not None and peers:
            metric_component = sum(1 for v in peers if v <= views) / len(peers)
            metric_basis = "within_lane_views_percentile"
        score = round(
            100
            * (
                0.45 * recency + 0.45 * metric_component + 0.10 * (1.0 if item["eligible"] else 0.0)
            ),
            3,
        )
        entry.update(
            {
                "rank_score": score,
                "score_components": {
                    "recency": round(recency, 4),
                    "metric_percentile": round(metric_component, 4),
                    "metric_basis": metric_basis,
                    "eligible": bool(item["eligible"]),
                },
                "ranking_calibration": "uncalibrated_ranking_v1",
            }
        )
        pool[item["lane"]].append(entry)

    for lane in lanes:
        pool[lane].sort(key=lambda e: (-e["rank_score"], str(e["id"])))
        overflow = pool[lane][limit_per_lane:]
        pool[lane] = pool[lane][:limit_per_lane]
        for rank, entry in enumerate(pool[lane], start=1):
            entry["lane_rank"] = rank
        for entry in overflow:
            entry["gate_reasons"] = ["below_top_%d_cut" % limit_per_lane]
            rejected.append(entry)

    # Joint selection: one per distinct lane, diversity-penalised.
    selected = []
    for lane in lanes:
        best, best_adjusted = None, None
        for entry in pool[lane]:
            penalty = 0.0
            for chosen in selected:
                if entry.get("category") and entry["category"] == chosen.get("category"):
                    penalty += 8.0
                if entry.get("format") == chosen.get("format"):
                    penalty += 3.0
                penalty += 20.0 * lexical_similarity(
                    entry.get("canonical_subject") or "", chosen.get("canonical_subject") or ""
                )
            adjusted = entry["rank_score"] - penalty
            if best_adjusted is None or adjusted > best_adjusted:
                best, best_adjusted = entry, adjusted
        if best is not None:
            selected.append(
                {
                    **best,
                    "joint_adjusted_score": round(best_adjusted, 3),
                    "diversity_penalty": round(best["rank_score"] - best_adjusted, 3),
                }
            )
    blocked_lanes = [lane for lane in lanes if not pool[lane]]
    result = _ok(
        "F027",
        brief_id=brief_id,
        platform=platform,
        limit_per_lane=limit_per_lane,
        pool=pool,
        pool_sizes={lane: len(pool[lane]) for lane in lanes},
        rejected=rejected,
        joint_selection=selected,
        blocked_lanes=blocked_lanes,
        daily3_complete=len(selected) == len(lanes) and len(lanes) == 3,
        no_lane_substitution=True,
    )
    if persist:
        await _append(
            db,
            user_id,
            "engine_candidate_pool",
            brief_id or _iso(now())[:10],
            {
                "platform": platform,
                "pool_sizes": result["pool_sizes"],
                "selected_ids": [s["id"] for s in selected],
                "blocked_lanes": blocked_lanes,
                "rejected": [
                    {"id": r["id"], "gate_reasons": r["gate_reasons"]} for r in rejected
                ],
            },
        )
        await db.commit()
    return result


async def register_candidate(db, user_id, candidate):
    """Register an explicit candidate record for the F027 pool."""
    candidate = dict(candidate or {})
    if candidate.get("lane") not in LANES:
        raise AppError("INVALID_LANE", f"lane must be one of {LANES}", 422)
    key = str(candidate.get("id") or candidate.get("external_id") or uid())
    candidate.setdefault("id", key)
    await _upsert(
        db, user_id, "engine_candidate", key, candidate, origin=LANE_ORIGIN[candidate["lane"]]
    )
    await db.commit()
    return _ok("F027", origin=LANE_ORIGIN[candidate["lane"]], candidate=candidate)


# --------------------------------------------------------------------------
# F037 numeric-grounded Why / no-vague-AI ban
# --------------------------------------------------------------------------
VAGUE_CLAIMS = [
    "engaging",
    "viral",
    "algorithm loves",
    "algorithm will push",
    "high quality",
    "resonates",
    "boost engagement",
    "boosts engagement",
    "great content",
    "compelling",
    "captivating",
    "game changer",
    "game-changer",
    "stands out",
    "eye-catching",
    "scroll-stopping",
    "powerful hook",
    "strong hook",
    "audience will love",
    "proven to work",
    "guaranteed",
    "will perform well",
    "performs well",
]


def audit_rationale(rationale, citations=None, evidence=None):
    """F037 pure deterministic audit (no DB): numbers cited, vague banned."""
    citations = citations or []
    evidence = evidence or []
    registry = {str(item.get("id")): item for item in evidence if item.get("id")}
    violations = []
    cited_values = set()
    for citation in citations:
        if not isinstance(citation, dict):
            continue
        source_id = str(citation.get("source_id") or "")
        if registry and source_id not in registry:
            violations.append({"code": "unknown_evidence_source", "detail": source_id})
        metric, value = citation.get("metric"), citation.get("value")
        if metric and value is not None:
            try:
                cited_values.add(float(value))
            except (TypeError, ValueError):
                violations.append({"code": "metric_value_not_numeric", "detail": str(value)})
                continue
            actual = (
                _metric_value(registry.get(source_id, {}), metric)
                if source_id in registry
                else None
            )
            if actual is not None and float(actual) != float(value):
                violations.append(
                    {
                        "code": "metric_mismatch",
                        "metric": metric,
                        "claimed": value,
                        "actual": actual,
                    }
                )
    text = str(rationale or "")
    # Cited source ids are identifiers, not numeric claims: scrub them
    # before scanning (a UUID's digit runs are not performance numbers).
    scrubbed = text
    for citation in citations:
        if isinstance(citation, dict) and citation.get("source_id"):
            scrubbed = scrubbed.replace(str(citation["source_id"]), " source ")
    for number in re.findall(r"(?<!\w)\d+(?:\.\d+)?", scrubbed.replace(",", "")):
        if float(number) not in cited_values:
            violations.append({"code": "unverified_numeric_claim", "detail": number})
    lowered = scrubbed.lower()
    for phrase in VAGUE_CLAIMS:
        if phrase in lowered:
            # A vague phrase is allowed only when the same sentence carries a
            # cited number grounding it.
            sentence = next((s for s in re.split(r"[.!?]", lowered) if phrase in s), "")
            grounded = any(str(int(v)) in sentence or str(v) in sentence for v in cited_values)
            if not grounded:
                violations.append({"code": "vague_claim_banned", "detail": phrase})
    sentences = [s.strip() for s in re.split(r"[.!?]", text) if s.strip()]
    factual = [
        s
        for s in sentences
        if re.search(
            r"\b(because|since|shows|data|posts|views|likes|saves|shares|"
            r"comments|followers|rate|percent|%)\b",
            s.lower(),
        )
    ]
    grounded_ratio = 1.0 if not factual else round(min(1.0, len(citations) / len(factual)), 3)
    if factual and not citations:
        violations.append(
            {
                "code": "factual_claims_without_citations",
                "detail": f"{len(factual)} factual sentence(s), 0 citations",
            }
        )
    if not text.strip():
        violations.append({"code": "empty_rationale", "detail": "rationale is empty"})
    return {
        "grounded": not violations,
        "violations": violations,
        "citation_count": len(citations),
        "factual_sentences": len(factual),
        "grounded_ratio": grounded_ratio,
    }


def _grounded_repair_rationale(lane, citations, evidence):
    """Deterministic repair built only from validated citations.

    Never invents a number: a metric is quoted only when the citation
    value matches the evidence registry (or no registry was supplied and
    the citation itself is the validated reference from generation).
    """
    registry = {str(item.get("id")): item for item in (evidence or []) if item.get("id")}
    parts = []
    for citation in citations or []:
        if not isinstance(citation, dict):
            continue
        source_id = str(citation.get("source_id") or "")
        if not source_id or (registry and source_id not in registry):
            continue
        metric, value = citation.get("metric"), citation.get("value")
        if metric and value is not None:
            actual = (
                _metric_value(registry.get(source_id, {}), metric)
                if source_id in registry
                else value
            )
            if actual is not None and float(actual) == float(value):
                shown = int(value) if float(value).is_integer() else value
                parts.append(f"source {source_id} recorded {metric}={shown}")
                continue
        parts.append(f"source {source_id}")
    lane_label = lane or "selected"
    if parts:
        return (
            f"Selected from {lane_label} evidence: " + "; ".join(parts[:3]) + ". "
            "No measured performance claim beyond the cited source."
        )
    return (
        f"Selected from {lane_label} evidence. "
        "No measured performance claim is made for this card."
    )


def gate_rationale(rationale, citations=None, evidence=None, lane=None):
    """F037 generation gate: vague/ungrounded rationale never ships silently.

    Returns (rationale_to_ship, why_grounding_label). A grounded
    rationale ships unchanged (status=grounded). An ungrounded one is
    deterministically repaired from its validated citations and
    re-audited (status=repaired, original violations recorded); if the
    repair somehow still fails, the minimal no-claim rationale ships
    (status=repaired_minimal). The original vague text is never kept.
    """
    audit = audit_rationale(rationale, citations, evidence)
    if audit["grounded"]:
        return rationale, {
            "feature": "F037",
            "status": "grounded",
            "grounded": True,
            "violations": [],
            "citation_count": audit["citation_count"],
            "grounded_ratio": audit["grounded_ratio"],
            "method": "why_grounding_audit_v1",
        }
    repaired = _grounded_repair_rationale(lane, citations, evidence)
    reaudit = audit_rationale(repaired, citations, evidence)
    status = "repaired"
    if not reaudit["grounded"]:
        repaired = (
            f"Selected from {lane or 'selected'} evidence. "
            "No measured performance claim is made for this card."
        )
        reaudit = audit_rationale(repaired, citations, evidence)
        status = "repaired_minimal"
    return repaired, {
        "feature": "F037",
        "status": status,
        "grounded": reaudit["grounded"],
        "violations": audit["violations"],
        "citation_count": audit["citation_count"],
        "grounded_ratio": reaudit["grounded_ratio"],
        "method": "why_grounding_audit_v1_deterministic_repair",
        "note": "Original rationale failed the Why-grounding audit and was "
        "replaced with a citation-only rationale; vague/uncited claims "
        "were not shipped.",
    }


async def why_grounding_audit(
    db, user_id, rationale, citations=None, evidence=None, persist=True
):
    """F037: every number cited, vague claims banned, claims grounded."""
    audit = audit_rationale(rationale, citations, evidence)
    result = _ok(
        "F037",
        grounded=audit["grounded"],
        violations=audit["violations"],
        citation_count=audit["citation_count"],
        factual_sentences=audit["factual_sentences"],
        grounded_ratio=audit["grounded_ratio"],
        rewrite_guidance=(
            "Replace vague claims with the cited metric and its source, or delete the claim."
            if audit["violations"]
            else None
        ),
    )
    if persist:
        await _append(
            db,
            user_id,
            "engine_why_grounding",
            _fingerprint(str(rationale or ""))[:32],
            result,
            status="grounded" if audit["grounded"] else "rejected",
            numeric_value=audit["grounded_ratio"],
        )
        await db.commit()
    return result


# --------------------------------------------------------------------------
# F039 seven-layer anti-repetition wired to embeddings
# --------------------------------------------------------------------------
async def seven_layer_anti_repetition(db, user_id, candidate, candidate_embedding=None, llm=None):
    """F039: exact/canonical/lexical/semantic/category/format/trend layers."""
    candidate = candidate or {}
    text = _text_of(candidate)
    ideas, states = await _recent_ideas(db, user_id, days=90)
    prior = [
        {
            "id": idea.id,
            "text": _text_of(idea.data),
            "data": idea.data,
            "state": states.get(idea.id),
        }
        for idea in ideas
    ]
    layers = []

    exact = [p["id"] for p in prior if _fingerprint(p["data"]) == _fingerprint(candidate)]
    layers.append(
        {
            "layer": 1,
            "name": "exact_hash",
            "status": "block" if exact else "pass",
            "conflicts": exact,
        }
    )

    subject = canonical_subject(candidate.get("subject") or text)
    canonical = [
        p["id"]
        for p in prior
        if subject and canonical_subject(p["data"].get("subject") or p["text"]) == subject
    ]
    layers.append(
        {
            "layer": 2,
            "name": "canonical_subject",
            "status": "block" if canonical else "pass",
            "conflicts": canonical,
            "canonical_subject": subject,
        }
    )

    lexical = [{"id": p["id"], "similarity": lexical_similarity(text, p["text"])} for p in prior]
    lexical = [row for row in lexical if row["similarity"] >= 0.85]
    layers.append(
        {
            "layer": 3,
            "name": "lexical",
            "status": "block" if lexical else "pass",
            "conflicts": lexical,
        }
    )

    method, scored = await semantic_similarity(
        db, user_id, text, prior, candidate_embedding=candidate_embedding, llm=llm
    )
    semantic = [row for row in scored if row["similarity"] >= 0.85]
    layers.append(
        {
            "layer": 4,
            "name": "semantic_embedding",
            "method": method,
            "status": "block" if semantic else "pass",
            "conflicts": semantic[:5],
            "note": None
            if method.startswith("embedding")
            else "No tenant embedding vector supplied/stored; lexical fallback used and labelled.",
        }
    )

    category = candidate.get("category")
    recent_categories = Counter(
        p["data"].get("category") for p in prior[:14] if p["data"].get("category")
    )
    category_count = recent_categories.get(category, 0) if category else 0
    layers.append(
        {
            "layer": 5,
            "name": "category_diversity",
            "status": "warn" if category_count >= 4 else "pass",
            "category": category,
            "recent_14_count": category_count,
        }
    )

    fmt = candidate.get("format")
    streak = 0
    for p in prior:
        state_format = p["state"].format if p["state"] else p["data"].get("format")
        if fmt and state_format == fmt:
            streak += 1
        else:
            break
    layers.append(
        {
            "layer": 6,
            "name": "format_streak",
            "status": "warn" if streak >= 3 else "pass",
            "format": fmt,
            "current_streak": streak,
        }
    )

    daily_sets = (
        await db.scalars(
            select(DailySet).where(
                DailySet.user_id == user_id, DailySet.created_at >= now() - timedelta(days=30)
            )
        )
    ).all()
    trend_cards = total_cards = 0
    for daily in daily_sets:
        for card in (daily.data or {}).get("cards") or []:
            total_cards += 1
            if isinstance(card, dict) and (card.get("lane") == "trend" or card.get("is_trend")):
                trend_cards += 1
    trend_share = trend_cards / total_cards if total_cards else 0.0
    is_trend = candidate.get("lane") == "trend" or candidate.get("is_trend")
    layers.append(
        {
            "layer": 7,
            "name": "trend_slot_share",
            "status": "warn" if is_trend and trend_share > 0.20 else "pass",
            "trend_share_30d": round(trend_share, 4),
            "trend_cards": trend_cards,
            "total_cards": total_cards,
            "limit": 0.20,
        }
    )

    blocked = any(layer["status"] == "block" for layer in layers)
    warned = any(layer["status"] == "warn" for layer in layers)
    return _ok(
        "F039",
        eligible=not blocked,
        blocked=blocked,
        warned=warned,
        layers=layers,
        prior_considered=len(prior),
        window_days=90,
    )


# --------------------------------------------------------------------------
# F040 execution match score versus brief
# --------------------------------------------------------------------------
MATCH_ELEMENTS = (
    "hook",
    "script",
    "caption",
    "cta",
    "title",
    "subject",
    "format",
    "objective",
    "category",
)


async def execution_match_score(
    db, user_id, brief, execution, idea_id=None, published=False, visual_evidence_id=None
):
    """F040: numeric per-element match of execution against the brief."""
    brief, execution = brief or {}, execution or {}
    elements, weighted, weights = {}, 0.0, 0.0
    for element in MATCH_ELEMENTS:
        expected = brief.get(element)
        if expected in (None, "", []):
            continue
        actual = execution.get(element)
        weight = 2.0 if element in {"hook", "subject", "format"} else 1.0
        if actual in (None, "", []):
            score, status = 0.0, "missing"
        elif isinstance(expected, str) and isinstance(actual, str):
            score = (
                1.0
                if expected.strip().lower() == actual.strip().lower()
                else lexical_similarity(expected, actual)
            )
            status = "exact" if score == 1.0 else "partial"
        else:
            score = (
                1.0
                if expected == actual
                else lexical_similarity(
                    _text_of({"title": str(expected)}), _text_of({"title": str(actual)})
                )
            )
            status = "exact" if score == 1.0 else "partial"
        elements[element] = {"score": round(score, 4), "status": status, "weight": weight}
        weighted += score * weight
        weights += weight
    if not weights:
        return _unavailable(
            "F040", "brief_has_no_comparable_elements", idea_id=idea_id, execution_match_score=None
        )
    overall = round(100 * weighted / weights, 2)
    result = _ok(
        "F040",
        idea_id=idea_id,
        execution_match_score=overall,
        elements=elements,
        published=published,
        visual_execution_verified=bool(visual_evidence_id),
        visual_evidence_id=visual_evidence_id,
        method="per_element_token_overlap_v1",
        note=None
        if visual_evidence_id
        else "Text/format match only; visual execution is not verified without visual evidence.",
    )
    await _append(
        db,
        user_id,
        "engine_execution_match",
        idea_id or _fingerprint(brief)[:32],
        result,
        numeric_value=overall,
    )
    await db.commit()
    return result


# --------------------------------------------------------------------------
# F090 truthful lanes (placeholder is never evidence)
# --------------------------------------------------------------------------
async def truthful_lanes(db, user_id, platform="instagram"):
    """F090: per-lane truth report; placeholders excluded, no substitution."""
    platform = (platform or "instagram").lower()
    rows = (
        await db.scalars(
            select(SourceEvidence).where(
                SourceEvidence.user_id == user_id, SourceEvidence.platform == platform
            )
        )
    ).all()
    lanes = {}
    for lane in LANES:
        lane_rows = [r for r in rows if r.lane == lane]
        real = [
            r
            for r in lane_rows
            if r.eligible
            and not _is_placeholder(r.data)
            and not (r.expires_at and _aware(r.expires_at) <= now())
        ]
        placeholders = [r for r in lane_rows if _is_placeholder(r.data)]
        expired = [r for r in lane_rows if r.expires_at and _aware(r.expires_at) <= now()]
        lanes[lane] = {
            "origin": LANE_ORIGIN[lane],
            "real_evidence_count": len(real),
            "placeholder_count_excluded": len(placeholders),
            "expired_count": len(expired),
            "truthful": bool(real),
            "status": "evidence_backed" if real else "blocked_no_real_evidence",
            "substituted_from_other_lane": False,
        }
    return _ok(
        "F090",
        platform=platform,
        lanes=lanes,
        all_lanes_truthful=all(v["truthful"] for v in lanes.values()),
        placeholder_as_evidence=False,
        placeholder_seeding_in_generation=False,
    )


# --------------------------------------------------------------------------
# F091 immutable brief lifecycle
# --------------------------------------------------------------------------
async def _brief(db, user_id, brief_id):
    brief = await db.scalar(
        select(IntelligenceBrief).where(
            IntelligenceBrief.id == brief_id, IntelligenceBrief.user_id == user_id
        )
    )
    if brief is None:
        raise AppError("NOT_FOUND", "Resource not found", 404)
    return brief


async def freeze_brief(db, user_id, brief_id):
    """F091: freeze a brief snapshot; later mutation is detectable/blocked."""
    brief = await _brief(db, user_id, brief_id)
    existing = await _get_record(db, user_id, "engine_brief_lifecycle", brief_id)
    fingerprint = _fingerprint(brief.data)
    if existing and existing.payload.get("fingerprint") != fingerprint:
        return _unavailable(
            "F091",
            "brief_mutated_after_freeze_refreeze_blocked",
            brief_id=brief_id,
            frozen_fingerprint=existing.payload.get("fingerprint"),
            current_fingerprint=fingerprint,
            note="Create a new brief instead of refilling this one in place.",
        )
    if existing:
        return _ok("F091", **existing.payload, already_frozen=True)
    payload = {
        "brief_id": brief_id,
        "fingerprint": fingerprint,
        "declared_fingerprint": brief.fingerprint,
        "state": "frozen",
        "frozen_at": _iso(now()),
        "expires_at": _iso(brief.expires_at),
        "retention_until": _iso(_aware(brief.expires_at) + timedelta(days=90)),
        "immutable": True,
    }
    await _upsert(db, user_id, "engine_brief_lifecycle", brief_id, payload, status="frozen")
    await db.commit()
    return _ok("F091", **payload)


async def brief_lifecycle_status(db, user_id, brief_id):
    brief = await _brief(db, user_id, brief_id)
    record = await _get_record(db, user_id, "engine_brief_lifecycle", brief_id)
    if record is None:
        return _unavailable(
            "F091",
            "brief_not_frozen_via_lifecycle",
            brief_id=brief_id,
            expires_at=_iso(brief.expires_at),
            expired=_aware(brief.expires_at) <= now(),
        )
    payload = dict(record.payload)
    payload.pop("state", None)
    mutated = payload.get("fingerprint") != _fingerprint(brief.data)
    expired = _aware(brief.expires_at) <= now()
    state = record.payload.get("state")
    if state == "frozen" and expired:
        state = "expired"
    return _ok(
        "F091",
        **payload,
        state=state,
        expired=expired,
        mutated_after_freeze=mutated,
        usable_for_new_daily3=bool(state == "frozen" and not mutated),
    )


async def transition_brief(db, user_id, brief_id, action, superseded_by=None):
    if action not in {"expire", "archive", "supersede"}:
        raise AppError("INVALID_TRANSITION", "action: expire/archive/supersede", 422)
    status = await brief_lifecycle_status(db, user_id, brief_id)
    if not status.get("available"):
        return status
    payload = {
        k: status[k]
        for k in (
            "brief_id",
            "fingerprint",
            "declared_fingerprint",
            "frozen_at",
            "expires_at",
            "retention_until",
            "immutable",
        )
        if k in status
    }
    payload.update(
        {
            "state": {"expire": "expired", "archive": "archived", "supersede": "superseded"}[
                action
            ],
            "transitioned_at": _iso(now()),
            "superseded_by": superseded_by,
        }
    )
    await _upsert(db, user_id, "engine_brief_lifecycle", brief_id, payload, status=payload["state"])
    await db.commit()
    return _ok("F091", **payload)


async def create_brief_version(
    db, user_id, brief_id, evidence_updates=None, commit=True, data_updates=None
):
    """F091: refill as a NEW brief version; the frozen brief is untouched.

    Copies the frozen brief's data, applies only the supplied lane
    evidence updates, stamps brief_version+1 / supersedes, recomputes
    the fingerprint, and persists a new IntelligenceBrief row. The
    below-service guard makes the in-place alternative impossible.
    Returns the new brief row.
    """
    brief = await _brief(db, user_id, brief_id)
    # Plain (unfrozen) deep copy via JSON round-trip; brief.data is a
    # FrozenBriefDict on loaded rows.
    data = json.loads(json.dumps(brief.data or {}, default=str))
    evidence = dict(data.get("evidence") or {})
    for lane, items in (evidence_updates or {}).items():
        if lane in LANES:
            evidence[lane] = json.loads(json.dumps(items, default=str))
    data["evidence"] = evidence
    for key, value in (data_updates or {}).items():
        if key not in {"evidence", "brief_version", "supersedes_brief_id"}:
            data[key] = json.loads(json.dumps(value, default=str))
    data["brief_version"] = int(data.get("brief_version") or 1) + 1
    data["supersedes_brief_id"] = brief.id
    data["version_reason"] = "lane_evidence_refill_new_version"
    new_brief = IntelligenceBrief(
        user_id=brief.user_id,
        account_id=brief.account_id,
        data=data,
        fingerprint=_fingerprint(data),
        expires_at=brief.expires_at,
    )
    db.add(new_brief)
    await db.flush()
    if commit:
        await db.commit()
    return new_brief


# --------------------------------------------------------------------------
# F092 pool ranking / joint selection calibration contract
# --------------------------------------------------------------------------
POOL_CONTRACT = {
    "ranking": "source_local_recency_metric_percentile_eligibility_v1",
    "weights": {"recency": 0.45, "metric_percentile": 0.45, "eligible": 0.10},
    "joint_selection": "one_per_distinct_lane_diversity_penalised",
    "diversity_penalties": {"same_category": 8.0, "same_format": 3.0, "subject_similarity_x": 20.0},
    "fixed_fallback_scores": False,
    "calibration": "uncalibrated_until_recorded_selection_outcomes",
}


async def record_pool_outcome(db, user_id, candidate_id, lane_rank, metric, value, selected=True):
    payload = {
        "candidate_id": candidate_id,
        "lane_rank": int(lane_rank),
        "metric": metric,
        "value": float(value),
        "selected": selected,
    }
    await _append(
        db, user_id, "engine_pool_outcome", candidate_id, payload, numeric_value=float(value)
    )
    await db.commit()
    return _ok("F092", **payload)


async def pool_ranking_calibration(db, user_id):
    """F092: contract + calibration from recorded selection outcomes."""
    rows = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.user_id == user_id, CompletionRecord.kind == "engine_pool_outcome"
            )
        )
    ).all()
    samples = [r.payload for r in rows if r.payload.get("selected")]
    if len(samples) < 8:
        return _unavailable(
            "F092",
            "insufficient_recorded_selection_outcomes",
            contract=POOL_CONTRACT,
            sample_size=len(samples),
            minimum_sample=8,
            calibrated=False,
        )
    # Spearman-style rank correlation between lane rank and outcome value:
    # negative correlation means better (lower) ranks earn higher outcomes.
    ranks = [s["lane_rank"] for s in samples]
    values = [s["value"] for s in samples]

    def rank_of(items):
        ordered = sorted(range(len(items)), key=lambda i: items[i])
        out = [0] * len(items)
        for position, index in enumerate(ordered):
            out[index] = position + 1
        return out

    rr, vr = rank_of(ranks), rank_of(values)
    n = len(samples)
    mean_r, mean_v = sum(rr) / n, sum(vr) / n
    numerator = sum((a - mean_r) * (b - mean_v) for a, b in zip(rr, vr))
    denominator = (
        math.sqrt(sum((a - mean_r) ** 2 for a in rr) * sum((b - mean_v) ** 2 for b in vr)) or 1.0
    )
    correlation = numerator / denominator
    top1 = [s["value"] for s in samples if s["lane_rank"] == 1]
    rest = [s["value"] for s in samples if s["lane_rank"] > 1]
    return _ok(
        "F092",
        contract=POOL_CONTRACT,
        sample_size=n,
        calibrated=True,
        rank_outcome_correlation=round(correlation, 4),
        ranking_direction_valid=correlation < 0,
        top1_median=_median(top1) if top1 else None,
        lower_rank_median=_median(rest) if rest else None,
    )


# --------------------------------------------------------------------------
# F093 format scoring with personal weighting + streak
# --------------------------------------------------------------------------
async def format_scoring_personal(
    db, user_id, fits, objective="reach", streaks=None, metric="views"
):
    """F093: personal weighting from own format history + real streaks."""
    from app.services.engine_policy import SUITABILITY

    posts = (await db.scalars(select(IngestedPost).where(IngestedPost.user_id == user_id))).all()
    by_format = defaultdict(list)
    for post in posts:
        value = _metric_value(post.data, metric)
        if value is not None:
            by_format[post.format].append(value)
    medians = {fmt: _median(values) for fmt, values in by_format.items() if values}
    best_median = max(medians.values()) if medians else None
    if streaks is None:
        ideas, states = await _recent_ideas(db, user_id, days=30)
        streaks, last_format = {}, None
        for idea in ideas:
            state = states.get(idea.id)
            fmt = state.format if state else idea.data.get("format")
            if fmt == last_format or last_format is None:
                streaks[fmt] = streaks.get(fmt, 0) + 1
                last_format = fmt
            else:
                break
    scores = []
    for fmt in sorted(fits):
        fit = fits[fmt]
        if fit not in SUITABILITY or SUITABILITY[fit] is None:
            continue
        values = by_format.get(fmt, [])
        # Personal weight ramps with confirmed own-post count for the format;
        # below 5 posts it stays 0 rather than guessing.
        personal_weight = round(min(0.35, 0.35 * len(values) / 20), 4) if len(values) >= 5 else 0.0
        personal_score = (
            round(100 * medians[fmt] / best_median, 2) if fmt in medians and best_median else None
        )
        weighted = [(float(SUITABILITY[fit]), 0.65)]
        if personal_score is not None and personal_weight:
            weighted.append((personal_score, personal_weight))
        base = sum(v * w for v, w in weighted) / sum(w for _, w in weighted)
        streak = int(streaks.get(fmt, 0))
        penalty = [0, 2, 5, 9, 14][min(max(streak, 0), 4)]
        scores.append(
            {
                "format": fmt,
                "fit": fit,
                "score": round(max(0.0, base - penalty), 2),
                "personal_weight": personal_weight,
                "personal_score": personal_score,
                "personal_sample_size": len(values),
                "streak": streak,
                "streak_penalty": penalty,
                "confidence": "medium" if personal_weight >= 0.2 else "low",
            }
        )
    scores.sort(key=lambda s: (-s["score"], s["format"]))
    return _ok(
        "F093",
        objective=objective,
        metric=metric,
        scores=scores,
        winner=scores[0]["format"] if scores else None,
        personal_weighting_basis="own_format_median_vs_best_format",
        streaks_supplied=streaks,
    )


# --------------------------------------------------------------------------
# F094 Growth / Deepen / Both taxonomy
# --------------------------------------------------------------------------
INTENT_LEXICON = {
    "growth": (
        "reach",
        "new audience",
        "followers",
        "discover",
        "viral",
        "non-followers",
        "grow",
        "growth",
        "new people",
    ),
    "deepen": (
        "loyal",
        "community",
        "trust",
        "existing audience",
        "deepen",
        "engage",
        "comments",
        "conversation",
        "retention",
        "fans",
    ),
}
SEARCH_INTENTS = {
    "discovery": ("discover", "reach", "new audience", "explore"),
    "search": ("search", "how to", "tutorial", "guide", "keywords"),
    "save": ("save", "checklist", "bookmark", "reference"),
    "share": ("share", "send to", "forward"),
    "profile_visit": ("profile", "bio", "visit"),
    "conversion": ("buy", "book", "dm me", "link in bio", "offer"),
}
LEGACY_OBJECTIVE_MAP = {
    "grow": "growth",
    "engage": "deepen",
    "both": "both",
    "reach": "growth",
    "followers": "growth",
    "comments": "deepen",
    "authority": "deepen",
}


async def classify_intent(db, user_id, text="", objective=None, format=None):
    """F094: Growth/Deepen/Both separate from format and search intent."""
    lowered = " " + str(text or "").lower() + " "
    hits = {
        intent: [phrase for phrase in phrases if phrase in lowered]
        for intent, phrases in INTENT_LEXICON.items()
    }
    growth, deepen = len(hits["growth"]), len(hits["deepen"])
    if objective in LEGACY_OBJECTIVE_MAP and not (growth or deepen):
        intent, basis = LEGACY_OBJECTIVE_MAP[objective], "legacy_objective_mapping"
        confidence = "medium"
    elif growth and deepen:
        intent, basis, confidence = "both", "text_lexicon", "medium"
    elif growth:
        intent, basis = "growth", "text_lexicon"
        confidence = "high" if growth >= 2 else "medium"
    elif deepen:
        intent, basis = "deepen", "text_lexicon"
        confidence = "high" if deepen >= 2 else "medium"
    else:
        return _unavailable(
            "F094",
            "no_growth_or_deepen_signal_in_text",
            intent=None,
            format=format,
            taxonomy=["growth", "deepen", "both"],
        )
    search_hits = {
        name: [p for p in phrases if p in lowered] for name, phrases in SEARCH_INTENTS.items()
    }
    search_intent = (
        max(search_hits, key=lambda k: len(search_hits[k])) if any(search_hits.values()) else None
    )
    result = _ok(
        "F094",
        intent=intent,
        basis=basis,
        confidence=confidence,
        matched=hits,
        format=format,
        format_is_separate=True,
        search_intent=search_intent,
        search_intent_is_separate=True,
        legacy_objective=objective,
    )
    await _append(
        db,
        user_id,
        "engine_intent_classification",
        _fingerprint(text or objective)[:32],
        result,
        status=intent,
    )
    await db.commit()
    return result


# --------------------------------------------------------------------------
# F097 granular per-element acceptance (original preserved)
# --------------------------------------------------------------------------
async def create_element_review(db, user_id, original, refined, idea_id=None):
    """F097: per-element diff review; original fingerprint preserved."""
    original, refined = original or {}, refined or {}
    elements = {}
    for element in sorted(set(original) | set(refined)):
        changed = original.get(element) != refined.get(element)
        elements[element] = {
            "original": original.get(element),
            "refined": refined.get(element),
            "changed": changed,
            "decision": "pending" if changed else "unchanged",
        }
    review_key = uid()
    payload = {
        "review_key": review_key,
        "idea_id": idea_id,
        "original": original,
        "refined": refined,
        "elements": elements,
        "original_fingerprint": _fingerprint(original),
        "status": "pending",
    }
    await _upsert(db, user_id, "engine_element_review", review_key, payload, status="pending")
    await db.commit()
    return _ok(
        "F097",
        review_key=review_key,
        idea_id=idea_id,
        elements=elements,
        original_fingerprint=payload["original_fingerprint"],
        original_preserved=True,
    )


async def decide_element(db, user_id, review_key, element, decision, edited_value=None):
    if decision not in {"accept", "reject", "edit"}:
        raise AppError("INVALID_DECISION", "decision: accept/reject/edit", 422)
    row = await _get_record(db, user_id, "engine_element_review", review_key)
    if row is None:
        raise AppError("NOT_FOUND", "Resource not found", 404)
    payload = deepcopy(row.payload)
    if element not in payload["elements"]:
        raise AppError("UNKNOWN_ELEMENT", "Element not in this review", 422)
    entry = payload["elements"][element]
    entry["decision"] = decision
    if decision == "edit":
        entry["edited_value"] = edited_value
    pending = [name for name, item in payload["elements"].items() if item["decision"] == "pending"]
    payload["status"] = "pending" if pending else "decided"
    await _upsert(
        db, user_id, "engine_element_review", review_key, payload, status=payload["status"]
    )
    await db.commit()
    return _ok(
        "F097",
        review_key=review_key,
        element=element,
        decision=decision,
        pending_elements=pending,
        status=payload["status"],
    )


async def apply_element_review(db, user_id, review_key):
    row = await _get_record(db, user_id, "engine_element_review", review_key)
    if row is None:
        raise AppError("NOT_FOUND", "Resource not found", 404)
    payload = row.payload
    merged, applied, kept_original = {}, [], []
    for element, entry in payload["elements"].items():
        if entry["decision"] == "accept":
            merged[element] = entry["refined"]
            applied.append(element)
        elif entry["decision"] == "edit":
            merged[element] = entry.get("edited_value")
            applied.append(element)
        else:  # reject / pending / unchanged keep the original
            merged[element] = entry["original"]
            if entry["changed"]:
                kept_original.append(element)
    return _ok(
        "F097",
        review_key=review_key,
        merged=merged,
        applied_elements=applied,
        kept_original_elements=kept_original,
        original_fingerprint=payload["original_fingerprint"],
        original_preserved=True,
        pending_elements=[n for n, e in payload["elements"].items() if e["decision"] == "pending"],
    )


# --------------------------------------------------------------------------
# F098 explicit undo
# --------------------------------------------------------------------------
async def explicit_undo(db, user_id, idea_id, expected_version=None, unlock=None):
    """F098: undo = new immutable version restoring the parent content."""
    from app.services.versions import VersionService

    service = VersionService(db, user_id)
    idea, state = await service.state(idea_id)
    if expected_version is not None and state.current_version != expected_version:
        raise AppError(
            "VERSION_CONFLICT",
            "Idea changed; reload its current version",
            409,
            current_version=state.current_version,
        )
    current = await db.scalar(
        select(IdeaVersion).where(
            IdeaVersion.idea_id == idea_id,
            IdeaVersion.user_id == user_id,
            IdeaVersion.number == state.current_version,
        )
    )
    if current is None or current.parent_number is None:
        return _unavailable(
            "F098",
            "nothing_to_undo_at_first_version",
            idea_id=idea_id,
            current_version=state.current_version,
        )
    parent = await db.scalar(
        select(IdeaVersion).where(
            IdeaVersion.idea_id == idea_id,
            IdeaVersion.user_id == user_id,
            IdeaVersion.number == current.parent_number,
        )
    )
    if parent is None:
        return _unavailable("F098", "parent_version_missing", idea_id=idea_id)
    unlock = set(unlock or [])
    locks = [k for k in (state.locks or []) if k not in unlock]
    locked_changes = [k for k in locks if parent.data.get(k) != idea.data.get(k)]
    if locked_changes:
        return _unavailable(
            "F098",
            "locked_fields_require_explicit_unlock",
            idea_id=idea_id,
            locked_fields=locked_changes,
            current_version=state.current_version,
        )
    result = await service.append(
        idea,
        state,
        deepcopy(parent.data),
        "undo",
        instruction=f"Undo version {current.number}",
        locks=locks,
    )
    await _append(
        db,
        user_id,
        "engine_undo",
        idea_id,
        {
            "undone_version": current.number,
            "restored_from_version": parent.number,
            "new_version": result["version"],
        },
    )
    await db.commit()
    return _ok(
        "F098",
        idea_id=idea_id,
        undone_version=current.number,
        restored_from_version=parent.number,
        new_version=result["version"],
        content=result["content"],
        locks=result["locks"],
        history_rewritten=False,
    )


# --------------------------------------------------------------------------
# F099 three shared model regenerations; unlimited manual edits
# --------------------------------------------------------------------------
SHARED_REGENERATION_LIMIT = 3
DAILY_REGENERATION_LIMIT = 5


async def regeneration_status(db, user_id, idea_id=None):
    used_lineage = 0
    if idea_id:
        _idea, state = await _idea_and_state(db, user_id, idea_id)
        used_lineage = (state.regenerations or 0) if state else 0
    midnight = now().replace(hour=0, minute=0, second=0, microsecond=0)
    reservations = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.user_id == user_id,
                CompletionRecord.kind == "engine_regeneration_reservation",
                CompletionRecord.created_at >= midnight,
            )
        )
    ).all()
    daily_used = len({r.key for r in reservations})
    return _ok(
        "F099",
        idea_id=idea_id,
        shared_limit=SHARED_REGENERATION_LIMIT,
        lineage_used=used_lineage,
        lineage_remaining=max(0, SHARED_REGENERATION_LIMIT - used_lineage),
        daily_limit=DAILY_REGENERATION_LIMIT,
        daily_used=daily_used,
        daily_remaining=max(0, DAILY_REGENERATION_LIMIT - daily_used),
        manual_edits_unlimited=True,
        manual_edits_count_toward_limit=False,
    )


async def reserve_regeneration(db, user_id, idea_id, request_key):
    """F099: enforce 3 shared (per lineage) + 5/day; idempotent by key."""
    if not request_key or len(str(request_key)) < 8:
        raise AppError("IDEMPOTENCY_KEY_INVALID", "Use an 8 to 100 character request key", 422)
    existing = await _get_record(db, user_id, "engine_regeneration_reservation", request_key)
    if existing is not None:
        return _ok("F099", **existing.payload, idempotent_replay=True)
    idea, state = await _idea_and_state(db, user_id, idea_id)
    if state is None:
        state = IdeaState(
            user_id=user_id,
            idea_id=idea_id,
            current_version=1,
            regenerations=0,
            locks=[],
            status="saved",
            metadata_json={},
        )
        db.add(state)
        await db.flush()
    status = await regeneration_status(db, user_id, idea_id)
    if status["lineage_remaining"] <= 0:
        return _unavailable(
            "F099",
            "three_shared_regenerations_exhausted",
            idea_id=idea_id,
            **{k: status[k] for k in ("shared_limit", "lineage_used", "daily_used")},
            manual_edits_unlimited=True,
        )
    if status["daily_remaining"] <= 0:
        return _unavailable(
            "F099",
            "daily_regeneration_limit_reached",
            idea_id=idea_id,
            daily_limit=DAILY_REGENERATION_LIMIT,
            daily_used=status["daily_used"],
            manual_edits_unlimited=True,
        )
    state.regenerations = (state.regenerations or 0) + 1
    payload = {
        "idea_id": idea_id,
        "request_key": request_key,
        "reserved": True,
        "lineage_used": state.regenerations,
        "lineage_remaining": SHARED_REGENERATION_LIMIT - state.regenerations,
        "daily_used": status["daily_used"] + 1,
        "manual_edits_unlimited": True,
    }
    await _upsert(
        db,
        user_id,
        "engine_regeneration_reservation",
        request_key,
        payload,
        numeric_value=float(state.regenerations),
    )
    await db.commit()
    return _ok("F099", **payload, idempotent_replay=False)


# --------------------------------------------------------------------------
# F100 explicit feedback semantics with learning separation
# --------------------------------------------------------------------------
FEEDBACK_SEMANTICS = {
    "use": {
        "preference_signal": "positive",
        "suppression": False,
        "performance_evidence": False,
        "effect": "mark_used_for_production",
    },
    "save": {
        "preference_signal": "positive",
        "suppression": False,
        "performance_evidence": False,
        "effect": "content_bank_saved",
    },
    "not_for_me": {
        "preference_signal": "negative",
        "suppression": True,
        "performance_evidence": False,
        "effect": "family_suppression_candidate",
    },
    "not_now": {
        "preference_signal": "neutral",
        "suppression": False,
        "performance_evidence": False,
        "effect": "snooze_14_days",
    },
    "move_to_day": {
        "preference_signal": "neutral",
        "suppression": False,
        "performance_evidence": False,
        "effect": "reschedule",
    },
    "posted": {
        "preference_signal": "neutral",
        "suppression": False,
        "performance_evidence": "only_if_publication_verified",
        "effect": "await_outcome_measurement",
    },
}


async def record_feedback_semantics(
    db, user_id, idea_id, action, scheduled_for=None, publication_id=None
):
    """F100: each action has one explicit, separated learning effect."""
    if action not in FEEDBACK_SEMANTICS:
        raise AppError(
            "INVALID_FEEDBACK_ACTION", f"action must be one of {sorted(FEEDBACK_SEMANTICS)}", 422
        )
    idea, state = await _idea_and_state(db, user_id, idea_id)
    semantics = dict(FEEDBACK_SEMANTICS[action])
    performance_evidence = False
    if action == "posted":
        publication = None
        if publication_id:
            publication = await db.scalar(
                select(Publication).where(
                    Publication.id == publication_id, Publication.user_id == user_id
                )
            )
        performance_evidence = bool(publication and publication.verified)
        semantics["performance_evidence"] = performance_evidence
        semantics["performance_reason"] = (
            "verified_publication"
            if performance_evidence
            else "posted_claim_unverified_not_performance_evidence"
        )
    snooze_until = _iso(now() + timedelta(days=14)) if action == "not_now" else None
    payload = {
        "idea_id": idea_id,
        "action": action,
        "semantics": semantics,
        "performance_evidence": performance_evidence,
        "scheduled_for": scheduled_for,
        "snooze_until": snooze_until,
        "publication_id": publication_id,
        "learning_separation": "preference, suppression, scheduling and "
        "performance are separate signals; only "
        "verified posted outcomes teach performance",
    }
    await _append(db, user_id, "engine_feedback_semantics", idea_id, payload, status=action)
    family = (idea.data or {}).get("family_key")
    if family and action in {"use", "save", "not_for_me", "posted"}:
        await record_family_event(
            db,
            user_id,
            family,
            {"use": "used", "save": "saved", "not_for_me": "ignored", "posted": "posted"}[action],
        )
    await db.commit()
    return _ok("F100", **payload)


async def feedback_semantics_audit(db, user_id, idea_id=None):
    rows = (
        await db.scalars(
            select(CompletionRecord)
            .where(
                CompletionRecord.user_id == user_id,
                CompletionRecord.kind == "engine_feedback_semantics",
            )
            .order_by(CompletionRecord.created_at.desc())
            .limit(200)
        )
    ).all()
    items = [r.payload for r in rows if not idea_id or r.payload.get("idea_id") == idea_id]
    return _ok(
        "F100",
        contract=FEEDBACK_SEMANTICS,
        records=items,
        count=len(items),
        performance_evidence_records=sum(1 for item in items if item.get("performance_evidence")),
    )


# --------------------------------------------------------------------------
# F101 freshness / saved-idea duplicate blocking / canonical subjects (90d)
# --------------------------------------------------------------------------
async def freshness_dedupe(db, user_id, candidate, candidate_embedding=None, window_days=90, llm=None):
    candidate = candidate or {}
    text = _text_of(candidate)
    subject = canonical_subject(candidate.get("subject") or text)
    ideas, states = await _recent_ideas(db, user_id, days=window_days)
    prior = [
        {
            "id": idea.id,
            "text": _text_of(idea.data),
            "data": idea.data,
            "saved": bool(states.get(idea.id) and states[idea.id].status in {"saved", "scheduled"}),
        }
        for idea in ideas
        if idea.id != candidate.get("id")
    ]
    method, scored = await semantic_similarity(
        db, user_id, text, prior, candidate_embedding=candidate_embedding, llm=llm
    )
    by_id = {p["id"]: p for p in prior}
    conflicts = []
    for row in scored:
        item = by_id[row["id"]]
        canonical_match = (
            bool(subject)
            and canonical_subject(item["data"].get("subject") or item["text"]) == subject
        )
        if row["similarity"] >= 0.85 or canonical_match:
            conflicts.append(
                {**row, "canonical_subject_match": canonical_match, "saved_idea": item["saved"]}
            )
    saved_conflicts = [c for c in conflicts if c["saved_idea"]]
    return _ok(
        "F101",
        blocked=bool(conflicts),
        saved_duplicate_blocked=bool(saved_conflicts),
        conflicts=conflicts[:5],
        canonical_subject=subject,
        method=method,
        window_days=window_days,
        threshold=0.85,
        prior_considered=len(prior),
    )


# --------------------------------------------------------------------------
# F102 diversity / adaptive fatigue / sequel rules
# --------------------------------------------------------------------------
async def diversity_fatigue_sequel(db, user_id, candidate):
    candidate = candidate or {}
    ideas, states = await _recent_ideas(db, user_id, days=30)
    categories, formats, objectives, families = Counter(), Counter(), Counter(), Counter()
    for idea in ideas:
        state = states.get(idea.id)
        if idea.data.get("category"):
            categories[idea.data["category"]] += 1
        fmt = state.format if state else idea.data.get("format")
        if fmt:
            formats[fmt] += 1
        objective = state.objective if state else idea.data.get("objective")
        if objective:
            objectives[objective] += 1
        if idea.data.get("family_key"):
            families[idea.data["family_key"]] += 1
    category = candidate.get("category")
    fmt = candidate.get("format")
    family = candidate.get("family_key")
    fatigue = 0.0
    if category:
        fatigue += min(40.0, categories.get(category, 0) * 8.0)
    if fmt:
        fatigue += min(30.0, formats.get(fmt, 0) * 5.0)
    if family:
        fatigue += min(30.0, families.get(family, 0) * 10.0)
    is_sequel = bool(
        candidate.get("sequel_of")
        or candidate.get("series_key")
        or re.search(r"\b(part|episode|ep\.?)\s*\d+", _text_of(candidate).lower())
    )
    sequel_allowed = bool(is_sequel and candidate.get("differentiation"))
    if fatigue >= 60 and not sequel_allowed:
        recommendation = "rotate_category_or_format"
    elif is_sequel and not candidate.get("differentiation"):
        recommendation = "sequel_requires_stated_differentiation"
    elif fatigue >= 35:
        recommendation = "proceed_with_fatigue_warning"
    else:
        recommendation = "proceed"
    return _ok(
        "F102",
        fatigue_score=round(fatigue, 2),
        counts={
            "categories": dict(categories),
            "formats": dict(formats),
            "objectives": dict(objectives),
            "families": dict(families),
        },
        is_sequel=is_sequel,
        sequel_allowed=sequel_allowed,
        recommendation=recommendation,
        window_days=30,
        adaptive_basis="own_recent_idea_mix_counts",
    )


# --------------------------------------------------------------------------
# F103 content-bank age warnings + stale blocking / requalification
# --------------------------------------------------------------------------
def _bank_age_status(age_days, evidence_expires_at):
    if evidence_expires_at and _aware(evidence_expires_at) <= now():
        return "blocked_stale_evidence"
    if age_days > 60:
        return "stale"
    if age_days > 30:
        return "aging"
    if age_days > 14:
        return "watch"
    return "fresh"


async def content_bank_age(db, user_id):
    """F103: age warnings for saved/scheduled bank items."""
    states = (
        await db.scalars(
            select(IdeaState).where(
                IdeaState.user_id == user_id, IdeaState.status.in_(["saved", "scheduled"])
            )
        )
    ).all()
    items = []
    for state in states:
        idea = await db.get(ContentIdea, state.idea_id)
        created = _aware(state.created_at)
        age_days = round((now() - created).total_seconds() / 86400, 2) if created else None
        metadata = state.metadata_json or {}
        expires = metadata.get("evidence_expires_at")
        status = _bank_age_status(age_days or 0, expires)
        items.append(
            {
                "idea_id": state.idea_id,
                "status": state.status,
                "format": state.format,
                "source": state.source,
                "title": (idea.data or {}).get("title") if idea else None,
                "age_days": age_days,
                "age_status": status,
                "warning": None if status == "fresh" else f"bank_item_{status}_review_before_use",
                "evidence_expires_at": expires,
                "scheduled_at": _iso(state.scheduled_at),
            }
        )
    items.sort(key=lambda i: -(i["age_days"] or 0))
    return _ok(
        "F103", items=items, count=len(items), warnings=sum(1 for i in items if i["warning"])
    )


async def reschedule_bank_item(db, user_id, idea_id, new_date, requalifying_evidence_ids=None):
    """F103: source-preserving reschedule; stale evidence blocks."""
    idea, state = await _idea_and_state(db, user_id, idea_id)
    if state is None:
        return _unavailable("F103", "idea_not_in_content_bank", idea_id=idea_id)
    metadata = state.metadata_json or {}
    expires = metadata.get("evidence_expires_at")
    stale = bool(expires and _aware(expires) <= now())
    if stale and not requalifying_evidence_ids:
        return _unavailable(
            "F103",
            "stale_evidence_blocks_reschedule_until_requalified",
            idea_id=idea_id,
            evidence_expires_at=expires,
            source_preserved=state.source,
        )
    scheduled = _aware(new_date)
    if scheduled is None:
        raise AppError("INVALID_DATE", "new_date must be an ISO date/datetime", 422)
    state.scheduled_at = scheduled
    state.status = "scheduled"
    if requalifying_evidence_ids:
        state.metadata_json = {
            **metadata,
            "requalifying_evidence_ids": requalifying_evidence_ids,
            "evidence_expires_at": _iso(now() + timedelta(days=30)),
        }
    await _append(
        db,
        user_id,
        "engine_bank_reschedule",
        idea_id,
        {
            "new_date": _iso(scheduled),
            "source": state.source,
            "requalified": bool(requalifying_evidence_ids),
        },
    )
    await db.commit()
    return _ok(
        "F103",
        idea_id=idea_id,
        scheduled_at=_iso(scheduled),
        source_preserved=state.source,
        requalified=bool(requalifying_evidence_ids),
    )


# --------------------------------------------------------------------------
# F104 weekly quotas / objective enforcement + batch daily actions
# --------------------------------------------------------------------------
async def set_weekly_plan(
    db, user_id, week_start, format_quotas, objective_mix=None, trend_limit_share=0.20
):
    start = _aware(week_start)
    if start is None:
        raise AppError("INVALID_DATE", "week_start must be an ISO date", 422)
    payload = {
        "week_start": start.date().isoformat(),
        "format_quotas": {k: int(v) for k, v in (format_quotas or {}).items()},
        "objective_mix": objective_mix or {},
        "trend_limit_share": float(trend_limit_share),
    }
    await _upsert(db, user_id, "engine_weekly_plan", payload["week_start"], payload)
    await db.commit()
    return _ok("F104", **payload)


async def _week_counts(db, user_id, week_start):
    start = _aware(week_start).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=7)
    states = (
        await db.scalars(
            select(IdeaState).where(
                IdeaState.user_id == user_id,
                IdeaState.scheduled_at >= start,
                IdeaState.scheduled_at < end,
            )
        )
    ).all()
    formats, objectives, trend = Counter(), Counter(), 0
    for state in states:
        formats[state.format] += 1
        objectives[state.objective] += 1
        if state.source == "trend" or (state.metadata_json or {}).get("is_trend"):
            trend += 1
    return start, states, formats, objectives, trend


async def weekly_quota_status(db, user_id, week_start):
    """F104: quota/objective/trend enforcement state for a week."""
    start, states, formats, objectives, trend = await _week_counts(db, user_id, week_start)
    plan_row = await _get_record(db, user_id, "engine_weekly_plan", start.date().isoformat())
    if plan_row is None:
        return _unavailable(
            "F104",
            "no_weekly_plan_set_for_week",
            week_start=start.date().isoformat(),
            scheduled_count=len(states),
            format_counts=dict(formats),
        )
    plan = plan_row.payload
    quotas = plan.get("format_quotas") or {}
    quota_rows = {
        fmt: {
            "quota": quota,
            "used": formats.get(fmt, 0),
            "remaining": max(0, quota - formats.get(fmt, 0)),
            "exceeded": formats.get(fmt, 0) > quota,
        }
        for fmt, quota in quotas.items()
    }
    total_quota = sum(quotas.values()) or 1
    trend_limit = math.floor(total_quota * plan.get("trend_limit_share", 0.20))
    objective_rows = {}
    for objective, target in (plan.get("objective_mix") or {}).items():
        objective_rows[objective] = {
            "target": target,
            "used": objectives.get(objective, 0),
            "remaining": max(0, target - objectives.get(objective, 0)),
        }
    return _ok(
        "F104",
        week_start=start.date().isoformat(),
        plan=plan,
        scheduled_count=len(states),
        format_quotas=quota_rows,
        objective_mix=objective_rows,
        trend_count=trend,
        trend_limit=trend_limit,
        trend_exceeded=trend > trend_limit,
        batch_daily_actions=[
            {"day_offset": offset, "action": "review_daily3_and_schedule_or_rest"}
            for offset in range(7)
        ],
    )


async def check_weekly_addition(db, user_id, week_start, format, objective=None, is_trend=False):
    status = await weekly_quota_status(db, user_id, week_start)
    if not status.get("available"):
        return status
    reasons = []
    quota = status["format_quotas"].get(format)
    if quota is None:
        reasons.append("format_not_in_weekly_quotas")
    elif quota["remaining"] <= 0:
        reasons.append("format_quota_exhausted")
    if is_trend and status["trend_count"] >= status["trend_limit"]:
        reasons.append("trend_slot_limit_reached")
    if (
        objective
        and objective in status["objective_mix"]
        and status["objective_mix"][objective]["remaining"] <= 0
    ):
        reasons.append("objective_mix_target_reached")
    return _ok(
        "F104",
        allowed=not reasons,
        reasons=reasons,
        format=format,
        objective=objective,
        is_trend=is_trend,
        week_start=status["week_start"],
    )
