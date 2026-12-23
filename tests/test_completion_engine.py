"""Slice B: engine/Daily3/steering completion service tests.

Service-level only (router is wired by the coordinator, not tested via HTTP).
"""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import (
    IdeaState,
    IngestedPost,
    IntelligenceBrief,
    Publication,
    SourceEvidence,
)
from app.models.entities import AuditRun, ContentIdea, InstagramAccount, User, now
from app.services import completion_engine as svc
from tests.conftest import register


async def make_user(harness, username="creator"):
    client, factory, _redis = harness
    await register(client, username)
    async with factory() as db:
        user_id = await db.scalar(select(User.id).where(User.username == username))
        account_id = await db.scalar(
            select(InstagramAccount.id).where(InstagramAccount.user_id == user_id)
        )
    return factory, user_id, account_id


async def make_idea(factory, user_id, data=None, position=1, state=None):
    async with factory() as db:
        run = AuditRun(user_id=user_id, kind="test", status="done")
        db.add(run)
        await db.flush()
        idea = ContentIdea(
            user_id=user_id,
            run_id=run.id,
            position=position,
            data=data
            or {
                "title": "Grow with reels",
                "hook": "Stop scrolling",
                "caption": "A caption",
                "cta": "Follow for more",
                "format": "reel",
                "category": "growth",
                "family_key": "reel-growth",
            },
        )
        db.add(idea)
        await db.flush()
        idea_id = idea.id
        if state is not None:
            db.add(IdeaState(user_id=user_id, idea_id=idea_id, **state))
        await db.commit()
    return idea_id


async def add_evidence(
    factory, user_id, lane, external_id, data, eligible=True, expires_at=None, observed_at=None
):
    async with factory() as db:
        row = SourceEvidence(
            user_id=user_id,
            lane=lane,
            external_id=external_id,
            format="reel",
            data=data,
            eligible=eligible,
            expires_at=expires_at,
            observed_at=observed_at or now(),
        )
        db.add(row)
        await db.commit()
        return row.id


async def add_posts(factory, user_id, account_id, views_list, fmt="reel"):
    async with factory() as db:
        for index, views in enumerate(views_list):
            db.add(
                IngestedPost(
                    user_id=user_id,
                    account_id=account_id,
                    provider_user_id="ig-creator",
                    media_id=f"m{fmt}{index}",
                    format=fmt,
                    published_at=now() - timedelta(days=index + 1),
                    data={"views": views, "likes": views // 10},
                )
            )
        await db.commit()


# F001 / F003 / F005 ----------------------------------------------------------
async def test_f001_directed_iteration_tiers(harness):
    factory, user_id, _ = await make_user(harness)
    idea_id = await make_idea(
        factory,
        user_id,
        state={
            "current_version": 2,
            "regenerations": 1,
            "locks": ["hook"],
            "status": "saved",
            "format": "reel",
        },
    )
    async with factory() as db:
        result = await svc.directed_iteration_contract(db, user_id, idea_id)
    assert [t["name"] for t in result["tiers"]] == [
        "guided_chips",
        "directed_free_text",
        "advanced_manual",
    ]
    assert result["tiers"][2]["model_regeneration"] is False
    assert result["shared_model_regenerations"] == {"limit": 3, "used": 1, "remaining": 2}
    assert result["locks"] == ["hook"] and result["manual_edits_unlimited"]


async def test_f003_context_aware_chips(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        result = await svc.context_aware_chips(
            db, user_id, "script", brief_text="teach beginners with examples, simple"
        )
    assert result["available"]
    top = result["options"][0]
    assert top["chip"] in {"more_educational", "more_examples", "simpler"}
    assert top["context_matches"] and result["performance_evidence"] is False
    async with factory() as db:
        with pytest.raises(AppError):
            await svc.context_aware_chips(db, user_id, "bogus")


async def test_f005_semantic_ambiguity(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        vague = await svc.semantic_ambiguity(db, user_id, "make it better")
        contradiction = await svc.semantic_ambiguity(
            db, user_id, "make the hook shorter but also longer and more detailed", fields=["hook"]
        )
        clear = await svc.semantic_ambiguity(
            db, user_id, "make the hook shorter and more specific", fields=["hook"]
        )
    assert vague["clarification_required"] and vague["charged"] is False
    assert any(i["kind"] == "contradictory_directions" for i in contradiction["issues"])
    assert clear["clarification_required"] is False


# F007 / F008 -----------------------------------------------------------------
async def test_f007_steering_pattern_detection(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        empty = await svc.steering_pattern_detection(db, user_id)
        assert empty["available"] is False
        for _ in range(3):
            await svc.record_steering_observation(
                db, user_id, "hook chota karo, misal do", input_mode="voice"
            )
        await svc.record_steering_observation(
            db, user_id, "do not make it shorter", input_mode="text"
        )
        result = await svc.steering_pattern_detection(db, user_id)
    assert result["direction_counts"]["shorter"] == 3  # negated one abstained
    assert result["direction_counts"]["more_examples"] == 3
    assert result["voice_share"] == 0.75
    assert result["suggestions"] and result["automatic_preference_changes"] is False


async def test_f008_tier_feasibility_from_recorded_durations(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        uncalibrated = await svc.tier_feasibility(db, user_id, 45)
        assert uncalibrated["calibration_available"] is False
        assert uncalibrated["tiers"]["pro"]["calibration"].startswith("unavailable")
        for minutes in (40, 50, 60, 70):
            await svc.record_effort_duration(db, user_id, "standard", minutes)
        result = await svc.tier_feasibility(db, user_id, 45)
    standard = result["tiers"]["standard"]
    assert standard["sample_size"] == 4 and standard["median_minutes"] == 55
    assert standard["feasible"] is False  # p75 above the 45 available
    assert result["recommended_tier"] == "quick"


# F012 / F017 / F018 / F024 ---------------------------------------------------
async def test_f012_suppression_registry_and_why_not(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        await svc.register_pattern_suppression(
            db, user_id, "rage-bait", "creator banned this pattern", evidence_ids=["e1"]
        )
        result = await svc.why_not_explanation(
            db,
            user_id,
            {
                "id": "c1",
                "pattern_key": "rage-bait",
                "lane": "leader",
                "title": "Totally new topic about taxes",
            },
        )
        clean = await svc.why_not_explanation(
            db,
            user_id,
            {
                "id": "c2",
                "pattern_key": "teach",
                "lane": "own",
                "title": "How to price your first offer",
            },
        )
    assert result["recommended"] is False
    assert result["why_not"][0]["code"] == "pattern_suppressed"
    assert clean["recommended"] is True and clean["why_not"] == []


async def test_f017_layered_entities_lineage(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        await svc.upsert_layer_entity(
            db,
            user_id,
            "pattern",
            "mistake-hook",
            "Mistake hook",
            evidence_ids=["e1"],
            attributes={"length": "short"},
        )
        with pytest.raises(AppError):
            await svc.upsert_layer_entity(
                db, user_id, "execution", "orphan", "Orphan", parent_key="missing-framework"
            )
        await svc.upsert_layer_entity(
            db, user_id, "framework", "three-mistakes", "Three mistakes", parent_key="mistake-hook"
        )
        await svc.upsert_layer_entity(
            db, user_id, "execution", "reel-30s", "30s reel", parent_key="three-mistakes"
        )
        lineage = await svc.layer_lineage(db, user_id, "execution", "reel-30s")
        listed = await svc.list_layer_entities(db, user_id)
    assert [row["layer"] for row in lineage["lineage"]] == ["pattern", "framework", "execution"]
    assert listed["count"] == 3


async def test_f018_negative_pattern_maturity(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        candidate = await svc.register_negative_pattern(
            db, user_id, "shame-hook", "Shaming beginners", evidence_ids=["e1"], sample_size=3
        )
        assert candidate["qualified"] is False
        check = await svc.check_negative_pattern(db, user_id, "shame-hook")
        assert check["usable_in_daily3"] is False
        qualified = await svc.register_negative_pattern(
            db,
            user_id,
            "shame-hook",
            "Shaming beginners",
            evidence_ids=["e1", "e2", "e3"],
            sample_size=25,
            safeguard_acknowledged=True,
            reframe_guidance="teach, do not shame",
        )
        missing = await svc.check_negative_pattern(db, user_id, "nope")
    assert qualified["maturity"] == "qualified" and qualified["qualified"]
    assert missing["available"] is False


async def test_f024_tradeoff_flags(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        unavailable = await svc.steering_pattern_tradeoff(
            db, user_id, ["longer"], pattern_key="unknown"
        )
        assert unavailable["available"] is False and unavailable["flags"] == []
        await svc.upsert_layer_entity(
            db,
            user_id,
            "pattern",
            "short-hook",
            "Short hook",
            evidence_ids=["e1", "e2"],
            attributes={"length": "short", "tone": "direct"},
        )
        result = await svc.steering_pattern_tradeoff(
            db, user_id, ["longer", "more_direct"], pattern_key="short-hook"
        )
    flags = {f["direction"]: f["flag"] for f in result["flags"]}
    assert flags == {"longer": "conflict", "more_direct": "aligned"}
    assert result["requires_creator_choice"] is True


# F026 / F029 -----------------------------------------------------------------
async def test_f026_predicted_range_own_history_only(harness):
    factory, user_id, account_id = await make_user(harness)
    async with factory() as db:
        insufficient = await svc.predicted_performance_range(db, user_id)
    assert insufficient["available"] is False
    assert insufficient["predicted_range"] is None
    await add_posts(
        factory, user_id, account_id, [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000]
    )
    async with factory() as db:
        result = await svc.predicted_performance_range(db, user_id, "views", "reel")
    assert result["available"] and result["sample_size"] == 10
    assert result["predicted_range"]["median"] == 550
    assert result["predicted_range"]["p25"] < 550 < result["predicted_range"]["p75"]
    assert result["method"] == "own_history_percentiles_v1"
    assert result["confidence"] in {"low", "medium", "high"}


async def test_f029_family_overuse_frequency_control(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        for _ in range(3):
            status = await svc.record_family_event(db, user_id, "tax-tips", "ignored")
        assert status["frequency_blocked"] is True
        assert "ignored" in status["reason"]
        other = await svc.record_family_event(db, user_id, "pricing", "used")
        assert other["frequency_blocked"] is False
        all_families = await svc.family_overuse_status(db, user_id)
    assert all_families["count"] == 2


# F027 ------------------------------------------------------------------------
async def test_f027_top10_freshness_gated_pool_and_joint_selection(harness):
    factory, user_id, _ = await make_user(harness)
    await make_idea(
        factory,
        user_id,
        {
            "title": "Grow with reels daily",
            "hook": "Stop scrolling",
            "caption": "x",
            "format": "reel",
        },
    )
    topics = [
        "pricing",
        "hiring",
        "taxes",
        "branding",
        "sales",
        "mindset",
        "systems",
        "offers",
        "content",
        "audience",
        "launches",
        "retention",
    ]
    for lane in ("own", "leader", "trend"):
        for index in range(12):
            await add_evidence(
                factory,
                user_id,
                lane,
                f"{lane}-{index}",
                {
                    "title": f"{lane} {topics[index]} lesson number {index}",
                    "subject": f"{lane} {topics[index]}",
                    "category": f"cat-{index % 3}",
                    "metrics": {"views": 1000 + index * 100},
                    "qualification": "observed_sample",
                },
            )
    # Placeholder + expired + duplicate-of-recent-idea must be gated out.
    await add_evidence(
        factory,
        user_id,
        "leader",
        "starter-1",
        {
            "id": "starter:leader:x",
            "title": "Starter pack",
            "qualification": "starter_placeholder_until_leader_ready",
            "starter_lane": True,
        },
    )
    await add_evidence(
        factory,
        user_id,
        "trend",
        "expired-1",
        {"title": "Old trend", "subject": "old trend"},
        expires_at=now() - timedelta(days=1),
    )
    await add_evidence(
        factory,
        user_id,
        "own",
        "dupe-1",
        {
            "title": "Grow with reels daily",
            "hook": "Stop scrolling",
            "caption": "x",
            "subject": "Grow with reels daily",
        },
    )
    async with factory() as db:
        result = await svc.build_candidate_pool(db, user_id)
    assert result["pool_sizes"] == {"own": 10, "leader": 10, "trend": 10}
    assert result["daily3_complete"] is True
    assert [s["lane"] for s in result["joint_selection"]] == ["own", "leader", "trend"]
    assert all(s["origin"] for s in result["joint_selection"])
    gate_codes = {code for row in result["rejected"] for code in row["gate_reasons"]}
    assert "placeholder_not_evidence" in gate_codes
    assert "evidence_expired" in gate_codes
    assert "below_top_10_cut" in gate_codes
    assert gate_codes & {"freshness_duplicate_90d", "canonical_subject_duplicate_in_pool"}


async def test_f027_blocked_lane_no_substitution(harness):
    factory, user_id, _ = await make_user(harness)
    await add_evidence(
        factory,
        user_id,
        "own",
        "own-1",
        {"title": "My pricing lesson", "subject": "pricing lesson", "metrics": {"views": 500}},
    )
    async with factory() as db:
        result = await svc.build_candidate_pool(db, user_id)
    assert result["blocked_lanes"] == ["leader", "trend"]
    assert result["daily3_complete"] is False
    assert [s["lane"] for s in result["joint_selection"]] == ["own"]
    assert result["no_lane_substitution"] is True


# F037 / F039 / F040 ----------------------------------------------------------
async def test_f037_why_grounding_no_vague_ban(harness):
    factory, user_id, _ = await make_user(harness)
    evidence = [{"id": "e1", "metrics": {"views": 12000}}]
    async with factory() as db:
        bad = await svc.why_grounding_audit(
            db,
            user_id,
            "This engaging hook is viral because it got 99999 views.",
            citations=[{"source_id": "e1", "metric": "views", "value": 12000}],
            evidence=evidence,
        )
        good = await svc.why_grounding_audit(
            db,
            user_id,
            "The source post reached 12000 views.",
            citations=[{"source_id": "e1", "metric": "views", "value": 12000}],
            evidence=evidence,
        )
    codes = {v["code"] for v in bad["violations"]}
    assert bad["grounded"] is False
    assert "vague_claim_banned" in codes
    assert "unverified_numeric_claim" in codes
    assert good["grounded"] is True


async def test_f039_seven_layer_anti_repetition(harness):
    factory, user_id, _ = await make_user(harness)
    for index in range(4):
        await make_idea(
            factory,
            user_id,
            {
                "title": f"Pricing tip {index}",
                "hook": f"Hook {index}",
                "caption": "c",
                "format": "reel",
                "category": "pricing",
            },
            position=index + 1,
            state={
                "current_version": 1,
                "regenerations": 0,
                "locks": [],
                "status": "saved",
                "format": "reel",
            },
        )
    async with factory() as db:
        duplicate = await svc.seven_layer_anti_repetition(
            db,
            user_id,
            {
                "title": "Pricing tip 0",
                "hook": "Hook 0",
                "caption": "c",
                "format": "reel",
                "category": "pricing",
            },
        )
        fresh = await svc.seven_layer_anti_repetition(
            db,
            user_id,
            {
                "title": "Hiring your first editor",
                "hook": "I hired wrong twice",
                "caption": "story",
                "format": "carousel",
                "category": "hiring",
            },
        )
    assert len(duplicate["layers"]) == 7
    assert duplicate["blocked"] is True and duplicate["eligible"] is False
    assert fresh["eligible"] is True
    semantic_layer = duplicate["layers"][3]
    assert semantic_layer["method"] == "lexical_fallback_no_embedding"
    assert duplicate["layers"][4]["status"] == "warn"  # category diversity
    assert duplicate["layers"][5]["status"] == "warn"  # format streak


async def test_f040_execution_match_score(harness):
    factory, user_id, _ = await make_user(harness)
    brief = {
        "hook": "Stop scrolling",
        "caption": "Price with confidence",
        "cta": "Save this",
        "format": "reel",
    }
    async with factory() as db:
        exact = await svc.execution_match_score(db, user_id, brief, dict(brief))
        partial = await svc.execution_match_score(
            db, user_id, brief, {"hook": "Stop scrolling", "format": "carousel"}, published=True
        )
        empty = await svc.execution_match_score(db, user_id, {}, brief)
    assert exact["execution_match_score"] == 100
    assert 0 < partial["execution_match_score"] < 100
    assert partial["elements"]["caption"]["status"] == "missing"
    assert partial["visual_execution_verified"] is False
    assert empty["available"] is False


# F090-F094 -------------------------------------------------------------------
async def test_f090_truthful_lanes_placeholder_excluded(harness):
    factory, user_id, _ = await make_user(harness)
    await add_evidence(factory, user_id, "own", "own-1", {"title": "Real own post"})
    await add_evidence(
        factory,
        user_id,
        "leader",
        "starter-1",
        {
            "id": "starter:leader:x",
            "starter_lane": True,
            "qualification": "starter_placeholder_until_leader_ready",
        },
    )
    async with factory() as db:
        result = await svc.truthful_lanes(db, user_id)
    assert result["lanes"]["own"]["truthful"] is True
    assert result["lanes"]["leader"]["truthful"] is False
    assert result["lanes"]["leader"]["placeholder_count_excluded"] == 1
    assert result["lanes"]["leader"]["substituted_from_other_lane"] is False
    assert result["all_lanes_truthful"] is False


async def test_f091_brief_lifecycle_immutable(harness):
    factory, user_id, account_id = await make_user(harness)
    async with factory() as db:
        brief = IntelligenceBrief(
            user_id=user_id,
            account_id=account_id,
            data={"lanes": {"own": ["e1"]}},
            fingerprint="abc123",
            expires_at=now() + timedelta(days=1),
        )
        db.add(brief)
        await db.commit()
        brief_id = brief.id
        frozen = await svc.freeze_brief(db, user_id, brief_id)
        status = await svc.brief_lifecycle_status(db, user_id, brief_id)
        assert frozen["immutable"] and status["usable_for_new_daily3"]
        # v4 F091: mutating a persistent brief in place is rejected outright
        # (BRIEF_IMMUTABLE); a new version must be created instead.
        import pytest as _pytest

        from app.core.errors import AppError as _AppError

        row = await db.get(IntelligenceBrief, brief_id)
        with _pytest.raises(_AppError) as _exc:
            row.data = {"lanes": {"own": ["tampered"]}}
        assert _exc.value.code == "BRIEF_IMMUTABLE"
        await db.rollback()
        mutated = await svc.brief_lifecycle_status(db, user_id, brief_id)
        refreeze = await svc.freeze_brief(db, user_id, brief_id)
        transitioned = await svc.transition_brief(db, user_id, brief_id, "archive")
    assert mutated["mutated_after_freeze"] is False
    assert mutated["usable_for_new_daily3"] is True
    assert refreeze["available"] is True
    assert transitioned["state"] == "archived"


async def test_f092_pool_calibration_contract_and_outcomes(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        insufficient = await svc.pool_ranking_calibration(db, user_id)
        assert insufficient["available"] is False
        assert insufficient["contract"]["fixed_fallback_scores"] is False
        for rank, value in [
            (1, 900),
            (1, 800),
            (2, 600),
            (2, 500),
            (3, 300),
            (3, 250),
            (4, 100),
            (5, 50),
        ]:
            await svc.record_pool_outcome(db, user_id, f"c{rank}-{value}", rank, "views", value)
        result = await svc.pool_ranking_calibration(db, user_id)
    assert result["calibrated"] is True
    assert result["rank_outcome_correlation"] < 0
    assert result["ranking_direction_valid"] is True
    assert result["top1_median"] > result["lower_rank_median"]


async def test_f093_format_scoring_personal_weighting_and_streak(harness):
    factory, user_id, account_id = await make_user(harness)
    await add_posts(factory, user_id, account_id, [1000] * 10, fmt="reel")
    await add_posts(factory, user_id, account_id, [200] * 10, fmt="carousel")
    async with factory() as db:
        result = await svc.format_scoring_personal(
            db,
            user_id,
            {"reel": "strong", "carousel": "strong", "static": "acceptable"},
            streaks={"reel": 3, "carousel": 0, "static": 0},
        )
    scores = {row["format"]: row for row in result["scores"]}
    assert scores["reel"]["personal_weight"] > 0
    assert scores["reel"]["personal_score"] == 100
    assert scores["carousel"]["personal_score"] == 20
    assert scores["static"]["personal_weight"] == 0  # no own static history
    assert scores["reel"]["streak_penalty"] == 9


async def test_f094_growth_deepen_both_taxonomy(harness):
    factory, user_id, _ = await make_user(harness)
    async with factory() as db:
        growth = await svc.classify_intent(
            db, user_id, "reach new audience and gain followers", format="reel"
        )
        deepen = await svc.classify_intent(
            db, user_id, "build trust and conversation with existing audience"
        )
        both = await svc.classify_intent(
            db, user_id, "reach new audience while deepening community trust"
        )
        legacy = await svc.classify_intent(db, user_id, "", objective="engage")
        unknown = await svc.classify_intent(db, user_id, "post something")
    assert growth["intent"] == "growth" and growth["format_is_separate"]
    assert deepen["intent"] == "deepen"
    assert both["intent"] == "both"
    assert legacy["intent"] == "deepen"
    assert unknown["available"] is False


# F097-F100 -------------------------------------------------------------------
async def test_f097_granular_per_element_acceptance(harness):
    factory, user_id, _ = await make_user(harness)
    original = {"hook": "Old hook", "caption": "Old caption", "cta": "Follow"}
    refined = {"hook": "New hook", "caption": "New caption", "cta": "Follow"}
    async with factory() as db:
        review = await svc.create_element_review(db, user_id, original, refined)
        key = review["review_key"]
        await svc.decide_element(db, user_id, key, "hook", "accept")
        await svc.decide_element(db, user_id, key, "caption", "reject")
        applied = await svc.apply_element_review(db, user_id, key)
    assert review["original_preserved"] is True
    assert applied["merged"]["hook"] == "New hook"
    assert applied["merged"]["caption"] == "Old caption"  # rejected keeps original
    assert applied["kept_original_elements"] == ["caption"]


async def test_f098_explicit_undo(harness):
    from app.services.versions import VersionService

    factory, user_id, _ = await make_user(harness)
    idea_id = await make_idea(factory, user_id)
    async with factory() as db:
        service = VersionService(db, user_id)
        idea, state = await service.state(idea_id)
        await service.append(idea, state, {**idea.data, "hook": "Changed hook"}, "manual_edit")
        await db.commit()
        nothing = None
        undone = await svc.explicit_undo(db, user_id, idea_id, expected_version=2)
        assert undone["available"] and undone["new_version"] == 3
        assert undone["content"]["hook"] == "Stop scrolling"
        assert undone["history_rewritten"] is False
        # Undo again returns to the changed version (parent chain intact).
        redone = await svc.explicit_undo(db, user_id, idea_id)
        assert redone["content"]["hook"] == "Changed hook"
    fresh_id = await make_idea(factory, user_id, position=2)
    async with factory() as db:
        nothing = await svc.explicit_undo(db, user_id, fresh_id)
    assert nothing["available"] is False


async def test_f099_three_shared_regenerations_enforced(harness):
    factory, user_id, _ = await make_user(harness)
    idea_id = await make_idea(
        factory,
        user_id,
        state={
            "current_version": 1,
            "regenerations": 0,
            "locks": [],
            "status": "saved",
            "format": "reel",
        },
    )
    async with factory() as db:
        for index in range(3):
            reserved = await svc.reserve_regeneration(db, user_id, idea_id, f"request-key-{index}")
            assert reserved["available"] and reserved["reserved"]
        replay = await svc.reserve_regeneration(db, user_id, idea_id, "request-key-0")
        assert replay["idempotent_replay"] is True
        blocked = await svc.reserve_regeneration(db, user_id, idea_id, "request-key-3")
        status = await svc.regeneration_status(db, user_id, idea_id)
    assert blocked["available"] is False
    assert blocked["reason"] == "three_shared_regenerations_exhausted"
    assert blocked["manual_edits_unlimited"] is True
    assert status["lineage_remaining"] == 0 and status["daily_used"] == 3


async def test_f100_feedback_semantics_separation(harness):
    factory, user_id, _ = await make_user(harness)
    idea_id = await make_idea(factory, user_id)
    async with factory() as db:
        not_for_me = await svc.record_feedback_semantics(db, user_id, idea_id, "not_for_me")
        posted_unverified = await svc.record_feedback_semantics(db, user_id, idea_id, "posted")
        publication = Publication(
            user_id=user_id,
            platform_post_id="p1",
            idea_id=idea_id,
            verified=True,
            published_at=now(),
            baseline={},
            data={},
        )
        db.add(publication)
        await db.commit()
        posted_verified = await svc.record_feedback_semantics(
            db, user_id, idea_id, "posted", publication_id=publication.id
        )
        audit = await svc.feedback_semantics_audit(db, user_id, idea_id)
    assert not_for_me["semantics"]["suppression"] is True
    assert not_for_me["performance_evidence"] is False
    assert posted_unverified["performance_evidence"] is False
    assert posted_verified["performance_evidence"] is True
    assert audit["performance_evidence_records"] == 1
    assert set(audit["contract"]) == {
        "use",
        "save",
        "not_for_me",
        "not_now",
        "move_to_day",
        "posted",
    }


# F101-F104 -------------------------------------------------------------------
async def test_f101_freshness_dedupe_canonical_subjects_90d(harness):
    factory, user_id, _ = await make_user(harness)
    await make_idea(
        factory,
        user_id,
        {
            "title": "Tips for beginners to grow followers",
            "subject": "beginner follower growth tips",
            "hook": "Start here",
            "caption": "c",
            "format": "reel",
        },
        state={
            "current_version": 1,
            "regenerations": 0,
            "locks": [],
            "status": "saved",
            "format": "reel",
        },
    )
    async with factory() as db:
        duplicate = await svc.freshness_dedupe(
            db,
            user_id,
            {
                "title": "Beginner tips to grow your followers",
                "subject": "tips beginner growth follower",
                "hook": "Start here",
                "caption": "c",
            },
        )
        fresh = await svc.freshness_dedupe(
            db,
            user_id,
            {
                "title": "Hiring an editor on a budget",
                "subject": "editor hiring",
                "hook": "I wasted money",
                "caption": "story",
            },
        )
    assert svc.canonical_subject("Grow followers, beginners!") == svc.canonical_subject(
        "beginner follower growth"
    )
    assert duplicate["blocked"] is True
    assert duplicate["saved_duplicate_blocked"] is True
    assert duplicate["window_days"] == 90
    assert fresh["blocked"] is False


async def test_f102_diversity_fatigue_and_sequel(harness):
    factory, user_id, _ = await make_user(harness)
    for index in range(5):
        await make_idea(
            factory,
            user_id,
            {
                "title": f"Pricing {index}",
                "hook": "h",
                "caption": "c",
                "format": "reel",
                "category": "pricing",
                "family_key": "pricing",
            },
            position=index + 1,
            state={
                "current_version": 1,
                "regenerations": 0,
                "locks": [],
                "status": "saved",
                "format": "reel",
            },
        )
    async with factory() as db:
        fatigued = await svc.diversity_fatigue_sequel(
            db,
            user_id,
            {
                "title": "More pricing",
                "category": "pricing",
                "format": "reel",
                "family_key": "pricing",
            },
        )
        sequel = await svc.diversity_fatigue_sequel(
            db,
            user_id,
            {
                "title": "Pricing part 2",
                "category": "pricing",
                "format": "reel",
                "family_key": "pricing",
                "sequel_of": "idea-1",
                "differentiation": "advanced tier examples",
            },
        )
    assert fatigued["fatigue_score"] >= 60
    assert fatigued["recommendation"] == "rotate_category_or_format"
    assert sequel["is_sequel"] is True and sequel["sequel_allowed"] is True


async def test_f103_content_bank_age_and_stale_blocking(harness):
    factory, user_id, _ = await make_user(harness)
    idea_id = await make_idea(
        factory,
        user_id,
        state={
            "current_version": 1,
            "regenerations": 0,
            "locks": [],
            "status": "saved",
            "format": "reel",
            "source": "leader",
            "metadata_json": {"evidence_expires_at": (now() - timedelta(days=1)).isoformat()},
        },
    )
    async with factory() as db:
        state = await db.scalar(select(IdeaState).where(IdeaState.idea_id == idea_id))
        state.created_at = now() - timedelta(days=45)
        await db.commit()
        bank = await svc.content_bank_age(db, user_id)
        blocked = await svc.reschedule_bank_item(
            db, user_id, idea_id, (now() + timedelta(days=2)).date().isoformat()
        )
        allowed = await svc.reschedule_bank_item(
            db,
            user_id,
            idea_id,
            (now() + timedelta(days=2)).date().isoformat(),
            requalifying_evidence_ids=["fresh-e1"],
        )
    assert bank["items"][0]["age_status"] == "blocked_stale_evidence"
    assert bank["warnings"] == 1
    assert blocked["available"] is False
    assert allowed["available"] and allowed["source_preserved"] == "leader"
    assert allowed["requalified"] is True


async def test_f104_weekly_quotas_objective_enforcement(harness):
    factory, user_id, _ = await make_user(harness)
    week_start = now().date().isoformat()
    async with factory() as db:
        missing = await svc.weekly_quota_status(db, user_id, week_start)
        assert missing["available"] is False
        await svc.set_weekly_plan(
            db,
            user_id,
            week_start,
            {"reel": 2, "carousel": 1},
            objective_mix={"growth": 2, "deepen": 1},
        )
    for index in range(2):
        await make_idea(
            factory,
            user_id,
            position=index + 1,
            state={
                "current_version": 1,
                "regenerations": 0,
                "locks": [],
                "status": "scheduled",
                "format": "reel",
                "objective": "growth",
                "scheduled_at": now(),
            },
        )
    async with factory() as db:
        status = await svc.weekly_quota_status(db, user_id, week_start)
        over_quota = await svc.check_weekly_addition(
            db, user_id, week_start, "reel", objective="growth"
        )
        within = await svc.check_weekly_addition(
            db, user_id, week_start, "carousel", objective="deepen"
        )
    assert status["format_quotas"]["reel"]["remaining"] == 0
    assert status["trend_limit"] == 0  # floor(20% of 3)
    assert over_quota["allowed"] is False
    assert "format_quota_exhausted" in over_quota["reasons"]
    assert within["allowed"] is True
    assert len(status["batch_daily_actions"]) == 7
