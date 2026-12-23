"""Provider-reported usage only; unknown prices are never counted as zero-cost calls."""

import math
from collections import Counter


def finite_nonnegative(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def usage_summary(calls):
    latencies, costs = [], []
    tokens = 0
    missing_tokens = 0
    by_model: Counter[str] = Counter()
    for row in calls:
        by_model[row.model] += 1
        usage = row.usage
        if finite_nonnegative(usage.get("latency_ms")):
            latencies.append(usage["latency_ms"])
        if finite_nonnegative(usage.get("cost")):
            costs.append(usage["cost"])
        if finite_nonnegative(usage.get("total_tokens")):
            tokens += usage["total_tokens"]
        else:
            missing_tokens += 1
    latencies.sort()

    def percentile(p):
        return latencies[max(0, math.ceil(p * len(latencies)) - 1)] if latencies else None

    return {
        "attempts": len(calls),
        "successful_outputs": sum(bool(row.success) for row in calls),
        "reported_tokens": tokens,
        "calls_missing_token_usage": missing_tokens,
        "reported_cost_usd": round(sum(costs), 8),
        "priced_calls": len(costs),
        "unpriced_calls": len(calls) - len(costs),
        "latency_ms": {
            "p50": percentile(0.50),
            "p95": percentile(0.95),
            "observations": len(latencies),
            "scope": "model request including transport retries; excludes queue time",
        },
        "model_attempt_counts": dict(by_model),
        "all_in_cost_known": False,
        "limitations": [
            "Apify/storage/shared corpus/infrastructure costs are not included.",
            "Older calls without latency data do not enter percentiles.",
        ],
    }
