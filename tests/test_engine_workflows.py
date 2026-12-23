from datetime import timedelta
from unittest.mock import AsyncMock

from sqlalchemy import select

from app.models.engine import (
    Capability,
    DailySet,
    DraftReview,
    SourceEvidence,
)
from app.models.entities import ContentIdea, User, now
from app.schemas.engine import CandidateBatch, DraftAssessment, EngineIdea, PublishInput
from app.services.publishing import PublishingService
from app.workers.jobs import run_step
from tests.conftest import register
from tests.test_engine import idea_seed
from tests.test_pipeline import IDEA


async def test_daily3_source_lanes_frozen_candidates_and_repeat_no_model_spend(
    harness, monkeypatch
):
    client, factory, redis = harness
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        for lane in ["own", "leader", "trend"]:
            db.add(
                SourceEvidence(
                    user_id=user.id,
                    lane=lane,
                    external_id=lane + "-post",
                    format="reel",
                    eligible=True,
                    expires_at=now() + timedelta(days=1),
                    data={"metrics": {"play_count": 1000}, "caption": lane + " observed content"},
                )
            )
        await db.commit()
    calls = []
    titles = {
        "own": "Teach safe knife technique",
        "leader": "Compare pantry storage methods",
        "trend": "Answer this current kitchen question",
    }

    async def fake_generate(self, task, data, schema, memory=None):
        calls.append(task)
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
                            "title": titles[lane] + f" variation {i}",
                            "angle": lane + f" angle {i}",
                            "hook": lane + f" opening {i}",
                            "outline": ["Explain", "Demonstrate"],
                            "cta": "Follow",
                            "category": {"own": "topic", "leader": "format", "trend": "timing"}[
                                lane
                            ],
                            "rationale": "An observed transferable mechanism",
                            "evidence": evidence,
                            "fits": {
                                "reel": "strong",
                                "carousel": "invalid",
                                "static": "invalid",
                                "story": "invalid",
                            },
                        }
                        for i in range(3)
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
                "alternative_hooks": [
                    selected["hook"] + " alternative",
                    selected["hook"] + " question",
                ],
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
        "/api/v1/daily3/generate", headers={**headers, "Idempotency-Key": "daily-build-first"}
    )
    assert response.status_code == 202, response.text
    await run_step({"redis": redis}, response.json()["job_id"], "ENGINE")
    job = (
        await client.get(f"/api/v1/analysis/{response.json()['job_id']}", headers=headers)
    ).json()
    assert job["status"] == "completed", job
    result = job["result"]
    assert {c["lane"] for c in result["cards"]} == {"own", "leader", "trend"}
    assert result["candidate_count"] == 9
    baseline_calls = 6 + calls.count("subject_audit")
    assert len(calls) == baseline_calls
    decisions = await client.get("/api/v1/daily3/decisions", headers=headers)
    assert decisions.status_code == 200, decisions.text
    assert len(decisions.json()["decisions"]) == 9
    assert sum(row["selected"] for row in decisions.json()["decisions"]) == 3
    assert len(calls) == baseline_calls
    second = await client.post(
        "/api/v1/daily3/generate", headers={**headers, "Idempotency-Key": "daily-build-second"}
    )
    await run_step({"redis": redis}, second.json()["job_id"], "ENGINE")
    assert len(calls) == baseline_calls
    async with factory() as db:
        assert len((await db.scalars(select(DailySet))).all()) == 1
        assert len((await db.scalars(select(ContentIdea))).all()) == 3


async def test_pre_post_uses_exact_immutable_version(harness, monkeypatch):
    client, factory, redis = harness
    headers, _ = await register(client)
    idea = await idea_seed(factory)
    await client.get(f"/api/v1/content-ideas/{idea}/versions", headers=headers)
    await client.patch(
        f"/api/v1/content-ideas/{idea}",
        headers={**headers, "Idempotency-Key": "draft-edit-caption"},
        json={"expected_version": 1, "changes": {"caption": "Later caption"}},
    )

    async def generate(self, task, data, schema, memory=None):
        assert data["assigned_version"] == 1
        assert data["assigned_brief"]["caption"] == IDEA["caption"]
        assert data["draft_transcript"] == "Dinner in minutes. Follow."
        return DraftAssessment(
            alignment=[
                {
                    "element": "hook",
                    "assigned_path": ["hook"],
                    "assigned_quote": "Dinner in minutes",
                    "draft_quote": "Dinner in minutes",
                    "verdict": "kept",
                    "explanation": "The spoken opening retains the assigned hook.",
                },
                {
                    "element": "premise",
                    "assigned_path": ["angle"],
                    "assigned_quote": IDEA["angle"],
                    "draft_quote": "Dinner in minutes",
                    "verdict": "kept",
                    "explanation": "The time-saving premise remains.",
                },
                {
                    "element": "talking_points",
                    "assigned_path": ["script", 1, "text"],
                    "assigned_quote": "body",
                    "draft_quote": None,
                    "verdict": "omitted",
                    "explanation": "The assigned body is absent.",
                },
                {
                    "element": "payoff",
                    "assigned_path": ["script", 2, "text"],
                    "assigned_quote": "payoff",
                    "draft_quote": None,
                    "verdict": "omitted",
                    "explanation": "The assigned payoff is absent.",
                },
                {
                    "element": "cta",
                    "assigned_path": ["cta"],
                    "assigned_quote": IDEA["cta"],
                    "draft_quote": "Follow",
                    "verdict": "changed",
                    "explanation": "The delivered ask differs.",
                },
            ],
            kept=["Spoken opening"],
            changed=[],
            omitted=[],
            strengths=["Clear opening"],
            fixes=[],
            limitations=["Transcript only"],
        )

    monkeypatch.setattr("app.services.llm.LLMClient.generate", generate)
    queued = await client.post(
        f"/api/v1/content-ideas/{idea}/pre-post",
        headers={**headers, "Idempotency-Key": "draft-review-exact"},
        json={"version": 1, "transcript": "Dinner in minutes. Follow."},
    )
    await run_step({"redis": redis}, queued.json()["job_id"], "ENGINE")
    async with factory() as db:
        row = await db.scalar(select(DraftReview))
        assert row.version == 1 and not row.data["visual_execution_verified"]


async def test_manual_publish_is_reminder_not_verified_publication(harness):
    client, factory, _ = harness
    await register(client)
    idea = await idea_seed(factory)
    async with factory() as db:
        user = await db.scalar(select(User))
        service = PublishingService(db, user.id)
        job = await service.create(
            idea,
            PublishInput(
                version=1,
                approved=True,
                scheduled_at=now() - timedelta(seconds=1),
                assets=[{"kind": "video", "url": "https://example.com/video.mp4"}],
                mode="manual",
            ),
        )
        await db.commit()
        result = await service.process(job.id)
        assert result["status"] == "awaiting_manual"
        from app.models.engine import Publication

        assert await db.scalar(select(Publication)) is None


async def test_uncertain_publish_never_resubmits(harness, monkeypatch):
    client, factory, _ = harness
    await register(client)
    idea = await idea_seed(factory)
    monkeypatch.setenv("META_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("PUBLISHING_MEDIA_HOSTS", "example.com")
    from app.core.config import get_settings

    get_settings.cache_clear()
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(
            Capability(
                user_id=user.id,
                platform="instagram",
                name="publish_reel",
                status="proven",
                data={"proof": "test_fixture"},
            )
        )
        await db.commit()
        service = PublishingService(db, user.id)
        job = await service.create(
            idea,
            PublishInput(
                version=1,
                approved=True,
                scheduled_at=now() - timedelta(seconds=1),
                assets=[{"kind": "video", "url": "https://example.com/video.mp4"}],
            ),
        )
        job.status = "uncertain"
        job.data = {**job.data, "publish_attempted": True, "container_id": "container-1"}
        await db.commit()
        service.call = AsyncMock(return_value={"status_code": "PUBLISHED"})
        result = await service.process(job.id)
        assert result["status"] == "uncertain"
        assert service.call.await_args.args[1] == "GET"
        assert service.call.await_count == 1


async def test_changed_version_requires_fresh_publish_approval(harness):
    from app.schemas.engine import IdeaEditInput
    from app.services.versions import VersionService

    client, factory, _ = harness
    await register(client)
    idea = await idea_seed(factory)
    async with factory() as db:
        user = await db.scalar(select(User))
        service = PublishingService(db, user.id)
        job = await service.create(
            idea,
            PublishInput(
                version=1,
                approved=True,
                scheduled_at=now() - timedelta(seconds=1),
                assets=[{"kind": "video", "url": "https://example.com/video.mp4"}],
                mode="manual",
            ),
        )
        await db.commit()
        await VersionService(db, user.id).edit(
            idea, IdeaEditInput(expected_version=1, changes={"caption": "Changed since approval"})
        )
        await db.commit()
        result = await service.process(job.id)
        assert result["status"] == "held" and result["error"] == "FRESH_APPROVAL_REQUIRED"
