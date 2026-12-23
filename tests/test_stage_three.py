from copy import deepcopy
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import (
    CreatorProfile,
    IdeaVersion,
    SourceEvidence,
)
from app.models.entities import AuditRun, InstagramAccount, User, now
from app.schemas.audit import ContentPiece
from app.schemas.engine import IterateInput
from app.schemas.identity import IdentityInference, SubjectAudit
from app.services import identity
from app.services.generation import GenerationService
from app.services.versions import VersionService
from app.workers.jobs import run_step
from tests.conftest import register
from tests.test_engine import idea_seed
from tests.test_foundations import admin_headers
from tests.test_pipeline import IDEA


async def creator(harness):
    client, factory, redis = harness
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        linked = await db.scalar(select(InstagramAccount))
        linked.profile = {
            **linked.profile,
            "biography": "I teach practical tech tutorials.",
            "website": "",
        }
        db.add(
            CreatorProfile(
                user_id=user.id,
                timezone="Asia/Karachi",
                data={
                    "content_areas": ["tech"],
                    "ambition": "consistent",
                    "time_available_minutes": 30,
                    "tone": "playful",
                    "constraints": ["No face"],
                },
            )
        )
        await db.commit()
    return client, factory, redis, headers


async def test_day_preferences_expire_locally_and_feed_effective_profile(harness, monkeypatch):
    client, factory, _, headers = await creator(harness)
    result = await client.put(
        "/api/v1/creator/day-preference",
        headers={**headers, "Idempotency-Key": "today-five-minutes"},
        json={"ambition": "viral", "time_available_minutes": 5},
    )
    assert result.status_code == 200, result.text
    assert result.json()["data"]["eligible_execution_tiers"] == ["quick"]
    async with factory() as db:
        user = await db.scalar(select(User))
        effective = await identity.effective_profile(db, user.id)
        assert effective["time_available_minutes"] == 5
        assert (await db.scalar(select(CreatorProfile))).data["time_available_minutes"] == 30
    instant = now()
    monkeypatch.setattr(identity, "now", lambda: instant + timedelta(days=1))
    tomorrow = (await client.get("/api/v1/creator/day-preference", headers=headers)).json()["data"]
    assert tomorrow["time_available_minutes"] == 30 and tomorrow["ambition"] == "consistent"


async def test_reported_effort_history_restricts_tiers_without_false_measurement(harness):
    client, factory, _, headers = await creator(harness)
    idea = await idea_seed(factory)
    feedback = await client.post(
        "/api/v1/creator/day-preference/feedback",
        headers={**headers, "Idempotency-Key": "effort-report-once"},
        json={"confirmed": True, "idea_id": idea, "tier": "pro", "actual_minutes": 200},
    )
    assert feedback.status_code == 200
    result = await client.put(
        "/api/v1/creator/day-preference",
        headers={**headers, "Idempotency-Key": "today-three-hours"},
        json={"ambition": "grow_fast", "time_available_minutes": 180},
    )
    assert "pro" not in result.json()["data"]["eligible_execution_tiers"]
    assert result.json()["data"]["effort_history"]["basis"] == "creator_reported_not_measured"


@pytest.mark.parametrize("change", ["source", "quote", "visual"])
def test_identity_inference_rejects_unowned_quotes_and_transcript_visuals(change):
    obs = {
        "kind": "voice",
        "value": "Short explanations",
        "source_id": "owned",
        "quote": "Brief tutorial",
        "confidence": "medium",
    }
    if change == "source":
        obs["source_id"] = "invented"
    if change == "quote":
        obs["quote"] = "not observed"
    if change == "visual":
        obs["kind"] = "visual_identity"
    with pytest.raises(ValidationError):
        IdentityInference.model_validate(
            {"observations": [obs], "limitations": []},
            context={
                "source": {
                    "sources": [
                        {
                            "id": "owned",
                            "text": "Brief tutorial",
                            "modality": "transcript_or_caption",
                        }
                    ]
                }
            },
        )


async def test_identity_worker_cache_corrections_and_account_isolation(harness, monkeypatch):
    client, factory, redis, headers = await creator(harness)
    inferred = IdentityInference(
        observations=[
            {
                "kind": "inferred_constraint",
                "value": "Prefer short tutorials",
                "source_id": "profile:biography",
                "quote": "tech tutorials",
                "confidence": "low",
            }
        ],
        limitations=["Limited sample"],
    )
    model = AsyncMock(return_value=inferred)
    monkeypatch.setattr("app.services.llm.LLMClient.generate", model)
    queued = await client.post(
        "/api/v1/creator/identity/refresh",
        headers={**headers, "Idempotency-Key": "identity-refresh-one"},
    )
    assert queued.status_code == 202
    await run_step({"redis": redis}, queued.json()["job_id"], "ENGINE")
    async with factory() as db:
        run = await db.get(AuditRun, queued.json()["job_id"])
        assert run.status == "completed", run.steps
        user = await db.scalar(select(User))
        assert (await identity.refresh(db, user.id))["reused"] is True
        assert (await db.scalar(select(CreatorProfile))).data["constraints"] == ["No face"]
        assert model.await_count == 1
    assert (await client.get("/api/v1/creator/identity", headers=headers)).json()["data"][
        "correction_requested"
    ] is True
    correction = {"confirmed": True, "expected_version": 0, "values": {"tone": ["calm"]}}
    updated = await client.patch(
        "/api/v1/creator/identity",
        headers={**headers, "Idempotency-Key": "identity-correct-one"},
        json=correction,
    )
    assert updated.status_code == 200
    async with factory() as db:
        user = await db.scalar(select(User))
        assert (await identity.effective_profile(db, user.id))["tone"] == "calm"
    stale = await client.patch(
        "/api/v1/creator/identity",
        headers={**headers, "Idempotency-Key": "identity-correct-stale"},
        json=correction,
    )
    assert stale.status_code == 409
    async with factory() as db:
        linked = await db.scalar(select(InstagramAccount))
        linked.ig_user_id = "another-provider"
        await db.commit()
    assert (await client.get("/api/v1/creator/identity", headers=headers)).json()["data"][
        "creator_confirmed"
    ] == {}


async def test_risk_overlays_apply_outside_declared_niche_and_constraints_are_enforced(harness):
    _, factory, _, _ = await creator(harness)
    async with factory() as db:
        user = await db.scalar(select(User))
        llm = type("AuditClient", (), {})()
        llm.generate = AsyncMock(
            return_value=SubjectAudit(
                mentions=[], risk_signals=[{"category": "health", "quote": "دوائی"}], uncertainty=[]
            )
        )
        screened = await identity.enforce_subjects(db, user.id, {"caption": "دوائی"}, llm)
        assert "health" in screened["risk_overlays"]
        llm.generate = AsyncMock(
            return_value=SubjectAudit(
                mentions=[],
                constraint_conflicts=[{"constraint": "No face", "quote": "Show your face"}],
                uncertainty=[],
            )
        )
        with pytest.raises(AppError) as blocked:
            await identity.enforce_subjects(db, user.id, {"shot_list": ["Show your face"]}, llm)
        assert blocked.value.code == "PERSISTENT_CONSTRAINT_CONFLICT"


async def test_food_guard_requires_confirmed_subject_and_rejects_invention(harness):
    _, factory, _, _ = await creator(harness)
    async with factory() as db:
        user = await db.scalar(select(User))
        llm = type("AuditClient", (), {})()
        llm.generate = AsyncMock(
            return_value=SubjectAudit(
                mentions=[{"kind": "dish", "name": "Rice", "quote": "Try Rice"}], uncertainty=[]
            )
        )
        with pytest.raises(AppError) as blocked:
            await identity.enforce_subjects(db, user.id, {"caption": "Try Rice"}, llm)
        assert blocked.value.code == "SUBJECT_CONFIRMATION_REQUIRED"
        passed = await identity.enforce_subjects(
            db, user.id, {"caption": "Try Rice"}, llm, allowed=[{"kind": "dish", "name": "Rice"}]
        )
        assert len(passed["mentions"]) == 1 and passed["guarantee"] is False
        with pytest.raises(AppError):
            await identity.enforce_subjects(
                db,
                user.id,
                {"caption": "Try Rice"},
                llm,
                allowed=[{"kind": "dish", "name": "Pasta"}],
            )


async def test_subject_derivative_is_typed_immutable_and_not_a_permanent_constraint(harness):
    client, factory, _, headers = await creator(harness)
    idea_id = await idea_seed(factory)
    body = {
        "confirmed": True,
        "expected_version": 1,
        "subjects": [{"subject_id": "rice", "kind": "dish", "name": "Rice"}],
    }
    auth = await client.post(
        f"/api/v1/content-ideas/{idea_id}/subject-derivative",
        headers={**headers, "Idempotency-Key": "subject-derivative"},
        json=body,
    )
    assert auth.status_code == 200, auth.text
    async with factory() as db:
        user = await db.scalar(select(User))
        initial = await db.scalar(
            select(IdeaVersion).where(IdeaVersion.idea_id == idea_id, IdeaVersion.number == 1)
        )
        original = deepcopy(initial.data)

        class Model:
            run_id = None

            async def generate(self, task, source, schema, *args, **kwargs):
                if schema is SubjectAudit:
                    return SubjectAudit(
                        mentions=[
                            {"kind": "dish", "name": "Rice", "quote": "Rice lighting technique"}
                        ],
                        uncertainty=[],
                    )
                return ContentPiece.model_validate({**IDEA, "title": "Rice lighting technique"})

        result = await VersionService(db, user.id).iterate(
            idea_id,
            IterateInput(
                expected_version=1,
                instruction="Use Rice as the subject in the title",
                fields=["title"],
            ),
            Model(),
        )
        assert result["version"] == 2
        changed = await db.scalar(
            select(IdeaVersion).where(IdeaVersion.idea_id == idea_id, IdeaVersion.number == 2)
        )
        assert changed.kind == "subject_derivative"
        assert initial.data == original
        assert (await db.scalar(select(CreatorProfile))).data["constraints"] == ["No face"]


async def test_analyzed_native_source_not_crowded_out_by_metadata_overflow(harness):
    _, factory, _, _ = await creator(harness)
    async with factory() as db:
        user = await db.scalar(select(User))
        for i in range(75):
            db.add(
                SourceEvidence(
                    user_id=user.id,
                    lane="own",
                    format="reel",
                    external_id=str(i),
                    eligible=True,
                    data={"acquisition": "meta", "caption": "Pending", "analysis_state": "pending"},
                )
            )
        ready = SourceEvidence(
            user_id=user.id,
            lane="own",
            format="static",
            external_id="ready",
            eligible=True,
            observed_at=now() - timedelta(days=1),
            data={
                "acquisition": "meta",
                "caption": "Analyzed tech post",
                "analysis_state": "complete",
                "understanding_state": "complete_visual_scope",
            },
        )
        db.add(ready)
        await db.commit()
        evidence = await GenerationService(db, user.id).evidence("own")
        assert len(evidence) == 1 and evidence[0]["id"] == ready.id


async def test_discovery_override_is_scoped_and_empty_is_distinguished(harness):
    client, factory, _, headers = await creator(harness)
    body = {
        "display_name": "My Creator",
        "biography": "User provided",
        "website": "https://example.com",
    }
    response = await client.put(
        "/api/v1/creator/discovery-fields",
        headers={**headers, "Idempotency-Key": "discovery-owned"},
        json=body,
    )
    assert response.status_code == 200, response.text
    async with factory() as db:
        from app.services.discovery_support import profile_discovery

        user = await db.scalar(select(User))
        audit = await profile_discovery(db, user.id)
        assert (
            next(r for r in audit["fields"] if r["field"] == "website")["status"]
            == "confirmed_empty"
        )
        linked = await db.scalar(select(InstagramAccount))
        linked.ig_user_id = "new-provider"
        await db.commit()
        audit = await profile_discovery(db, user.id)
        assert (
            next(r for r in audit["fields"] if r["field"] == "biography")["creator_supplied_value"]
            is None
        )


async def test_risk_policy_is_admin_versioned_and_generic_write_protected(harness, monkeypatch):
    client, _, _, headers = await creator(harness)
    body = {
        "expected_version": 0,
        "profiles": {"tech": {"guidance": ["Use evidence"]}},
        "overlays": {},
        "prohibited_phrases": {},
    }
    assert (
        await client.put("/api/v1/admin/identity/risk-policy", headers=headers, json=body)
    ).status_code == 403
    admin = {**headers, **admin_headers(monkeypatch)}
    assert (
        await client.put("/api/v1/admin/identity/risk-policy", headers=admin, json=body)
    ).status_code == 200
    assert (
        await client.put("/api/v1/admin/identity/risk-policy", headers=admin, json=body)
    ).status_code == 409


async def test_confirmed_niche_correction_survives_cached_refresh_and_can_clear(harness):
    client, factory, _, headers = await creator(harness)
    async with factory() as db:
        user = await db.scalar(select(User))
        await identity.record(
            db,
            user.id,
            "niche_mix",
            {
                "source_fingerprint": "observed-source",
                "sample_count": 2,
                "assignments": [
                    {
                        "source_id": "one",
                        "category": "tech",
                        "support_quote": "AI",
                        "model_confidence": "medium",
                    },
                    {
                        "source_id": "two",
                        "category": "food",
                        "support_quote": "rice",
                        "model_confidence": "medium",
                    },
                ],
                "distribution": [
                    {"category": "tech", "share_percent": 50, "posts": 1},
                    {"category": "food", "share_percent": 50, "posts": 1},
                ],
            },
        )
        await db.commit()
    corrected = await client.patch(
        "/api/v1/creator/niche-mix/corrections",
        headers={**headers, "Idempotency-Key": "niche-correct-source"},
        json={
            "confirmed": True,
            "expected_source_fingerprint": "observed-source",
            "changes": {"two": "Tech"},
        },
    )
    assert corrected.status_code == 200, corrected.text
    data = corrected.json()["data"]
    assert data["distribution"] == [{"category": "tech", "posts": 2, "share_percent": 100}]
    assert (await client.get("/api/v1/creator/niche-mix", headers=headers)).json()["data"][
        "source_fingerprint"
    ] == data["source_fingerprint"]
    bad = await client.patch(
        "/api/v1/creator/niche-mix/corrections",
        headers={**headers, "Idempotency-Key": "niche-foreign-source"},
        json={
            "confirmed": True,
            "expected_source_fingerprint": data["source_fingerprint"],
            "changes": {"foreign": "Food"},
        },
    )
    assert bad.status_code == 404
    cleared = await client.patch(
        "/api/v1/creator/niche-mix/corrections",
        headers={**headers, "Idempotency-Key": "niche-clear-source"},
        json={
            "confirmed": True,
            "expected_source_fingerprint": data["source_fingerprint"],
            "changes": {"two": None},
        },
    )
    assert len(cleared.json()["data"]["distribution"]) == 2


async def test_niche_fingerprint_drives_screened_tier_leader_matching(harness):
    from app.models.engine import AdminConfiguration

    client, factory, _, headers = await creator(harness)
    async with factory() as db:
        user = await db.scalar(select(User))
        profile = await db.scalar(select(CreatorProfile))
        profile.data = {**profile.data, "content_areas": ["food"], "leader_tier": "micro"}
        await identity.record(
            db,
            user.id,
            "niche_mix",
            {
                "source_fingerprint": "source",
                "sample_count": 10,
                "assignments": [],
                "distribution": [
                    {"category": "tech", "share_percent": 70},
                    {"category": "food", "share_percent": 30},
                ],
            },
        )
        leaders = [
            {
                "username": name,
                "content_areas": [area],
                "tier": tier,
                "source_url": "https://www.instagram.com/" + name,
                "reviewed_at": (now() - timedelta(days=1)).isoformat(),
                "expires_at": (now() + timedelta(days=30)).isoformat(),
                "screening_notes": "Synthetic screened test entry",
            }
            for name, area, tier in [
                ("testtech", "tech", "micro"),
                ("testfood", "food", "micro"),
                ("testmega", "tech", "mega"),
            ]
        ]
        db.add(AdminConfiguration(key="leader_catalogue", version=1, data={"leaders": leaders}))
        await db.commit()
    response = await client.get("/api/v1/creator/leader-relevance", headers=headers)
    assert response.status_code == 200, response.text
    rows = response.json()["data"]["matches"]
    assert rows[0]["fit"]["matched_niches"] == ["tech"] and rows[0]["tier"] == "micro"
    assert rows[0]["fit"]["matched_sample_share"] == 70
    assert "testtech" not in response.text
    fingerprint = (await client.get("/api/v1/creator/niche-fingerprint", headers=headers)).json()[
        "data"
    ]
    assert fingerprint["audience"]["demographics"] is None


def test_parent_niche_fallback_and_cycles_are_explicit():
    from app.schemas.identity import RiskPolicy

    configured = {
        "food": {"guidance": ["Use confirmed dishes"]},
        "food/dessert": {"parent": "food", "guidance": ["Keep source ingredients"]},
    }
    selected = identity.resolve_profile(configured, ["food/dessert"])
    assert selected["guidance"] == ["Use confirmed dishes", "Keep source ingredients"]
    assert identity.resolve_profile(configured, ["unknown"])["name"] == "universal"
    with pytest.raises(ValidationError):
        RiskPolicy(expected_version=0, profiles={"a": {"parent": "b"}, "b": {"parent": "a"}})


async def test_generic_creator_flag_rechecked_for_already_queued_identity(harness, monkeypatch):
    client, factory, redis, headers = await creator(harness)
    queued = await client.post(
        "/api/v1/creator/identity/refresh",
        headers={**headers, "Idempotency-Key": "queued-identity-flag"},
    )
    admin = admin_headers(monkeypatch)
    policy = {
        "expected_version": 0,
        "reference": "creator disabled",
        "expires_at": (now() + timedelta(days=1)).isoformat(),
        "features": {"creator": False},
        "rules": {},
    }
    assert (
        await client.put(
            "/api/v1/admin/foundations/platform-policies/instagram", headers=admin, json=policy
        )
    ).status_code == 200
    model = AsyncMock()
    monkeypatch.setattr("app.workers.jobs.Pipeline.execute", model)
    await run_step({"redis": redis}, queued.json()["job_id"], "ENGINE")
    model.assert_not_called()
    async with factory() as db:
        run = await db.get(AuditRun, queued.json()["job_id"])
        assert run.steps["ENGINE"]["error"] == "FEATURE_DISABLED"


async def test_metric_cron_stops_provider_work_after_processing_withdrawal(harness, monkeypatch):
    from app.models.engine import Publication
    from app.workers.jobs import refresh_post_metrics

    client, factory, redis, headers = await creator(harness)
    admin = admin_headers(monkeypatch)
    body = {
        "expected_version": 0,
        "document_reference": "policy",
        "processing_notice": "Creator analysis",
        "collective_learning_notice": "Optional learning",
    }
    assert (
        await client.put("/api/v1/admin/foundations/consent-policy", headers=admin, json=body)
    ).status_code == 200
    async with factory() as db:
        user = await db.scalar(select(User))
        post = Publication(
            user_id=user.id,
            platform_post_id="123456789",
            published_at=now() - timedelta(days=7),
            verified=True,
            origin="unknown",
            baseline={},
            data={},
        )
        db.add(post)
        await db.commit()
        post_id = post.id
    provider = AsyncMock()
    monkeypatch.setattr("app.services.metric_refresh.capture_metrics", provider)
    result = await refresh_post_metrics({"redis": redis}, post_id)
    provider.assert_not_called()
    assert result["status"] == "deferred" and result["error"] == "PROCESSING_CONSENT_REQUIRED"


async def test_periodic_identity_scheduler_is_durable_and_daily_deduplicated(harness):
    from app.models.engine import AccountSync
    from app.workers.jobs import dispatch_creator_identity

    _, factory, redis, _ = await creator(harness)
    async with factory() as db:
        linked = await db.scalar(select(InstagramAccount))
        db.add(
            AccountSync(
                user_id=linked.user_id,
                account_id=linked.id,
                provider_user_id=linked.ig_user_id,
                data={"bootstrapped_at": now().isoformat()},
            )
        )
        await db.commit()
    await dispatch_creator_identity({"redis": redis})
    await dispatch_creator_identity({"redis": redis})
    async with factory() as db:
        runs = (await db.scalars(select(AuditRun))).all()
        assert len(runs) == 1 and runs[0].context["action"] == "identity_refresh"
