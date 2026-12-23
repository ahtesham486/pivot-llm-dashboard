"""Bind model interpretations to exact acquired observations."""

from app.core.errors import AppError

SERVER_REEL_FIELDS = {
    "title",
    "description",
    "views",
    "likes",
    "comments",
    "shares",
    "duration_seconds",
    "transcript_available",
    "rank_in_sample",
    "view_metric_source",
}


def bind_analysis_fields(output, payload):
    if not isinstance(output, dict):
        return output
    targets = list(payload.get("reels") or [])
    for leader in payload.get("influencers") or []:
        targets.extend(leader.get("reels") or [])
    sources = {row["shortcode"]: row for row in targets if row.get("shortcode")}
    for row in output.get("reel_breakdowns") or []:
        if not isinstance(row, dict) or row.get("shortcode") not in sources:
            continue
        source = sources[row["shortcode"]]
        row["title"] = source.get("title") or source.get("caption", "").split("\n", 1)[0][:180]
        row["description"] = source.get("caption", "")
        row["transcript_available"] = bool(source.get("transcript"))
    return output


def lock_analysis(analysis, payload):
    reels = list(payload.get("reels") or [])
    for influencer in payload.get("influencers") or []:
        reels.extend(influencer.get("reels") or [])
    if not reels:
        return analysis
    by_code = {r["shortcode"]: r for r in reels}
    actual = [r.shortcode for r in analysis.reel_breakdowns]
    if len(actual) != len(set(actual)) or set(actual) != set(by_code):
        raise AppError(
            "ANALYSIS_COVERAGE", "Every acquired Reel must have exactly one analysis entry", 502
        )

    preferred = (
        "play_count" if any(r.get("play_count") is not None for r in reels) else "view_count"
    )

    def views(row):
        return row.get(preferred)

    ranked = sorted(
        [code for code in by_code if views(by_code[code]) is not None],
        key=lambda code: (views(by_code[code]), code),
        reverse=True,
    )
    for row in analysis.reel_breakdowns:
        source = by_code[row.shortcode]
        row.views = views(source)
        row.likes, row.comments, row.shares = (
            source.get("likes_count"),
            source.get("comments_count"),
            source.get("shares_count"),
        )
        row.duration_seconds = source.get("duration")
        row.transcript_available = bool(source.get("transcript"))
        row.rank_in_sample = ranked.index(row.shortcode) + 1 if row.shortcode in ranked else None
        row.view_metric_source = preferred if views(source) is not None else "unavailable"
        row.description = source.get("caption", "")
    return analysis
