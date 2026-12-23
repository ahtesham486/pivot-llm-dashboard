"""pgvector embeddings: Creator DNA fingerprints, content dedupe/similarity,
admin leader-corpus patterns, tightly-gated semantic cache.

Tenant isolation rule: scope+owner_key are ALWAYS in the WHERE clause before
any vector distance ordering, so cross-tenant rows can never enter results.
On SQLite (tests) similarity is computed in Python over the owner's rows only.
"""

import asyncio
import math

from sqlalchemy import select

from app.core.config import get_settings
from app.models.entities import now
from app.models.platform import ContentEmbedding
from app.services.llm_cache import fingerprint

VERSION = "v1"

# F039/F101: kinds written on-write (GenerationService.save) and by the
# backfill job. ``content`` ref_id is a ContentIdea id, ``evidence`` ref_id
# is a SourceEvidence id; both are owner-scoped to the creator.
BACKFILL_KINDS = ("content", "evidence")


def provider_key_present(settings=None) -> bool:
    s = settings or get_settings()
    key = (
        s.openai_api_key.get_secret_value()
        if s.llm_provider == "openai"
        else s.openrouter_api_key.get_secret_value()
    )
    return bool(key)


def embeddings_available(settings=None) -> bool:
    """True only when embeddings are enabled AND a provider key exists.

    When False every caller must use the labelled lexical fallback; no
    vector is ever fabricated.
    """
    s = settings or get_settings()
    return bool(s.embeddings_enabled and provider_key_present(s))


def embedding_text(data) -> str:
    """Bounded plain text for embedding from an idea/evidence payload."""
    if not isinstance(data, dict):
        return str(data or "")[:4000]
    parts = []
    for key in ("title", "angle", "hook", "topic", "subject", "caption", "description"):
        if data.get(key):
            parts.append(str(data[key]))
    script = data.get("script")
    if isinstance(script, list):
        parts += [str(b.get("text", "")) for b in script if isinstance(b, dict)]
    if data.get("transcript"):
        parts.append(str(data["transcript"])[:2000])
    return " ".join(parts).strip()[:4000]


async def upsert_embedding(
    db, llm, *, scope, owner_key, kind, ref_id, text, data=None, commit=True
):
    s = get_settings()
    if not s.embeddings_enabled or not text.strip():
        return None
    if not provider_key_present(s):
        return None  # no provider key: skip instead of retrying into a wall
    content_hash = fingerprint({"text": text})
    row = await db.scalar(
        select(ContentEmbedding).where(
            ContentEmbedding.scope == scope,
            ContentEmbedding.owner_key == owner_key,
            ContentEmbedding.kind == kind,
            ContentEmbedding.ref_id == ref_id,
            ContentEmbedding.model == s.model_embedding,
            ContentEmbedding.version == VERSION,
        )
    )
    if row is not None and row.content_hash == content_hash and row.embedding:
        return row  # unchanged: no provider call
    try:
        # Bounded: on-write embedding must never stall Daily3 generation.
        vector = await asyncio.wait_for(llm.embed(text[:4000]), timeout=20)
    except Exception:
        return None  # embeddings are an accelerator, never a failure source
    if row is None:
        row = ContentEmbedding(
            scope=scope, owner_key=owner_key, kind=kind, ref_id=ref_id,
            model=s.model_embedding, version=VERSION,
        )
        db.add(row)
    row.dimensions = len(vector)
    row.content_hash = content_hash
    row.summary = text[:1000]
    row.embedding = vector
    row.data = data or {}
    row.updated_at = now()
    if commit:
        await db.commit()
    else:
        # On-write callers (GenerationService.save) own the transaction;
        # flushing here must not commit their half-built aggregate.
        await db.flush()
    return row


async def embed_on_write(db, llm, *, user_id, kind, ref_id, text, data=None):
    """F039/F101 on-write embedding: key-gated and never fatal.

    Returns the ContentEmbedding row, or None when embeddings are
    disabled / no provider key / provider failure. The caller's
    transaction is not committed (flush only).
    """
    if not embeddings_available() or not (text or "").strip():
        return None
    try:
        return await upsert_embedding(
            db,
            llm,
            scope="user",
            owner_key=user_id,
            kind=kind,
            ref_id=str(ref_id),
            text=text,
            data=data,
            commit=False,
        )
    except Exception:
        return None  # embeddings are an accelerator, never a failure source


def _is_placeholder_payload(data) -> bool:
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


async def backfill_embeddings(db, llm, *, user_id=None, limit=100, kinds=BACKFILL_KINDS):
    """F039/F101 bounded, tenant-filtered embedding backfill job function.

    Callable from a cron/worker or the API. Embeds at most ``limit``
    (clamped 1..500) not-yet-embedded ContentIdea (kind=content) and
    eligible non-placeholder SourceEvidence (kind=evidence) rows. Every
    vector is stored under scope='user', owner_key=<row's user_id>, so a
    cross-tenant backfill can never mix tenants. Key-gated: with no
    provider key (or embeddings disabled) it returns an honest
    unavailable summary and writes nothing. Per-item provider failures
    are counted, never raised.
    """
    kinds = tuple(k for k in (kinds or BACKFILL_KINDS) if k in BACKFILL_KINDS)
    effective_limit = max(1, min(500, int(limit or 100)))
    summary = {
        "feature": "F039/F101",
        "available": embeddings_available(),
        "reason": None,
        "tenant_scope": f"user:{user_id}" if user_id else "all_tenants_owner_scoped_rows",
        "kinds": list(kinds),
        "limit": effective_limit,
        "scanned": 0,
        "embedded": 0,
        "skipped_existing": 0,
        "skipped_placeholder": 0,
        "skipped_empty_text": 0,
        "failed": 0,
        "method": "provider_embedding_backfill_v1",
        "lexical_fallback_when_unavailable": True,
    }
    if not summary["available"]:
        summary["reason"] = "embeddings_disabled_or_no_provider_key"
        return summary
    if not kinds:
        summary["available"] = False
        summary["reason"] = "no_supported_kinds"
        return summary

    from app.models.engine import SourceEvidence
    from app.models.entities import ContentIdea

    s = get_settings()
    scan_limit = min(1500, effective_limit * 5)
    candidates = []  # (owner_key, kind, ref_id, text)
    if "content" in kinds:
        query = select(ContentIdea).order_by(ContentIdea.created_at.desc()).limit(scan_limit)
        if user_id:
            query = query.where(ContentIdea.user_id == user_id)
        for idea in (await db.scalars(query)).all():
            candidates.append((idea.user_id, "content", idea.id, embedding_text(idea.data)))
    if "evidence" in kinds:
        query = (
            select(SourceEvidence)
            .where(SourceEvidence.eligible.is_(True))
            .order_by(SourceEvidence.observed_at.desc())
            .limit(scan_limit)
        )
        if user_id:
            query = query.where(SourceEvidence.user_id == user_id)
        for row in (await db.scalars(query)).all():
            if _is_placeholder_payload(row.data):
                summary["skipped_placeholder"] += 1
                continue
            candidates.append((row.user_id, "evidence", row.id, embedding_text(row.data)))

    existing = {}
    owners = {owner for owner, _kind, _ref, _text in candidates}
    if owners:
        rows = (
            await db.scalars(
                select(ContentEmbedding).where(
                    ContentEmbedding.scope == "user",
                    ContentEmbedding.owner_key.in_(owners),
                    ContentEmbedding.kind.in_(kinds),
                    ContentEmbedding.model == s.model_embedding,
                    ContentEmbedding.version == VERSION,
                    ContentEmbedding.embedding.is_not(None),
                )
            )
        ).all()
        existing = {(r.owner_key, r.kind, r.ref_id): r.content_hash for r in rows}

    for owner_key, kind, ref_id, text in candidates:
        if summary["embedded"] + summary["failed"] >= effective_limit:
            break
        summary["scanned"] += 1
        if not text.strip():
            summary["skipped_empty_text"] += 1
            continue
        if existing.get((owner_key, kind, str(ref_id))) == fingerprint({"text": text}):
            summary["skipped_existing"] += 1
            continue
        row = await embed_on_write(
            db, llm, user_id=owner_key, kind=kind, ref_id=ref_id, text=text
        )
        if row is None:
            summary["failed"] += 1
        else:
            summary["embedded"] += 1
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        summary["available"] = False
        summary["reason"] = "embedding_commit_failed"
        summary["embedded"] = 0
    return summary


def _cosine(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


async def similar(db, llm, *, scope, owner_key, kind, text, limit=5, min_similarity=0.0):
    """Owner-scoped similarity search. Returns [{ref_id, similarity, summary, data}]."""
    s = get_settings()
    if not s.embeddings_enabled:
        return []
    try:
        vector = await asyncio.wait_for(llm.embed(text[:4000]), timeout=20)
    except Exception:
        return []
    base = select(ContentEmbedding).where(
        ContentEmbedding.scope == scope,
        ContentEmbedding.owner_key == owner_key,
        ContentEmbedding.kind == kind,
        ContentEmbedding.embedding.is_not(None),
    )
    if db.bind.dialect.name == "postgresql":
        distance = ContentEmbedding.embedding.cosine_distance(vector)
        rows = (
            await db.execute(base.add_columns(distance).order_by(distance).limit(limit * 4))
        ).all()
        scored = [
            (row, max(0.0, 1 - float(dist))) for row, dist in rows
        ]
    else:
        rows = (await db.scalars(base.limit(500))).all()
        scored = sorted(
            ((row, _cosine(vector, row.embedding)) for row in rows),
            key=lambda pair: pair[1],
            reverse=True,
        )
    return [
        {
            "ref_id": row.ref_id,
            "similarity": round(sim, 4),
            "summary": row.summary,
            "data": row.data,
            "model": row.model,
            "version": row.version,
        }
        for row, sim in scored[:limit]
        if sim >= min_similarity
    ]


async def semantic_cache_lookup(db, llm, *, user_id, text, evidence_fp):
    """Tightly gated: enabled flag + very high similarity + exact fingerprint.

    Returns the stored brief payload or None. Never cross-tenant.
    """
    s = get_settings()
    if not s.semantic_cache_enabled:
        return None
    hits = await similar(
        db, llm, scope="user", owner_key=user_id, kind="evidence_brief",
        text=text, limit=1, min_similarity=s.semantic_cache_min_similarity,
    )
    if hits and hits[0]["data"].get("evidence_fingerprint") == evidence_fp:
        return hits[0]["data"].get("payload")
    return None
