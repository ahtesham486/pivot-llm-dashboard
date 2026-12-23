from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import Allowance, AllowanceTransaction, IdeaVersion, PlanSlot
from app.models.entities import AuditRun, ContentIdea, User, now
from app.schemas.engine import SlotGenerateInput
from app.services.engine_policy import (
    distribute,
    format_scores,
    sample_comments,
    validate_references,
)
from app.services.planner import PlannerService
from tests.conftest import register
from tests.test_pipeline import IDEA


async def idea_seed(factory):
    async with factory() as db:
        user = await db.scalar(select(User))
        run = AuditRun(user_id=user.id, kind="audit", status="completed", steps={}, context={})
        db.add(run)
        await db.flush()
        idea = ContentIdea(user_id=user.id, run_id=run.id, position=0, data=IDEA)
        db.add(idea)
        await db.commit()
        return idea.id


def idem(key):
    return {"Idempotency-Key": key}


async def test_manual_versions_auto_lock_merge_and_idempotency(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    idea = await idea_seed(factory)
    history = (await client.get(f"/api/v1/content-ideas/{idea}/versions", headers=headers)).json()
    assert history["current_version"] == 1
    body = {"expected_version": 1, "changes": {"caption": "My own exact caption"}}
    response = await client.patch(
        f"/api/v1/content-ideas/{idea}", headers={**headers, **idem("manual-edit-1")}, json=body
    )
    assert response.status_code == 200, response.text
    assert response.json()["version"] == 2
    assert "caption" in response.json()["locks"]
    repeat = await client.patch(
        f"/api/v1/content-ideas/{idea}", headers={**headers, **idem("manual-edit-1")}, json=body
    )
    assert repeat.json() == response.json()
    mismatch = await client.patch(
        f"/api/v1/content-ideas/{idea}",
        headers={**headers, **idem("manual-edit-1")},
        json={**body, "changes": {"caption": "different"}},
    )
    assert mismatch.status_code == 409
    locked = await client.patch(
        f"/api/v1/content-ideas/{idea}",
        headers={**headers, **idem("manual-edit-2")},
        json={"expected_version": 2, "changes": {"caption": "cannot overwrite"}},
    )
    assert locked.status_code == 409
    unlocked = await client.patch(
        f"/api/v1/content-ideas/{idea}",
        headers={**headers, **idem("manual-edit-3")},
        json={"expected_version": 2, "changes": {"caption": "new"}, "unlock": ["caption"]},
    )
    assert unlocked.status_code == 200, unlocked.text
    history = (await client.get(f"/api/v1/content-ideas/{idea}/versions", headers=headers)).json()
    assert history["versions"][0]["content"]["caption"] == IDEA["caption"]
    assert history["versions"][1]["content"]["caption"] == "My own exact caption"


async def test_cross_tenant_versions_rejected(harness):
    client, factory, _ = harness
    await register(client)
    idea = await idea_seed(factory)
    other, _ = await register(client, "other")
    assert (
        await client.get(f"/api/v1/content-ideas/{idea}/versions", headers=other)
    ).status_code == 404


async def test_iteration_preserves_locks_and_caps_lineage(harness, monkeypatch):
    from app.schemas.audit import ContentPiece
    from app.schemas.engine import IterateInput, LockInput
    from app.services.versions import VersionService

    client, factory, _ = harness
    await register(client)
    idea = await idea_seed(factory)
    async with factory() as db:
        user = await db.scalar(select(User))
        service = VersionService(db, user.id)
        await service.lock(idea, LockInput(expected_version=1, fields=["hook"]))
        llm = AsyncMock(run_id=None)
        for i in range(3):
            piece = ContentPiece.model_validate(
                {**IDEA, "hook": "MODEL TRIED TO CHANGE LOCK", "caption": f"iteration {i}"}
            )
            from app.schemas.identity import SubjectAudit

            llm.generate.side_effect = [piece, SubjectAudit(mentions=[], uncertainty=[])]
            output = await service.iterate(
                idea,
                IterateInput(
                    expected_version=i + 2, instruction="shorten caption", fields=["caption"]
                ),
                llm,
            )
            assert output["content"]["hook"] == IDEA["hook"]
            await db.commit()
        with pytest.raises(AppError, match="Three model regenerations"):
            await service.iterate(
                idea, IterateInput(expected_version=5, instruction="another change"), llm
            )


async def test_clarification_does_not_call_model(harness):
    from app.schemas.engine import IterateInput
    from app.services.versions import VersionService

    client, factory, _ = harness
    await register(client)
    idea = await idea_seed(factory)
    async with factory() as db:
        user = await db.scalar(select(User))
        llm = AsyncMock()
        result = await VersionService(db, user.id).iterate(
            idea, IterateInput(expected_version=1, instruction="improve it"), llm
        )
        assert result["clarification_required"]
        llm.generate.assert_not_called()


async def test_planner_overlap_formats_trends_and_free_moves(harness):
    client, _, _ = harness
    headers, _ = await register(client)
    start = now().date()
    body = {
        "start_date": str(start),
        "end_date": str(start + timedelta(days=6)),
        "publishing_days": list(range(7)),
        "approach": "flexible",
        "quantities": {"reel": 4, "carousel": 1, "static": 1},
        "trend_formats": ["reel"],
    }
    response = await client.post(
        "/api/v1/plans", headers={**headers, **idem("create-plan-1")}, json=body
    )
    assert response.status_code == 201, response.text
    plan = response.json()
    assert len(plan["slots"]) == 7
    assert sum(s["trend"] for s in plan["slots"]) == 1
    overlap = await client.post(
        "/api/v1/plans", headers={**headers, **idem("create-plan-2")}, json=body
    )
    assert overlap.status_code == 409
    slot = plan["slots"][0]
    moved = await client.patch(
        f"/api/v1/planner/slots/{slot['id']}",
        headers={**headers, **idem("move-slot-001")},
        json={"publish_date": str(start + timedelta(days=2))},
    )
    assert moved.status_code == 200, moved.text
    balance = (await client.get("/api/v1/planner/allowance", headers=headers)).json()
    assert balance["generations_used"] == 0
    invalid = {**body, "trend_formats": ["reel", "static"], "quantities": {"reel": 5}}
    assert (
        await client.post(
            "/api/v1/plans", headers={**headers, **idem("create-plan-3")}, json=invalid
        )
    ).status_code == 422


async def create_service_plan(factory):
    from app.schemas.engine import PlanInput

    async with factory() as db:
        user = await db.scalar(select(User))
        service = PlannerService(db, user.id)
        day = (await service.clock()).date()
        plan = await service.create(
            PlanInput(
                start_date=day,
                end_date=day,
                publishing_days=[day.weekday()],
                quantities={"reel": 1},
            )
        )
        await db.commit()
        return user.id, plan["slots"][0]["id"]


async def test_failed_generation_releases_reservation(harness, monkeypatch):
    client, factory, _ = harness
    await register(client)
    user_id, slot_id = await create_service_plan(factory)
    monkeypatch.setattr(
        "app.services.generation.GenerationService.evidence",
        AsyncMock(return_value=[{"id": "source"}]),
    )
    monkeypatch.setattr(
        "app.services.generation.GenerationService.generate",
        AsyncMock(side_effect=AppError("LLM_UNAVAILABLE", "provider failed", 502)),
    )
    async with factory() as db:
        with pytest.raises(AppError):
            await PlannerService(db, user_id).generate_slot(
                slot_id, SlotGenerateInput(), "retry-key"
            )
    async with factory() as db:
        allowance = await db.scalar(select(Allowance))
        assert allowance.generations == 0
        assert allowance.reserved_generations == 0
        tx = await db.scalar(select(AllowanceTransaction))
        assert tx.status == "released"
        assert (await db.get(PlanSlot, slot_id)).idea_id is None


async def test_slot_success_retry_charges_once(harness, monkeypatch):
    client, factory, _ = harness
    await register(client)
    user_id, slot_id = await create_service_plan(factory)
    monkeypatch.setattr(
        "app.services.generation.GenerationService.evidence",
        AsyncMock(return_value=[{"id": "source"}]),
    )
    generated = {
        "lane": "own",
        "format": "reel",
        "objective": "both",
        "content": IDEA,
        "evidence": [{"source_id": "source"}],
        "rationale": "Observed theme",
        "limitations": [],
        "category": "topic",
    }
    generate = AsyncMock(return_value=generated)
    monkeypatch.setattr("app.services.generation.GenerationService.generate", generate)
    async with factory() as db:
        service = PlannerService(db, user_id)
        first = await service.generate_slot(slot_id, SlotGenerateInput(), "first-request")
        second = await service.generate_slot(slot_id, SlotGenerateInput(), "second-request")
        assert first["idea_id"] == second["idea_id"]
        assert second["already_generated"]
    assert generate.await_count == 1
    async with factory() as db:
        row = await db.scalar(select(Allowance))
        assert row.generations == 1 and row.reserved_generations == 0
        assert len((await db.scalars(select(IdeaVersion))).all()) == 1


def test_typed_evidence_rejects_unknown_and_changed_numbers():
    evidence = [{"id": "A", "metrics": {"views": 123}}]
    assert validate_references(
        {"evidence": [{"source_id": "A", "metric": "views", "value": 123}]}, evidence
    )
    with pytest.raises(AppError):
        validate_references({"evidence": [{"source_id": "B"}]}, evidence)
    with pytest.raises(AppError):
        validate_references(
            {"evidence": [{"source_id": "A", "metric": "views", "value": 999}]}, evidence
        )


def test_format_scoring_invalid_and_unconfirmed_personal_weight():
    result = format_scores(
        {"reel": "strong", "carousel": "weak"}, "reach", personal={"reel": 100}, mature_posts=100
    )
    assert result["winner"] == "reel"
    assert all(r["personal_weight"] == 0 for r in result["scores"])
    assert format_scores({}, "reach")["reframe_required"]


def test_comment_sampling_deterministic_and_distinct():
    comments = [
        {"id": str(i), "likes": i, "created_at": f"{i:06}", "text": "comment"} for i in range(1000)
    ]
    first = sample_comments(comments, "post-a")
    assert len(first) == len({c["id"] for c in first}) == 400
    assert first == sample_comments(list(reversed(comments)), "post-a")
    assert set(distribute({"reel": 4, "carousel": 2})) == {"reel", "carousel"}


async def test_oauth_missing_and_invalid_state_never_falls_back(harness, monkeypatch):
    from app.core.config import get_settings

    client, _, _ = harness
    monkeypatch.setenv("FRONTEND_URL", "")
    monkeypatch.setenv("ALLOW_CODE_ONLY_OAUTH", "false")
    get_settings.cache_clear()
    provider = AsyncMock()
    monkeypatch.setattr("app.api.instagram.InstagramService.login_or_register", provider)
    assert (await client.get("/api/v1/instagram/callback?code=valid-code")).status_code == 400
    assert (
        await client.get("/api/v1/instagram/callback?code=valid-code&state=invalid")
    ).status_code == 400
    provider.assert_not_called()


async def test_custom_auth_and_profile_onboarding(harness):
    client, _, _ = harness
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "first_name": "Creator",
            "email": "creator@example.com",
            "password": "LongEnoughSecret12",
            "timezone": "Asia/Karachi",
            "consent_version": "v1",
        },
    )
    assert response.status_code == 201, response.text
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "creator@example.com", "password": "LongEnoughSecret12"},
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    onboarding = await client.get("/api/v1/onboarding", headers=headers)
    assert onboarding.status_code == 200
    assert not onboarding.json()["steps"][0]["complete"]


async def test_onboarding_ignores_unrelated_completed_jobs(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(AuditRun(user_id=user.id, kind="memory", status="completed", steps={}, context={}))
        await db.commit()
    response = await client.get("/api/v1/onboarding", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["analysis"] is None
    assert not response.json()["steps"][-1]["complete"]


async def test_planner_replacement_retains_lineage_and_failure_preserves_version(
    harness, monkeypatch
):
    from app.models.engine import IdeaState

    client, factory, _ = harness
    await register(client)
    user_id, slot_id = await create_service_plan(factory)
    monkeypatch.setattr(
        "app.services.generation.GenerationService.evidence",
        AsyncMock(return_value=[{"id": "source"}]),
    )
    package = {
        "lane": "own",
        "format": "reel",
        "objective": "both",
        "content": dict(IDEA),
        "evidence": [{"source_id": "source"}],
        "rationale": "Observed theme",
        "limitations": [],
        "category": "topic",
    }
    generate = AsyncMock(return_value=package)
    monkeypatch.setattr("app.services.generation.GenerationService.generate", generate)
    async with factory() as db:
        service = PlannerService(db, user_id)
        first = await service.generate_slot(slot_id, SlotGenerateInput(), "lineage-initial")
        generate.return_value = {**package, "content": {**IDEA, "caption": "Replacement caption"}}
        replacement = await service.generate_slot(
            slot_id, SlotGenerateInput(replacement=True), "lineage-replace"
        )
        assert replacement["idea_id"] == first["idea_id"]
        state = await db.scalar(select(IdeaState).where(IdeaState.idea_id == first["idea_id"]))
        assert state.current_version == 2 and state.regenerations == 1
        generate.side_effect = AppError("LLM_UNAVAILABLE", "provider failed", 502)
        with pytest.raises(AppError):
            await service.generate_slot(
                slot_id, SlotGenerateInput(replacement=True), "lineage-failed"
            )
    async with factory() as db:
        idea = await db.get(ContentIdea, first["idea_id"])
        assert idea.data["caption"] == "Replacement caption"
        versions = (await db.scalars(select(IdeaVersion).order_by(IdeaVersion.number))).all()
        assert len(versions) == 2 and versions[0].data["caption"] == IDEA["caption"]
        allowance = await db.scalar(select(Allowance))
        assert allowance.generations == 1 and allowance.replacements == 1
        assert allowance.reserved_replacements == 0


async def test_daily_delivery_local_time_pause_and_durable_deduplication(harness):
    from datetime import datetime, timezone

    from app.models.engine import CreatorProfile, EngineEvent
    from app.services.delivery import delivery_due, enqueue_delivery

    client, factory, redis = harness
    await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        profile = CreatorProfile(
            user_id=user.id,
            timezone="Asia/Karachi",
            data={"daily_auto_generate": True, "daily_delivery_time": "09:00"},
        )
        db.add(profile)
        await db.commit()
        instant = now().replace(hour=4, minute=1, second=0, microsecond=0)
        assert delivery_due(profile, instant.replace(hour=3)) is None
        assert delivery_due(profile, instant) == instant.date()
        first = await enqueue_delivery(db, redis, user.id, instant)
        assert first
        assert await enqueue_delivery(db, redis, user.id, instant) is None
        assert (
            len(
                (
                    await db.scalars(
                        select(EngineEvent).where(EngineEvent.kind == "daily_delivery_queued")
                    )
                ).all()
            )
            == 1
        )
        profile.data = {**profile.data, "paused": True}
        assert delivery_due(profile, instant) is None
        profile.timezone = "America/New_York"
        profile.data = {**profile.data, "paused": False}
        # Spring DST jump still follows wall-clock delivery time, without duplicate hours.
        assert delivery_due(profile, datetime(2026, 3, 8, 12, 59, tzinfo=timezone.utc)) is None
        assert (
            delivery_due(profile, datetime(2026, 3, 8, 13, 0, tzinfo=timezone.utc)).isoformat()
            == "2026-03-08"
        )


async def test_curated_leaders_require_fresh_niche_match_and_preserve_selection(harness):
    from app.models.engine import AdminConfiguration, CreatorProfile
    from app.models.entities import Influencer
    from app.services.leaders import assign_curated_leaders

    client, factory, _ = harness
    await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(
            CreatorProfile(
                user_id=user.id,
                timezone="Asia/Karachi",
                data={"content_areas": ["Fitness"], "country": "Pakistan"},
            )
        )
        leader = {
            "username": "screened_fitness",
            "content_areas": ["fitness"],
            "tier": "micro",
            "source_url": "https://www.instagram.com/screened_fitness/",
            "reviewed_at": (now() - timedelta(days=1)).isoformat(),
            "expires_at": (now() + timedelta(days=20)).isoformat(),
            "screening_notes": "Reviewed public fitness posts",
        }
        db.add(
            AdminConfiguration(
                key="leader_catalogue",
                version=1,
                data={
                    "leaders": [
                        leader,
                        {**leader, "username": "unrelated", "content_areas": ["finance"]},
                        {
                            **leader,
                            "username": "expired",
                            "expires_at": (now() - timedelta(hours=1)).isoformat(),
                        },
                    ]
                },
            )
        )
        await db.commit()
        result = await assign_curated_leaders(db, user.id)
        assert result["selected"] == 1
        saved = (await db.scalars(select(Influencer))).all()
        assert [r.username for r in saved] == ["screened_fitness"]
        repeat = await assign_curated_leaders(db, user.id)
        assert repeat["source"] == "existing_selection"
        assert len((await db.scalars(select(Influencer))).all()) == 1


async def test_export_uses_selected_saved_version_without_model(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    idea = await idea_seed(factory)
    await client.patch(
        f"/api/v1/content-ideas/{idea}",
        headers={**headers, **idem("export-edit")},
        json={"expected_version": 1, "changes": {"caption": "Changed after original"}},
    )
    original = await client.get(f"/api/v1/content-ideas/{idea}/export?version=1", headers=headers)
    current = await client.get(
        f"/api/v1/content-ideas/{idea}/export?version=2&format=markdown", headers=headers
    )
    assert original.status_code == current.status_code == 200
    assert original.json()["content"]["caption"] == IDEA["caption"]
    assert "Changed after original" in current.text
    assert (
        await client.get(f"/api/v1/content-ideas/{idea}/export?version=99", headers=headers)
    ).status_code == 404
    async with factory() as db:
        from app.models.entities import LLMCall

        assert not (await db.scalars(select(LLMCall))).all()


async def test_hidden_leader_redaction_keeps_own_evidence_and_internal_records(harness):
    from app.models.entities import Influencer, Reel
    from app.services.redaction import hide_leaders

    client, factory, _ = harness
    await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(
            Influencer(user_id=user.id, username="known_leader", profile={"name": "Leader Name"})
        )
        db.add(
            Reel(
                user_id=user.id,
                shortcode="LeaderCode",
                owner_type="influencer",
                data={},
            )
        )
        await db.commit()
        value = {
            "text": "@known_leader Leader Name https://www.instagram.com/known_leader/ https://www.instagram.com/reel/LeaderCode/",
            "own": "https://www.instagram.com/reel/OwnCode/",
            "owner_id": "private",
        }
        masked = await hide_leaders(db, user.id, value)
        assert "known_leader" not in masked["text"] and "LeaderCode" not in masked["text"]
        assert "Leader Name" not in masked["text"] and "owner_id" not in masked
        assert masked["own"] == value["own"]
        assert (await db.scalar(select(Influencer))).username == "known_leader"


async def test_disconnect_revokes_capability_and_preserves_saved_package(harness):
    from app.models.engine import Capability
    from app.models.entities import InstagramAccount

    client, factory, _ = harness
    headers, _ = await register(client)
    idea = await idea_seed(factory)
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(
            Capability(
                user_id=user.id,
                platform="instagram",
                name="publish_reel",
                status="proven",
                data={"verification": "test"},
            )
        )
        await db.commit()
    response = await client.delete("/api/v1/instagram/disconnect", headers=headers)
    assert response.status_code == 204, response.text
    async with factory() as db:
        assert not (await db.scalars(select(Capability))).all()
        assert not (await db.scalars(select(InstagramAccount))).all()
        assert (await db.get(ContentIdea, idea)).data == IDEA


async def test_outcomes_manual_metrics_never_become_learning_and_reports_freeze(
    harness, monkeypatch
):
    from app.core.config import get_settings
    from app.schemas.engine import PublicationInput
    from app.services.outcomes import OutcomeService

    client, factory, _ = harness
    await register(client)
    monkeypatch.setenv("OUTCOME_CAPTURE_GRACE_HOURS", "24")
    get_settings.cache_clear()
    async with factory() as db:
        user = await db.scalar(select(User))
        service = OutcomeService(db, user.id)
        publication = await service.register(
            PublicationInput(
                platform_post_id="recorded-only",
                origin="creator_original",
                published_at=now() - timedelta(days=7, hours=1),
            )
        )
        outcome = await service.observe(
            publication.id, "d7", now(), {"views": 900}, "creator_supplied"
        )
        assert not outcome.data["learning_eligible"] and not publication.verified
        with pytest.raises(AppError, match="at least 28 days"):
            await service.observe(publication.id, "d28", now(), {"views": 900}, "meta")
        start, end = (now() - timedelta(days=8)).date(), (now() - timedelta(days=1)).date()
        report = await service.report("weekly", start, end)
        await db.commit()
        assert report.facts["mature_eligible_outcomes"] == 0
        frozen = report.facts.copy()
        outcome.data = {**outcome.data, "learning_eligible": True}
        await db.commit()
        repeat = await service.report("weekly", start, end)
        assert repeat.id == report.id and repeat.facts == frozen


def test_draft_alignment_rejects_invented_transcript_and_visual_claims():
    from app.schemas.engine import DraftAssessment
    from app.services.draft_validation import validate_alignment

    finding = {
        "element": "hook",
        "assigned_path": ["hook"],
        "assigned_quote": IDEA["hook"],
        "draft_quote": IDEA["hook"],
        "verdict": "kept",
        "explanation": "Spoken opening retained",
    }

    def assessment(item):
        return DraftAssessment(
            alignment=[item],
            kept=[],
            changed=[],
            omitted=[],
            strengths=[],
            fixes=[],
            limitations=[],
        )

    validate_alignment(assessment(finding), {"hook": IDEA["hook"]}, IDEA["hook"])
    with pytest.raises(AppError, match="element does not match"):
        validate_alignment(assessment({**finding, "element": "payoff"}), IDEA, IDEA["hook"])
    with pytest.raises(AppError, match="beat role"):
        validate_alignment(
            assessment(
                {
                    **finding,
                    "element": "payoff",
                    "assigned_path": ["script", 0, "text"],
                    "assigned_quote": IDEA["script"][0]["text"],
                }
            ),
            IDEA,
            IDEA["script"][0]["text"],
        )
    with pytest.raises(AppError, match="Draft quote did not match"):
        validate_alignment(
            assessment({**finding, "draft_quote": "Invented delivered speech"}), IDEA, IDEA["hook"]
        )
    with pytest.raises(AppError, match="cannot verify visual"):
        validate_alignment(
            assessment(
                {**finding, "assigned_path": ["shot_list", 0], "assigned_quote": "Hands chopping"}
            ),
            IDEA,
            IDEA["hook"],
        )
    with pytest.raises(AppError, match="Assigned quote did not match"):
        validate_alignment(
            assessment({**finding, "assigned_quote": "Invented assignment"}), IDEA, IDEA["hook"]
        )


async def test_discovery_overlap_removal_and_caption_updates_without_model(harness, monkeypatch):
    from app.models.engine import SourceEvidence
    from app.models.entities import Reel
    from app.services.discovery import DiscoveryService
    from app.services.generation import GenerationService
    from app.services.ingestion import IngestionService

    client, factory, _ = harness
    await register(client)
    timestamp = now() - timedelta(days=1)
    listing = AsyncMock(
        return_value=[
            {
                "id": "active-post",
                "caption": "Edited caption",
                "timestamp": timestamp.isoformat(),
                "media_type": "VIDEO",
                "permalink": "https://www.instagram.com/reel/ActiveCode/",
                "like_count": 4,
                "comments_count": 0,
            }
        ]
    )
    monkeypatch.setattr("app.services.instagram.InstagramService.media", listing)
    monkeypatch.setattr(
        "app.services.instagram.InstagramService.profile",
        AsyncMock(return_value={"user_id": "ig-creator", "username": "creator"}),
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        current_listing = listing.return_value
        listing.return_value = [
            {**current_listing[0], "caption": "Original caption"},
            {
                **current_listing[0],
                "id": "removed-post",
                "caption": "Original caption",
                "permalink": "https://www.instagram.com/reel/RemovedCode/",
            },
        ]
        await IngestionService(db, user.id).synchronize("bootstrap", dispatch=False)
        from app.models.engine import AccountSync

        sync = await db.scalar(select(AccountSync))
        sync.data = {**sync.data, "last_reconciliation": (now() - timedelta(days=8)).isoformat()}
        listing.return_value = current_listing
        db.add(
            Reel(
                user_id=user.id,
                shortcode="RemovedCode",
                owner_type="self",
                data={"caption": "Must not be reused after removal"},
            )
        )
        await db.commit()
        result = await DiscoveryService(db, user.id).discover(force=True)
        assert result["complete_overlap"] and result["changed_captions"] == 1
        assert result["removed_posts"] == 1
        assert result["model_calls"] == result["transcription_calls"] == 0
        assert result["high_water"] == timestamp.isoformat()
        removed = await db.scalar(
            select(SourceEvidence).where(SourceEvidence.external_id == "removed-post")
        )
        assert not removed.eligible
        available = await GenerationService(db, user.id).evidence("own")
        assert not any("Must not be reused" in row.get("caption", "") for row in available)
        cached = await DiscoveryService(db, user.id).discover()
        assert cached["cached"] and listing.await_count == 2
        listing.return_value = []
        empty = await DiscoveryService(db, user.id).discover(force=True)
        assert not empty["complete_overlap"] and empty["high_water"] == result["high_water"]
        active = await db.scalar(
            select(SourceEvidence).where(SourceEvidence.external_id == "active-post")
        )
        assert active.eligible  # Unexplained empty provider listing cannot delete all history.


def test_operations_never_treat_missing_cost_as_free_or_invent_latency():
    from types import SimpleNamespace

    from app.services.operations import usage_summary

    calls = [
        SimpleNamespace(
            model="a", success=True, usage={"cost": 0.0, "total_tokens": 12, "latency_ms": 20}
        ),
        SimpleNamespace(model="b", success=False, usage={}),
        SimpleNamespace(model="a", success=True, usage={"cost": 0.02, "latency_ms": 100}),
    ]
    result = usage_summary(calls)
    assert result["reported_cost_usd"] == 0.02
    assert result["priced_calls"] == 2 and result["unpriced_calls"] == 1
    assert result["calls_missing_token_usage"] == 2
    assert result["latency_ms"]["p50"] == 20 and result["latency_ms"]["p95"] == 100
    assert not result["all_in_cost_known"]


async def test_restore_retains_history_requires_unlock_and_is_free(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    idea = await idea_seed(factory)
    changed = await client.patch(
        f"/api/v1/content-ideas/{idea}",
        headers={**headers, **idem("restore-edit")},
        json={"expected_version": 1, "changes": {"caption": "Creator investment"}},
    )
    assert changed.status_code == 200
    path = f"/api/v1/content-ideas/{idea}/restore"
    blocked = await client.post(
        path,
        headers={**headers, **idem("restore-locked")},
        json={"expected_version": 2, "restore_version": 1},
    )
    assert blocked.status_code == 409
    body = {"expected_version": 2, "restore_version": 1, "unlock": ["caption"]}
    restored = await client.post(path, headers={**headers, **idem("restore-approved")}, json=body)
    assert restored.status_code == 200, restored.text
    assert restored.json()["content"]["caption"] == IDEA["caption"]
    assert restored.json()["version"] == 3
    repeat = await client.post(path, headers={**headers, **idem("restore-approved")}, json=body)
    assert repeat.json() == restored.json()
    history = (await client.get(f"/api/v1/content-ideas/{idea}/versions", headers=headers)).json()
    assert history["versions"][1]["content"]["caption"] == "Creator investment"
    assert history["remaining_regenerations"] == 3


async def test_leader_selection_preserves_history_and_failure_keeps_old_selection(harness):
    from app.models.entities import Influencer, Reel
    from app.schemas.normalized import ProfileNormalized
    from app.services.generation import GenerationService
    from app.services.leaders import select_leader_handles, selected_leaders

    client, factory, _ = harness
    await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        for handle in ["old_one", "old_two", "old_three"]:
            db.add(Influencer(user_id=user.id, username=handle, profile={}))
        db.add(
            Reel(
                user_id=user.id,
                shortcode="old-code",
                owner_type="influencer",
                data={"caption": "old selection only", "leader_username": "old_one"},
            )
        )
        await db.commit()
        scraper = AsyncMock()
        scraper.get_profile.side_effect = AppError("SCRAPE_ERROR", "Unavailable", 502)
        with pytest.raises(AppError):
            await select_leader_handles(db, user.id, ["handlytech"], scraper, "failed-selection")
        assert len((await db.scalars(selected_leaders(user.id))).all()) == 3
        scraper.get_profile.side_effect = None
        scraper.get_profile.return_value = ProfileNormalized(
            username="handlytech", name="Handly Tech"
        )
        result = await select_leader_handles(
            db, user.id, ["handlytech"], scraper, "selected-handly"
        )
        assert result["history_preserved"]
        assert [row.username for row in (await db.scalars(selected_leaders(user.id))).all()] == [
            "handlytech"
        ]
        assert len((await db.scalars(select(Influencer))).all()) == 4
        assert not await GenerationService(db, user.id).evidence("leader")
        await select_leader_handles(db, user.id, ["handlytech"], scraper, "selected-handly")
        assert scraper.get_profile.await_count == 2


async def test_influencer_limit_checked_before_paid_acquisition(harness):
    from app.models.entities import Influencer
    from app.services.pipeline import Pipeline

    client, factory, redis = harness
    await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        for handle in ["one", "two", "three"]:
            db.add(Influencer(user_id=user.id, username=handle, profile={}))
        run = AuditRun(
            user_id=user.id,
            kind="influencer_add",
            status="running",
            steps={},
            context={"username": "fourth"},
        )
        db.add(run)
        await db.commit()
        pipeline = Pipeline(db, redis, run)
        pipeline.scraper.get_profile = AsyncMock()
        with pytest.raises(AppError, match="Maximum saved influencers"):
            await pipeline.influencer_add()
        pipeline.scraper.get_profile.assert_not_called()


async def test_steering_defaults_require_consent_and_three_ignores_suppress_prompt(harness):
    from app.models.engine import CreatorProfile, EngineEvent

    client, factory, _ = harness
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(CreatorProfile(user_id=user.id, timezone="Asia/Karachi", data={}))
        for index in range(5):
            db.add(
                EngineEvent(
                    user_id=user.id,
                    event_key=f"steering-history-{index}",
                    kind="steering",
                    data={"chips": ["more_examples"], "elements": ["script"], "persistent": False},
                )
            )
        await db.commit()
    suggestions = (
        await client.get("/api/v1/steering-preferences/suggestions", headers=headers)
    ).json()
    assert suggestions["suggestions"][0]["occurrences"] == 5
    assert not suggestions["automatic_preference_changes"]
    ranked = (await client.get("/api/v1/steering-chips?element=script", headers=headers)).json()
    assert ranked["chips"][0] == "more_examples"
    body = {"element": "script", "chip": "more_examples", "action": "ignore"}
    first = await client.post(
        "/api/v1/steering-preferences", headers={**headers, **idem("ignore-first")}, json=body
    )
    assert first.status_code == 200, first.text
    repeat = await client.post(
        "/api/v1/steering-preferences", headers={**headers, **idem("ignore-first")}, json=body
    )
    assert repeat.json()["state"]["ignored"] == 1
    for index in range(2):
        await client.post(
            "/api/v1/steering-preferences",
            headers={**headers, **idem(f"ignore-next-{index}")},
            json=body,
        )
    assert not (
        await client.get("/api/v1/steering-preferences/suggestions", headers=headers)
    ).json()["suggestions"]
    accepted = await client.post(
        "/api/v1/steering-preferences",
        headers={**headers, **idem("accept-default")},
        json={**body, "action": "accept"},
    )
    assert accepted.json()["defaults"]["script"] == ["more_examples"]
    async with factory() as db:
        profile = await db.scalar(select(CreatorProfile))
        assert profile.data["steering_defaults"]["script"] == ["more_examples"]
        decisions = (
            await db.scalars(
                select(EngineEvent).where(EngineEvent.kind == "steering_preference_decision")
            )
        ).all()
        assert len(decisions) == 4 and decisions[-1].data["explicit_consent"]


async def test_voice_transcript_and_chips_share_same_scoped_iteration(harness):
    from app.schemas.audit import ContentPiece
    from app.schemas.engine import IterateInput
    from app.services.versions import VersionService

    client, factory, _ = harness
    await register(client)
    idea = await idea_seed(factory)
    async with factory() as db:
        user = await db.scalar(select(User))
        llm = AsyncMock(run_id=None)
        piece = ContentPiece.model_validate({**IDEA, "caption": "Shorter with an example"})
        from app.schemas.identity import SubjectAudit

        llm.generate.side_effect = [piece, SubjectAudit(mentions=[], uncertainty=[])]
        result = await VersionService(db, user.id).iterate(
            idea,
            IterateInput(
                expected_version=1,
                voice_transcript="Please shorten the caption",
                chips=["more_examples"],
                fields=["caption"],
            ),
            llm,
        )
        assert result["content"]["caption"] == "Shorter with an example"
        payload = llm.generate.await_args_list[0].args[1]
        assert payload["instruction"] == "Please shorten the caption"
        assert payload["chips"] == ["more_examples"] and payload["allowed_fields"] == ["caption"]
        assert result["content"]["hook"] == IDEA["hook"]


def test_apify_memory_rejects_invalid_non_power_of_two(monkeypatch):
    from pydantic import ValidationError

    from app.core.config import Settings

    with pytest.raises(ValidationError, match="power of two"):
        Settings(apify_memory_mb=14336)
    assert Settings(apify_memory_mb=8192).apify_memory_mb == 8192


async def test_scrape_failure_does_not_restart_billable_actor_job(harness, monkeypatch):
    from app.core.errors import ScrapeError
    from app.workers.jobs import run_step

    client, factory, redis = harness
    headers, _ = await register(client)
    queued = await client.put(
        "/api/v1/influencers/selection", headers=headers, json={"usernames": ["handlytech"]}
    )
    assert queued.status_code == 202
    before = redis.enqueue_job.await_count
    monkeypatch.setattr(
        "app.services.pipeline.Pipeline.execute",
        AsyncMock(
            side_effect=ScrapeError(
                "Provider rejected request", provider_status=400, retry_safe=False
            )
        ),
    )
    await run_step({"redis": redis}, queued.json()["job_id"], "INFLUENCER_SELECT")
    assert redis.enqueue_job.await_count == before
    async with factory() as db:
        run = await db.get(AuditRun, queued.json()["job_id"])
        assert run.status == "failed" and run.steps["INFLUENCER_SELECT"]["attempts"] == 1
        assert run.steps["INFLUENCER_SELECT"]["error_details"]["retry_safe"] is False


@pytest.mark.parametrize(
    "instruction,fields,ambiguous",
    [
        ("bhai kuch aur", [], True),
        ("CTA change kro", ["cta"], False),
        ("Hook ko 8 lafzon mein kar do", ["hook"], False),
        ("CTA mein save krny ko bolo", ["cta"], False),
        ("Shorten caption", ["caption"], False),
    ],
)
def test_steering_intent_abstains_only_without_concrete_direction(instruction, fields, ambiguous):
    from app.schemas.engine import IterateInput
    from app.services.steering_intent import steering_clarification

    result = steering_clarification(
        IterateInput(expected_version=1, instruction=instruction, fields=fields)
    )
    assert bool(result) == ambiguous
    if result:
        assert 2 <= len(result["options"]) <= 4 and result["charged"] is False


async def test_completed_job_does_not_claim_full_onboarding_with_missing_lanes(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        from app.models.entities import InstagramAccount

        account = await db.scalar(select(InstagramAccount))
        db.add(
            AuditRun(
                user_id=user.id,
                kind="engine",
                status="completed",
                steps={},
                context={
                    "action": "bootstrap",
                    "foundation_snapshot": {
                        "account_id": account.id,
                        "provider_user_id": account.ig_user_id,
                    },
                    "REELS_ANALYSIS": {"reels": [{"shortcode": "observed"}]},
                    "INFLUENCERS": {"influencers": []},
                },
            )
        )
        await db.commit()
    response = await client.get("/api/v1/onboarding", headers=headers)
    assert response.status_code == 200
    assert response.json()["analysis"]["status"] == "completed"
    assert response.json()["analysis"]["readiness"]["own_content_analyzed"]
    assert not response.json()["steps"][-1]["complete"]
