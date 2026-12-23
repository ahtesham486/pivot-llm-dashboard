"""Reproducible offline evaluation; live experiments stay opt-in and gated."""

import hashlib
import random

from app.core.errors import AppError


def blind_preference_test(votes, seed=0, iterations=5000):
    if len(votes) < 200 or any(v not in {"engine", "generic", "tie"} for v in votes):
        raise AppError("BENCHMARK_SAMPLE", "Supply at least 200 blinded paired votes", 422)
    # Ties conservatively count as non-wins, explicitly disclosed.
    values = [1 if vote == "engine" else 0 for vote in votes]
    rng = random.Random(seed)
    n = len(values)
    boot = sorted(sum(rng.choices(values, k=n)) / n for _ in range(iterations))
    win_rate = sum(values) / n
    lower = boot[int(0.025 * (iterations - 1))]
    upper = boot[int(0.975 * (iterations - 1))]
    return {
        "pairs": n,
        "engine_win_rate": win_rate,
        "bootstrap_95_interval": [lower, upper],
        "passes": win_rate >= 0.60 and lower > 0.50,
        "seed": seed,
        "iterations": iterations,
        "tie_policy": "non_win",
        "causal_uplift_claim": False,
    }


def deterministic_assignment(account_id, day, lane, *, authorized=False):
    if lane not in {"leader", "trend"} or not authorized:
        return {"assigned": False, "reason": "off_until_authorized_or_ineligible_lane"}
    bucket = (
        int(hashlib.sha256(f"live-test-v1:{account_id}:{day}:{lane}".encode()).hexdigest()[:12], 16)
        / 16**12
    )
    return {
        "assigned": bucket < 0.05,
        "arm": "generic" if bucket < 0.05 else "engine",
        "probability": 0.05,
        "requires_itt_capture": True,
    }


def exploration_choice(account_id, day, candidates):
    eligible = [
        c
        for c in candidates
        if c["lane"] in {"leader", "trend"}
        and c.get("untested")
        and c.get("negative_evidence_checked")
        and not c.get("known_negative")
        and c.get("lane_best_score", 0) > 0
        and c["score"] >= 0.70 * c["lane_best_score"]
    ]
    draw = (
        int(hashlib.sha256(f"exploration-v1:{account_id}:{day}".encode()).hexdigest()[:12], 16)
        / 16**12
    )
    return (
        min(
            eligible,
            key=lambda c: hashlib.sha256(f"{account_id}:{day}:{c['id']}".encode()).hexdigest(),
        )
        if eligible and draw < 0.33
        else None
    )
