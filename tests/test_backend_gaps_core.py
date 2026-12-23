"""AREA A core-intelligence backend gaps tests.

The coordinator registers app.api.backend_gaps_core.router in app.main;
until then this module mounts it (guarded, so no duplicates once main does).
"""

import pytest
from sqlalchemy import select

from app.models.completion import CompletionRecord
from app.models.entities import User
from tests.conftest import register

BASE = "/api/v1"


@pytest.fixture(autouse=True)
def _no_tiktok_env(monkeypatch):
    for name in ("TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_REDIRECT_URI"):
        monkeypatch.delenv(name, raising=False)


async def _auth(harness, username="creator"):
    client, factory, _ = harness
    headers, _ = await register(client, username)
    return client, factory, headers


# --- TikTok -------------------------------------------------------------------

async def test_tiktok_status_unconfigured_is_honest(harness):
    client, _, headers = await _auth(harness)
    body = (await client.get(f"{BASE}/tiktok/status", headers=headers)).json()
    assert body["configured"] is False
    assert body["connected"] is False
    # Redirect URI has a settings default; key/secret must be reported missing.
    assert {"TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET"} <= set(body["missing_fields"])


async def test_tiktok_connect_503_when_unconfigured(harness):
    client, _, headers = await _auth(harness)
    response = await client.post(f"{BASE}/tiktok/connect", headers=headers)
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "TIKTOK_NOT_CONFIGURED"
    assert "TIKTOK_CLIENT_KEY" in error["details"]["missing_fields"]


async def test_tiktok_callback_503_when_unconfigured(harness):
    client, _, _ = await _auth(harness)
    response = await client.get(f"{BASE}/tiktok/callback",
                                params={"code": "abc", "state": "xyz"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TIKTOK_NOT_CONFIGURED"


async def test_tiktok_sync_and_analysis_blocked_when_unconfigured(harness):
    client, _, headers = await _auth(harness)
    for path, method in (("/tiktok/sync", "post"),
                         ("/tiktok/posts/p1/analyze", "post"),
                         ("/tiktok/account/analysis", "get")):
        response = await getattr(client, method)(f"{BASE}{path}", headers=headers)
        assert response.status_code == 503, path


async def test_tiktok_scope_explains_disconnected_surfaces(harness):
    client, _, headers = await _auth(harness)
    body = (await client.get(f"{BASE}/tiktok/scope", headers=headers)).json()
    for surface in ("daily3", "planner", "trends", "stories"):
        assert body["surfaces"][surface]["usable"] is False
        assert body["surfaces"][surface]["reason"]


async def test_tiktok_disconnect_preserves_user_work(harness):
    client, _, headers = await _auth(harness)
    await client.post(f"{BASE}/evidence-loop/experiments", headers=headers,
                      json={"lane": "own", "topic": "keep me"})
    body = (await client.post(f"{BASE}/tiktok/disconnect", headers=headers)).json()
    assert body["disconnected"] is True
    assert body["user_work_preserved"].get("evidence_experiment") == 1
    listed = (await client.get(f"{BASE}/evidence-loop/experiments",
                               headers=headers)).json()
    assert listed["count"] == 1


async def test_tiktok_connect_builds_authorize_url_when_configured(harness, monkeypatch):
    monkeypatch.setenv("TIKTOK_CLIENT_KEY", "test-key")
    monkeypatch.setenv("TIKTOK_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("TIKTOK_REDIRECT_URI", "https://example.test/cb")
    client, _, headers = await _auth(harness)
    response = await client.post(f"{BASE}/tiktok/connect", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["authorize_url"].startswith("https://www.tiktok.com/v2/auth/authorize/")
    assert "client_key=test-key" in body["authorize_url"]
    assert body["state"] in body["authorize_url"]
    # Configured but not connected: sync is an honest 409, not a fake success.
    sync = await client.post(f"{BASE}/tiktok/sync", headers=headers)
    assert sync.status_code == 409
    assert sync.json()["error"]["code"] == "TIKTOK_NOT_CONNECTED"


async def test_endpoints_require_auth(harness):
    client, _, _ = harness
    assert (await client.get(f"{BASE}/tiktok/status")).status_code == 401
    assert (await client.post(f"{BASE}/daily3/validate-lanes",
                              json={"cards": []})).status_code == 401


# --- Evidence Building Loop -----------------------------------------------------

async def test_evidence_assess_no_evidence_no_fabrication(harness):
    client, _, headers = await _auth(harness)
    body = (await client.post(f"{BASE}/evidence-loop/assess", headers=headers,
                              json={"lane": "trend"})).json()
    assert body["objective"] == "both"  # default
    assert body["alternatives"] == []
    assert body["overall_confidence"] is None
    assert body["gap"]["explanation"]
    plan = body["experiment_plan"]
    for field in ("topic", "format", "hook", "objective", "metrics_to_measure",
                  "meaningful_result", "future_effect"):
        assert plan[field]


async def test_evidence_assess_labels_alternatives_from_supplied_evidence(harness):
    client, _, headers = await _auth(harness)
    body = (await client.post(f"{BASE}/evidence-loop/assess", headers=headers, json={
        "lane": "leader", "objective": "followers",
        "available_evidence": [
            {"source": "leader_corpus", "summary": "Before/after hooks",
             "confidence": 0.9, "sample_size": 12},
            {"source": "audience_demand", "summary": "Requests for routines",
             "confidence": 0.3, "sample_size": 2},
        ]})).json()
    labels = {a["source"]: a["label"] for a in body["alternatives"]}
    assert labels == {"leader_corpus": "supported", "audience_demand": "directional"}
    assert body["experiment_plan"]["metrics_to_measure"][0] == "follower_delta"


async def test_experiment_outcome_updates_confidence_and_dna_note(harness):
    client, _, headers = await _auth(harness)
    created = (await client.post(f"{BASE}/evidence-loop/experiments", headers=headers,
                                 json={"lane": "own", "topic": "Morning routine",
                                       "confidence_before": 0.3})).json()
    outcome = (await client.post(
        f"{BASE}/evidence-loop/experiments/{created['id']}/outcome", headers=headers,
        json={"metrics": {"views": 2000}, "baseline": {"views": 1000}})).json()
    assert outcome["outcome"]["comparison"]["views"]["ratio"] == 2.0
    assert outcome["outcome"]["meaningful"] is True
    assert outcome["confidence_after"] > outcome["confidence_before"]
    assert outcome["creator_dna_note"]
    history = (await client.get(f"{BASE}/evidence-loop/confidence",
                                headers=headers)).json()
    assert history["current_confidence"] == outcome["confidence_after"]
    assert len(history["history"]) == 1


async def test_experiment_tenant_isolation(harness):
    client, _, first = await _auth(harness, "first_creator")
    _, _, second = await _auth(harness, "second_creator")
    created = (await client.post(f"{BASE}/evidence-loop/experiments", headers=first,
                                 json={"lane": "own", "topic": "mine"})).json()
    response = await client.post(
        f"{BASE}/evidence-loop/experiments/{created['id']}/outcome", headers=second,
        json={"metrics": {"views": 10}, "baseline": {"views": 5}})
    assert response.status_code == 404
    assert (await client.get(f"{BASE}/evidence-loop/experiments",
                             headers=second)).json()["count"] == 0


# --- Named features ---------------------------------------------------------------

async def test_inside_the_post_sections_and_missing_evidence(harness):
    client, _, headers = await _auth(harness)
    body = (await client.post(f"{BASE}/features/inside-the-post", headers=headers, json={
        "post": {"transcript": "Stop skipping breakfast. Here is why. Save this.",
                 "caption": "Breakfast matters", "format": "reel"}})).json()
    assert body["sections"]["hook"]["value"].startswith("Stop skipping")
    assert "save" in body["sections"]["cta"]["detected"]
    assert body["sections"]["metrics"]["status"] == "unavailable"
    assert "post metrics" in body["suggestion"]["missing_evidence"]


async def test_why_it_flopped_needs_baseline_and_avoids_causal_claim(harness):
    client, _, headers = await _auth(harness)
    unavailable = (await client.post(f"{BASE}/features/why-it-flopped", headers=headers,
                                     json={"metrics": {"views": 100}})).json()
    assert unavailable["status"] == "unavailable"
    assert unavailable["diagnosis"] is None
    body = (await client.post(f"{BASE}/features/why-it-flopped", headers=headers, json={
        "metrics": {"views": 400, "saves": 10},
        "baseline": {"views": 1000, "saves": 12}})).json()
    assert body["is_flop_vs_baseline"] is True
    factor = body["associated_factors"][0]
    assert factor["metric"] == "views" and factor["causal_claim"] is False


async def test_before_you_post_and_improve_my_idea(harness):
    client, _, headers = await _auth(harness)
    check = (await client.post(f"{BASE}/features/before-you-post", headers=headers, json={
        "post": {"hook": "3 mistakes", "format": "reel", "platform": "tiktok"}})).json()
    assert check["checks"]["hook_present"] is True
    assert check["checks"]["caption_present"] is False
    assert check["readiness"]["passed"] < check["readiness"]["total"]
    improved = (await client.post(f"{BASE}/features/improve-my-idea", headers=headers,
                                  json={"idea": {"topic": "meal prep for beginners"}})).json()
    assert improved["status"] == "available"
    assert any("meal prep" in item["text"] for item in improved["improvements"])
    empty = (await client.post(f"{BASE}/features/improve-my-idea", headers=headers,
                               json={})).json()
    assert empty["status"] == "unavailable" and empty["improvements"] == []


# --- Video intelligence --------------------------------------------------------------

async def test_video_combine_ocr_source_separation_and_no_retention_claim(harness):
    client, _, headers = await _auth(harness)
    body = (await client.post(f"{BASE}/video-intelligence/combine", headers=headers, json={
        "transcript_segments": [
            {"start": 0, "end": 2, "text": "Stop skipping breakfast"},
            {"start": 2, "end": 8, "text": "Here is the fix, save this video"}],
        "keyframes": [{"timestamp": 0}, {"timestamp": 1.5}, {"timestamp": 6}],
        "ocr_items": [
            {"text": "Stop skipping breakfast", "source": "creator_text", "timestamp": 0},
            {"text": "stop skipping breakfast", "source": "subtitle", "timestamp": 0},
            {"text": "Day 1", "source": "caption", "timestamp": 0}],
        "scenes": [{"start": 0, "end": 4, "label": "hook"},
                   {"start": 4, "end": 10, "label": "demo"}],
        "duration_seconds": 10})).json()
    assert body["hook"]["text"] == "Stop skipping breakfast"
    assert body["on_screen_text_by_source"]["creator_text"][0]["text"] \
        == "Stop skipping breakfast"
    assert body["on_screen_text_by_source"]["subtitle"]
    assert body["on_screen_text_by_source"]["spoken"] == []
    assert body["cta"]["detected"] is True
    assert body["pacing"]["words_per_minute"] > 0
    assert body["retention"]["status"] == "unavailable"
    assert body["combined_audio_visual_findings"]


async def test_acceptance_corpus_has_14_formats_and_evaluate_scores(harness):
    client, _, headers = await _auth(harness)
    corpus = (await client.get(f"{BASE}/video-intelligence/acceptance-corpus",
                               headers=headers)).json()
    assert corpus["format_count"] == 14
    checks = {name: True for name in corpus["formats"][0]["expected_checks"]}
    body = (await client.post(f"{BASE}/video-intelligence/acceptance/evaluate",
                              headers=headers,
                              json={"results": [{"format": "talking_head",
                                                 "checks": checks}]})).json()
    assert body["overall"]["score"] == 1.0
    assert len(body["missing_formats"]) == 13


async def test_carousel_sequence_without_dropoff_claim(harness):
    client, _, headers = await _auth(harness)
    body = (await client.post(f"{BASE}/video-intelligence/carousel", headers=headers, json={
        "slides": [{"index": 2, "text": "Save this for later"},
                   {"index": 1, "text": "5 breakfast mistakes"}]})).json()
    assert body["hook_slide"]["text"] == "5 breakfast mistakes"
    assert body["cta_on_final_slide"] is True
    assert body["drop_off"]["status"] == "unavailable"


# --- Comments ---------------------------------------------------------------------------

def _comments(count):
    return [{"id": f"c{i}", "text": f"comment {i}", "likes": i,
             "created_at": f"2026-12-{(i % 28) + 1:02d}T00:00:00Z"}
            for i in range(count)]


async def test_comments_sample_hard_cap_400_and_exclusions(harness):
    client, _, headers = await _auth(harness)
    comments = _comments(600) + [
        {"id": "creator1", "text": "mine", "likes": 9999, "author_is_creator": True},
        {"id": "hidden1", "text": "hidden", "likes": 9998, "is_hidden": True},
        {"id": "spam1", "text": "buy followers", "likes": 9997, "is_spam": True},
    ]
    body = (await client.post(f"{BASE}/comments/sample", headers=headers,
                              json={"comments": comments, "limit": 400})).json()
    assert body["sampled_count"] == 400
    assert body["excluded"] == {"creator": 1, "hidden": 1, "spam": 1}
    sampled_ids = {c["id"] for c in body["sampled"]}
    assert not sampled_ids & {"creator1", "hidden1", "spam1"}
    assert body["retention"]["retention_days"] == 90
    # Balanced buckets: highly-liked third present, deterministic repeat.
    again = (await client.post(f"{BASE}/comments/sample", headers=headers,
                               json={"comments": comments, "limit": 400})).json()
    assert [c["id"] for c in again["sampled"]] == [c["id"] for c in body["sampled"]]
    buckets = body["sampling"]["buckets"]
    assert buckets["highly_liked"] >= 130 and buckets["recent"] >= 130


async def test_comments_sample_limit_over_cap_rejected(harness):
    client, _, headers = await _auth(harness)
    response = await client.post(f"{BASE}/comments/sample", headers=headers,
                                 json={"comments": [], "limit": 401})
    assert response.status_code == 422


async def test_comments_analyze_context_categories(harness):
    client, _, headers = await _auth(harness)
    body = (await client.post(f"{BASE}/comments/analyze-context", headers=headers, json={
        "comments": [
            {"id": "1", "text": "How do I start?"},
            {"id": "2", "text": "This is too expensive, but good"},
            {"id": "3", "text": "Please make a tutorial, part 2"},
            {"id": "4", "text": "Where can I buy this? link please"},
            {"id": "5", "text": "Exactly, so true"},
        ]})).json()
    categories = body["categories"]
    assert categories["questions"]["count"] >= 1
    assert categories["objections"]["count"] == 1
    assert categories["requests"]["count"] == 1
    assert categories["demand"]["count"] == 1
    assert categories["agreement"]["count"] == 1
    assert body["retention"]["delete_on_provider_deletion"] is True


# --- Leaders / trends ----------------------------------------------------------------------

async def test_leaders_coverage_target_honest_zero(harness):
    client, _, headers = await _auth(harness)
    body = (await client.get(f"{BASE}/leaders/coverage-target", headers=headers,
                             params={"subcategory": "home-fitness"})).json()
    assert body["target"] == {"leaders_min": 10, "leaders_max": 15,
                              "posts_per_leader_up_to": 50}
    assert body["approved_leaders_found"] == 0
    assert body["gap"]["leaders_short_of_minimum"] == 10
    assert body["gap"]["meets_target"] is False


async def test_trends_enriched_nulls_missing_identity_fields(harness):
    client, factory, headers = await _auth(harness)
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "creator"))
        db.add(CompletionRecord(
            user_id=user.id, kind="trend_signal", key="t1", origin="trend",
            payload={"topic": "Morning routines", "platform": "tiktok"}))
        await db.commit()
    body = (await client.get(f"{BASE}/trends/enriched", headers=headers)).json()
    assert body["count"] == 1
    trend = body["trends"][0]
    assert trend["title"] == "Morning routines"
    assert trend["author"] is None and trend["thumbnail"] is None
    assert set(trend["missing_fields"]) == {"author", "url", "thumbnail"}
    assert trend["evidence_quality"] in ("partial_identity", "directional")


# --- Daily 3 ----------------------------------------------------------------------------------

async def test_daily3_validate_lanes_exactly_one_each_and_filler(harness):
    client, _, headers = await _auth(harness)
    good = (await client.post(f"{BASE}/daily3/validate-lanes", headers=headers, json={
        "cards": [
            {"lane": "own", "title": "My routine", "evidence_source": "own_posts"},
            {"lane": "leader", "title": "Leader hook", "evidence_source": "leader_corpus"},
            {"lane": "trend", "title": "Trend format", "evidence_source": "trends"},
        ]})).json()
    assert good["valid"] is True
    bad = (await client.post(f"{BASE}/daily3/validate-lanes", headers=headers, json={
        "cards": [
            {"lane": "own", "title": "Placeholder card"},
            {"lane": "own", "title": "Placeholder card"},
            {"lane": "trend", "title": "Trend format", "evidence_source": "trends"},
        ]})).json()
    assert bad["valid"] is False
    assert any("leader" in issue for issue in bad["issues"])
    assert any("Filler" in issue or "Duplicate" in issue for issue in bad["issues"])


async def test_daily3_objective_ranking_actually_changes(harness):
    client, _, headers = await _auth(harness)
    candidates = [
        {"id": "growth", "title": "Growth play", "growth_signal": 10,
         "engagement_signal": 1},
        {"id": "engagement", "title": "Engagement play", "growth_signal": 1,
         "engagement_signal": 10},
    ]
    orders = {}
    for objective in ("followers", "engagement", "both"):
        body = (await client.post(f"{BASE}/daily3/objective-ranking", headers=headers,
                                  json={"candidates": candidates,
                                        "objective": objective})).json()
        orders[objective] = [item["id"] for item in body["ranked"]]
        top = body["ranked"][0]
        assert "growth_component" in top and "engagement_component" in top
    assert orders["followers"][0] == "growth"
    assert orders["engagement"][0] == "engagement"
    # Default objective is both.
    default = (await client.post(f"{BASE}/daily3/objective-ranking", headers=headers,
                                 json={"candidates": candidates})).json()
    assert default["objective"] == "both"
