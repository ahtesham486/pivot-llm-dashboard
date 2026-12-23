import pytest

from app.schemas.normalized import normalize_reel
from app.services.metrics import metrics


def test_metrics_missing_values_are_not_zero():
    reels = [
        normalize_reel(
            {"shortCode": "A", "videoPlayCount": 100, "likesCount": 10, "commentsCount": 2}
        ),
        normalize_reel(
            {"shortCode": "B", "videoPlayCount": 300, "likesCount": -1, "commentsCount": 4}
        ),
    ]
    result = metrics(reels, 200)
    assert result["views"]["average"] == 200
    assert result["likes"]["average"] == 10
    assert result["engagement_by_views_percent"]["average"] == pytest.approx(12)
    assert result["engagement_by_followers_percent"]["average"] == pytest.approx(6)
    assert result["best_reel"] == "B"
    assert metrics([])["views"]["average"] is None


def test_zero_views_and_constant_duration():
    reels = [
        normalize_reel(
            {
                "shortCode": str(i),
                "videoPlayCount": 0,
                "videoDuration": 10,
                "likesCount": 0,
                "commentsCount": 0,
            }
        )
        for i in range(3)
    ]
    result = metrics(reels, 0)
    assert result["engagement_by_views_percent"]["observations"] == 0
    assert result["duration_views_correlation"] is None
