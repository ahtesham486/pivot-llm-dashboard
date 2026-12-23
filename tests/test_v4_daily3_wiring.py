"""Pivot v4 slice A: Daily3 wiring for F026/F027/F037/F049/F090/F091/F039/F101.

Mocked LLM/external only. Covers: predicted range on cards, top-10 pool
consumption + fallback, Why-grounding gate, per-platform Daily3, no
placeholder seeding (previous-day labelled reuse preserved), brief
immutability below service level + refill-as-new-version, and embedding
on-write/backfill with labelled lexical fallback.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.models.completion import CompletionRecord
from app.models.engine import (
    CreatorProfile,
    DailySet,
    IngestedPost,
    IntelligenceBrief,
    SourceEvidence,
)
from app.models.entities import AuditRun, ContentIdea, InstagramAccount, User, now
from app.models.platform import ContentEmbedding, DailyPackageCache, PlatformContent
from app.schemas.engine import CandidateBatch, EngineIdea
from app.services import completion_engine as svc
from app.services.embeddings import backfill_embeddings
from app.services.generation import GenerationService
from app.services.orchestrator import EngineOrchestrator
from tests.conftest import register
from tests.test_pipeline import IDEA

TITLES = {
    "own": "Teach safe knife technique",
    "leader": "Compare pantry storage methods",
    "trend": "Answer this current kitchen question",
}


async def make_user(harness, username="creator"):
    client, factory, redis = harness
    await register(client, username)
    async with factory() as db:
        user_id = await db.scalar(select(User.id).where(User.username == username))
        account = await db.scalar(
            select(InstagramAccount).where(InstagramAccount.user_id == user_id)
        )
        db.add(CreatorProfile(user_id=user_id, timezone="Europe/London", data={"strategy": "both"}))
        await db.commit()
        return factory, redis, user_id, account.id, account.ig_user_id


async def add_evidence(
    factory, user_id, account_id, ig_id, lane, external_id, *, platform="instagram", topic=None
):
    async with factory() as db:
        row = SourceEvidence(
            user_id=user_id,
            platform=platform,
            lane=lane,
            external_id=external_id,
            format="reel",
            eligible=True,
            expires_at=now() + timedelta(days=2),
            data={
                "account_id": account_id,
                "provider_user_id": ig_id,
                "metrics": {"views": 1000},
                "caption": topic or f"{lane} observed content {external_id}",
                "topic": topic or f"{lane} topic {external_id}",
                "subject": topic or f"{lane} subject {external_id}",
                "category": {"own": "topic", "leader": "format", "trend": "timing"}[lane],
                "qualification": "observed_sample_not_proven_pattern",
            },
        )
        db.add(row)
        await db.commit()
        return row.id


async def seed_lanes(
    factory, user_id, account_id, ig_id, lanes=("own", "leader", "trend"), platform="instagram"
):
    ids = {}
    for lane in lanes:
        ids[lane] = await add_evidence(
            factory,
            user_id,
            account_id,
            ig_id,
            lane,
            f"{platform}-{lane}-1",
            platform=platform,
            topic=f"{platform} {lane} distinct subject matter",
        )
    return ids


def mock_llm(monkeypatch, rationale="An observed transferable mechanism"):
    calls = []

    async def fake_generate(self, task, data, schema, memory=None):
        calls.append(task)
        from app.schemas.identity import SubjectAudit

        if schema is SubjectAudit:
            return SubjectAudit(mentions=[], uncertainty=[])
        evidence = [{"source_id": data["evidence"][0]["id"], "metric": "views", "value": 1000}]
        if schema is CandidateBatch:
            lane = data["lane"]
            return CandidateBatch.model_validate(
                {
                    "lane": lane,
                    "candidates": [
                        {
                            "title": TITLES[lane] + f" variation {i}",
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
            selected = data.get("selected_concept") or {
                "title": TITLES[data["lane"]],
                "angle": data["lane"] + " angle",
                "hook": data["lane"] + " opening",
            }
            hook = selected.get("hook") or data["lane"] + " opening"
            content = {
                **IDEA,
                "title": selected["title"],
                "angle": selected["angle"],
                "hook": hook,
                "alternative_hooks": [hook + " alternative", hook + " question"],
            }
            return EngineIdea.model_validate(
                {
                    "lane": data["lane"],
                    "format": "reel",
                    "objective": data["objective"],
                    "category": selected.get("category") or "topic",
                    "rationale": rationale,
                    "evidence": evidence,
                    "content": content,
                    "limitations": [],
                }
            )
        raise AssertionError(task)

    monkeypatch.setattr("app.services.llm.LLMClient.generate", fake_generate)
    monkeypatch.setattr(
        "app.services.llm.LLMClient.embed",
        AsyncMock(return_value=[0.25] * 8),
    )
    return calls


async def run_daily(factory, redis, user_id, platform=None):
    async with factory() as db:
        run_row = AuditRun(
            user_id=user_id,
            kind="engine",
            status="running",
            steps={},
            context={"action": "daily3"},
        )
        db.add(run_row)
        await db.commit()
        run = SimpleNamespace(
            id=run_row.id,
            user_id=user_id,
            context={"action": "daily3", "input": {"platform": platform} if platform else {}},
        )
        result = await EngineOrchestrator(db, redis, run).daily(platform=platform)
        await db.commit()  # execute() commits after daily() in production
        return result


# F026 ---------------------------------------------------------------------
async def test_f026_predicted_range_attached_to_cards_and_unavailable_honest(harness):
    factory, _redis, user_id, account_id, _ig = await make_user(harness)
    cards = [{"lane": "own", "format": "reel"}, {"lane": "leader", "format": "reel"}]
    async with factory() as db:
        await svc.attach_predicted_ranges(db, user_id, cards)
    for card in cards:
        envelope = card["predicted_range"]
        assert envelope["available"] is False
        assert envelope["predicted_range"] is None
        assert envelope["evidence_origin"] == "creator_owned"
        assert envelope["reason"] == "insufficient_own_historical_metrics"

    async with factory() as db:
        for index, views in enumerate([100, 200, 300, 400, 500, 600, 700, 800, 900, 1000]):
            db.add(
                IngestedPost(
                    user_id=user_id,
                    account_id=account_id,
                    provider_user_id="ig-creator",
                    media_id=f"hist-{index}",
                    format="reel",
                    published_at=now() - timedelta(days=index + 1),
                    data={"views": views},
                )
            )
        await db.commit()
    cards = [{"lane": "trend", "format": "reel"}]
    async with factory() as db:
        await svc.attach_predicted_ranges(db, user_id, cards)
    envelope = cards[0]["predicted_range"]
    assert envelope["available"] is True
    assert envelope["sample_size"] == 10
    assert envelope["method"] == "own_history_percentiles_v1"
    assert envelope["confidence"] in {"low", "medium", "high"}
    assert envelope["predicted_range"]["median"] == 550
    assert envelope["lane"] == "trend" and envelope["platform"] == "instagram"


# F027 + F026/F037 on orchestrator cards ------------------------------------
async def test_f027_orchestrator_consumes_pool_joint_selection(harness, monkeypatch):
    factory, redis, user_id, account_id, ig_id = await make_user(harness)
    await seed_lanes(factory, user_id, account_id, ig_id)
    mock_llm(monkeypatch)
    result = await run_daily(factory, redis, user_id)
    assert result["platform"] == "instagram"
    assert {c["lane"] for c in result["cards"]} == {"own", "leader", "trend"}
    pool = result["candidate_pool"]
    assert pool["consumed"] is True and pool["available"] is True
    assert pool["pool_sizes"] == {"own": 1, "leader": 1, "trend": 1}
    assert [s["lane"] for s in pool["joint_selection"]] == ["own", "leader", "trend"]
    assert all(s["origin"] for s in pool["joint_selection"])
    for card in result["cards"]:
        assert card["predicted_range"]["feature"] == "F026"
        assert card["why_grounding"]["status"] == "grounded"
        assert card["evidence_origin"] in {"creator_owned", "leader_corpus", "trend"}
    # Same-day repeat: prior pack returned, no new model spend implied by
    # identical brief/cards.
    again = await run_daily(factory, redis, user_id)
    assert again["brief_id"] == result["brief_id"]
    assert len(again["cards"]) == 3


async def test_f027_pool_unavailable_falls_back_never_empty(harness, monkeypatch):
    factory, redis, user_id, _account_id, _ig = await make_user(harness)
    evidence = {"own": [{"id": "e1"}], "leader": [], "trend": [{"id": "e3"}]}

    async def boom(*args, **kwargs):
        raise RuntimeError("pool down")

    monkeypatch.setattr(svc, "build_candidate_pool", boom)
    async with factory() as db:
        run = SimpleNamespace(id=str(uuid4()), user_id=user_id, context={"action": "daily3"})
        gated, summary = await EngineOrchestrator(db, redis, run)._candidate_pool_gate(
            evidence, "instagram", llm=None
        )
    assert gated == evidence
    assert summary["consumed"] is False
    assert summary["reason"] == "candidate_pool_unavailable_fallback_existing_path"


# F037 ---------------------------------------------------------------------
def test_f037_gate_repairs_vague_and_keeps_grounded():
    evidence = [{"id": "e1", "metrics": {"views": 12000}}]
    citations = [{"source_id": "e1", "metric": "views", "value": 12000}]
    shipped, label = svc.gate_rationale(
        "This engaging viral hook will perform well because it got 99999 views.",
        citations,
        evidence,
        lane="own",
    )
    assert label["status"] == "repaired" and label["grounded"] is True
    assert "engaging" not in shipped and "99999" not in shipped
    assert "12000" in shipped
    codes = {v["code"] for v in label["violations"]}
    assert "vague_claim_banned" in codes and "unverified_numeric_claim" in codes

    shipped, label = svc.gate_rationale(
        "The source post reached 12000 views.", citations, evidence, lane="own"
    )
    assert shipped == "The source post reached 12000 views."
    assert label["status"] == "grounded"


async def test_f037_generation_rationale_gated_not_shipped(harness, monkeypatch):
    factory, _redis, user_id, account_id, ig_id = await make_user(harness)
    evidence_id = await add_evidence(factory, user_id, account_id, ig_id, "own", "own-why")
    mock_llm(monkeypatch, rationale="A captivating viral hook the algorithm loves.")
    async with factory() as db:
        gen = GenerationService(db, user_id)
        gen._learning_state = SimpleNamespace(mode="peer_led", patterns=[])
        gen.learning_prompt_context = AsyncMock(return_value={})
        result = await gen.generate(
            "own",
            "reel",
            frozen_evidence=[
                {
                    "id": evidence_id,
                    "topic": "Knife skills",
                    "format": "reel",
                    "metrics": {"views": 1000},
                    "qualification": "observed_sample_not_proven_pattern",
                    "caption": "Knife skills basics",
                }
            ],
        )
    assert "captivating" not in result["rationale"]
    assert result["why_grounding"]["status"] == "repaired"
    assert result["content"]["why_it_will_work"]["text"] == result["rationale"]
    assert result["predicted_range"]["feature"] == "F026"


# F049 ---------------------------------------------------------------------
async def test_f049_platform_evidence_and_dna_isolation(harness):
    factory, _redis, user_id, account_id, ig_id = await make_user(harness)
    ig_own = await add_evidence(factory, user_id, account_id, ig_id, "own", "ig-own")
    tt_own = await add_evidence(
        factory, user_id, account_id, ig_id, "own", "tt-own", platform="tiktok"
    )
    async with factory() as db:
        db.add(
            PlatformContent(
                user_id=user_id,
                platform="tiktok",
                external_id="tt-leader-1",
                lane="leader",
                format="reel",
                data={"title": "TikTok leader move", "metrics": {"views": 5000}},
            )
        )
        db.add(
            CompletionRecord(
                user_id=user_id,
                kind="platform_dna_snapshot",
                key="tiktok",
                status="active",
                origin="platform",
                payload={"platform": "tiktok", "content_count": 3},
            )
        )
        await db.commit()
    async with factory() as db:
        gen = GenerationService(db, user_id, platform="tiktok")
        own = await gen.evidence("own")
        leader = await gen.evidence("leader")
        trend = await gen.evidence("trend")
        profile = await gen._platform_profile("tiktok")
    assert [item["id"] for item in own] == [tt_own]
    assert ig_own not in {item["id"] for item in own}
    assert leader and leader[0]["platform"] == "tiktok"
    assert trend == [] and gen.blocked_evidence_reasons["trend"] == "no_tiktok_trend_evidence"
    assert profile["creator_dna"]["content_count"] == 3
    assert profile["cross_platform_data_used"] is False


async def test_f049_orchestrator_daily3_per_platform(harness, monkeypatch):
    factory, redis, user_id, account_id, ig_id = await make_user(harness)
    await seed_lanes(factory, user_id, account_id, ig_id, platform="tiktok")
    await seed_lanes(factory, user_id, account_id, ig_id, platform="instagram")
    mock_llm(monkeypatch)
    result = await run_daily(factory, redis, user_id, platform="tiktok")
    assert result["platform"] == "tiktok"
    assert {c["lane"] for c in result["cards"]} == {"own", "leader", "trend"}
    assert all(c["platform"] == "tiktok" for c in result["cards"])
    assert result["candidate_pool"]["platform"] == "tiktok"
    # No Instagram DailySet was written for a TikTok pack.
    async with factory() as db:
        assert (await db.scalars(select(DailySet))).all() == []
        package = await db.scalar(
            select(CompletionRecord).where(
                CompletionRecord.kind == "platform_daily3_package",
                CompletionRecord.key.like("tiktok:%"),
            )
        )
        assert package is not None
    with pytest.raises(AppError):
        await run_daily(factory, redis, user_id, platform="myspace")


# F090 ---------------------------------------------------------------------
async def test_f090_no_placeholder_seeding_empty_lane_labelled(harness):
    factory, _redis, user_id, _account_id, _ig = await make_user(harness)
    async with factory() as db:
        gen = GenerationService(db, user_id)
        for lane in ("own", "leader", "trend"):
            assert await gen.evidence(lane) == []
            assert gen.blocked_evidence_reasons[lane] == f"no_{lane}_evidence"
        with pytest.raises(AppError) as exc:
            await gen.generate(
                "leader",
                "reel",
                frozen_evidence=[
                    {
                        "id": "starter:leader:x",
                        "starter_lane": True,
                        "qualification": "starter_placeholder_until_leader_ready",
                        "topic": "What top creators are doing",
                    }
                ],
            )
        assert exc.value.code == "SOURCE_UNAVAILABLE"
        pool, rejected = await gen.candidates(
            "trend",
            "both",
            [{"id": "starter:trend:x", "starter_lane": True, "topic": "Rising topic"}],
            [],
            SimpleNamespace(id=str(uuid4()), data={}),
        )
        assert pool == []
        assert rejected[0]["reason"] == "no_real_evidence_placeholder_excluded"


async def test_f090_previous_day_package_reuse_preserved(harness, monkeypatch):
    factory, redis, user_id, account_id, _ig = await make_user(harness)
    mock_llm(monkeypatch)
    yesterday = now().date() - timedelta(days=1)
    cards = [
        {
            "idea_id": f"old-{lane}",
            "lane": lane,
            "platform": "instagram",
            "format": "reel",
            "content": {"title": f"Yesterday {lane}", "hook": f"Hook {lane}"},
            "predicted_range": {"feature": "F026", "available": False},
        }
        for lane in ("own", "leader", "trend")
    ]
    async with factory() as db:
        db.add(
            DailyPackageCache(
                user_id=user_id,
                account_key=account_id,
                day=yesterday,
                fingerprint="fp",
                lane_fingerprints={},
                package={"platform": "instagram", "cards": cards},
            )
        )
        await db.commit()
    result = await run_daily(factory, redis, user_id)
    assert result["complete"] is True
    assert {c["lane"] for c in result["cards"]} == {"own", "leader", "trend"}
    assert all(c["reused_from_day"] == str(yesterday) for c in result["cards"])
    assert all(
        c["reuse_reason"] == "evidence_or_generation_unavailable_today" for c in result["cards"]
    )


# F091 ---------------------------------------------------------------------
async def test_f091_brief_immutable_below_service_and_refill_new_version(harness):
    factory, _redis, user_id, account_id, _ig = await make_user(harness)
    async with factory() as db:
        brief = IntelligenceBrief(
            user_id=user_id,
            account_id=account_id,
            data={"platform": "instagram", "evidence": {"own": [{"id": "e1"}], "trend": []}},
            fingerprint="fp1",
            expires_at=now() + timedelta(days=1),
        )
        db.add(brief)
        await db.commit()
        brief_id = brief.id
    async with factory() as db:
        row = await db.get(IntelligenceBrief, brief_id)
        with pytest.raises(AppError) as exc:
            row.data = {"evidence": {"own": [{"id": "tampered"}]}}
        assert exc.value.code == "BRIEF_IMMUTABLE"
        await db.rollback()
    async with factory() as db:
        row = await db.get(IntelligenceBrief, brief_id)
        with pytest.raises(AppError) as exc:
            row.data["evidence"]["trend"] = [{"id": "refilled-in-place"}]
        assert exc.value.code == "BRIEF_IMMUTABLE"
        await db.rollback()
    async with factory() as db:
        new_brief = await svc.create_brief_version(
            db, user_id, brief_id, {"trend": [{"id": "trend-1"}]}
        )
        assert new_brief.id != brief_id
        assert new_brief.data["brief_version"] == 2
        assert new_brief.data["supersedes_brief_id"] == brief_id
        assert new_brief.data["evidence"]["trend"] == [{"id": "trend-1"}]
        old = await db.get(IntelligenceBrief, brief_id)
        assert old.data["evidence"]["trend"] == []


async def test_f091_topup_refill_creates_new_brief_version(harness, monkeypatch):
    factory, redis, user_id, account_id, ig_id = await make_user(harness)
    await seed_lanes(factory, user_id, account_id, ig_id, lanes=("own", "leader"))
    mock_llm(monkeypatch)
    first = await run_daily(factory, redis, user_id)
    assert {c["lane"] for c in first["cards"]} == {"own", "leader"}
    assert first["brief_version"] == 1
    await add_evidence(factory, user_id, account_id, ig_id, "trend", "trend-late")
    second = await run_daily(factory, redis, user_id)
    assert {c["lane"] for c in second["cards"]} == {"own", "leader", "trend"}
    assert second["brief_version"] == 2
    assert second["brief_id"] != first["brief_id"]
    async with factory() as db:
        old = await db.get(IntelligenceBrief, first["brief_id"])
        assert not (old.data.get("evidence") or {}).get("trend")


# F039 / F101 ---------------------------------------------------------------
async def test_f039_f101_backfill_bounded_tenant_filtered_and_idempotent(harness):
    factory, _redis, user_id, account_id, ig_id = await make_user(harness)
    await add_evidence(factory, user_id, account_id, ig_id, "own", "own-embed")
    async with factory() as db:
        run = AuditRun(user_id=user_id, kind="test", status="done")
        db.add(run)
        await db.flush()
        idea = ContentIdea(
            user_id=user_id,
            run_id=run.id,
            position=1,
            data={"title": "Pricing basics", "hook": "Charge more", "caption": "Pricing"},
        )
        db.add(idea)
        db.add(
            SourceEvidence(
                user_id=user_id,
                lane="leader",
                external_id="starter-1",
                format="reel",
                eligible=True,
                data={"id": "starter:leader:x", "starter_lane": True, "title": "Starter"},
            )
        )
        other = User(username="other-creator")
        db.add(other)
        await db.flush()
        other_run = AuditRun(user_id=other.id, kind="test", status="done")
        db.add(other_run)
        await db.flush()
        db.add(
            ContentIdea(
                user_id=other.id,
                run_id=other_run.id,
                position=1,
                data={"title": "Other tenant idea", "hook": "Nope"},
            )
        )
        await db.commit()
        idea_id, other_id = idea.id, other.id
    llm = SimpleNamespace(embed=AsyncMock(return_value=[0.5] * 8))
    async with factory() as db:
        summary = await backfill_embeddings(db, llm, user_id=user_id, limit=10)
    assert summary["available"] is True
    assert summary["embedded"] == 2  # one idea + one real evidence row
    assert summary["skipped_placeholder"] == 1
    async with factory() as db:
        rows = (await db.scalars(select(ContentEmbedding))).all()
        assert {r.owner_key for r in rows} == {user_id}
        assert {r.kind for r in rows} == {"content", "evidence"}
        assert idea_id in {r.ref_id for r in rows}
        assert other_id not in {r.owner_key for r in rows}
        again = await backfill_embeddings(db, llm, user_id=user_id, limit=10)
    assert again["embedded"] == 0 and again["skipped_existing"] == 2


async def test_f039_f101_backfill_no_key_honest_unavailable(harness, monkeypatch):
    factory, _redis, user_id, _account_id, _ig = await make_user(harness)
    monkeypatch.setattr("app.services.embeddings.embeddings_available", lambda settings=None: False)
    llm = SimpleNamespace(embed=AsyncMock(return_value=[0.5] * 8))
    async with factory() as db:
        summary = await backfill_embeddings(db, llm, user_id=user_id, limit=5)
    assert summary["available"] is False
    assert summary["reason"] == "embeddings_disabled_or_no_provider_key"
    assert summary["embedded"] == 0
    llm.embed.assert_not_called()


async def test_f039_on_write_embedding_and_semantic_path(harness):
    factory, _redis, user_id, _account_id, _ig = await make_user(harness)
    async with factory() as db:
        gen = GenerationService(db, user_id)
        gen._learning_state = SimpleNamespace(mode="peer_led", patterns=[])
        gen.llm.embed = AsyncMock(return_value=[1.0, 0.0, 0.0, 0.0])
        idea = await gen.save(
            {
                "lane": "own",
                "format": "reel",
                "objective": "both",
                "category": "topic",
                "content": {"title": "Pricing basics", "hook": "Charge more"},
                "evidence": [{"source_id": "e1"}],
                "rationale": "An observed transferable mechanism",
                "limitations": [],
            }
        )
        await db.commit()
        row = await db.scalar(select(ContentEmbedding).where(ContentEmbedding.ref_id == idea.id))
        assert row is not None and row.kind == "content" and row.owner_key == user_id

        # Semantic layer is real when stored vectors + key exist...
        llm = SimpleNamespace(embed=AsyncMock(return_value=[1.0, 0.0, 0.0, 0.0]))
        result = await svc.seven_layer_anti_repetition(
            db,
            user_id,
            {
                "title": "Completely different words",
                "hook": "Another angle",
                "format": "carousel",
                "category": "hiring",
            },
            llm=llm,
        )
        semantic = result["layers"][3]
        assert semantic["method"] == "embedding_cosine_tenant_scoped"
        # ...and labelled lexical only when no llm/key path is supplied.
        lexical = await svc.freshness_dedupe(
            db, user_id, {"title": "Unrelated subject", "hook": "Fresh"}
        )
        assert lexical["method"] == "lexical_fallback_no_embedding"
