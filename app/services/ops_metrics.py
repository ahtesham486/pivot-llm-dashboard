"""Bounded in-process metrics (cache hit rate, LLM latency/tokens).

Fixed-size counters only — no per-user/per-request growth, so this cannot
leak memory over weeks of uptime. Durable history stays in llm_calls.
"""

import threading
from collections import defaultdict

_lock = threading.Lock()
_counters: dict[str, int] = defaultdict(int)
_latency: dict[str, list[float]] = defaultdict(lambda: [0.0, 0])  # sum, n


def inc(name: str, amount: int = 1) -> None:
    with _lock:
        _counters[name] += amount


def observe_latency(name: str, ms: float) -> None:
    with _lock:
        slot = _latency[name]
        slot[0] += ms
        slot[1] += 1


def snapshot() -> dict:
    with _lock:
        counters = dict(_counters)
        latency = {
            k: {"avg_ms": round(v[0] / v[1], 1) if v[1] else None, "count": int(v[1])}
            for k, v in _latency.items()
        }
    hits = counters.get("llm_cache_hit", 0)
    misses = counters.get("llm_cache_miss", 0)
    total = hits + misses
    d_hit = counters.get("daily3_package_hit", 0)
    d_total = d_hit + counters.get("daily3_package_miss", 0)
    return {
        "counters": counters,
        "latency": latency,
        "llm_cache_hit_rate": round(hits / total, 4) if total else None,
        "daily3_cache_hit_rate": round(d_hit / d_total, 4) if d_total else None,
        "sla": sla_snapshot(),
    }


def reset() -> None:  # tests
    with _lock:
        _counters.clear()
        _latency.clear()
        _job_samples.clear()


# --- SLA / job timing (client targets) ---------------------------------------
# sync freshness 15 min; 95% of post analysis < 5 min; 95% of Daily 3 < 3 min.
SLA_TARGETS = {
    "sync": {"p95_seconds": 15 * 60, "percentile": 95},
    "analysis": {"p95_seconds": 5 * 60, "percentile": 95},
    "daily3": {"p95_seconds": 3 * 60, "percentile": 95},
}
_JOB_KINDS = tuple(SLA_TARGETS)
_MAX_SAMPLES = 1000  # bounded ring per kind; durable history stays in DB rows
_job_samples: dict[str, list[float]] = defaultdict(list)


def percentile(values, pct: float = 95) -> float | None:
    """Pure nearest-rank percentile; None for an empty sample."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    rank = max(1, -(-len(ordered) * pct // 100))  # ceil(n * pct / 100)
    return ordered[min(int(rank), len(ordered)) - 1]


def record_job_timing(kind: str, seconds: float) -> None:
    """Record one sync/analysis/daily3 duration (seconds) for SLA reporting."""
    if kind not in SLA_TARGETS or seconds is None or seconds < 0:
        return
    with _lock:
        samples = _job_samples[kind]
        samples.append(float(seconds))
        del samples[:-_MAX_SAMPLES]
    observe_latency(f"job_{kind}", float(seconds) * 1000)


def sla_snapshot() -> dict:
    """Per-kind p95 vs target; honest ``no_data`` when nothing recorded."""
    with _lock:
        samples = {k: list(v) for k, v in _job_samples.items()}
    report = {}
    for kind, target in SLA_TARGETS.items():
        values = samples.get(kind, [])
        p95 = percentile(values, target["percentile"])
        report[kind] = {
            "samples": len(values),
            "p95_seconds": round(p95, 3) if p95 is not None else None,
            "target_p95_seconds": target["p95_seconds"],
            "within_target": (p95 <= target["p95_seconds"]) if p95 is not None else None,
            "status": "measured" if values else "no_data",
        }
    return report
