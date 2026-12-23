"""Area D existing-code fixes (23 Dec 2026 backend gaps audit).

Comments 400 cap + balanced sampling, retention/disconnect policy,
planner TikTok platform, trends identity fields, TikTok/SMTP settings,
SLA job metrics, Daily 3 objective ranking effect, brand pitch gate.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.schemas.engine import PlanInput, SlotPatchInput
from app.services import ops_metrics
from app.services.comments import COMMENT_HARD_CAP, balanced_comment_sample
from app.services.engine_policy import format_scores, trend_identity_fields
from app.services.privacy import (
    RETENTION_POLICY,
    disconnect_deletion_plan,
    disconnect_platform_data,
    retention_cutoffs,
)

PLAN = {
    "start_date": "2026-12-28",
    "end_date": "2027-01-03",
    "publishing_days": [0, 2, 4],
    "quantities": {"reel": 3},
}


# --- 1. Comments spec --------------------------------------------------------


def test_comment_limit_default_and_hard_cap():
    assert Settings().comment_collection_limit == 400
    assert Settings(comment_collection_limit=250).comment_collection_limit == 250
    with pytest.raises(ValidationError):
        Settings(comment_collection_limit=401)


def _comments(n=1000):
    return [
        {"id": str(i), "likes": i, "created_at": f"2026-12-{(i % 28) + 1:02d}T{i:06d}"}
        for i in range(n)
    ]


def test_balanced_sample_caps_400_deterministic_and_balanced():
    comments = _comments()
    first = balanced_comment_sample(comments, "post-a")
    assert len(first) == len({c["id"] for c in first}) == 400
    assert first == balanced_comment_sample(list(reversed(comments)), "post-a")
    ids = {c["id"] for c in first}
    # Highly-liked slice: the top-liked comment is always in.
    assert "999" in ids
    # Not simply the 400 most-liked: stable remainder reaches low-like ids.
    assert any(int(i) < 100 for i in ids)


def test_balanced_sample_excludes_creator_hidden_spam_and_respects_limit():
    comments = _comments(50)
    comments[0]["creator"] = True
    comments[1]["hidden"] = True
    comments[2]["spam"] = True
    sample = balanced_comment_sample(comments, "post-a", limit=10_000)
    ids = {c["id"] for c in sample}
    assert not {"0", "1", "2"} & ids
    assert len(sample) == 47  # hard cap does not invent rows
    assert len(balanced_comment_sample(_comments(), "s", limit=40)) == 40
    assert COMMENT_HARD_CAP == 400


# --- 2. Retention / disconnect ----------------------------------------------


def test_retention_policy_constants_and_cutoffs():
    assert RETENTION_POLICY == {
        "raw_media_days": 30,
        "identifiable_comments_days": 90,
        "draft_reviews_days": 30,
    }
    instant = datetime(2026, 12, 23, tzinfo=UTC)
    cutoffs = retention_cutoffs(instant)
    assert cutoffs["raw_media"] == instant - timedelta(days=30)
    assert cutoffs["identifiable_comments"] == instant - timedelta(days=90)
    assert cutoffs["draft_reviews"] == instant - timedelta(days=30)


def test_disconnect_plan_deletes_platform_preserves_user_work():
    plan = disconnect_deletion_plan()
    assert "InstagramAccount" in plan["delete"]
    assert "CommentRecord" in plan["delete"]
    assert "ContentIdea" in plan["preserve"]
    assert not set(plan["delete"]) & set(plan["preserve"])


async def test_disconnect_platform_data_only_deletes_platform_tables():
    deleted_tables = []

    class FakeDB:
        async def execute(self, stmt):
            deleted_tables.append(stmt.table.name)

        async def commit(self):
            pass

    plan = await disconnect_platform_data(FakeDB(), "user-1")
    assert "instagram_accounts" in deleted_tables
    assert "comment_records" in deleted_tables
    assert "content_ideas" not in deleted_tables
    assert plan["preserve"]


# --- 3. Planner platforms ----------------------------------------------------


def test_planner_accepts_instagram_and_tiktok_and_legacy_default():
    assert PlanInput(**PLAN).platforms == ["instagram"]
    both = PlanInput(**PLAN, platforms=["instagram", "tiktok"])
    assert both.platforms == ["instagram", "tiktok"]
    assert PlanInput(**PLAN, platforms=["tiktok"]).platforms == ["tiktok"]
    assert SlotPatchInput(platforms=["tiktok", "instagram"]).platforms == [
        "tiktok",
        "instagram",
    ]


def test_planner_rejects_duplicate_or_unknown_platforms():
    with pytest.raises(ValidationError):
        PlanInput(**PLAN, platforms=["tiktok", "tiktok"])
    with pytest.raises(ValidationError):
        PlanInput(**PLAN, platforms=["instagram", "tiktok", "instagram"])
    with pytest.raises(ValidationError):
        SlotPatchInput(platforms=["youtube"])


# --- 4. Trends identity fields ----------------------------------------------


def test_trend_identity_from_source_data():
    fields = trend_identity_fields(
        {
            "caption": "Morning routine that works",
            "owner_id": 42,
            "source_url": "https://www.instagram.com/reel/abc/",
            "thumbnail_url": "https://cdn.example/t.jpg",
        }
    )
    assert fields["title"] == "Morning routine that works"
    assert fields["author"] == "42"
    assert fields["platform"] == "instagram"
    assert fields["url"] == "https://www.instagram.com/reel/abc/"
    assert fields["thumbnail"] == "https://cdn.example/t.jpg"
    assert fields["missing_fields"] == []


def test_trend_identity_missing_fields_are_null_not_invented():
    fields = trend_identity_fields({"topic": "fitness"})
    assert fields["title"] is None and fields["author"] is None
    assert fields["platform"] is None and fields["url"] is None
    assert fields["thumbnail"] is None
    assert set(fields["missing_fields"]) == {
        "title",
        "author",
        "platform",
        "url",
        "thumbnail",
    }
    tiktok = trend_identity_fields({"url": "https://www.tiktok.com/@x/video/1"})
    assert tiktok["platform"] == "tiktok"


# --- 5. TikTok / SMTP settings ----------------------------------------------


def test_tiktok_and_smtp_settings_exist_with_secret_types():
    settings = Settings()
    assert settings.tiktok_client_key == ""
    assert settings.tiktok_api_base_url == "https://open.tiktokapis.com/v2"
    assert settings.tiktok_redirect_uri.endswith("/tiktok/callback")
    assert settings.smtp_port == 587
    # Secrets are SecretStr: repr never leaks the value.
    secret = Settings(tiktok_client_secret="shh", smtp_password="shh2")
    assert "shh" not in repr(secret.tiktok_client_secret)
    assert "shh2" not in repr(secret.smtp_password)


def test_env_example_has_placeholders_without_secrets():
    text = (Path(__file__).parent.parent / ".env.example").read_text()
    for key in (
        "TIKTOK_CLIENT_KEY=",
        "TIKTOK_CLIENT_SECRET=",
        "TIKTOK_REDIRECT_URI=",
        "TIKTOK_API_BASE_URL=",
        "SMTP_HOST=",
        "SMTP_PORT=",
        "SMTP_FROM=",
        "SMTP_USERNAME=",
        "SMTP_PASSWORD=",
    ):
        assert key in text
    assert "SMTP_PASSWORD=\n" in text and "TIKTOK_CLIENT_SECRET=\n" in text


# --- 6. SLA / job metrics ----------------------------------------------------


def test_percentile_nearest_rank():
    assert ops_metrics.percentile([], 95) is None
    assert ops_metrics.percentile([5], 95) == 5
    assert ops_metrics.percentile(list(range(1, 101)), 95) == 95
    assert ops_metrics.percentile([10, 20, 30], 50) == 20


def test_sla_targets_and_snapshot():
    assert ops_metrics.SLA_TARGETS["sync"]["p95_seconds"] == 15 * 60
    assert ops_metrics.SLA_TARGETS["analysis"]["p95_seconds"] == 5 * 60
    assert ops_metrics.SLA_TARGETS["daily3"]["p95_seconds"] == 3 * 60
    ops_metrics.reset()
    try:
        empty = ops_metrics.sla_snapshot()
        assert empty["daily3"]["status"] == "no_data"
        assert empty["daily3"]["within_target"] is None
        for seconds in (60, 90, 120):
            ops_metrics.record_job_timing("daily3", seconds)
        ops_metrics.record_job_timing("analysis", 400)
        ops_metrics.record_job_timing("unknown-kind", 1)  # ignored, no crash
        report = ops_metrics.sla_snapshot()
        assert report["daily3"]["samples"] == 3
        assert report["daily3"]["within_target"] is True
        assert report["analysis"]["within_target"] is False
        assert ops_metrics.snapshot()["sla"]["daily3"]["samples"] == 3
    finally:
        ops_metrics.reset()


# --- 7. Daily 3 objective ranking -------------------------------------------


def test_objective_changes_format_ranking_and_score():
    fits = {"reel": "strong", "carousel": "strong", "static": "acceptable"}
    grow = format_scores(fits, "followers")  # objective grow
    engage = format_scores(fits, "comments")  # objective engage
    both = format_scores(fits, "reach")  # objective both (default)
    assert grow["winner"] == "reel"
    assert engage["winner"] == "carousel"
    assert both["winner"] == "reel"
    # Scores themselves move, so candidate selection_score ranking moves too.
    assert grow["scores"][0]["score"] != engage["scores"][0]["score"] or (
        grow["scores"][0]["format"] != engage["scores"][0]["format"]
    )
    reel_grow = next(s["score"] for s in grow["scores"] if s["format"] == "reel")
    reel_engage = next(s["score"] for s in engage["scores"] if s["format"] == "reel")
    assert reel_grow > reel_engage


def test_objective_affinity_never_overrides_suitability():
    # A weak reel must not beat a strong carousel just for "followers".
    result = format_scores({"reel": "weak", "carousel": "strong"}, "followers")
    assert result["winner"] == "carousel"
    assert all(0 <= s["score"] <= 100 for s in result["scores"])


# --- 8. Brand pitch gate: record-only, never auto-send -----------------------


async def test_outreach_sent_records_only_never_sends(harness, monkeypatch):
    from tests.test_completion_brands import make_user, seed_brand

    client, factory, _ = harness
    user_id = await make_user(factory, client)
    brand_id, _ = await seed_brand(factory, user_id, "Alpha")

    # Any real send path would need network/SMTP: make both explode.
    import httpx

    def _boom(*args, **kwargs):
        raise AssertionError("outreach must never send")

    monkeypatch.setattr(httpx.AsyncClient, "post", _boom)
    monkeypatch.setattr("smtplib.SMTP", _boom, raising=False)

    from app.services.completion_brands import BrandsCompletionService

    async with factory() as db:
        service = BrandsCompletionService(db, user_id)
        sent = await service.record_outreach_sent(brand_id)
        await db.commit()
    payload = sent["outreach"]["payload"]
    assert payload["automatically_sent"] is False
    assert payload["recorded_by"] == "creator"
    assert sent["outreach"]["status"] == "recorded"


async def test_cleanup_expired_deletes_comments_older_than_90_days(harness):
    from sqlalchemy import select

    from app.models.engine import CommentRecord
    from app.models.entities import User, now
    from app.services.privacy import cleanup_expired
    from tests.conftest import register

    client, factory, _ = harness
    await register(client, "retentionuser")
    async with factory() as db:
        user_id = await db.scalar(select(User.id).where(User.username == "retentionuser"))
        for ext, age_days in (("old", 91), ("fresh", 10)):
            db.add(
                CommentRecord(
                    user_id=user_id,
                    post_id="post1",
                    external_id=ext,
                    account_pseudonym="p" * 64,
                    text="hello",
                    likes=1,
                    published_at=now() - timedelta(days=age_days),
                    classification={},
                    deleted=False,
                    created_at=now() - timedelta(days=age_days),
                )
            )
        await db.commit()
        result = await cleanup_expired(db, user_id)
        remaining = (
            await db.scalars(
                select(CommentRecord.external_id).where(CommentRecord.user_id == user_id)
            )
        ).all()
    assert result["comments_deleted"] == 1
    assert remaining == ["fresh"]
    assert result["retention_policy"]["identifiable_comments_days"] == 90
