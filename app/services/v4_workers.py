"""Pivot v4 worker execution (slice B): F044 / F069 / F077 / F144.

Executes the work that v3 only planned/queued:

- F044 scheduled niche-fingerprint / tone-profile refresh: due-check via
  ``completion_leaders.fingerprint_refresh_due``, refresh via the existing
  ``identity.refresh`` (LLM), outcome recorded via
  ``completion_leaders.record_fingerprint_refresh``.
- F069 own-post comment collection (baseline 50 + new posts): consumes the
  dispatch descriptors from ``completion_audience.plan_comment_collection``
  and executes them through the existing approved path only —
  ``CommentService.collect`` (own acquired posts, Apify-gated inside
  ``ApifyService.scrape``). No direct scraping anywhere in this module.
- F077 external leader/trend comment evidence: executes queued
  ``external_comment_evidence`` plans through ``ApifyService.scrape``
  (comment actor), origin-separated storage, cost-ledger aware.
- F144 user-initiated profile analysis: executes ``queued_external_fetch``
  rows via ``ApifyService.get_profile`` / ``get_recent_reels`` after
  re-checking consent and the rate limit at execution time.

Honesty / safety rules:
- Apify is primary for public-data collection; when ``APIFY_ENABLED`` is
  false (or no token) every collector returns/records an explicit
  ``unavailable`` / ``metadata_only`` outcome and performs no fetch. There
  is no direct-scraping fallback.
- Bounded batches everywhere (env-tunable, hard-capped), rotating user
  cursor so a bounded cron cannot starve later users forever.
- Redis locks are short claim locks only (TTL ``V4_WORKER_LOCK_TTL_SECONDS``,
  default 30 s): a lock is held while a claim row is checked/written and
  released *before* any external or LLM call. Concurrent execution is then
  prevented by the persisted claim (token + expiry); a crashed worker's
  claim expires after ``V4_WORKER_CLAIM_TTL_SECONDS`` and can be reclaimed.
  Finalising checks the claim token, so a superseded worker cannot
  overwrite a newer worker's outcome.
- Idempotent: due-checks, already-collected windows, collected/terminal
  statuses, descriptor de-duplication and claim tokens make re-runs safe.
- No fabricated metrics or costs: unknown provider cost stays ``None``
  with a labelled basis; unavailable evidence is an explicit marker.

Env vars (read directly so no config change is required; coordinator to
document in .env.example): V4_FINGERPRINT_BATCH_LIMIT,
V4_FINGERPRINT_CADENCE_DAYS, V4_FINGERPRINT_NEW_POST_THRESHOLD,
V4_FINGERPRINT_SKIP_COOLDOWN_HOURS, V4_COMMENT_COLLECTION_USER_LIMIT,
V4_COMMENT_COLLECTION_POST_LIMIT, V4_COMMENT_RECOLLECT_MIN_HOURS,
V4_EXTERNAL_COMMENT_USER_LIMIT, V4_EXTERNAL_COMMENT_BATCH_LIMIT,
V4_EXTERNAL_COMMENT_COST_CAP_USD, V4_PROFILE_ANALYSIS_BATCH_LIMIT,
V4_PROFILE_ANALYSIS_REEL_LIMIT, V4_PROFILE_ANALYSIS_MAX_ATTEMPTS,
V4_WORKER_LOCK_TTL_SECONDS, V4_WORKER_CLAIM_TTL_SECONDS.
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta

import structlog
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.completion import AdminCompletionRecord, CompletionRecord
from app.models.engine import EngineEvent, IngestedPost, SourceEvidence
from app.models.entities import InstagramAccount, Reel, User, now
from app.services import completion_audience as audience
from app.services import completion_leaders as leaders
from app.services.engine_policy import aware

log = structlog.get_logger()

K_FINGERPRINT_RUN = "v4_fingerprint_refresh"
K_OWN_COLLECTION = "v4_own_comment_collection"
K_OWN_COLLECTION_RUN = "v4_own_comment_collection_run"
K_EXTERNAL_COLLECTION = "v4_external_comment_collection"
K_EXTERNAL_COMMENTS = "external_comment_evidence_comments"
K_CURSOR = "v4_worker_cursor"

# ARQ function names registered in app/workers/jobs.py WorkerSettings.
BATCH_JOBS = {
    "fingerprint_refresh": "completion_fingerprint_refresh",
    "own_comments": "completion_own_comment_collection",
    "external_comments": "completion_external_comment_collection",
    "profile_analysis": "completion_profile_analysis_queue",
}
USER_JOBS = {
    "fingerprint_refresh": "v4_refresh_fingerprint",
    "own_comments": "v4_collect_own_comments",
    "external_comments": "v4_collect_external_comments",
    "profile_analysis": "v4_execute_profile_analysis",
}

_POST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def _env_int(name, default, *, minimum=1, maximum=10000):
    try:
        value = int(os.getenv(name, "") or default)
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _env_float(name, default, *, minimum=0.0, maximum=100000.0):
    try:
        value = float(os.getenv(name, "") or default)
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _iso(value):
    return value.isoformat() if value else None


def _parse_dt(value):
    if not value:
        return None
    from datetime import datetime

    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return aware(parsed)


def _lock_ttl():
    return _env_int("V4_WORKER_LOCK_TTL_SECONDS", 30, minimum=5, maximum=300)


def _claim_ttl():
    return _env_int("V4_WORKER_CLAIM_TTL_SECONDS", 1200, minimum=60, maximum=7200)


@asynccontextmanager
async def _short_lock(redis, key):
    """Yield True if the short claim lock was acquired.

    The lock only ever guards a claim/outcome row write; callers must not
    perform external or LLM work inside this context.
    """
    if redis is None:
        yield False
        return
    lock = redis.lock(key, timeout=_lock_ttl(), blocking_timeout=2)
    acquired = False
    try:
        acquired = bool(await lock.acquire())
    except Exception:
        acquired = False
    try:
        yield acquired
    finally:
        if acquired:
            try:
                await lock.release()
            except Exception:
                pass


def _claim_lock_key(kind, user_id, key):
    digest = hashlib.sha256(f"{kind}:{user_id}:{key}".encode()).hexdigest()[:32]
    return f"v4:claim:{digest}"


async def _record(db, user_id, kind, key):
    return await db.scalar(
        select(CompletionRecord)
        .where(
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == kind,
            CompletionRecord.key == key,
        )
        # A claim can expire or be finalized by another session while this
        # session remains open. Always refresh the row before deciding whether
        # a persisted claim is still active.
        .execution_options(populate_existing=True)
        .order_by(CompletionRecord.created_at.desc(), CompletionRecord.id.desc())
        .limit(1)
    )


async def _claim(db, redis, *, user_id, kind, key, origin="creator_owned", instant=None):
    """Persist a claim under a short lock; release before external work.

    Returns (row, token) or (None, reason) where reason is
    ``queue_unavailable`` (no redis), ``lock_busy`` or ``already_running``
    (an unexpired claim exists).
    """
    instant = instant or now()
    if redis is None:
        return None, "queue_unavailable"
    async with _short_lock(redis, _claim_lock_key(kind, user_id, key)) as acquired:
        if not acquired:
            return None, "lock_busy"
        row = await _record(db, user_id, kind, key)
        if row is not None and row.status == "running":
            expires = _parse_dt((row.payload or {}).get("claim_expires_at"))
            if expires and expires > instant:
                return None, "already_running"
        token = uuid.uuid4().hex
        payload = {
            **(row.payload or {} if row else {}),
            "claim_token": token,
            "claim_started_at": _iso(instant),
            "claim_expires_at": _iso(instant + timedelta(seconds=_claim_ttl())),
            "attempts": int((row.payload or {}).get("attempts") or 0) + 1 if row else 1,
        }
        if row is None:
            row = CompletionRecord(
                user_id=user_id, kind=kind, key=key, status="running",
                origin=origin, payload=payload,
            )
            db.add(row)
        else:
            row.status, row.origin, row.payload = "running", origin, payload
        await db.commit()
        return row, token


async def _finalize(db, redis, row, token, *, status, patch=None, instant=None):
    """Write the outcome iff our claim token is still current.

    Uses the same lock key as the claim so claim/finalize cannot interleave.
    """
    instant = instant or now()
    row_id = row.id
    lock_key = _claim_lock_key(row.kind, row.user_id, row.key)
    async with _short_lock(redis, lock_key) as acquired:
        if not acquired:
            return False
        row = await db.get(CompletionRecord, row_id, populate_existing=True)
        if row is None or (row.payload or {}).get("claim_token") != token:
            return False
        row.status = status
        row.payload = {
            **(row.payload or {}),
            **(patch or {}),
            "claim_expires_at": None,
            "finished_at": _iso(instant),
        }
        await db.commit()
        return True


async def _upsert_outcome(db, user_id, kind, key, *, status, origin, payload):
    row = await _record(db, user_id, kind, key)
    if row is None:
        row = CompletionRecord(user_id=user_id, kind=kind, key=key)
        db.add(row)
    row.status, row.origin, row.payload = status, origin, payload
    await db.commit()
    return row


def _error_code(exc):
    return exc.code if isinstance(exc, AppError) else type(exc).__name__


def _llm_key_present(settings):
    provider = str(getattr(settings, "llm_provider", "openai") or "openai").lower()
    field = "openrouter_api_key" if provider == "openrouter" else "openai_api_key"
    secret = getattr(settings, field, None)
    value = secret.get_secret_value() if hasattr(secret, "get_secret_value") else secret
    return bool(str(value or "").strip()), provider


async def _batch_user_ids(session_factory, job_key, limit, *, candidate_ids=None):
    """Bounded rotating slice of users (cursor persisted admin-scope)."""
    async with session_factory() as db:
        cursor_row = await db.scalar(
            select(AdminCompletionRecord).where(
                AdminCompletionRecord.kind == K_CURSOR,
                AdminCompletionRecord.key == job_key,
            )
        )
        cursor = (cursor_row.payload or {}).get("last_user_id") or "" if cursor_row else ""
        if candidate_ids is None:
            ids = list(
                (
                    await db.scalars(
                        select(User.id)
                        .where(User.id > cursor)
                        .order_by(User.id)
                        .limit(limit)
                    )
                ).all()
            )
            if not ids and cursor:
                ids = list(
                    (await db.scalars(select(User.id).order_by(User.id).limit(limit))).all()
                )
        else:
            ordered = sorted(set(candidate_ids))
            ids = [uid for uid in ordered if uid > cursor][:limit]
            if not ids and cursor:
                ids = ordered[:limit]
        if ids:
            payload = {"last_user_id": ids[-1], "updated_at": _iso(now())}
            if cursor_row is None:
                db.add(
                    AdminCompletionRecord(
                        kind=K_CURSOR, key=job_key, status="active",
                        origin="system", payload=payload,
                    )
                )
            else:
                cursor_row.payload = payload
            await db.commit()
        return ids


# --------------------------------------------------------------------------
# F044 — scheduled niche-fingerprint / tone refresh
# --------------------------------------------------------------------------


async def _own_evidence_count(db, user_id):
    counts = {}
    for label, stmt in (
        ("own_source_evidence", select(func.count()).select_from(SourceEvidence).where(
            SourceEvidence.user_id == user_id, SourceEvidence.lane == "own")),
        ("ingested_posts", select(func.count()).select_from(IngestedPost).where(
            IngestedPost.user_id == user_id)),
        ("own_reels", select(func.count()).select_from(Reel).where(
            Reel.user_id == user_id, Reel.owner_type == "self")),
    ):
        counts[label] = int(await db.scalar(stmt) or 0)
    account = await db.scalar(
        select(InstagramAccount).where(InstagramAccount.user_id == user_id)
    )
    biography = bool(
        account and ((account.profile or {}).get("biography") or (account.profile or {}).get("bio"))
    )
    counts["profile_biography"] = 1 if biography else 0
    counts["instagram_connected"] = bool(account)
    counts["total"] = sum(v for k, v in counts.items() if k != "instagram_connected")
    return counts



async def _own_tone_items(db, user_id, *, limit=200):
    """Own evidence texts for the deterministic tone profile.

    Wider than completion_leaders._own_items (which reads SourceEvidence /
    IngestedPost only): own acquired Reel captions are creator-owned
    evidence too, so a creator with reels but no ingested rows still gets a
    real tone sample instead of an empty profile.
    """
    items = []
    sources = (
        await db.scalars(
            select(SourceEvidence).where(
                SourceEvidence.user_id == user_id, SourceEvidence.lane == "own")
            .limit(limit))
    ).all()
    for row in sources:
        data = row.data or {}
        text = " ".join(str(data.get(k) or "") for k in ("caption", "transcript", "text"))
        if text.strip():
            items.append({"id": row.id, "format": row.format, "text": text.strip(),
                          "published_at": data.get("published_at")})
    posts = (
        await db.scalars(
            select(IngestedPost).where(IngestedPost.user_id == user_id).limit(limit))
    ).all()
    for post in posts:
        data = post.data or {}
        text = " ".join(str(data.get(k) or "") for k in ("caption", "transcript", "text"))
        if text.strip():
            items.append({"id": post.id, "format": post.format, "text": text.strip(),
                          "published_at": _iso(post.published_at)})
    reels = (
        await db.scalars(
            select(Reel).where(Reel.user_id == user_id, Reel.owner_type == "self")
            .limit(limit))
    ).all()
    for reel in reels:
        data = reel.data or {}
        text = " ".join(str(data.get(k) or "") for k in ("caption", "transcript", "text"))
        if text.strip():
            items.append({"id": reel.id, "format": "reel", "text": text.strip(),
                          "published_at": data.get("timestamp")})
    return items[:limit]


async def refresh_fingerprint_for_user(
    db, redis, user_id, *, refresh_fn=None, settings=None, instant=None,
    cadence_days=None, new_post_threshold=None, force=False,
):
    """F044: refresh one due user; honest skip when evidence/key absent."""
    instant = instant or now()
    settings = settings or get_settings()
    cadence_days = cadence_days or _env_int(
        "V4_FINGERPRINT_CADENCE_DAYS", 30, minimum=1, maximum=365)
    new_post_threshold = new_post_threshold or _env_int(
        "V4_FINGERPRINT_NEW_POST_THRESHOLD", 10, minimum=1, maximum=1000)
    due = await leaders.fingerprint_refresh_due(
        db, user_id, cadence_days=cadence_days,
        new_post_threshold=new_post_threshold, instant=instant,
    )
    if not due["due"] and not force:
        return {"user_id": user_id, "status": "not_due", "refreshed": False, **due}

    # Cooldown: a recent honest skip / repeated failure must not be retried
    # every cron tick; the fingerprint state stays due and is retried after
    # the cooldown (or immediately with force=True from an admin trigger).
    prior = await _record(db, user_id, K_FINGERPRINT_RUN, "scheduled")
    if prior is not None and not force and prior.status in {"skipped", "failed"}:
        last = _parse_dt((prior.payload or {}).get("finished_at"))
        cooldown = _env_int(
            "V4_FINGERPRINT_SKIP_COOLDOWN_HOURS", 24, minimum=1, maximum=720)
        failures = int((prior.payload or {}).get("consecutive_failures") or 0)
        wait_hours = cooldown * (7 if failures >= 3 else 1)
        if last and instant < last + timedelta(hours=wait_hours):
            return {
                "user_id": user_id, "status": "skipped_cooldown", "refreshed": False,
                "previous_outcome": (prior.payload or {}).get("outcome"),
                "retry_after": _iso(last + timedelta(hours=wait_hours)), **due,
            }

    evidence = await _own_evidence_count(db, user_id)
    key_present, provider = _llm_key_present(settings)
    skip_reason = None
    if not evidence["instagram_connected"]:
        skip_reason = "instagram_not_connected"
    elif evidence["total"] == 0:
        skip_reason = "no_own_evidence"
    elif not key_present:
        skip_reason = "llm_key_absent"
    if skip_reason:
        payload = {
            "outcome": f"skipped_{skip_reason}", "reason": skip_reason,
            "evidence": evidence, "llm_provider": provider,
            "llm_key_present": key_present, "due": due,
            "finished_at": _iso(instant), "consecutive_failures": 0,
            "note": "Fingerprint/tone state left due; nothing fabricated.",
        }
        await _upsert_outcome(
            db, user_id, K_FINGERPRINT_RUN, "scheduled",
            status="skipped", origin="creator_owned", payload=payload,
        )
        return {"user_id": user_id, **due, "status": "skipped", "refreshed": False,
                "reason": skip_reason, "evidence": evidence}

    row, token_or_reason = await _claim(
        db, redis, user_id=user_id, kind=K_FINGERPRINT_RUN, key="scheduled",
        instant=instant,
    )
    if row is None:
        return {"user_id": user_id, "status": token_or_reason, "refreshed": False, **due}
    token = token_or_reason
    # Claim lock already released: LLM work happens with no lock held.
    try:
        if refresh_fn is None:
            from app.services.identity import refresh as identity_refresh

            refresh_fn = identity_refresh
        result = refresh_fn(db, user_id)
        if hasattr(result, "__await__"):
            result = await result
    except Exception as exc:
        await db.rollback()
        failures = int((row.payload or {}).get("consecutive_failures") or 0) + 1
        await _finalize(
            db, redis, row, token, status="failed", instant=instant,
            patch={"outcome": "refresh_failed", "error_code": _error_code(exc),
                   "consecutive_failures": failures, "due": due},
        )
        log.warning("v4_fingerprint_refresh_failed", user_id=user_id,
                    error_code=_error_code(exc))
        return {"user_id": user_id, "status": "failed", "refreshed": False,
                "error_code": _error_code(exc), **due}
    fingerprint_hash = None
    if isinstance(result, dict):
        fingerprint_hash = result.get("source_fingerprint") or result.get("fingerprint")
    tone_fp = leaders.build_fingerprint(
        await _own_tone_items(db, user_id), origin="creator_owned")
    recorded = await leaders.record_fingerprint_refresh(
        db, user_id, fingerprint_hash=fingerprint_hash,
        tone_profile={"tone_markers": tone_fp["tone_markers"],
                      "tone_method": tone_fp["tone_method"],
                      "sample_count": tone_fp["sample_count"]},
        source="scheduled_refresh_cron", instant=instant,
    )
    await _finalize(
        db, redis, row, token, status="completed", instant=instant,
        patch={"outcome": "refreshed", "due": due, "evidence": evidence,
               "fingerprint_hash": fingerprint_hash,
               "tone_sample_count": (recorded.get("tone_profile") or {}).get("sample_count"),
               "consecutive_failures": 0,
               "identity_reused": bool(result.get("reused")) if isinstance(result, dict) else None},
    )
    return {"user_id": user_id, "status": "completed", "refreshed": True,
            "recorded": recorded, **due}


async def run_fingerprint_refresh_batch(session_factory, redis, *, limit=None, **kwargs):
    limit = limit or _env_int("V4_FINGERPRINT_BATCH_LIMIT", 50, maximum=1000)
    user_ids = await _batch_user_ids(session_factory, "fingerprint_refresh", limit)
    summary = {"job": BATCH_JOBS["fingerprint_refresh"], "users_checked": len(user_ids),
               "refreshed": 0, "not_due": 0, "skipped": 0, "failed": 0, "locked": 0}
    for user_id in user_ids:
        try:
            async with session_factory() as db:
                result = await refresh_fingerprint_for_user(db, redis, user_id, **kwargs)
        except Exception as exc:  # one bad user never blocks the batch
            log.warning("v4_fingerprint_batch_user_failed", user_id=user_id,
                        error_code=_error_code(exc))
            summary["failed"] += 1
            continue
        status = result["status"]
        if status == "completed":
            summary["refreshed"] += 1
        elif status == "not_due":
            summary["not_due"] += 1
        elif status == "failed":
            summary["failed"] += 1
        elif status in {"already_running", "lock_busy", "queue_unavailable"}:
            summary["locked"] += 1
        else:
            summary["skipped"] += 1
    return summary


# --------------------------------------------------------------------------
# F069 — own-post comment collection (baseline 50 + new posts)
# --------------------------------------------------------------------------


async def collect_own_comments_for_user(
    db, redis, user_id, *, collect_fn=None, settings=None, instant=None,
    post_limit=None, baseline_size=50, new_post_days=7,
):
    """F069: execute scheduled own-post collection descriptors.

    Approved path only: ``CommentService.collect`` (own acquired Reel,
    Apify-gated). Apify off -> explicit unavailable outcome, no fetch.
    """
    instant = instant or now()
    settings = settings or get_settings()
    post_limit = post_limit or _env_int(
        "V4_COMMENT_COLLECTION_POST_LIMIT", 10, maximum=50)
    gate = audience.apify_state(settings)
    plan = await audience.plan_comment_collection(
        db, user_id, baseline_size=baseline_size, new_post_days=new_post_days,
        settings=settings,
    )
    if not gate["apify_effective"]:
        payload = {
            "outcome": "unavailable_apify_disabled", "coverage": "metadata_only",
            "collection_mode": gate["collection_mode"],
            "planned_entries": len(plan["entries"]), "collected": 0,
            "finished_at": _iso(instant),
            "note": "APIFY_ENABLED off or token absent: no collection attempted, "
                    "no direct scraping fallback.",
        }
        await _upsert_outcome(
            db, user_id, K_OWN_COLLECTION_RUN, "latest", status="unavailable",
            origin="creator_owned", payload=payload,
        )
        return {"user_id": user_id, "status": "unavailable", **payload}

    # Consume dispatch descriptors, de-duplicated by post.
    descriptors, seen = [], set()
    for entry in plan["entries"]:
        job = entry.get("job") or {}
        post_id = (job.get("payload") or {}).get("post_id") or entry.get("post_id")
        if entry.get("status") != "scheduled" or job.get("function") != "comments_collect":
            continue
        if not post_id or post_id in seen:
            continue
        seen.add(post_id)
        descriptors.append({**entry, "post_id": post_id})

    collected_events = {
        event.subject_id: event
        for event in (
            await db.scalars(
                select(EngineEvent).where(
                    EngineEvent.user_id == user_id,
                    EngineEvent.kind == "comments_collected",
                )
            )
        ).all()
        if event.subject_id in seen
    }
    min_hours = _env_int("V4_COMMENT_RECOLLECT_MIN_HOURS", 72, minimum=1, maximum=8760)

    def _last_collected(post_id):
        event = collected_events.get(post_id)
        return _parse_dt((event.data or {}).get("last_collected_at")) if event else None

    # Never-collected first, then oldest collection: bounded batches rotate
    # through the baseline instead of re-burning the same posts.
    descriptors.sort(key=lambda e: (_last_collected(e["post_id"]) is not None,
                                    _last_collected(e["post_id"]) or instant))
    results, counts = [], {"collected": 0, "skipped_recent": 0, "held": 0,
                           "failed": 0, "locked": 0}
    attempted = 0
    for entry in descriptors:
        if attempted >= post_limit:
            break
        post_id = entry["post_id"]
        last = _last_collected(post_id)
        if last and instant < last + timedelta(hours=min_hours):
            counts["skipped_recent"] += 1
            results.append({"post_id": post_id, "status": "skipped_recently_collected",
                            "last_collected_at": _iso(last),
                            "coverage": "previously_collected"})
            continue
        attempted += 1
        row, token_or_reason = await _claim(
            db, redis, user_id=user_id, kind=K_OWN_COLLECTION, key=str(post_id)[:200],
            instant=instant,
        )
        if row is None:
            counts["locked"] += 1
            results.append({"post_id": post_id, "status": token_or_reason})
            continue
        token = token_or_reason
        # Claim lock released before the Apify call.
        try:
            if collect_fn is not None:
                result = collect_fn(db, user_id, post_id)
                if hasattr(result, "__await__"):
                    result = await result
            else:
                from app.services.comments import CommentService

                result = await CommentService(db, user_id, redis=redis).collect(post_id)
        except Exception as exc:
            await db.rollback()
            code = _error_code(exc)
            held = code in {"OWN_POST_REQUIRED", "QUEUE_UNAVAILABLE"}
            status = "held" if held else "failed"
            counts[status] += 1
            patch = {
                "outcome": status, "post_id": post_id, "reason": entry.get("reason"),
                "error_code": code, "coverage": "unavailable",
                "note": "Own post not yet acquired as a Reel; collection held, "
                        "nothing scraped." if code == "OWN_POST_REQUIRED" else None,
            }
            await _finalize(db, redis, row, token, status=status,
                            patch=patch, instant=instant)
            results.append({"post_id": post_id, "status": status, "error_code": code})
            continue
        frozen = isinstance(result, dict) and result.get("status") == "frozen_older_than_30_days"
        coverage = (result or {}).get("completeness") if isinstance(result, dict) else None
        patch = {
            "outcome": "frozen_older_than_30_days" if frozen else "collected",
            "post_id": post_id, "reason": entry.get("reason"),
            "previously_collected": bool(entry.get("previously_collected")),
            "imported": (result or {}).get("imported") if isinstance(result, dict) else None,
            "provenance": (result or {}).get("provenance", "apify")
            if isinstance(result, dict) else "apify",
            "coverage": coverage or ("frozen" if frozen else "unknown"),
            "evidence_origin": "creator_owned",
        }
        await _finalize(db, redis, row, token,
                        status="completed", patch=patch, instant=instant)
        counts["collected"] += 1
        results.append({"post_id": post_id, "status": patch["outcome"],
                        "imported": patch["imported"], "coverage": patch["coverage"]})

    remaining = max(0, len(descriptors) - attempted - counts["skipped_recent"])
    summary = {
        "user_id": user_id, "status": "completed" if counts["failed"] == 0 else "partial",
        "coverage": "apify_own_posts", "collection_mode": gate["collection_mode"],
        "planned_entries": len(plan["entries"]),
        "dispatchable_descriptors": len(descriptors),
        "attempted": attempted, "remaining_descriptors": remaining,
        **counts, "results": results,
    }
    await _upsert_outcome(
        db, user_id, K_OWN_COLLECTION_RUN, "latest",
        status=summary["status"], origin="creator_owned",
        payload={**{k: v for k, v in summary.items() if k != "user_id"},
                 "finished_at": _iso(instant)},
    )
    return summary


async def run_own_comment_collection_batch(session_factory, redis, *, limit=None, **kwargs):
    limit = limit or _env_int("V4_COMMENT_COLLECTION_USER_LIMIT", 50, maximum=1000)
    user_ids = await _batch_user_ids(session_factory, "own_comments", limit)
    summary = {"job": BATCH_JOBS["own_comments"], "users_checked": len(user_ids),
               "collected_posts": 0, "unavailable_users": 0, "failed_users": 0}
    for user_id in user_ids:
        try:
            async with session_factory() as db:
                result = await collect_own_comments_for_user(db, redis, user_id, **kwargs)
        except Exception as exc:
            log.warning("v4_own_comments_batch_user_failed", user_id=user_id,
                        error_code=_error_code(exc))
            summary["failed_users"] += 1
            continue
        summary["collected_posts"] += int(result.get("collected") or 0)
        if result["status"] == "unavailable":
            summary["unavailable_users"] += 1
    return summary


# --------------------------------------------------------------------------
# F077 — external leader/trend comment evidence collection
# --------------------------------------------------------------------------


async def _external_scope_check(db, user_id, row):
    """Consent/scope re-validation at execution time. Returns reason|None."""
    payload = row.payload or {}
    origin = payload.get("origin")
    if origin not in {"leader", "trend"}:
        return "invalid_origin"
    if not _POST_ID_RE.match(str(payload.get("external_post_id") or "")):
        return "invalid_external_post_id"
    evidence_id = payload.get("source_evidence_id")
    if evidence_id:
        evidence = await db.scalar(
            select(SourceEvidence).where(
                SourceEvidence.id == evidence_id, SourceEvidence.user_id == user_id)
        )
        if evidence is None:
            return "source_evidence_not_found_or_not_owned"
        lane = (evidence.lane or "").lower()
        if origin not in lane and lane not in {"leader", "trend", "leaders", "trends"}:
            return "origin_lane_mismatch"
    from app.services.foundation_controls import require_processing

    try:
        await require_processing(db, user_id)
    except AppError as exc:
        return f"processing_consent:{exc.code}"
    return None


async def collect_external_comments_for_user(
    db, redis, user_id, *, scrape_fn=None, settings=None, instant=None,
    batch_limit=None, cost_cap_usd=None,
):
    """F077: execute queued leader/trend comment-evidence plans.

    Cost-ledger aware: the recorded estimate must fit the per-run cap
    before any Apify call. Actual cost is recorded only when the provider
    path returns it; otherwise it stays ``None`` (unknown, not zero).
    """
    instant = instant or now()
    settings = settings or get_settings()
    batch_limit = batch_limit or _env_int(
        "V4_EXTERNAL_COMMENT_BATCH_LIMIT", 10, maximum=100)
    if cost_cap_usd is None:
        cost_cap_usd = _env_float(
            "V4_EXTERNAL_COMMENT_COST_CAP_USD",
            float(getattr(settings, "apify_max_charge_usd", 5.0) or 5.0),
            maximum=10000.0,
        )
    gate = audience.apify_state(settings)
    rows = (
        await db.scalars(
            select(CompletionRecord)
            .where(
                CompletionRecord.user_id == user_id,
                CompletionRecord.kind == audience.EXTERNAL_KIND,
                CompletionRecord.status.in_(
                    ["queued_for_worker", "unavailable_metadata_only"]),
            )
            .order_by(CompletionRecord.created_at, CompletionRecord.id)
            .limit(batch_limit)
        )
    ).all()
    if not gate["apify_effective"]:
        return {
            "user_id": user_id, "status": "unavailable",
            "reason": "apify_disabled_or_unconfigured",
            "coverage": "metadata_only", "queued_plans": len(rows),
            "collected": 0,
            "note": "Plans left queued; no fetch attempted, no direct scraping.",
        }
    ledger = await audience.cost_ledger(db, user_id)
    ledger_actual = sum(
        float(bucket.get("actual_usd") or 0) for bucket in ledger["by_origin"].values()
    )
    results, counts = [], {"collected": 0, "held": 0, "failed": 0, "locked": 0}
    estimated_this_run = 0.0
    for plan_row in rows:
        payload = dict(plan_row.payload or {})
        origin = payload.get("origin")
        external_post_id = str(payload.get("external_post_id") or "")
        key = f"{origin}:{external_post_id}"[:200]
        estimate = float(payload.get("estimated_cost_usd") or 0)
        scope_reason = await _external_scope_check(db, user_id, plan_row)
        if scope_reason:
            counts["held"] += 1
            plan_row.status = "held"
            plan_row.payload = {**payload, "held_reason": scope_reason,
                                "held_at": _iso(instant)}
            await db.commit()
            results.append({"origin": origin, "external_post_id": external_post_id,
                            "status": "held", "reason": scope_reason})
            continue
        if estimate > cost_cap_usd or estimated_this_run + estimate > cost_cap_usd:
            counts["held"] += 1
            plan_row.payload = {
                **payload, "held_reason": "estimated_cost_over_cap",
                "cost_cap_usd": cost_cap_usd, "held_at": _iso(instant),
            }
            await db.commit()  # stays queued; a raised cap can release it
            results.append({"origin": origin, "external_post_id": external_post_id,
                            "status": "held", "reason": "estimated_cost_over_cap",
                            "estimated_cost_usd": estimate, "cost_cap_usd": cost_cap_usd})
            continue
        claim, token_or_reason = await _claim(
            db, redis, user_id=user_id, kind=K_EXTERNAL_COLLECTION, key=key,
            origin=plan_row.origin, instant=instant,
        )
        if claim is None:
            counts["locked"] += 1
            results.append({"origin": origin, "external_post_id": external_post_id,
                            "status": token_or_reason})
            continue
        token = token_or_reason
        comment_limit = max(1, min(int(payload.get("comment_limit") or 100), 1000))
        # Claim lock released before the Apify call.
        try:
            if scrape_fn is not None:
                fetched = scrape_fn(db, user_id, origin, external_post_id, comment_limit)
                if hasattr(fetched, "__await__"):
                    fetched = await fetched
            else:
                from app.services.apify import ApifyService

                service = ApifyService(db, user_id, redis)
                fetched = await service.scrape(
                    service.settings.apify_comment_actor,
                    {"directUrls": [f"https://www.instagram.com/p/{external_post_id}/"],
                     "resultsLimit": comment_limit},
                    "comment", comment_limit,
                )
                _cost = getattr(service, "last_scrape_cost_usd", None)
                if _cost is not None:
                    fetched = {"comments": fetched, "actual_cost_usd": _cost}
        except Exception as exc:
            await db.rollback()
            code = _error_code(exc)
            attempts = int((claim.payload or {}).get("attempts") or 1)
            retryable = bool(getattr(exc, "details", {}).get("retry_safe")) \
                if isinstance(exc, AppError) else False
            terminal = attempts >= 3 or not retryable
            counts["failed"] += 1
            await _finalize(
                db, redis, claim, token,
                status="failed" if terminal else "queued", instant=instant,
                patch={"outcome": "collection_failed", "error_code": code,
                       "origin": origin, "external_post_id": external_post_id,
                       "evidence_origin": plan_row.origin},
            )
            fresh = await db.get(CompletionRecord, plan_row.id, populate_existing=True)
            if fresh is not None and fresh.status != "collected":
                fresh.status = "failed" if terminal else "queued_for_worker"
                fresh.payload = {**(fresh.payload or {}), "last_error_code": code,
                                 "last_attempt_at": _iso(instant), "attempts": attempts}
                await db.commit()
            results.append({"origin": origin, "external_post_id": external_post_id,
                            "status": "failed" if terminal else "queued_retry",
                            "error_code": code})
            continue
        if isinstance(fetched, dict):
            comments = fetched.get("comments") or []
            actual_cost = fetched.get("actual_cost_usd")
        else:
            comments, actual_cost = list(fetched or []), None
        # De-duplicate by provider comment id; pseudonyms only, as returned
        # by the approved normaliser. Stored origin-separated, never in the
        # creator-owned CommentRecord table.
        deduped, seen_ids = [], set()
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            cid = str(comment.get("id") or "")
            if cid and cid in seen_ids:
                continue
            seen_ids.add(cid)
            deduped.append({
                "id": cid or None,
                "account_pseudonym": comment.get("account_pseudonym"),
                "text": str(comment.get("text") or "")[:2000],
                "likes": comment.get("likes"),
                "created_at": comment.get("created_at"),
                "creator": bool(comment.get("creator")),
            })
        stored = deduped[:200]
        await _upsert_outcome(
            db, user_id, K_EXTERNAL_COMMENTS, key, status="collected",
            origin=plan_row.origin,
            payload={
                "origin": origin, "external_post_id": external_post_id,
                "evidence_origin": plan_row.origin,
                "source_evidence_id": payload.get("source_evidence_id"),
                "comments": stored, "comments_collected": len(deduped),
                "comments_stored": len(stored),
                "storage_truncated": len(deduped) > len(stored),
                "coverage": "partial" if len(deduped) >= comment_limit else "complete",
                "comment_limit": comment_limit, "collected_at": _iso(instant),
                "identity_storage": "account_scoped_pseudonyms",
            },
        )
        if actual_cost is not None:
            await audience.record_external_evidence_result(
                db, user_id, origin=origin, external_post_id=external_post_id,
                comments_collected=len(deduped), actual_cost_usd=float(actual_cost),
            )
        else:
            # ApifyService.scrape does not return the provider run cost; the
            # usage event it records is the cost record. Ledger actual stays
            # unknown (None), never a fabricated zero.
            fresh = await db.get(CompletionRecord, plan_row.id, populate_existing=True)
            fresh.status = "collected"
            fresh.payload = {
                **(fresh.payload or {}), "comments_collected": len(deduped),
                "actual_cost_usd": None,
                "cost_basis": "actual_unknown_provider_cost_not_returned_by_apify_service",
                "collected_at": _iso(instant),
            }
            await db.commit()
            await _upsert_outcome(
                db, user_id, audience.LEDGER_KIND, key + ":actual", status="actual",
                origin=plan_row.origin,
                payload={"origin": origin, "external_post_id": external_post_id,
                         "estimated_cost_usd": payload.get("estimated_cost_usd"),
                         "actual_cost_usd": None,
                         "cost_basis": "actual_unknown_provider_cost_not_returned",
                         "comments_collected": len(deduped)},
            )
        estimated_this_run += estimate
        counts["collected"] += 1
        await _finalize(
            db, redis, claim, token, status="completed", instant=instant,
            patch={"outcome": "collected", "origin": origin,
                   "external_post_id": external_post_id,
                   "evidence_origin": plan_row.origin,
                   "comments_collected": len(deduped),
                   "actual_cost_usd": actual_cost},
        )
        results.append({"origin": origin, "external_post_id": external_post_id,
                        "status": "collected", "comments_collected": len(deduped),
                        "evidence_origin": plan_row.origin,
                        "actual_cost_usd": actual_cost})
    return {
        "user_id": user_id,
        "status": "completed" if counts["failed"] == 0 else "partial",
        "queued_plans": len(rows), "cost_cap_usd": cost_cap_usd,
        "estimated_cost_this_run_usd": round(estimated_this_run, 6),
        "ledger_actual_usd_before_run": round(ledger_actual, 6),
        **counts, "results": results,
    }


async def run_external_comment_collection_batch(session_factory, redis, *, limit=None, **kwargs):
    limit = limit or _env_int("V4_EXTERNAL_COMMENT_USER_LIMIT", 50, maximum=1000)
    async with session_factory() as db:
        candidate_ids = list(
            (
                await db.scalars(
                    select(CompletionRecord.user_id)
                    .where(
                        CompletionRecord.kind == audience.EXTERNAL_KIND,
                        CompletionRecord.status.in_(
                            ["queued_for_worker", "unavailable_metadata_only"]),
                    )
                    .distinct()
                    .limit(1000)
                )
            ).all()
        )
    user_ids = await _batch_user_ids(
        session_factory, "external_comments", limit, candidate_ids=candidate_ids)
    summary = {"job": BATCH_JOBS["external_comments"], "users_checked": len(user_ids),
               "collected_plans": 0, "unavailable_users": 0, "failed_users": 0}
    for user_id in user_ids:
        try:
            async with session_factory() as db:
                result = await collect_external_comments_for_user(
                    db, redis, user_id, **kwargs)
        except Exception as exc:
            log.warning("v4_external_comments_batch_user_failed", user_id=user_id,
                        error_code=_error_code(exc))
            summary["failed_users"] += 1
            continue
        summary["collected_plans"] += int(result.get("collected") or 0)
        if result["status"] == "unavailable":
            summary["unavailable_users"] += 1
    return summary


# --------------------------------------------------------------------------
# F144 — user-initiated profile analysis live fetch
# --------------------------------------------------------------------------


async def _default_profile_fetch(db, redis, user_id, handle, reel_limit):
    from app.services.apify import ApifyService

    service = ApifyService(db, user_id, redis)
    profile = await service.get_profile(handle)
    reels, reels_error = [], None
    try:
        fetched = await service.get_recent_reels(
            handle, limit=reel_limit, with_transcripts=False)
        reels = [r.model_dump(mode="json") if hasattr(r, "model_dump") else dict(r)
                 for r in fetched]
    except Exception as exc:  # profile-only analysis stays honest
        reels_error = _error_code(exc)
    return {
        "profile": profile.model_dump(mode="json")
        if hasattr(profile, "model_dump") else dict(profile),
        "reels": reels, "reels_error_code": reels_error,
    }


async def execute_profile_analysis(
    db, redis, user_id, analysis_id, *, fetch_fn=None, settings=None, instant=None,
):
    """F144: execute one queued live profile fetch + analysis.

    Consent and rate limit are re-checked at execution; withdrawal during
    the fetch wins over the result. Apify off leaves the row queued with a
    recorded reason until the attempt/age budget is exhausted, then it is
    honestly ``blocked``.
    """
    instant = instant or now()
    settings = settings or get_settings()
    max_attempts = _env_int("V4_PROFILE_ANALYSIS_MAX_ATTEMPTS", 12, maximum=100)
    row = await db.scalar(
        select(CompletionRecord).where(
            CompletionRecord.id == analysis_id,
            CompletionRecord.user_id == user_id,
            CompletionRecord.kind == leaders.K_PROFILE_ANALYSIS,
        )
    )
    if row is None:
        raise AppError("NOT_FOUND", "Profile analysis not found", 404)
    payload = dict(row.payload or {})
    worker = dict(payload.get("worker") or {})
    if row.status == "consent_withdrawn" or not (payload.get("consent") or {}).get("granted"):
        return {"analysis_id": row.id, "status": "consent_withdrawn",
                "executed": False, "reason": "consent_not_granted_at_execution"}
    if row.status in {"completed", "blocked", "failed"}:
        return {"analysis_id": row.id, "status": row.status, "executed": False,
                "reason": "already_terminal"}
    if row.status == "running":
        expires = _parse_dt(worker.get("claim_expires_at"))
        if expires and expires > instant:
            return {"analysis_id": row.id, "status": "already_running", "executed": False}
    if row.status not in {"queued_external_fetch", "running"}:
        return {"analysis_id": row.id, "status": row.status, "executed": False,
                "reason": "not_queued_for_external_fetch"}

    handle = str(payload.get("username") or row.key or "").strip().lstrip("@").lower()
    daily_limit = int((payload.get("rate_limit") or {}).get("limit_per_24h")
                      or leaders.PROFILE_ANALYSIS_DAILY_LIMIT)
    prior = (
        await db.scalars(
            select(CompletionRecord).where(
                CompletionRecord.user_id == user_id,
                CompletionRecord.kind == leaders.K_PROFILE_ANALYSIS,
                CompletionRecord.id != row.id,
            )
        )
    ).all()
    used_before = sum(
        1 for r in prior
        if aware(r.created_at) >= instant - timedelta(hours=24)
        and aware(r.created_at) <= aware(row.created_at)
        and r.status != "consent_withdrawn"
    )
    gate = audience.apify_state(settings)
    terminal_reason = None
    if not leaders.HANDLE_RE.match(handle):
        terminal_reason = "handle_invalid_at_execution"
    elif payload.get("requested_source_path") not in {None, "apify"}:
        terminal_reason = "source_path_not_apify"
    elif used_before >= daily_limit:
        terminal_reason = "rate_limited_at_execution"
    if terminal_reason:
        row.status = "blocked"
        row.payload = {**payload, "analysis": {"reason": terminal_reason, "metrics": None},
                       "worker": {**worker, "last_outcome": "blocked",
                                  "reason": terminal_reason,
                                  "finished_at": _iso(instant)}}
        await db.commit()
        return {"analysis_id": row.id, "status": "blocked", "executed": False,
                "reason": terminal_reason}
    if not gate["apify_effective"]:
        attempts = int(worker.get("attempts") or 0) + 1
        age_hours = (instant - aware(row.created_at)).total_seconds() / 3600
        exhausted = attempts >= max_attempts or age_hours >= 24
        row.status = "blocked" if exhausted else "queued_external_fetch"
        row.payload = {
            **payload,
            "analysis": {"reason": "apify_disabled_or_unconfigured", "metrics": None}
            if exhausted else payload.get("analysis"),
            "worker": {**worker, "attempts": attempts,
                       "last_outcome": "unavailable_apify_disabled",
                       "last_attempt_at": _iso(instant)},
        }
        await db.commit()
        return {"analysis_id": row.id, "status": row.status, "executed": False,
                "reason": "apify_disabled_or_unconfigured", "attempts": attempts}

    # Claim under a short lock, then release it for the external fetch.
    token = uuid.uuid4().hex
    async with _short_lock(redis, f"v4:profile-analysis:{row.id}") as acquired:
        if not acquired:
            return {"analysis_id": row.id, "status": "lock_busy", "executed": False}
        fresh = await db.get(CompletionRecord, row.id, populate_existing=True)
        fresh_worker = dict((fresh.payload or {}).get("worker") or {})
        if fresh.status == "running":
            expires = _parse_dt(fresh_worker.get("claim_expires_at"))
            if expires and expires > instant:
                return {"analysis_id": row.id, "status": "already_running",
                        "executed": False}
        if fresh.status == "consent_withdrawn":
            return {"analysis_id": row.id, "status": "consent_withdrawn",
                    "executed": False}
        attempts = int(fresh_worker.get("attempts") or 0) + 1
        fresh.status = "running"
        fresh.payload = {
            **(fresh.payload or {}),
            "worker": {**fresh_worker, "attempts": attempts, "claim_token": token,
                       "claim_started_at": _iso(instant),
                       "claim_expires_at": _iso(
                           instant + timedelta(seconds=_claim_ttl()))},
        }
        await db.commit()
        payload = dict(fresh.payload or {})
        worker = dict(payload.get("worker") or {})

    reel_limit = _env_int("V4_PROFILE_ANALYSIS_REEL_LIMIT", 12, maximum=50)
    reel_limit = min(reel_limit, int(getattr(settings, "apify_max_results", 50) or 50))
    try:
        if fetch_fn is not None:
            fetched = fetch_fn(db, user_id, handle)
            if hasattr(fetched, "__await__"):
                fetched = await fetched
        else:
            fetched = await _default_profile_fetch(db, redis, user_id, handle, reel_limit)
    except Exception as exc:
        await db.rollback()
        code = _error_code(exc)
        message = str(getattr(exc, "message", exc)).lower()
        retryable = bool(getattr(exc, "details", {}).get("retry_safe")) \
            if isinstance(exc, AppError) else False
        if "private" in message:
            status, reason = "blocked", "private_profile"
        elif "not found" in message:
            status, reason = "blocked", "profile_not_found"
        elif retryable and attempts < 3:
            status, reason = "queued_external_fetch", "provider_retryable_failure"
        else:
            status, reason = "failed", "provider_fetch_failed"
        async with _short_lock(redis, f"v4:profile-analysis:{row.id}") as acquired:
            fresh = await db.get(CompletionRecord, row.id, populate_existing=True)
            if fresh is None or fresh.status == "consent_withdrawn":
                return {"analysis_id": row.id, "status": "consent_withdrawn",
                        "executed": False}
            if (fresh.payload or {}).get("worker", {}).get("claim_token") != token:
                return {"analysis_id": row.id, "status": "superseded", "executed": False}
            fresh.status = status
            fresh.payload = {
                **(fresh.payload or {}),
                "analysis": {"reason": reason, "error_code": code, "metrics": None},
                "worker": {**((fresh.payload or {}).get("worker") or {}),
                           "claim_expires_at": None, "last_outcome": status,
                           "reason": reason, "error_code": code,
                           "finished_at": _iso(instant)},
            }
            await db.commit()
        return {"analysis_id": row.id, "status": status, "executed": True,
                "reason": reason, "error_code": code}

    profile = (fetched or {}).get("profile") or {}
    reels = (fetched or {}).get("reels") or []
    items = [
        {"id": r.get("shortcode") or f"reel-{i}", "format": "reel",
         "text": " ".join(str(r.get(k) or "") for k in ("caption", "transcript")).strip(),
         "published_at": r.get("timestamp")}
        for i, r in enumerate(reels) if isinstance(r, dict)
    ]
    items = [item for item in items if item["text"]]
    analysis = {
        "basis": "apify_public_profile_and_recent_reels" if items
        else "apify_public_profile_only",
        "evidence_origin": "apify_public",
        "profile": {
            "username": profile.get("username") or handle,
            "name": profile.get("name") or "",
            "biography": profile.get("biography") or "",
            "is_private": bool(profile.get("is_private")),
        },
        "metrics": {
            "followers": profile.get("followers"),
            "following": profile.get("following"),
            "media_count": profile.get("media_count"),
            "basis": "provider_reported_at_fetch",
        },
        "fingerprint": leaders.build_fingerprint(items, origin="apify_public")
        if items else None,
        "reels_fetched": len(reels),
        "reels_error_code": (fetched or {}).get("reels_error_code"),
        "fetched_at": _iso(instant),
        "coverage": "public_profile_plus_recent_reels" if items else "public_profile_only",
    }
    async with _short_lock(redis, f"v4:profile-analysis:{row.id}") as acquired:
        fresh = await db.get(CompletionRecord, row.id, populate_existing=True)
        if fresh is None or fresh.status == "consent_withdrawn" or not (
            ((fresh.payload or {}).get("consent") or {}).get("granted")
        ):
            # Withdrawal during the fetch wins; fetched analysis is dropped.
            return {"analysis_id": row.id, "status": "consent_withdrawn",
                    "executed": False, "reason": "consent_withdrawn_during_fetch"}
        if (fresh.payload or {}).get("worker", {}).get("claim_token") != token:
            return {"analysis_id": row.id, "status": "superseded", "executed": False}
        fresh.status = "completed"
        fresh.origin = "apify"
        fresh.payload = {
            **(fresh.payload or {}), "analysis": analysis,
            "evidence_origin": "apify_public", "executed_at": _iso(instant),
            "worker": {**((fresh.payload or {}).get("worker") or {}),
                       "claim_expires_at": None, "last_outcome": "completed",
                       "finished_at": _iso(instant)},
        }
        await db.commit()
    return {"analysis_id": row.id, "status": "completed", "executed": True,
            "analysis": analysis}


async def run_profile_analysis_batch(session_factory, redis, *, limit=None, **kwargs):
    limit = limit or _env_int("V4_PROFILE_ANALYSIS_BATCH_LIMIT", 20, maximum=200)
    instant = kwargs.get("instant") or now()
    async with session_factory() as db:
        rows = (
            await db.scalars(
                select(CompletionRecord)
                .where(
                    CompletionRecord.kind == leaders.K_PROFILE_ANALYSIS,
                    CompletionRecord.status.in_(["queued_external_fetch", "running"]),
                )
                .order_by(CompletionRecord.created_at, CompletionRecord.id)
                .limit(limit)
            )
        ).all()
        targets = [(row.user_id, row.id) for row in rows]
    summary = {"job": BATCH_JOBS["profile_analysis"], "queued_checked": len(targets),
               "completed": 0, "blocked": 0, "failed": 0, "still_queued": 0,
               "checked_at": _iso(instant)}
    for user_id, analysis_id in targets:
        try:
            async with session_factory() as db:
                result = await execute_profile_analysis(
                    db, redis, user_id, analysis_id, **kwargs)
        except Exception as exc:
            log.warning("v4_profile_analysis_batch_failed", analysis_id=analysis_id,
                        error_code=_error_code(exc))
            summary["failed"] += 1
            continue
        status = result["status"]
        if status == "completed":
            summary["completed"] += 1
        elif status == "blocked":
            summary["blocked"] += 1
        elif status == "failed":
            summary["failed"] += 1
        else:
            summary["still_queued"] += 1
    return summary


# --------------------------------------------------------------------------
# status / enqueue helpers for the API router
# --------------------------------------------------------------------------


async def worker_status(db, user_id=None):
    kinds = [K_FINGERPRINT_RUN, K_OWN_COLLECTION, K_OWN_COLLECTION_RUN,
             K_EXTERNAL_COLLECTION, K_EXTERNAL_COMMENTS,
             audience.EXTERNAL_KIND, leaders.K_PROFILE_ANALYSIS]
    stmt = (
        select(CompletionRecord.kind, CompletionRecord.status, func.count())
        .where(CompletionRecord.kind.in_(kinds))
        .group_by(CompletionRecord.kind, CompletionRecord.status)
    )
    if user_id:
        stmt = stmt.where(CompletionRecord.user_id == user_id)
    counts: dict[str, dict[str, int]] = {}
    for kind, status, count in (await db.execute(stmt)).all():
        counts.setdefault(kind, {})[status] = int(count)
    settings = get_settings()
    return {
        "scope": "user" if user_id else "global",
        "counts": counts,
        "apify": audience.apify_state(settings),
        "batch_jobs": BATCH_JOBS,
        "user_jobs": USER_JOBS,
        "lock_policy": "short claim locks only; never held during external/LLM calls",
    }


async def enqueue_worker_job(redis, function_name, *args, job_id):
    if redis is None:
        raise AppError("QUEUE_UNAVAILABLE", "Worker queue is unavailable", 503)
    job = await redis.enqueue_job(function_name, *args, _job_id=job_id)
    return {
        "function": function_name, "job_id": job_id,
        "status": "queued" if job is not None else "already_queued",
    }
