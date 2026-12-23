"""Pivot v4 slice E: F045/F073/F083/F085/F119/F121.

All seed data below is test fixture data in a disposable test DB. Synthetic
blind pairs exist only here to exercise runner maths and are never an
evaluation claim (the approved-corpus import rejects synthetic sources).
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.models.completion import AdminCompletionRecord, CompletionRecord
from app.models.engine import CommentRecord, Outcome, Publication, SourceEvidence
from app.models.entities import User
from app.models.platform import LeaderProfile
from app.services import v4_data as svc
from app.services.completion_reports import CompletionReportsService

BASE = datetime(2026, 11, 1, tzinfo=UTC)


def baseline(median_views=100):
    ref = {"kind": "frozen_prepublication_reference", "format": "reel",
           "checkpoint": "d7",
           "metrics": {"play_count": {"median": median_views, "sample_count": 10}}}
    return {"references": {"d7": ref}, **ref}


async def make_user(factory, username):
    async with factory() as db:
        user = User(username=username)
        db.add(user)
        await db.commit()
        return user.id


async def add_pub(factory, user_id, idx, value, *, data=None, metrics=None,
                  published=None, with_outcome=True):
    published = published or BASE + timedelta(days=idx)
    async with factory() as db:
        pub = Publication(
            user_id=user_id, platform_post_id=f"post-{user_id[:6]}-{idx}",
            origin="daily3_untouched", verified=True, published_at=published,
            baseline=baseline(), data={"format": "reel", **(data or {})})
        db.add(pub)
        await db.flush()
        if with_outcome:
            db.add(Outcome(
                user_id=user_id, publication_id=pub.id, checkpoint="d7",
                observed_at=published + timedelta(days=7),
                data={"metrics": metrics or {"play_count": value},
                      "provenance": "meta", "mature": True}))
        await db.commit()
        return pub.id, pub.platform_post_id, published


async def add_comments(factory, user_id, post_id, published, specs):
    """specs: [(hours_after_publish, sentiment, target, intent)]"""
    async with factory() as db:
        for i, (hours, sentiment, target, intent) in enumerate(specs):
            db.add(CommentRecord(
                user_id=user_id, post_id=post_id, external_id=f"c-{post_id}-{i}",
                account_pseudonym=f"p{i}", text=f"comment {i}",
                published_at=published + timedelta(hours=hours),
                classification={"sentiment": sentiment, "target": target,
                                "intent": intent, "confidence": 0.9}))
        await db.commit()


def provider_reply(obj):
    return {"choices": [{"message": {"content": json.dumps(obj)}}]}


# --------------------------------------------------------------------- F045


async def test_f045_unavailable_when_insufficient(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f045thin")
    await add_pub(factory, user_id, 0, 150)
    async with factory() as db:
        result = await svc.derived_segments(db, user_id)
    assert result["status"] == "unavailable" and result["derived"] is True
    assert result["posts_with_mature_outcome"] == 1
    assert result["required"]["min_posts_with_mature_outcome"] == 3


async def test_f045_derived_segments_labelled_with_n(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f045derived")
    for idx, (views, saves) in enumerate([(1000, 50), (2000, 40), (500, 25), (800, 8)]):
        _pid, post_id, published = await add_pub(
            factory, user_id, idx, views,
            metrics={"play_count": views, "saves_count": saves, "shares_count": saves // 2})
        specs = [(0.5, "positive", "post", "request"), (2, "positive", "post", "none"),
                 (10, "negative", "creator", "none"), (30, "positive", "post", "none")]
        await add_comments(factory, user_id, post_id, published, specs)
    async with factory() as db:
        result = await svc.derived_segments(db, user_id)
    assert result["status"] == "available" and result["derived"] is True
    assert result["platform_retention_used"] is False
    assert result["n"]["posts_with_mature_outcome"] == 4
    assert result["n"]["comments_with_timing"] == 16
    assert result["attention_decay_segments"]["0_1h"]["comments"] == 4
    assert result["attention_decay_segments"]["6_24h"]["negative_creator_post_share"] == 1.0
    assert result["conversion_segments"]  # terciles over conversion proxy
    assert result["watch_ratio_proxy"]["status"] == "unavailable"
    assert any("not platform" in limit or "not\n" in limit or "is not" in limit
               for limit in result["limitations"])


async def test_f045_recorded_platform_segments_win(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f045platform")
    pub_id, _post, _pub = await add_pub(factory, user_id, 0, 150)
    async with factory() as db:
        await CompletionReportsService(db, user_id).record_retention_segments(
            pub_id,
            [{"start_seconds": 0, "end_seconds": 10, "retention_rate": 0.9,
              "conversions": 3},
             {"start_seconds": 10, "end_seconds": 20, "retention_rate": 0.5,
              "conversions": 1}],
            source="platform_export")
        await db.commit()
        result = await svc.derived_segments(db, user_id)
    assert result["status"] == "available" and result["derived"] is False
    assert result["platform_retention_used"] is True


# --------------------------------------------------------------------- F073


async def seed_safeguard(factory, user_id, post_id="post-x", triggered=True, share=0.4):
    async with factory() as db:
        db.add(CompletionRecord(
            user_id=user_id, kind="negative_safeguard", key=post_id,
            status="safeguard_triggered" if triggered else "not_triggered",
            payload={"post_id": post_id, "threshold_lower_ci": 0.20,
                     "negative_ci": {"estimate": share, "ci_low": 0.3, "ci_high": 0.5},
                     "triggered": triggered, "history": []}))
        await db.commit()
    published = BASE
    await add_comments(factory, user_id, post_id, published,
                       [(i, "negative", "creator", "none") for i in range(10)])


SECOND_ENV = {"SECOND_MODEL_ENABLED": "1", "SECOND_MODEL_NAME": "mock-second"}


async def test_f073_unconfigured_falls_back_deterministic_labelled(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f073fallback")
    await seed_safeguard(factory, user_id)
    async with factory() as db:
        result = await svc.second_model_recheck(
            db, user_id, "post-x", is_premium=True, env={})
    assert result["second_model_used"] is False
    assert result["fallback"] == "deterministic_strict_label_recheck"
    assert result["fallback_reason"] == "second_model_not_configured"
    assert result["premium_recheck"]["second_model_used"] is False


async def test_f073_premium_gate(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f073gate")
    await seed_safeguard(factory, user_id)
    async with factory() as db:
        with pytest.raises(AppError) as exc:
            await svc.second_model_recheck(db, user_id, "post-x",
                                           is_premium=False, env=SECOND_ENV)
    assert exc.value.code == "PREMIUM_REQUIRED"


async def test_f073_second_model_disagreement_goes_to_admin_queue(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f073disagree")
    await seed_safeguard(factory, user_id, triggered=True, share=0.4)

    async def chat_fn(payload):
        assert payload["model"] == "mock-second"
        assert len(payload["messages"][1]["content"]) > 0
        return provider_reply({"negative_count": 1, "sample_size": 10,
                               "rationale": "mostly fine"})

    async with factory() as db:
        result = await svc.second_model_recheck(
            db, user_id, "post-x", is_premium=True, env=SECOND_ENV, chat_fn=chat_fn)
        assert result["status"] == "admin_review_queue"
        assert result["admin_review_required"] is True
        assert result["premium_recheck"]["agreement"] is False
        queue = await svc.admin_review_queue(db)
        assert queue["count"] == 1 and queue["queue"][0]["post_id"] == "post-x"
        resolved = await svc.resolve_admin_review(
            db, user_id, "post-x", admin_actor="admin1", decision="dismiss")
    assert resolved["status"] == "admin_dismissed"


async def test_f073_second_model_agreement_clears_or_upholds(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f073agree")
    await seed_safeguard(factory, user_id, triggered=True, share=0.4)

    async def chat_fn(payload):
        return provider_reply({"negative_count": 4, "sample_size": 10, "rationale": "bad"})

    async with factory() as db:
        result = await svc.second_model_recheck(
            db, user_id, "post-x", is_premium=True, env=SECOND_ENV, chat_fn=chat_fn)
    assert result["status"] == "safeguard_triggered"
    assert result["premium_recheck"]["agreement"] is True


async def test_f073_second_model_failure_falls_back_labelled(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f073fail")
    await seed_safeguard(factory, user_id)

    async def chat_fn(payload):
        raise AppError("LLM_UNAVAILABLE", "down", 502)

    async with factory() as db:
        result = await svc.second_model_recheck(
            db, user_id, "post-x", is_premium=True, env=SECOND_ENV, chat_fn=chat_fn)
    assert result["second_model_used"] is False
    assert result["fallback_reason"].startswith("second_model_failed")


# --------------------------------------------------------------------- F083

# EXAMPLE ONLY fixture entries for validation tests -- not real accounts,
# never shipped as seed content or loaded by default.
EXAMPLE_SEED = [
    {"username": "example_leader_one", "platform": "instagram", "tier": "mid",
     "content_areas": ["fitness"], "screening_notes": "EXAMPLE ONLY screened",
     "source_url": "https://example.invalid/one", "followers": 120000},
    {"username": "example_leader_two", "content_areas": ["fitness", "food"],
     "screening_notes": "EXAMPLE ONLY screened"},
    {"username": "bad handle!", "content_areas": ["fitness"],
     "screening_notes": "x"},
    {"username": "example_leader_three", "content_areas": [],
     "screening_notes": ""},
    {"username": "example_leader_one", "content_areas": ["fitness"],
     "screening_notes": "duplicate"},
]


def test_f083_seed_validation_and_coverage():
    report = svc.validate_leader_seed(EXAMPLE_SEED, target_per_niche=50)
    assert report["valid_count"] == 2 and report["invalid_count"] == 3
    fields = {e["field"] for e in report["errors"]}
    assert {"username", "content_areas", "screening_notes"} <= fields
    assert report["coverage_of_valid_seed"]["fitness"] == {
        "valid_seed_entries": 2, "target_per_niche": 50, "shortfall": 48}
    assert report["seed_content_origin"].startswith("admin_supplied_only")
    assert svc.LEADER_SEED_SCHEMA["properties"]["entries"]["items"]["required"] == [
        "username", "content_areas", "screening_notes"]


async def test_f083_seed_import_dry_run_and_real(harness):
    _client, factory, _redis = harness
    async with factory() as db:
        dry = await svc.import_leader_seed(db, EXAMPLE_SEED, dry_run=True)
        assert dry["dry_run"] is True and dry["imported"] is None
        assert dry["corpus_coverage"]["corpus_total"] == 0
        result = await svc.import_leader_seed(db, EXAMPLE_SEED, actor="admin1")
        assert result["imported"]["created"] == 2
        assert result["imported"]["auto_approved"] == 0
        rows = (await db.scalars(select(LeaderProfile))).all()
    assert {r.status for r in rows} == {"screening"}  # never auto-approved
    assert result["corpus_coverage"]["approved_total"] == 0


async def seed_leader_with_evidence(factory, user_id):
    async with factory() as db:
        leader = LeaderProfile(username="evidenceleader", tier="mid",
                               status="approved", content_areas=["fitness"],
                               screening_notes="screened")
        db.add(leader)
        await db.flush()
        ids = []
        for i in range(3):
            row = SourceEvidence(
                user_id=user_id, lane="leader", external_id=f"ev-{i}", format="reel",
                data={"caption": f"How to train? Comment below part {i}",
                      "owner_username": "evidenceleader"},
                observed_at=BASE)
            db.add(row)
            await db.flush()
            ids.append(row.id)
        await db.commit()
        return leader.id, ids


async def test_f083_llm_extraction_citation_checked(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f083llm")
    leader_id, evidence_ids = await seed_leader_with_evidence(factory, user_id)

    async def chat_fn(payload):
        return provider_reply({"principles": [
            {"principle": "Opens with a how-to question", "kind": "hook",
             "evidence_ids": evidence_ids[:2] + ["not-a-real-id"]},
            {"principle": "Uncited invention", "kind": "x", "evidence_ids": ["nope"]},
        ]})

    env = {"PRINCIPLE_LLM_ENABLED": "1", "PRINCIPLE_LLM_API_KEY": "test-key",
           "PRINCIPLE_LLM_MODEL": "mock-principles"}
    async with factory() as db:
        result = await svc.extract_principles_llm(db, leader_id, env=env, chat_fn=chat_fn)
    assert result["llm_used"] is True and result["model"] == "mock-principles"
    assert len(result["principles"]) == 1  # uncited discarded
    assert result["principles"][0]["evidence_ids"] == evidence_ids[:2]


async def test_f083_llm_disabled_deterministic_fallback_labelled(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f083det")
    leader_id, _ids = await seed_leader_with_evidence(factory, user_id)
    async with factory() as db:
        result = await svc.extract_principles_llm(db, leader_id, env={})
    assert result["llm_used"] is False
    assert result["fallback_reason"] == "principle_llm_disabled"
    assert result["method"] == "deterministic_pattern_extraction_v1"
    assert result["principles"]  # from stored evidence only


# --------------------------------------------------------------------- F085


async def seed_trend_links(factory, user_id, specs):
    """specs: [(composite_index, outcome_value)] with baseline median 100."""
    pub_ids = []
    for idx, (index, value) in enumerate(specs):
        pub_id, _post, _pub = await add_pub(factory, user_id, idx, value)
        pub_ids.append(pub_id)
        async with factory() as db:
            await svc.record_trend_outcome_link(
                db, user_id, topic=f"topic{idx}", publication_id=pub_id,
                composite_index=index)
    return pub_ids


async def test_f085_uncalibrated_below_min_n(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f085thin")
    await seed_trend_links(factory, user_id, [(80, 150), (20, 50)])
    async with factory() as db:
        result = await svc.calibrate_trend_indices(db, user_id, min_n=8)
    assert result["status"] == "uncalibrated" and result["calibrated"] is False
    assert result["n"] == 2 and result["brier_score"] is not None


async def test_f085_calibration_bins_brier_and_recalibrate_all(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f085cal")
    # Well-calibrated synthetic fixture outcomes (test DB only).
    specs = [(90, 150)] * 4 + [(10, 50)] * 4 + [(60, 150), (60, 50)]
    await seed_trend_links(factory, user_id, specs)
    async with factory() as db:
        result = await svc.calibrate_trend_indices(db, user_id, min_n=8)
        assert result["status"] == "calibrated" and result["n"] == 10
        assert result["linkage_counts"] == {"explicit_link": 10}
        top_bin = result["bins"][3]
        assert top_bin["n"] == 4 and top_bin["observed_rate"] == 1.0
        assert result["brier_score"] < 0.1
        assert result["expected_calibration_error"] is not None
        job = await svc.recalibrate_all_trend_indices(db, user_ids=[user_id])
    assert job["recalibrated_users"] == 1
    assert job["results"][user_id]["status"] == "calibrated"


async def test_f085_trend_scores_labelled_uncalibrated(harness):
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f085scores")
    async with factory() as db:
        for i in range(3):
            db.add(SourceEvidence(
                user_id=user_id, lane="trend", external_id=f"tr-{i}", format="reel",
                data={"topic": "fitness", "caption": "fitness tips",
                      "owner_id": f"owner{i}", "authorized": True,
                      "metrics": {"views": 5000}, "previous_views": 1000,
                      "previous_observed_at": (BASE - timedelta(hours=10)).isoformat()},
                observed_at=BASE))
        await db.commit()
        result = await svc.trend_scores_calibrated(db, user_id, instant=BASE)
    assert result["calibration"]["status"] == "uncalibrated"
    assert result["topics"] and result["topics"][0]["calibrated"] is False
    assert result["topics"][0]["calibrated_probability_beat_baseline"] is None
    assert result["topics"][0]["calibration_n"] == 0


# --------------------------------------------------------------------- F119


async def seed_cohort(factory, creators, *, platform="instagram", value=150,
                      consent=True):
    user_ids = []
    for i in range(creators):
        user_id = await make_user(factory, f"cohort{platform}{i}_{value}")
        user_ids.append(user_id)
        await add_pub(factory, user_id, 0, value,
                      data={"platform": platform} if platform != "instagram" else None)
        if consent:
            async with factory() as db:
                await CompletionReportsService(db, user_id).set_cohort_consent(
                    platform, True)
                await db.commit()
    return user_ids


async def test_f119_too_small_unavailable_not_stored(harness):
    _client, factory, _redis = harness
    await seed_cohort(factory, 3)
    async with factory() as db:
        result = await svc.compute_cohort_prior(db, actor="admin1")
        priors = (await db.scalars(select(AdminCompletionRecord).where(
            AdminCompletionRecord.kind == "reports.cohort_prior"))).all()
    assert result["status"] == "unavailable"
    assert result["reason"] == "cohort_too_small_for_privacy_threshold"
    assert result["creators"] == 3 and result["min_creators"] == 20
    assert priors == []


async def test_f119_compute_from_consenting_and_blend_consumes(harness):
    _client, factory, _redis = harness
    user_ids = await seed_cohort(factory, 20, value=150)  # ratio 1.5 each
    await seed_cohort(factory, 2, platform="tiktok", value=900)  # isolated out
    async with factory() as db:
        result = await svc.compute_cohort_prior(db, actor="admin1")
        assert result["status"] == "available"
        assert result["creators"] == 20 and result["median_ratio"] == 1.5
        assert result["breakpoints"]["p50"] == 1.5
        assert result["provenance"] == "computed_from_consenting_cohort_v4"
        ranked = await svc.apply_cohort_priors_v4(
            db, user_ids[0], [{"id": "a", "score": 1.0, "platform": "instagram"},
                              {"id": "b", "score": 1.0, "platform": "tiktok"}])
    assert ranked["status"] == "available"
    assert ranked["prior_creators"] == 20
    by_id = {r["id"]: r for r in ranked["ranked"]}
    assert by_id["a"]["prior_applied"] is True and by_id["a"]["adjusted_score"] > 1.0
    assert by_id["b"]["prior_applied"] is False  # platform isolation


async def test_f119_seed_requires_provenance_and_threshold(harness):
    _client, factory, _redis = harness
    async with factory() as db:
        with pytest.raises(AppError):
            await svc.seed_cohort_prior(
                db, platform="instagram", content_format="reel", metric="play_count",
                median_ratio=1.2, breakpoints={"p50": 1.2}, creators=30, provenance="")
        with pytest.raises(AppError):
            await svc.seed_cohort_prior(
                db, platform="instagram", content_format="reel", metric="play_count",
                median_ratio=1.2, breakpoints={"p50": 1.2}, creators=5,
                provenance="external aggregate")
        seeded = await svc.seed_cohort_prior(
            db, platform="instagram", content_format="reel", metric="play_count",
            median_ratio=1.2, breakpoints={"p25": 0.8, "p50": 1.2, "p75": 1.6},
            creators=30, provenance="external aggregate 2026-11")
    assert seeded["provenance"].startswith("admin_seeded_aggregate:")


# --------------------------------------------------------------------- F121


def approved_pair(i):
    return {"pair_id": f"pair-{i}", "engine_ref": f"engine:{i}",
            "generic_ref": f"generic:{i}", "source": "admin_approved_corpus",
            "approved_by": "editor"}


async def test_f121_import_rejects_synthetic_and_reports_shortfall(harness):
    _client, factory, _redis = harness
    pairs = [approved_pair(1), approved_pair(2),
             {**approved_pair(3), "source": "synthetic_fixture"},
             {"pair_id": "pair-4", "engine_ref": "e", "generic_ref": "e",
              "source": "x", "approved_by": "editor"}]
    async with factory() as db:
        result = await svc.import_approved_pairs(db, pairs, actor="admin1")
        corpus = await svc.build_blind_corpus(db)
    assert result["imported"] == 2 and result["skipped"] == 2
    assert result["pairs_total"] == 2 and result["shortfall"] == 198
    assert corpus["pairs_total"] == 2
    assert corpus["discovered_from_stored_evidence"] == 0


async def test_f121_runner_honest_below_200(harness):
    _client, factory, _redis = harness
    async with factory() as db:
        await svc.import_approved_pairs(db, [approved_pair(i) for i in range(5)])
        report = await svc.run_blind_comparison(db, actor="admin1")
    assert report["status"] == "unavailable"
    assert report["pairs"] == 5 and report["votes"] == 0
    assert report["passes"] is None and report["evaluation_claim"] is False
    assert len(report["presentation"]) == 5
    assert all(set(p) == {"pair_id", "A_ref", "B_ref"} for p in report["presentation"])


async def test_f121_runner_at_200_votes_synthetic_fixture_only(harness):
    """Synthetic votes in the disposable test DB exercise runner maths only;
    this is not an evaluation result."""
    _client, factory, _redis = harness
    user_id = await make_user(factory, "f121voter")
    async with factory() as db:
        await svc.import_approved_pairs(db, [approved_pair(i) for i in range(200)])
        for i in range(200):
            db.add(CompletionRecord(
                user_id=user_id, kind="reports.blind_vote",
                key=f"test:pair-{i}:voter{i}",
                payload={"test_id": "test", "pair_id": f"pair-{i}",
                         "choice": "A", "winner": "engine" if i < 140 else "generic"}))
        await db.commit()
        report = await svc.run_blind_comparison(db, actor="admin1")
    assert report["status"] == "available" and report["votes"] == 200
    assert report["engine_win_rate"] == 0.7 and report["passes"] is True


# ---------------------------------------------------------------------- API


async def test_api_routers_mounted_admin_and_creator(harness, monkeypatch):
    from app.api import v4_data as api
    from app.core.config import get_settings
    from app.main import app
    from tests.conftest import register

    client, _factory, _redis = harness
    if not any(getattr(r, "path", "").startswith("/api/v1/v4-data") for r in app.routes):
        app.include_router(api.router, prefix="/api/v1")
        app.include_router(api.admin_router, prefix="/api/v1")
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin-key")
    get_settings.cache_clear()
    try:
        headers, _tokens = await register(client, "v4apiuser")
        resp = await client.get("/api/v1/v4-data/segments", headers=headers)
        assert resp.status_code == 200 and resp.json()["feature"] == "F045"
        resp = await client.get("/api/v1/admin/v4-data/leaders/seed-schema")
        assert resp.status_code == 403  # no admin auth
        resp = await client.get("/api/v1/admin/v4-data/leaders/seed-schema",
                                headers={"X-Admin-Key": "test-admin-key"})
        assert resp.status_code == 200
        assert resp.json()["title"].startswith("Pivot leader corpus seed")
        resp = await client.post("/api/v1/admin/v4-data/blind-comparison/run",
                                 headers={"X-Admin-Key": "test-admin-key"})
        assert resp.status_code == 200 and resp.json()["evaluation_claim"] is False
    finally:
        get_settings.cache_clear()



async def test_f083_llm_real_http_transport_path(harness):
    """Env-gated extraction over the real provider HTTP call shape (mock
    transport only; no network, no injected extraction function)."""
    import httpx

    _client, factory, _redis = harness
    user_id = await make_user(factory, "f083http")
    leader_id, evidence_ids = await seed_leader_with_evidence(factory, user_id)
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["model"] = json.loads(request.content)["model"]
        return httpx.Response(200, json=provider_reply({"principles": [
            {"principle": "Asks viewers to comment", "kind": "cta",
             "evidence_ids": evidence_ids}]}))

    env = {"PRINCIPLE_LLM_ENABLED": "1", "PRINCIPLE_LLM_API_KEY": "k",
           "PRINCIPLE_LLM_BASE_URL": "https://llm.example.invalid/v1",
           "PRINCIPLE_LLM_MODEL": "mock-http"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        async with factory() as db:
            result = await svc.extract_principles_llm(
                db, leader_id, env=env, http_client=http_client)
    assert result["llm_used"] is True
    assert seen == {"url": "https://llm.example.invalid/v1/chat/completions",
                    "auth": "Bearer k", "model": "mock-http"}
