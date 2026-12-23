from collections import Counter
from statistics import correlation, mean, median

from app.schemas.normalized import ProfileNormalized, ReelNormalized


def _hook_text(reel: ReelNormalized, limit: int = 220) -> str | None:
    source = reel.transcript or reel.caption
    if not source:
        return None
    first = source.splitlines()[0].strip()
    if not first:
        return None
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def metrics(reels: list[ReelNormalized], followers: int | None = None) -> dict:
    view_metric_source = (
        "play_count" if any(r.play_count is not None for r in reels) else "view_count"
    )

    def views(r):
        return getattr(r, view_metric_source)

    def stats(values):
        values = [v for v in values if v is not None]
        return {
            "average": mean(values) if values else None,
            "median": median(values) if values else None,
            "observations": len(values),
        }

    ranked = sorted([r for r in reels if views(r) is not None], key=lambda r: views(r))
    pairs = [
        (r.duration, views(r)) for r in reels if r.duration is not None and views(r) is not None
    ]
    corr = None
    if len(pairs) >= 3:
        try:
            corr = correlation([p[0] for p in pairs], [p[1] for p in pairs])
        except Exception:
            pass  # Constant samples have no defined correlation.
    dates = sorted([r.timestamp for r in reels if r.timestamp])
    gaps = [(b - a).total_seconds() / 86400 for a, b in zip(dates, dates[1:])]
    engagement = [r for r in reels if r.likes_count is not None and r.comments_count is not None]
    view_rates = [
        ((r.likes_count or 0) + (r.comments_count or 0)) / views(r) * 100
        for r in engagement
        if views(r) and views(r) > 0
    ]
    follower_rates = (
        [((r.likes_count or 0) + (r.comments_count or 0)) / followers * 100 for r in engagement]
        if followers and followers > 0
        else []
    )
    return {
        "reels_count": len(reels),
        "view_metric_source": view_metric_source,
        "views": stats([views(r) for r in reels]),
        "likes": stats([r.likes_count for r in reels]),
        "comments": stats([r.comments_count for r in reels]),
        "engagement_by_views_percent": stats(view_rates),
        "engagement_by_followers_percent": stats(follower_rates),
        "best_reel": ranked[-1].shortcode if ranked else None,
        "worst_reel": ranked[0].shortcode if ranked else None,
        "duration_views_correlation": corr,
        "duration_views_observations": len(pairs),
        "posting_interval_days": stats(gaps),
        "observed_posts_per_week": 7 / mean(gaps) if gaps and mean(gaps) > 0 else None,
        "top_hashtags": Counter(h for r in reels for h in r.hashtags).most_common(10),
        "top_music": Counter(
            r.music.song_name for r in reels if r.music and r.music.song_name
        ).most_common(10),
        "caption_length": stats([len(r.caption) for r in reels]),
        "hooks": [{"shortcode": r.shortcode, "text": _hook_text(r)} for r in reels],
        "limitations": [
            "Rates exclude reels with hidden or missing likes/comments.",
            "Posting cadence describes this sample, not the account lifetime.",
            "Correlation is observational and is not evidence of causation.",
            "Views comparisons use one consistent counter; missing counters are omitted rather than mixed.",
        ],
    }


def profile_metrics(profile: ProfileNormalized):
    return {
        "followers_following_ratio": profile.followers / profile.following
        if profile.followers is not None and profile.following
        else None,
        "bio_character_count": len(profile.biography),
        "has_bio": bool(profile.biography.strip()),
        "has_link_in_bio": bool(profile.external_url),
        "account_age_days": None,
        "limitations": [
            "Account creation date is unavailable; age is not inferred from the sampled reels."
        ],
    }
