"""Exact-match LLM response cache + evidence fingerprints + Daily 3 package cache.

Cache key = sha256(task | model | prompt_version | evidence_fingerprint |
schema_version). The evidence fingerprint hashes the *prepared* input data
(plus memory) canonically, so identical evidence hits and materially changed
evidence misses — freshness is inherent, never time-guessed. Redis holds a
short-TTL copy; Postgres holds the long window (ANALYSIS_REUSE_DAYS).
A hit returns the stored structured output with no provider call.
"""

import hashlib
import json
from datetime import timedelta

import structlog
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.models.entities import now
from app.models.platform import DailyPackageCache, LLMResponseCache
from app.services import ops_metrics

log = structlog.get_logger()


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))


def fingerprint(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def cache_key(task: str, model: str, prompt_version: str, evidence_fp: str, schema_version: str) -> str:
    return hashlib.sha256(
        "|".join([task, model, prompt_version, evidence_fp, schema_version]).encode()
    ).hexdigest()


async def cache_get(db, redis, key: str) -> dict | None:
    s = get_settings()
    if not s.llm_cache_enabled:
        return None
    if redis is not None:
        try:
            raw = await redis.get(f"llmcache:{key}")
            if raw:
                ops_metrics.inc("llm_cache_hit")
                ops_metrics.inc("llm_cache_hit_redis")
                return json.loads(raw)
        except Exception:
            pass  # cache is an optimization; Redis failure must not fail work
    row = await db.scalar(select(LLMResponseCache).where(LLMResponseCache.cache_key == key))
    if row is None or row.expires_at <= now():
        ops_metrics.inc("llm_cache_miss")
        return None
    row.hits = (row.hits or 0) + 1
    row.last_hit_at = now()
    await db.commit()
    ops_metrics.inc("llm_cache_hit")
    ops_metrics.inc("llm_cache_hit_postgres")
    if redis is not None:
        try:
            await redis.set(
                f"llmcache:{key}",
                canonical(row.result),
                ex=s.llm_cache_redis_ttl_seconds,
            )
        except Exception:
            pass
    return row.result


async def cache_put(db, redis, key, *, user_id, task, model, prompt_version, evidence_fp, result: dict):
    s = get_settings()
    if not s.llm_cache_enabled:
        return
    encoded = canonical(result)
    if len(encoded.encode()) > s.llm_cache_max_result_bytes:
        ops_metrics.inc("llm_cache_skip_oversize")
        return
    expires = now() + timedelta(days=s.analysis_reuse_days)
    row = await db.scalar(select(LLMResponseCache).where(LLMResponseCache.cache_key == key))
    if row is None:
        row = LLMResponseCache(cache_key=key)
        db.add(row)
    row.user_id = user_id
    row.task = task
    row.model = model
    row.prompt_version = prompt_version
    row.evidence_fingerprint = evidence_fp
    row.result = result
    row.expires_at = expires
    await db.commit()
    if redis is not None:
        try:
            await redis.set(f"llmcache:{key}", encoded, ex=s.llm_cache_redis_ttl_seconds)
        except Exception:
            pass
    ops_metrics.inc("llm_cache_store")


async def prune_expired(db) -> dict:
    """Housekeeping: expired LLM cache + old Daily packages (bounded growth)."""
    s = get_settings()
    cutoff_pkg = now() - timedelta(days=s.daily_package_retention_days)
    r1 = await db.execute(delete(LLMResponseCache).where(LLMResponseCache.expires_at <= now()))
    r2 = await db.execute(
        delete(DailyPackageCache).where(DailyPackageCache.generated_at <= cutoff_pkg)
    )
    await db.commit()
    return {"llm_cache_deleted": r1.rowcount or 0, "daily_packages_deleted": r2.rowcount or 0}


# --- Daily 3 package cache ---------------------------------------------------


async def daily_package_get(db, user_id: str, account_key: str, day) -> DailyPackageCache | None:
    return await db.scalar(
        select(DailyPackageCache).where(
            DailyPackageCache.user_id == user_id,
            DailyPackageCache.account_key == account_key,
            DailyPackageCache.day == day,
        )
    )


async def daily_package_latest_before(db, user_id: str, account_key: str, day):
    return await db.scalar(
        select(DailyPackageCache)
        .where(
            DailyPackageCache.user_id == user_id,
            DailyPackageCache.account_key == account_key,
            DailyPackageCache.day < day,
        )
        .order_by(DailyPackageCache.day.desc())
        .limit(1)
    )


async def daily_package_put(db, user_id, account_key, day, *, fp, lane_fps, package):
    row = await daily_package_get(db, user_id, account_key, day)
    if row is None:
        row = DailyPackageCache(user_id=user_id, account_key=account_key, day=day)
        db.add(row)
    row.fingerprint = fp
    row.lane_fingerprints = lane_fps or {}
    row.package = package
    row.generated_at = now()
    row.updated_at = now()
    await db.commit()
    return row


def lane_reuse_decision(previous_lane_fps: dict, current_lane_fps: dict) -> dict:
    """Which lanes may be reused verbatim vs must regenerate.

    A lane is reusable only when its evidence fingerprint is unchanged.
    """
    lanes = sorted(set(previous_lane_fps) | set(current_lane_fps))
    return {
        lane: (
            "reuse"
            if previous_lane_fps.get(lane)
            and previous_lane_fps.get(lane) == current_lane_fps.get(lane)
            else "regenerate"
        )
        for lane in lanes
    }
