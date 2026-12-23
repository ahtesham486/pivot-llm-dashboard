"""Daily 3 must finish as three truthful lanes; Stories must generate daily."""

from datetime import timedelta
from unittest.mock import AsyncMock

from sqlalchemy import select

from app.models.engine import EngineEvent, SourceEvidence
from app.models.entities import InstagramAccount
from app.models.entities import AuditRun, ContentIdea, User, now
from app.schemas.engine import CandidateBatch, EngineIdea
from app.services.generation import GenerationService, ensure_fresh_content
from app.workers.jobs import run_step
from tests.conftest import register
from tests.test_pipeline import IDEA


STORY = {
    "title": "Ask the audience first",
    "angle": "Open with a poll before the lesson",
    "hook": "Quick poll before I explain this",
    "alternative_hooks": ["Vote first", "Pick one"],
    "frames": [
        {
            "order": 1,
            "text": "Quick poll before I explain this",
            "visual_direction": "Talking frame",
            "interaction": "poll",
        },
        {
            "order": 2,
            "text": "Here is the takeaway",
            "visual_direction": "Text overlay",
            "interaction": "question",
        },
    ],
    "caption": "Reply with your vote",
    "cta": "Reply with your take",
    "guidance_tier": "general",
}


def _story_idea(evidence_id, content=None):
    return EngineIdea.model_validate(
        {
            "lane": "own",
            "format": "story",
            "objective": "engage",
            "category": "topic",
            "rationale": "An observed transferable mechanism",
            "evidence": [{"source_id": evidence_id, "metric": "play_count", "value": 1000}],
            "content": content or STORY,
            "limitations": [],
        }
    )


async def test_ensure_fresh_content_rewrites_duplicate_wording():
    prior = {
        "title": "Ask the audience first",
        "angle": "Open with a poll before the lesson",
        "hook": "Quick poll before I explain this",
        "caption": "Reply with your vote",
    }
    fresh = ensure_fresh_content(dict(STORY), [prior], salt="story-day-1")
    assert fresh["title"] != prior["title"]
    assert len({fresh["hook"], *fresh["alternative_hooks"]}) == 3


async def test_generate_recovers_duplicate_story_against_daily3(harness, monkeypatch):
    _, factory, _ = harness
    async with factory() as db:
        user = User(username="story-dup")
        db.add(user)
        await db.commit()
        user_id = user.id
    evidence = [
        {
            "id": "own-story-src",
            "topic": "Ask the audience first",
            "format": "reel",
            "qualification": "observed_sample_not_proven_pattern",
            "caption": "Ask the audience first",
            "metrics": {"play_count": 1000},
        }
    ]
    idea = _story_idea("own-story-src")
    async with factory() as db:
        gen = GenerationService(db, user_id)
        gen.learning_prompt_context = AsyncMock(return_value={})
        gen.llm.generate = AsyncMock(return_value=idea)
        monkeypatch.setattr(
            "app.services.identity.enforce_subjects",
            AsyncMock(return_value={"mentions": [], "uncertainty": []}),
        )
        result = await gen.generate(
            "own",
            "story",
            objective="engage",
            frozen_evidence=evidence,
            exclude=[STORY],
        )
    assert result["content"]["title"] != STORY["title"]
    assert result["format"] == "story"


async def test_daily3_identical_writer_output_still_completes_three_lanes(
    harness, monkeypatch
):
    client, factory, redis = harness
    headers, _ = await register(client, "daily3-complete")
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "daily3-complete"))
        for lane in ["own", "leader", "trend"]:
            db.add(
                SourceEvidence(
                    user_id=user.id,
                    lane=lane,
                    external_id=lane + "-same",
                    format="reel",
                    eligible=True,
                    expires_at=now() + timedelta(days=1),
                    data={"metrics": {"play_count": 1000}, "caption": "online earning tip"},
                )
            )
        await db.commit()

    async def fake_generate(self, task, data, schema, memory=None):
        from app.schemas.identity import SubjectAudit

        if schema is SubjectAudit:
            return SubjectAudit(mentions=[], uncertainty=[])
        evidence = [{"source_id": data["evidence"][0]["id"], "metric": "play_count", "value": 1000}]
        if schema is CandidateBatch:
            lane = data["lane"]
            return CandidateBatch.model_validate(
                {
                    "lane": lane,
                    "candidates": [
                        {
                            "title": "Same online earning idea",
                            "angle": "Same angle for every lane",
                            "hook": "Same opening hook",
                            "outline": ["Explain", "Demonstrate"],
                            "cta": "Follow",
                            "category": "topic",
                            "rationale": "An observed transferable mechanism",
                            "evidence": evidence,
                            "fits": {
                                "reel": "strong",
                                "carousel": "invalid",
                                "static": "invalid",
                                "story": "invalid",
                            },
                        }
                        for _ in range(3)
                    ],
                }
            )
        if schema is EngineIdea:
            selected = data["selected_concept"]
            content = {
                **IDEA,
                "title": selected["title"],
                "angle": selected["angle"],
                "hook": selected["hook"],
                "caption": "Same online earning idea",
                "alternative_hooks": ["Same opening hook alt", "Same opening hook question"],
            }
            return EngineIdea.model_validate(
                {
                    "lane": data["lane"],
                    "format": "reel",
                    "objective": data["objective"],
                    "category": selected["category"],
                    "rationale": "An observed transferable mechanism",
                    "evidence": evidence,
                    "content": content,
                    "limitations": [],
                }
            )
        raise AssertionError(task)

    monkeypatch.setattr("app.services.llm.LLMClient.generate", fake_generate)
    response = await client.post(
        "/api/v1/daily3/generate",
        headers={**headers, "Idempotency-Key": "daily-identical"},
    )
    assert response.status_code == 202, response.text
    await run_step({"redis": redis}, response.json()["job_id"], "ENGINE")
    job = (await client.get(f"/api/v1/analysis/{response.json()['job_id']}", headers=headers)).json()
    assert job["status"] == "completed", job
    view = (await client.get("/api/v1/daily3", headers=headers)).json()
    assert len(view["cards"]) == 3
    assert {card["lane"] for card in view["cards"]} == {"own", "leader", "trend"}
    assert view["complete"] is True
    assert view["blocked_lanes"] == []
    titles = [card["content"]["title"] for card in view["cards"]]
    assert len(set(titles)) == 3


async def test_daily_stories_generate_distinct_cards_and_survive_retry(
    harness, monkeypatch
):
    client, factory, redis = harness
    headers, _ = await register(client, "stories-daily")
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "stories-daily"))
        evidence = SourceEvidence(
            user_id=user.id,
            lane="own",
            external_id="own-story",
            format="reel",
            eligible=True,
            expires_at=now() + timedelta(days=1),
            data={"metrics": {"play_count": 1000}, "caption": "Ask the audience first"},
        )
        db.add(evidence)
        run = AuditRun(user_id=user.id, kind="audit", status="completed", steps={}, context={})
        db.add(run)
        await db.flush()
        db.add(
            ContentIdea(
                user_id=user.id,
                run_id=run.id,
                position=0,
                data={
                    **IDEA,
                    "title": STORY["title"],
                    "angle": STORY["angle"],
                    "hook": STORY["hook"],
                    "caption": STORY["caption"],
                },
            )
        )
        await db.commit()
        evidence_id = evidence.id

    story_calls = {"n": 0}

    async def fake_generate(self, task, data, schema, memory=None):
        from app.schemas.identity import SubjectAudit

        if schema is SubjectAudit:
            return SubjectAudit(mentions=[], uncertainty=[])
        if schema is EngineIdea:
            story_calls["n"] += 1
            n = story_calls["n"]
            source_id = data["evidence"][0]["id"]
            return _story_idea(
                source_id,
                {
                    **STORY,
                    "title": f"{STORY['title']} {n}",
                    "angle": f"{STORY['angle']} {n}",
                    "hook": f"{STORY['hook']} {n}",
                    "alternative_hooks": [f"Vote first {n}", f"Pick one {n}"],
                    "caption": f"{STORY['caption']} {n}",
                    "frames": [
                        {**STORY["frames"][0], "text": f"{STORY['hook']} {n}"},
                        {**STORY["frames"][1], "text": f"{STORY['frames'][1]['text']} {n}"},
                    ],
                },
            )
        raise AssertionError(task)

    monkeypatch.setattr("app.services.llm.LLMClient.generate", fake_generate)
    first = await client.post(
        "/api/v1/stories/daily/generate",
        headers={**headers, "Idempotency-Key": "stories-first"},
        json={"count": 3},
    )
    assert first.status_code == 202, first.text
    await run_step({"redis": redis}, first.json()["job_id"], "ENGINE")
    job = (await client.get(f"/api/v1/analysis/{first.json()['job_id']}", headers=headers)).json()
    assert job["status"] == "completed", job
    view = (await client.get("/api/v1/stories/daily", headers=headers)).json()
    assert view.get("status") != "not_generated"
    assert len(view["cards"]) == 3
    titles = [card["content"]["title"] for card in view["cards"]]
    hooks = [card["content"]["hook"] for card in view["cards"]]
    assert len(set(titles)) == 3
    assert len(set(hooks)) == 3

    retry = await client.post(
        "/api/v1/stories/daily/generate",
        headers={**headers, "Idempotency-Key": "stories-retry-count"},
        json={"count": 2},
    )
    assert retry.status_code == 202, retry.text
    await run_step({"redis": redis}, retry.json()["job_id"], "ENGINE")
    retry_job = (
        await client.get(f"/api/v1/analysis/{retry.json()['job_id']}", headers=headers)
    ).json()
    assert retry_job["status"] == "completed", retry_job
    again = (await client.get("/api/v1/stories/daily", headers=headers)).json()
    assert len(again["cards"]) == 3
    assert evidence_id


async def test_incomplete_story_checkpoint_does_not_freeze_count(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client, "stories-unfrozen")
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "stories-unfrozen"))
        account = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user.id)
        )
        evidence = SourceEvidence(
            user_id=user.id,
            lane="own",
            external_id="own-unfrozen",
            format="reel",
            eligible=True,
            expires_at=now() + timedelta(days=1),
            data={"metrics": {"play_count": 1000}, "caption": "Ask the audience first"},
        )
        db.add(evidence)
        await db.flush()
        day = now().date()
        db.add(
            EngineEvent(
                user_id=user.id,
                event_key=f"daily-stories:{account.id}:{day}:source",
                kind="daily_story_source",
                subject_id=account.id,
                data={
                    "evidence": [
                        {
                            "id": evidence.id,
                            "metrics": {"play_count": 1000},
                            "caption": "Ask the audience first",
                            "format": "reel",
                            "qualification": "observed_sample_not_proven_pattern",
                        }
                    ],
                    "day": str(day),
                    "count": 3,
                },
            )
        )
        await db.commit()

    story_calls = {"n": 0}

    async def fake_generate(self, task, data, schema, memory=None):
        from app.schemas.identity import SubjectAudit

        if schema is SubjectAudit:
            return SubjectAudit(mentions=[], uncertainty=[])
        if schema is EngineIdea:
            story_calls["n"] += 1
            n = story_calls["n"]
            return _story_idea(
                data["evidence"][0]["id"],
                {
                    **STORY,
                    "title": f"{STORY['title']} {n}",
                    "angle": f"{STORY['angle']} {n}",
                    "hook": f"{STORY['hook']} {n}",
                    "alternative_hooks": [f"Vote first {n}", f"Pick one {n}"],
                    "caption": f"{STORY['caption']} {n}",
                    "frames": [
                        {**STORY["frames"][0], "text": f"{STORY['hook']} {n}"},
                        {**STORY["frames"][1], "text": f"{STORY['frames'][1]['text']} {n}"},
                    ],
                },
            )
        raise AssertionError(task)

    monkeypatch.setattr("app.services.llm.LLMClient.generate", fake_generate)
    response = await client.post(
        "/api/v1/stories/daily/generate",
        headers={**headers, "Idempotency-Key": "stories-unfrozen"},
        json={"count": 2},
    )
    assert response.status_code == 202, response.text
    await run_step({"redis": redis}, response.json()["job_id"], "ENGINE")
    job = (await client.get(f"/api/v1/analysis/{response.json()['job_id']}", headers=headers)).json()
    assert job["status"] == "completed", job
    view = (await client.get("/api/v1/stories/daily", headers=headers)).json()
    assert len(view["cards"]) == 2
    assert view["count"] == 2


def test_auto_language_writes_recommendations_in_english():
    from app.services.generation import contains_non_english_script, recommendation_language
    from app.services.steering_intent import steering_clarification
    from app.schemas.engine import IterateInput

    assert recommendation_language({"language": "auto"}, {"output_language": "auto"}) == "English"
    assert recommendation_language({"language": "auto"}, {"output_language": "Urdu"}) == "Urdu"
    assert contains_non_english_script({"title": "Unlock Online Earning"}) is False
    assert contains_non_english_script({"hook": "कमेंट करो लिंक"}) is True
    assert (
        steering_clarification(
            IterateInput(expected_version=1, instruction="Create a fresh variation")
        )
        is None
    )
    assert (
        steering_clarification(
            IterateInput(expected_version=1, instruction="regenerate hook", fields=["hook"])
        )
        is None
    )
