"""Explicit metric identities. Unknown counters/denominators never become zero."""

from app.services.operations import finite_nonnegative

COUNTERS = {
    "play_count": "Provider-reported plays; not interchangeable with views or unique reach.",
    "view_count": "Provider-reported views under the source definition; not unique reach.",
    "reach": "Provider-reported unique accounts reached.",
    "impressions": "Provider-reported total impressions; not unique accounts.",
    "likes_count": "Observed likes at the observation time.",
    "comments_count": "Observed comments at the observation time.",
    "saves_count": "Observed saves at the observation time; no slide attribution.",
    "shares_count": "Observed shares at the observation time.",
    "followers_count": "Account follower stock at the observation time; not post-attributed follows.",
    "profile_visits": "Visits only when directly returned for the explicitly recorded scope.",
}
RATES = {
    "save_rate_by_reach": ("saves_count", "reach"),
    "share_rate_by_reach": ("shares_count", "reach"),
    "comment_rate_by_reach": ("comments_count", "reach"),
    "like_rate_by_reach": ("likes_count", "reach"),
}


def measurement_registry():
    return {
        "version": "measurement-v1",
        "platform": "instagram",
        "formats": ["reel", "carousel", "static", "story"],
        "observation_basis": "provider_counter_at_recorded_observation_time",
        "source_compatibility": "exact_recorded_provider_definition_and_checkpoint",
        "counters": COUNTERS,
        "rates": {
            key: {"numerator": pair[0], "denominator": pair[1], "unit": "fraction"}
            for key, pair in RATES.items()
        },
        "missing_value": None,
        "comparability": [
            "same_account",
            "same_format",
            "same_metric_definition",
            "same_checkpoint",
            "compatible_provenance",
        ],
        "confidence": "uncalibrated_until_evaluated",
        "inferred_metrics": False,
    }


def observed_rates(metrics):
    result = {}
    for key, (numerator, denominator) in RATES.items():
        a, b = metrics.get(numerator), metrics.get(denominator)
        valid = finite_nonnegative(a) and finite_nonnegative(b) and b > 0
        result[key] = {
            "value": a / b if valid else None,
            "numerator": numerator,
            "denominator": denominator,
            "reason": None if valid else "missing_or_zero_denominator_or_missing_counter",
        }
    return result


def comparable_metrics(baseline, metrics, checkpoint, provenance=None):
    baseline = baseline.get("references", {}).get(checkpoint, baseline)
    if provenance is not None and baseline.get("provenance") != provenance:
        return []
    if not baseline.get("maturity_known") or baseline.get("checkpoint") != checkpoint:
        return []
    reference = baseline.get("metrics", {})
    return [
        key
        for key, value in metrics.items()
        if key in COUNTERS
        and finite_nonnegative(value)
        and isinstance(reference.get(key), dict)
        and finite_nonnegative(reference[key].get("median"))
        and finite_nonnegative(reference[key].get("sample_count"))
        and reference[key]["sample_count"] > 0
    ]
