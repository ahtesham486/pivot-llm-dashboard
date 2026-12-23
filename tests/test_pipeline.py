from datetime import timedelta
from unittest.mock import AsyncMock

from sqlalchemy import func, select

from app.core.security import cipher
from app.models.entities import (
    AuditResult,
    AuditRun,
    ContentIdea,
    Influencer,
    InstagramAccount,
    Questionnaire,
    Reel,
    User,
    UserMemory,
    now,
)
from app.schemas.audit import Analysis, Audit, ContentIdeasBundle, DeepDive, MemoryExtraction
from app.schemas.normalized import ProfileNormalized, normalize_reel
from app.services.queue import STEPS
from app.workers.jobs import run_step
from tests.conftest import register

QUESTIONNAIRE = {
    "niche": "Cooking",
    "category": "Food",
    "target_audience": {
        "age": "18-35",
        "gender": "all",
        "location": "Pakistan",
        "language": "Urdu",
    },
    "goals": ["followers"],
    "monetization_status": "none",
    "posts_per_week": 3,
    "tone": "friendly",
    "camera_boundaries": "hands only",
    "cta_preference": "follow",
    "output_language": "Roman Urdu",
}
FINDING = {"text": "Use practical recipes", "evidence": ["reel ABC: 1000 plays"]}
ANALYSIS = {
    "detected_language": "Roman Urdu",
    "reel_breakdowns": [
        {
            "shortcode": "ABC",
            "title": "Aaj khana banayen",
            "description": "Aaj khana banayen",
            "views": 1000,
            "likes": 100,
            "comments": 10,
            "shares": None,
            "duration_seconds": 15.0,
            "transcript_available": False,
            "rank_in_sample": 1,
            "hook": FINDING,
            "script_summary": FINDING,
            "cta": FINDING,
            "why_it_ranked": FINDING,
        }
    ],
    "themes": [FINDING],
    "hook_patterns": [FINDING],
    "formats": [],
    "strengths": [FINDING],
    "weaknesses": [],
    "recommendations": [FINDING],
    "limitations": ["Small sample"],
}
IDEA = {
    "title": "Quick recipe",
    "angle": "Save time",
    "why_it_will_work": FINDING,
    "hook": "Dinner in minutes",
    "alternative_hooks": ["Hungry?", "Try this"],
    "script": [
        {"start_seconds": i * 3, "end_seconds": (i + 1) * 3, "role": role, "text": role}
        for i, role in enumerate(["hook", "body", "payoff", "cta"])
    ],
    "shot_list": ["Hands chopping"],
    "on_screen_text": ["Quick recipe"],
    "audio_music_suggestion": "Original audio",
    "cta": "Follow",
    "caption": "Try this",
    "description": "A recipe",
    "hashtags": [
        {"size": size, "tags": ["#food"], "reasoning": "Recipe audience"}
        for size in ["big", "mid", "niche"]
    ],
    "best_posting_time_suggestion": "Experiment with evenings",
    "estimated_duration_seconds": 12,
    "difficulty": "easy",
    "references": ["reel ABC"],
}
AUDIT = {
    "language": "Roman Urdu",
    "summary": {
        "score": 70,
        "sub_scores": {
            key: 70
            for key in [
                "hooks",
                "consistency",
                "engagement",
                "content_market_fit",
                "cta",
                "hashtags_seo",
            ]
        },
        "assessment": FINDING,
    },
    "strengths": [FINDING],
    "weaknesses": [],
    "opportunities": [FINDING],
    "quick_wins": [FINDING],
    "30_day_plan": [
        {"day": 1, "action": "Film a recipe", "evidence": ["questionnaire: hands only"]}
    ],
    "influencer_insights": [FINDING],
    "content_ideas": [{**IDEA, "title": f"Recipe {i}"} for i in range(3)],
    "limitations": ["Small sample"],
}


async def seed(factory, questionnaire=True):
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user.id)
        )
        if account is None:
            account = InstagramAccount(user_id=user.id)
            db.add(account)
        account.ig_user_id = "123"
        account.username = "creator"
        account.account_type = "BUSINESS"
        account.encrypted_token = cipher().encrypt(b"fake-token").decode()
        account.expires_at = now() + timedelta(days=30)
        account.profile = {}
        db.add(Influencer(user_id=user.id, username="chef", profile={"username": "chef"}))
        if questionnaire:
            db.add(Questionnaire(user_id=user.id, data=QUESTIONNAIRE))
        await db.commit()


def mock_pipeline(monkeypatch):
    profile = {
        "user_id": "123",
        "username": "creator",
        "account_type": "BUSINESS",
        "followers_count": 100,
        "follows_count": 10,
        "biography": "Recipes",
    }
    reel = normalize_reel(
        {
            "shortCode": "ABC",
            "videoPlayCount": 1000,
            "likesCount": 100,
            "commentsCount": 10,
            "caption": "Aaj khana banayen",
            "transcript": ".",
            "timestamp": "2026-10-20T12:00:00Z",
        }
    )
    monkeypatch.setattr(
        "app.services.pipeline.InstagramService.profile", AsyncMock(return_value=profile)
    )
    monkeypatch.setattr(
        "app.services.pipeline.ApifyService.get_profile",
        AsyncMock(return_value=ProfileNormalized(username="chef", followers=1000)),
    )
    monkeypatch.setattr(
        "app.services.pipeline.ApifyService.get_recent_reels", AsyncMock(return_value=[reel])
    )
    monkeypatch.setattr(
        "app.services.pipeline.ApifyService.get_reel_transcripts", AsyncMock(return_value=[reel])
    )

    async def generate(self, task, data, schema, memory=None):
        if schema is Analysis:
            return Analysis.model_validate(ANALYSIS)
        if schema is DeepDive:
            return DeepDive(reels=[], limitations=["No transcript"])
        if schema is Audit:
            assert memory is not None
            return Audit.model_validate(AUDIT)
        if schema is ContentIdeasBundle:
            assert memory is not None
            return ContentIdeasBundle.model_validate(
                {
                    "language": "Roman Urdu",
                    "ideas": AUDIT["content_ideas"],
                    "limitations": ["Test fixture"],
                }
            )
        if schema is MemoryExtraction:
            return MemoryExtraction(
                facts=[
                    {
                        "fact_key": "preference.camera",
                        "kind": "preference",
                        "content": "Hands only on camera",
                        "importance": 5,
                    }
                ],
                summary="Cooking creator; hands only",
            )
        raise AssertionError(task)

    monkeypatch.setattr("app.services.llm.LLMClient.generate", generate)


async def test_full_audit_and_idempotent_worker_with_mocked_services(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client)
    await seed(factory)
    mock_pipeline(monkeypatch)
    response = await client.post("/api/v1/audits", json={}, headers=headers)
    assert response.status_code == 202, response.text
    run_id = response.json()["audit_id"]
    for step in STEPS:
        await run_step({"redis": redis}, run_id, step)
        async with factory() as db:
            run = await db.get(AuditRun, run_id)
            assert run.steps[step]["status"] == "completed", (step, run.steps)
    await run_step({"redis": redis}, run_id, "AUDIT_GENERATION")
    status = (await client.get(f"/api/v1/audits/{run_id}", headers=headers)).json()
    assert status["status"] == "completed"
    assert any("transcripts" in warning for warning in status["warnings"])
    result = (await client.get(f"/api/v1/audits/{run_id}/result", headers=headers)).json()
    assert len(result["audit"]["content_ideas"]) == 3
    assert len(result["content_idea_ids"]) == 3
    assert (
        await client.get(f"/api/v1/audits/{run_id}/export?format=md", headers=headers)
    ).status_code == 200
    async with factory() as db:
        assert await db.scalar(select(func.count()).select_from(AuditResult)) == 1
        assert await db.scalar(select(func.count()).select_from(ContentIdea)) == 3
        assert await db.scalar(select(func.count()).select_from(UserMemory)) == 1


async def test_questionnaire_wait_resume_and_partial_influencer_failure(harness, monkeypatch):
    from app.core.errors import ScrapeError

    client, factory, redis = harness
    headers, _ = await register(client)
    await seed(factory, questionnaire=False)
    mock_pipeline(monkeypatch)
    monkeypatch.setattr(
        "app.services.pipeline.ApifyService.get_profile", AsyncMock(side_effect=ScrapeError())
    )
    response = await client.post(
        "/api/v1/audits", json={"wait_for_questionnaire": True}, headers=headers
    )
    run_id = response.json()["audit_id"]
    for step in STEPS[:5]:
        await run_step({"redis": redis}, run_id, step)
    status = (await client.get(f"/api/v1/audits/{run_id}", headers=headers)).json()
    assert status["status"] == "waiting_questionnaire"
    assert any("skipped" in warning for warning in status["warnings"])
    response = await client.put("/api/v1/questionnaire", json=QUESTIONNAIRE, headers=headers)
    assert response.status_code == 200, response.text
    for step in STEPS[4:]:
        await run_step({"redis": redis}, run_id, step)
    assert (await client.get(f"/api/v1/audits/{run_id}", headers=headers)).json()[
        "status"
    ] == "completed"


DEEP_DIVE_ITEM = {
    "shortcode": "ABC",
    "transcript_available": False,
    "hook_first_three_seconds": FINDING,
    "structure": FINDING,
    "pacing": FINDING,
    "retention_risks": [FINDING],
    "cta_quality": FINDING,
    "improvements": [FINDING],
}


async def test_recommendations_generates_three_full_content_ideas(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client)
    await seed(factory)
    mock_pipeline(monkeypatch)
    audit = await client.post("/api/v1/audits", json={}, headers=headers)
    audit_id = audit.json()["audit_id"]
    for step in STEPS:
        await run_step({"redis": redis}, audit_id, step)

    response = await client.post(
        "/api/v1/recommendations",
        json={"question": "Focus on free AI tools"},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    await run_step({"redis": redis}, job_id, "RECOMMENDATIONS")
    status = (await client.get(f"/api/v1/analysis/{job_id}", headers=headers)).json()
    assert status["status"] == "completed"
    assert len(status["result"]["idea_ids"]) == 3
    idea = status["result"]["ideas"][0]["data"]
    assert idea["title"]
    assert idea["script"][0]["role"] == "hook"
    assert {g["size"] for g in idea["hashtags"]} == {"big", "mid", "niche"}


async def test_audit_reuses_prior_reels_and_influencers(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client)
    await seed(factory)
    mock_pipeline(monkeypatch)
    first = await client.post("/api/v1/audits", json={}, headers=headers)
    assert first.status_code == 202, first.text
    first_id = first.json()["audit_id"]
    for step in STEPS:
        await run_step({"redis": redis}, first_id, step)
    assert (await client.get(f"/api/v1/audits/{first_id}", headers=headers)).json()[
        "status"
    ] == "completed"

    scrape = AsyncMock(side_effect=AssertionError("audit must reuse prior reels scrape"))
    monkeypatch.setattr("app.services.pipeline.ApifyService.get_recent_reels", scrape)

    second = await client.post("/api/v1/audits", json={}, headers=headers)
    assert second.status_code == 202, second.text
    second_id = second.json()["audit_id"]
    for step in STEPS:
        await run_step({"redis": redis}, second_id, step)
        async with factory() as db:
            run = await db.get(AuditRun, second_id)
            assert run.steps[step]["status"] == "completed", (step, run.steps)
    status = (await client.get(f"/api/v1/audits/{second_id}", headers=headers)).json()
    assert status["status"] == "completed"
    assert any("Reused reels analysis from the last 7 days" in w for w in status["warnings"])
    assert any("Reused influencer analysis from the last 7 days" in w for w in status["warnings"])
    scrape.assert_not_called()


async def test_audit_rescrapes_when_prior_older_than_reuse_window(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client)
    await seed(factory)
    mock_pipeline(monkeypatch)
    first = await client.post("/api/v1/audits", json={}, headers=headers)
    first_id = first.json()["audit_id"]
    for step in STEPS:
        await run_step({"redis": redis}, first_id, step)

    async with factory() as db:
        run = await db.get(AuditRun, first_id)
        run.updated_at = now() - timedelta(days=8)
        await db.commit()

    rescrape = AsyncMock(
        return_value=[
            normalize_reel(
                {
                    "shortCode": "ABC",
                    "videoPlayCount": 1000,
                    "likesCount": 100,
                    "commentsCount": 10,
                    "caption": "Aaj khana banayen",
                    "transcript": ".",
                    "timestamp": "2026-10-20T12:00:00Z",
                }
            )
        ]
    )
    monkeypatch.setattr("app.services.pipeline.ApifyService.get_recent_reels", rescrape)

    second = await client.post("/api/v1/audits", json={}, headers=headers)
    second_id = second.json()["audit_id"]
    for step in STEPS:
        await run_step({"redis": redis}, second_id, step)
    status = (await client.get(f"/api/v1/audits/{second_id}", headers=headers)).json()
    assert status["status"] == "completed"
    assert rescrape.await_count >= 1
    assert not any("Reused reels analysis from the last 7 days" in w for w in status["warnings"])


async def test_deep_dive_reuses_saved_reels_and_prior_analysis(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client)
    await seed(factory)
    mock_pipeline(monkeypatch)
    llm_calls = {"deep_dive": 0}

    async def generate(self, task, data, schema, memory=None):
        if schema is DeepDive:
            llm_calls["deep_dive"] += 1
            return DeepDive.model_validate({"reels": [DEEP_DIVE_ITEM], "limitations": []})
        if schema is Analysis:
            return Analysis.model_validate(ANALYSIS)
        raise AssertionError(task)

    monkeypatch.setattr("app.services.llm.LLMClient.generate", generate)
    scrape = AsyncMock(side_effect=AssertionError("deep dive must not re-scrape the feed"))
    monkeypatch.setattr("app.services.pipeline.ApifyService.get_recent_reels", scrape)
    monkeypatch.setattr(
        "app.services.pipeline.ApifyService.get_reel_transcripts", AsyncMock(return_value=[])
    )

    reel_payload = {
        "shortcode": "ABC",
        "url": "https://www.instagram.com/reel/ABC/",
        "caption": "Aaj khana banayen",
        "transcript": "Spoken recipe steps",
        "play_count": 1000,
        "likes_count": 100,
        "comments_count": 10,
        "timestamp": "2026-10-20T12:00:00Z",
    }
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(Reel(user_id=user.id, shortcode="ABC", owner_type="self", data=reel_payload))
        db.add(
            AuditRun(
                user_id=user.id,
                kind="reels",
                status="completed",
                context={
                    "REELS_ANALYSIS": {
                        "reels": [{**reel_payload, "transcript": None}],
                        "metrics": {},
                    },
                    "result": {"reels": [reel_payload]},
                },
                steps={
                    "PROFILE": {"status": "completed"},
                    "REELS_ANALYSIS": {"status": "completed"},
                },
                warnings=[],
                cost_totals={},
            )
        )
        await db.commit()

    first = await client.post("/api/v1/deep-dive", json={"count": 1}, headers=headers)
    assert first.status_code == 202, first.text
    first_id = first.json()["job_id"]
    await run_step({"redis": redis}, first_id, "DEEP_DIVE")
    first_status = (await client.get(f"/api/v1/deep-dive/{first_id}", headers=headers)).json()
    assert first_status["status"] == "completed"
    assert first_status["result"]["reels"][0]["transcript"] == "Spoken recipe steps"
    assert any("Reused" in w for w in first_status["warnings"])
    assert llm_calls["deep_dive"] == 1
    scrape.assert_not_called()

    second = await client.post(
        "/api/v1/deep-dive", json={"count": 1, "reel_shortcodes": ["ABC"]}, headers=headers
    )
    assert second.status_code == 202, second.text
    second_id = second.json()["job_id"]
    await run_step({"redis": redis}, second_id, "DEEP_DIVE")
    second_status = (await client.get(f"/api/v1/deep-dive/{second_id}", headers=headers)).json()
    assert second_status["status"] == "completed"
    assert any("skipped repeat LLM" in w for w in second_status["warnings"])
    assert llm_calls["deep_dive"] == 1
