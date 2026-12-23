"""Daily 3 top-up stays parallel; daily Stories validate as StoryPackages."""

from datetime import timedelta

from sqlalchemy import select

from app.models.engine import DailySet, IdeaState, IntelligenceBrief, SourceEvidence
from app.models.entities import AuditRun, ContentIdea, InstagramAccount, User, now
from app.schemas.engine import EngineIdea, StoryPackage
from app.services.content_support import daily_story_usable
from app.services.llm import ground_engine_idea_story
from app.workers.jobs import run_step
from tests.conftest import register
from tests.test_daily3_stories_complete import STORY, _story_idea
from tests.test_v4_daily3_wiring import make_user, mock_llm, run_daily, seed_lanes


FALLBACK_STORY = {
    "title": "Ask the audience first",
    "angle": "Turn this own observation into a clear story",
    "hook": "Stop scrolling — Ask the audience first",
    "alternative_hooks": [
        "I tested this own idea so you don't have to",
        "3 steps for Ask the audience first",
    ],
    "frames": [
        {
            "order": 1,
            "text": "Stop scrolling — Ask the audience first",
            "visual_direction": "Close-up talking frame",
            "interaction": "none",
        },
        {
            "order": 2,
            "text": "One practical takeaway on Ask the audience first",
            "visual_direction": "Text overlay",
            "interaction": "question",
        },
    ],
    "caption": "Ask the audience first",
    "cta": "Reply with your take",
    "guidance_tier": "general",
}


def _story_source(evidence_id):
    return {
        "format": "story",
        "lane": "own",
        "objective": "engage",
        "evidence": [
            {
                "id": evidence_id,
                "format": "reel",
                "qualification": "observed_sample_not_proven_pattern",
                "metrics": {"play_count": 11},
            }
        ],
    }


def test_story_grounding_accepts_live_invalid_packages():
    evidence_id = "656ca949-4002-405a-a54e-201c331f0e22"
    source = _story_source(evidence_id)
    parsed = {
        "format": "story",
        "lane": "own",
        "objective": "engage",
        "category": "topic",
        "rationale": "A poll invites the audience to answer first.",
        "evidence": [{"source_id": evidence_id}],
        "content": {
            "title": "Ask before the lesson",
            "angle": "Open with a poll",
            "hook": "Quick poll before I explain this",
            "alternative_hooks": ["Vote first"],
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
            "guidance_tier": "own_story_evidence",
            "hashtags": {"big": ["#onlineearning"]},
        },
        "limitations": [],
        "selected_concept": None,
        "hashtag_groups": {"big": ["#onlineearning"]},
    }
    ground_engine_idea_story(parsed, source)
    idea = EngineIdea.model_validate(parsed, context={"source": source})
    package = StoryPackage.model_validate(idea.content)
    assert package.guidance_tier == "general"
    assert len(package.alternative_hooks) == 2
    assert "selected_concept" not in parsed
    assert "hashtags" not in idea.content


def test_story_grounding_rebuilds_reel_shaped_story_content():
    evidence_id = "703f13db-4d9a-43f3-a660-0eaeef97dd71"
    source = _story_source(evidence_id)
    parsed = {
        "format": "reel",
        "lane": "own",
        "objective": "engage",
        "category": "topic",
        "rationale": "A surprising fact can open the Story.",
        "evidence": [{"source_id": evidence_id}],
        "content": {
            "title": "Myth versus fact",
            "angle": "Correct one common doubt",
            "hook": "This online earning myth is everywhere",
            "script": [
                {"role": "hook", "text": "This online earning myth is everywhere"},
                {"role": "cta", "text": "Comment YES if you want the fact"},
            ],
            "caption": "Myth versus fact",
            "cta": "Comment YES if you want the fact",
        },
        "limitations": [],
    }
    ground_engine_idea_story(parsed, source)
    idea = EngineIdea.model_validate(parsed, context={"source": source})
    package = StoryPackage.model_validate(idea.content)
    assert idea.format == "story"
    assert package.frames[0].text == "This online earning myth is everywhere"
    assert package.guidance_tier == "general"


def test_fallback_story_is_not_usable():
    assert daily_story_usable(STORY) is True
    assert daily_story_usable(FALLBACK_STORY) is False


async def test_empty_same_day_set_still_fills_three_lanes(harness, monkeypatch):
    factory, redis, user_id, account_id, ig_id = await make_user(harness, "empty-daily")
    await seed_lanes(factory, user_id, account_id, ig_id)
    mock_llm(monkeypatch)
    async with factory() as db:
        brief = IntelligenceBrief(
            user_id=user_id,
            account_id=account_id,
            data={"evidence": {}, "objective": "both", "brief_version": 1},
            fingerprint="e" * 64,
            expires_at=now() + timedelta(days=1),
        )
        db.add(brief)
        await db.flush()
        db.add(
            DailySet(
                user_id=user_id,
                account_id=account_id,
                provider_user_id=ig_id,
                day=now().date(),
                platform="instagram",
                brief_id=brief.id,
                data={
                    "day": str(now().date()),
                    "provider_user_id": ig_id,
                    "cards": [],
                    "status": "partial",
                    "complete": False,
                },
            )
        )
        await db.commit()
    result = await run_daily(factory, redis, user_id)
    assert {card["lane"] for card in result["cards"]} == {"own", "leader", "trend"}
    assert result["complete"] is True


async def test_daily_stories_replace_fallback_cards(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client, "stories-fallback")
    async with factory() as db:
        user = await db.scalar(select(User).where(User.username == "stories-fallback"))
        account = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user.id)
        )
        evidence = SourceEvidence(
            user_id=user.id,
            lane="own",
            external_id="own-fallback",
            format="reel",
            eligible=True,
            expires_at=now() + timedelta(days=1),
            data={"metrics": {"play_count": 1000}, "caption": "Ask the audience first"},
        )
        db.add(evidence)
        run = AuditRun(user_id=user.id, kind="audit", status="completed", steps={}, context={})
        db.add(run)
        await db.flush()
        day = now().date()
        key = f"daily-stories:{account.id}:{day}"
        cards = []
        for index in range(2):
            idea = ContentIdea(
                user_id=user.id,
                run_id=run.id,
                position=index,
                data=FALLBACK_STORY,
            )
            db.add(idea)
            await db.flush()
            db.add(
                IdeaState(
                    user_id=user.id,
                    idea_id=idea.id,
                    source="own",
                    format="story",
                    objective="engage",
                    metadata_json={
                        "artifact_type": "daily_story",
                        "daily_story_key": key,
                        "story_index": index,
                        "day": str(day),
                    },
                )
            )
            cards.append({"idea_id": idea.id, "content": FALLBACK_STORY})
        from app.models.engine import EngineEvent

        db.add(
            EngineEvent(
                user_id=user.id,
                event_key=key,
                kind="daily_stories",
                subject_id=account.id,
                data={"day": str(day), "count": 2, "cards": cards, "status": "ready"},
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
        headers={**headers, "Idempotency-Key": "stories-replace-fallback"},
        json={"count": 2},
    )
    assert response.status_code == 202, response.text
    await run_step({"redis": redis}, response.json()["job_id"], "ENGINE")
    job = (await client.get(f"/api/v1/analysis/{response.json()['job_id']}", headers=headers)).json()
    assert job["status"] == "completed", job
    view = (await client.get("/api/v1/stories/daily", headers=headers)).json()
    assert len(view["cards"]) == 2
    assert all(daily_story_usable(card["content"]) for card in view["cards"])
    titles = [card["content"]["title"] for card in view["cards"]]
    hooks = [card["content"]["hook"] for card in view["cards"]]
    assert FALLBACK_STORY["hook"] not in hooks
    assert len(set(titles)) == 2


def _live_leader_candidate(evidence):
    return {
        "title": "Practical earning step",
        "angle": "Turn the observed niche into one action",
        "hook": "Start with one practical step",
        "outline": ["Name the problem", "Show the first step"],
        "cta": "Follow for the next breakdown",
        "category": "topic",
        "rationale": "The observed niche mix supports a practical first step.",
        "evidence": evidence,
        "fits": {
            "reel": "strong",
            "carousel": "acceptable",
            "static": "weak",
            "story": "strong",
        },
    }


def test_candidate_grounding_repairs_live_empty_leader_evidence():
    from app.schemas.engine import CandidateBatch
    from app.services.llm import ground_candidate_batch

    leader_id = "656ca949-4002-405a-a54e-201c331f0e22"
    source = {
        "lane": "leader",
        "evidence": [
            {
                "id": leader_id,
                "topic": "online earning",
                "caption": "Practical online earning step",
            }
        ],
    }
    parsed = {
        "lane": "leader",
        "candidates": [
            _live_leader_candidate([]),
            _live_leader_candidate([{"source_id": "d395cab9-c99d-4fa6-aa9e-ee94a16d650f"}]),
            _live_leader_candidate([]),
        ],
        "selected_concept": None,
    }
    ground_candidate_batch(parsed, source)
    batch = CandidateBatch.model_validate(parsed, context={"source": source})
    assert batch.lane == "leader"
    assert len(batch.candidates) == 3
    assert all(citation.source_id == leader_id for item in batch.candidates for citation in item.evidence)


async def test_daily3_keeps_three_lanes_when_leader_candidates_fail(harness, monkeypatch):
    from app.core.errors import AppError
    from app.schemas.engine import CandidateBatch

    factory, redis, user_id, account_id, ig_id = await make_user(harness, "leader-cand-fail")
    await seed_lanes(factory, user_id, account_id, ig_id)
    mock_llm(monkeypatch)
    patched = __import__("app.services.llm", fromlist=["LLMClient"]).LLMClient.generate

    async def wrapped(self, task, data, schema, memory=None):
        if schema is CandidateBatch and data.get("lane") == "leader":
            raise AppError("LLM_INVALID_OUTPUT", "Model failed schema validation after one repair", 502)
        return await patched(self, task, data, schema, memory)

    monkeypatch.setattr("app.services.llm.LLMClient.generate", wrapped)
    result = await run_daily(factory, redis, user_id)
    assert {card["lane"] for card in result["cards"]} == {"own", "leader", "trend"}
    assert result["complete"] is True
    async with factory() as db:
        row = await db.scalar(select(DailySet).where(DailySet.user_id == user_id))
        assert row is not None
        assert {card["lane"] for card in row.data["cards"]} == {"own", "leader", "trend"}


async def test_daily3_keeps_three_lanes_when_leader_generate_raises(harness, monkeypatch):
    from app.core.errors import AppError
    from app.services.generation import GenerationService

    factory, redis, user_id, account_id, ig_id = await make_user(harness, "leader-gen-fail")
    await seed_lanes(factory, user_id, account_id, ig_id)
    mock_llm(monkeypatch)
    original = GenerationService.generate

    async def flaky(self, lane, fmt, **kwargs):
        if lane == "leader":
            raise AppError("LEADER_IDENTITY_LEAK", "Writer output exposed source identity", 502)
        return await original(self, lane, fmt, **kwargs)

    monkeypatch.setattr(GenerationService, "generate", flaky)
    result = await run_daily(factory, redis, user_id)
    assert {card["lane"] for card in result["cards"]} == {"own", "leader", "trend"}
    assert result["complete"] is True
    leader = next(card for card in result["cards"] if card["lane"] == "leader")
    assert leader["content"]["title"]


async def test_incomplete_pack_tops_up_after_leader_candidate_failure(harness, monkeypatch):
    from app.core.errors import AppError
    from app.schemas.engine import CandidateBatch
    from tests.test_pipeline import IDEA

    factory, redis, user_id, account_id, ig_id = await make_user(harness, "topup-leader-fail")
    ids = await seed_lanes(factory, user_id, account_id, ig_id)
    mock_llm(monkeypatch)
    patched = __import__("app.services.llm", fromlist=["LLMClient"]).LLMClient.generate

    async def wrapped(self, task, data, schema, memory=None):
        if schema is CandidateBatch and data.get("lane") == "leader":
            raise AppError("LLM_INVALID_OUTPUT", "Model failed schema validation after one repair", 502)
        return await patched(self, task, data, schema, memory)

    monkeypatch.setattr("app.services.llm.LLMClient.generate", wrapped)
    async with factory() as db:
        brief = IntelligenceBrief(
            user_id=user_id,
            account_id=account_id,
            data={
                "evidence": {
                    "own": [
                        {
                            "id": ids["own"],
                            "format": "reel",
                            "topic": "instagram own distinct subject matter",
                            "caption": "instagram own distinct subject matter",
                            "qualification": "observed_sample_not_proven_pattern",
                            "metrics": {"views": 1000},
                        }
                    ],
                    "leader": [
                        {
                            "id": ids["leader"],
                            "format": "reel",
                            "topic": "instagram leader distinct subject matter",
                            "caption": "instagram leader distinct subject matter",
                            "qualification": "observed_sample_not_proven_pattern",
                            "metrics": {"views": 1000},
                        }
                    ],
                    "trend": [
                        {
                            "id": ids["trend"],
                            "format": "reel",
                            "topic": "instagram trend distinct subject matter",
                            "caption": "instagram trend distinct subject matter",
                            "qualification": "observed_sample_not_proven_pattern",
                            "metrics": {"views": 1000},
                        }
                    ],
                },
                "objective": "both",
                "brief_version": 1,
            },
            fingerprint="f" * 64,
            expires_at=now() + timedelta(days=1),
        )
        db.add(brief)
        await db.flush()
        db.add(
            DailySet(
                user_id=user_id,
                account_id=account_id,
                provider_user_id=ig_id,
                day=now().date(),
                platform="instagram",
                brief_id=brief.id,
                data={
                    "day": str(now().date()),
                    "provider_user_id": ig_id,
                    "cards": [
                        {
                            "idea_id": "own-existing",
                            "lane": "own",
                            "format": "reel",
                            "objective": "both",
                            "content": IDEA,
                            "evidence": [{"source_id": ids["own"]}],
                        }
                    ],
                    "status": "partial",
                    "complete": False,
                },
            )
        )
        await db.commit()
    result = await run_daily(factory, redis, user_id)
    assert {card["lane"] for card in result["cards"]} == {"own", "leader", "trend"}
    assert result["complete"] is True
