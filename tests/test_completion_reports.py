"""Slice C service tests: prediction/reports/experiments/learning.

Seeded recorded facts only; every feature plus its unavailable path.
"""

from datetime import UTC, date, datetime, timedelta

import pytest

from app.core.errors import AppError
from app.models.completion import AdminCompletionRecord
from app.models.engine import (
    BrandLead,
    CommentRecord,
    DailySet,
    DraftReview,
    IdeaState,
    IdeaVersion,
    IntelligenceBrief,
    Invoice,
    Outcome,
    PaymentEvent,
    Publication,
)
from app.models.entities import AuditRun, ContentIdea, InstagramAccount, User
from app.services.completion_reports import CompletionReportsService, bucket

BASE = datetime(2026, 11, 1, tzinfo=UTC)


def baseline(median_views=100, checkpoint="d7"):
    ref = {
        "kind": "frozen_prepublication_reference",
        "maturity_known": True,
        "format": "reel",
        "checkpoint": checkpoint,
        "metrics": {"play_count": {"median": median_views, "sample_count": 10}},
    }
    return {"references": {checkpoint: ref}, **ref}


async def make_user(factory, username="creator"):
    async with factory() as db:
        user = User(username=username)
        db.add(user)
        await db.flush()
        account = InstagramAccount(
            user_id=user.id,
            ig_user_id=f"ig-{username}",
            username=username,
            account_type="BUSINESS",
            encrypted_token="x",
            expires_at=BASE + timedelta(days=365),
            profile={},
        )
        db.add(account)
        await db.commit()
        return user.id, account.id


async def add_pub(
    factory,
    user_id,
    idx,
    value,
    *,
    origin="daily3_untouched",
    category="fitness",
    checkpoint="d7",
    idea_id=None,
    version=None,
    published=None,
    with_outcome=True,
    base=100,
):
    published = published or BASE + timedelta(days=idx)
    async with factory() as db:
        pub = Publication(
            user_id=user_id,
            platform_post_id=f"post-{idx}-{checkpoint}-{origin}",
            idea_id=idea_id,
            version=version,
            origin=origin,
            verified=True,
            published_at=published,
            baseline=baseline(base, checkpoint),
            data={
                "format": "reel",
                "category": category,
                "account_id": "a",
                "provider_user_id": "ig",
            },
        )
        db.add(pub)
        await db.flush()
        if with_outcome:
            db.add(
                Outcome(
                    user_id=user_id,
                    publication_id=pub.id,
                    checkpoint=checkpoint,
                    observed_at=published + timedelta(days=7 if checkpoint == "d7" else 28),
                    data={
                        "metrics": {"play_count": value},
                        "provenance": "meta",
                        "mature": True,
                        "measurement_version": "measurement-v1",
                        "learning_eligible": True,
                    },
                )
            )
        await db.commit()
        return pub.id


async def seed_history(factory, user_id, values=(150, 200, 120, 180, 90, 160, 140, 210)):
    return [await add_pub(factory, user_id, i, v) for i, v in enumerate(values)]


# ------------------------------------------------------------------- F041
async def test_f041_lift_and_unavailable(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        empty = await svc.baseline_lift()
        assert empty["status"] == "unavailable" and empty["n"] == 0
    await seed_history(factory, user_id)
    async with factory() as db:
        result = await CompletionReportsService(db, user_id).baseline_lift()
    assert result["status"] == "available" and result["n"] == 8
    assert result["median_ratio"] == pytest.approx(1.55)
    assert result["median_lift"] == pytest.approx(0.55)
    assert result["causal_claim"] is False
    assert result["bootstrap_95_ci_median_ratio"] is not None
    assert result["by_origin"]["daily3_untouched"]["n"] == 8


# ------------------------------------------------------------------- F045
async def test_f045_segments_recorded_only(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    pub_id = await add_pub(factory, user_id, 0, 150)
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        assert (await svc.conversion_retention_segments())["status"] == "unavailable"
        await svc.record_retention_segments(
            pub_id,
            [
                {"start_seconds": 0, "end_seconds": 3, "retention_rate": 1.0, "conversions": 1},
                {
                    "start_seconds": 3,
                    "end_seconds": 10,
                    "retention_rate": 0.6,
                    "conversions": 6,
                    "label": "demo",
                },
                {"start_seconds": 10, "end_seconds": 20, "retention_rate": 0.55, "conversions": 2},
            ],
            "platform_export",
        )
        await db.commit()
        result = await svc.conversion_retention_segments()
    assert result["status"] == "available" and result["posts"] == 1
    post = result["per_post"][0]
    assert post["largest_retention_drop"]["at_seconds"] == 3
    assert post["conversion_moment"]["label"] == "demo"
    assert result["causal_claim"] is False


# ------------------------------------------------------------------- F013
async def test_f013_draft_vs_published(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        assert (await svc.draft_vs_published())["status"] == "unavailable"
    for i in range(5):
        async with factory() as db:
            run = AuditRun(user_id=user_id)
            db.add(run)
            await db.flush()
            idea = ContentIdea(user_id=user_id, run_id=run.id, position=0, data={})
            db.add(idea)
            await db.flush()
            kept = i + 1
            db.add(
                DraftReview(
                    user_id=user_id,
                    idea_id=idea.id,
                    version=1,
                    transcript="t",
                    data={
                        "alignment": [{"verdict": "kept"}] * kept
                        + [{"verdict": "omitted"}] * (5 - kept)
                    },
                    expires_at=BASE + timedelta(days=60),
                    saved=True,
                )
            )
            await db.commit()
            idea_id = idea.id
        await add_pub(factory, user_id, i, 100 + i * 50, idea_id=idea_id, version=1)
    async with factory() as db:
        result = await CompletionReportsService(db, user_id).draft_vs_published()
    assert result["status"] == "available" and result["n"] == 5
    assert result["spearman_alignment_vs_ratio"] == pytest.approx(1.0)
    assert result["visual_execution_verified"] is False


# ------------------------------------------------------- F079/F080/F062
async def test_f079_f080_f062_patterns_modes_diagnosis(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        cold = await svc.cold_start_state()
        assert cold["mode"] == "peer_led" and cold["cold_start"] is True
        assert (await svc.personal_patterns())["status"] == "unavailable"
        assert (await svc.single_post_diagnosis("missing"))["status"] == "unavailable"
        await db.commit()
    pub_ids = await seed_history(factory, user_id)  # fitness, mostly > baseline
    for i in range(3):  # weak category
        await add_pub(factory, user_id, 20 + i, 50, category="weak", origin="creator_original")
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        patterns = await svc.personal_patterns()
        fitness = next(
            p
            for p in patterns["patterns"]
            if p["feature"] == "category" and p["value"] == "fitness"
        )
        weak = next(
            p for p in patterns["patterns"] if p["feature"] == "category" and p["value"] == "weak"
        )
        assert fitness["qualification"] == "qualified_positive"
        assert fitness["evidence_class"] == "Eligible"
        assert weak["qualification"] == "qualified_negative"
        assert weak["evidence_class"] == "Proven-negative"
        state = await svc.cold_start_state()
        assert state["mode"] in {"blended", "own_led"}
        assert state["weak_history"] is False
        diagnosis = await svc.single_post_diagnosis(pub_ids[1])
        assert diagnosis["status"] == "available"
        assert diagnosis["ratio"] == pytest.approx(2.0)
        assert diagnosis["own_format_percentile"] > 50
        await db.commit()


# ------------------------------------------------------------------- F116
async def test_f116_refine_retention_credit(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    async with factory() as db:
        assert (await CompletionReportsService(db, user_id).refine_effects())[
            "status"
        ] == "unavailable"
        run = AuditRun(user_id=user_id)
        db.add(run)
        await db.flush()
        idea = ContentIdea(
            user_id=user_id, run_id=run.id, position=0, data={"hook": "new", "cta": "old"}
        )
        db.add(idea)
        await db.flush()
        db.add(
            IdeaVersion(
                user_id=user_id,
                idea_id=idea.id,
                number=1,
                kind="original",
                data={"hook": "old", "cta": "old"},
            )
        )
        db.add(
            IdeaVersion(
                user_id=user_id,
                idea_id=idea.id,
                number=2,
                parent_number=1,
                kind="model_iteration",
                data={"hook": "new", "cta": "new"},
                changes={
                    "hook": {"before": "old", "after": "new"},
                    "cta": {"before": "old", "after": "new"},
                },
            )
        )
        db.add(
            IdeaVersion(
                user_id=user_id,
                idea_id=idea.id,
                number=3,
                parent_number=2,
                kind="manual_edit",
                data={"hook": "new", "cta": "old"},
                changes={"cta": {"before": "new", "after": "old"}},
            )
        )
        await db.commit()
        idea_id = idea.id
    await add_pub(factory, user_id, 0, 200, origin="creator_refined", idea_id=idea_id, version=3)
    async with factory() as db:
        result = await CompletionReportsService(db, user_id).refine_effects()
    assert result["status"] == "available" and result["n"] == 1
    post = result["per_post"][0]
    assert post["retained_fields"] == ["hook"]  # cta edit was reverted
    assert post["retained_edit_rate"] == pytest.approx(0.5)
    assert post["assisted_credit"]["assisted_lift_points"] == pytest.approx(0.5)
    assert result["change_type_effects"]["by_field"]["hook"]["n"] == 1


# ------------------------------------------------------------------- F123
async def test_f123_engine_vs_original_and_use(harness):
    _, factory, _ = harness
    user_id, account_id = await make_user(factory)
    async with factory() as db:
        assert (await CompletionReportsService(db, user_id).engine_vs_original())[
            "status"
        ] == "unavailable"
    idea_ids = []
    for i in range(3):
        async with factory() as db:
            run = AuditRun(user_id=user_id)
            db.add(run)
            await db.flush()
            idea = ContentIdea(user_id=user_id, run_id=run.id, position=0, data={})
            db.add(idea)
            await db.flush()
            db.add(IdeaState(user_id=user_id, idea_id=idea.id, current_version=2, source="own"))
            await db.commit()
            idea_ids.append(idea.id)
    async with factory() as db:
        brief = IntelligenceBrief(
            user_id=user_id,
            account_id=account_id,
            data={},
            fingerprint="f" * 64,
            expires_at=BASE + timedelta(days=30),
        )
        db.add(brief)
        await db.flush()
        db.add(
            DailySet(
                user_id=user_id,
                account_id=account_id,
                provider_user_id="ig-creator",
                day=date(2026, 11, 1),
                brief_id=brief.id,
                data={
                    "cards": [
                        {"idea_id": idea_ids[0], "lane": "own"},
                        {"idea_id": idea_ids[1], "lane": "leader"},
                        {"idea_id": idea_ids[2], "lane": "trend"},
                    ]
                },
            )
        )
        await db.commit()
    await add_pub(
        factory, user_id, 0, 200, origin="daily3_untouched", idea_id=idea_ids[0], version=1
    )
    await add_pub(factory, user_id, 1, 100, origin="creator_original")
    async with factory() as db:
        result = await CompletionReportsService(db, user_id).engine_vs_original()
    assert result["comparison"]["median_ratio_difference_engine_minus_original"] == pytest.approx(
        1.0
    )
    use = result["recommendation_use"]
    assert use["recommended_cards"] == 3 and use["published"] == 1
    assert use["use_rate"] == pytest.approx(1 / 3)
    assert use["by_lane"]["own"]["use_rate"] == 1.0


# ------------------------------------------------------------------- F113
async def test_f113_shadow_never_served(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    pub_ids = await seed_history(factory, user_id, (100, 150, 200, 250, 300))
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        with pytest.raises(AppError):
            await svc.create_shadow_experiment("bad", {"hook": 0.5}, {"hook": 1})
        exp = await svc.create_shadow_experiment(
            "alignment", {"hook": 0.5, "cta": 0.5}, {"hook": 0.9, "cta": 0.1}
        )
        assert exp["served"] is False
        missing = await svc.shadow_score(exp["experiment_id"], "s0", {"hook": 0.5})
        assert missing["status"] == "unavailable" and missing["served"] is False
        for i, pub_id in enumerate(pub_ids):
            scored = await svc.shadow_score(
                exp["experiment_id"], f"s{i}", {"hook": 0.2 * i, "cta": 0.5}, publication_id=pub_id
            )
            assert scored["served"] is False
        await db.commit()
        evaluation = await svc.shadow_evaluation(exp["experiment_id"])
    assert evaluation["status"] == "available" and evaluation["n"] == 5
    assert evaluation["spearman_variant_vs_outcome"] == pytest.approx(1.0)
    assert evaluation["served"] is False


# ------------------------------------------------------------------- F119
async def test_f119_cohort_prior_consent_and_ranking(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        assert (await svc.cohort_prior())["reason"] == "cohort_consent_not_granted"
        await svc.set_cohort_consent("instagram", True)
        assert (await svc.cohort_prior())["status"] == "unavailable"  # no prior yet
        db.add(
            AdminCompletionRecord(
                kind="reports.cohort_prior",
                key="instagram:reel:play_count",
                payload={
                    "platform": "instagram",
                    "creators": 50,
                    "median_ratio": 1.4,
                    "breakpoints": {"50": 1.4},
                    "provenance": "admin_aggregate",
                },
            )
        )
        await db.commit()
        prior = await svc.cohort_prior()
        assert prior["status"] == "available" and prior["raw_peer_rows_exposed"] is False
        ranked = await svc.apply_cohort_priors(
            [{"id": "a", "score": 100}, {"id": "b", "score": 90, "platform": "tiktok"}]
        )
        assert ranked["ranked"][0]["id"] == "a"
        assert ranked["ranked"][0]["prior_applied"] is True
        assert ranked["ranked"][1]["prior_applied"] is False  # platform isolated
        await svc.set_cohort_consent("instagram", False)
        await db.commit()
        assert (await svc.cohort_prior())["status"] == "unavailable"


# ------------------------------------------------------------------- F120
async def test_f120_exploration_and_brake(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    candidates = [
        {
            "id": "c1",
            "lane": "leader",
            "score": 80,
            "untested": True,
            "negative_evidence_checked": True,
            "source_id": "src1",
        }
    ]
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        # epsilon=1 forces the deterministic draw to explore.
        choice = await svc.exploration_choice(date(2026, 11, 2), candidates, epsilon=1)
        assert choice["explored"] is True and choice["source_preserved"] is True
        assert choice["brake"]["brake_on"] is False
        await db.commit()
    # Three explored failures trip the performance brake.
    for i in range(3):
        pub_id = await add_pub(factory, user_id, 30 + i, 40)
        async with factory() as db:
            svc = CompletionReportsService(db, user_id)
            await svc.exploration_choice(
                date(2026, 11, 3 + i),
                [
                    {
                        "id": f"x{i}",
                        "lane": "trend",
                        "score": 50,
                        "untested": True,
                        "negative_evidence_checked": True,
                        "source_id": "s",
                        "publication_id": pub_id,
                    }
                ],
                epsilon=1,
            )
            await db.commit()
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        brake = await svc.exploration_brake()
        assert brake["brake_on"] is True
        choice = await svc.exploration_choice(date(2026, 11, 10), candidates, epsilon=1)
        assert choice["explored"] is False
        await db.commit()


# ------------------------------------------------------------------- F121
async def test_f121_blind_test_a(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        test = await svc.create_blind_test(
            "test-a",
            [{"pair_id": f"p{i}", "engine_ref": "e", "generic_ref": "g"} for i in range(3)],
        )
        assert test["blinded"] is True
        await svc.record_blind_vote(test["test_id"], "p0", "A", "voter1")
        with pytest.raises(AppError):
            await svc.record_blind_vote(test["test_id"], "p0", "B", "voter1")
        await db.commit()
        analysis = await svc.blind_test_analysis(test["test_id"])
        assert analysis["status"] == "unavailable" and analysis["votes"] == 1
        assert analysis["passes"] is None
        # Reach the approved 200-vote corpus.
        for i in range(199):
            await svc.record_blind_vote(test["test_id"], f"p{i % 3}", "tie", f"v{i}")
        await db.commit()
        analysis = await svc.blind_test_analysis(test["test_id"])
    assert analysis["status"] == "available" and analysis["pairs"] == 200
    assert analysis["tie_policy"] == "non_win"


# ------------------------------------------------------------------- F122
async def test_f122_live_test_b_itt(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        off = await svc.live_test_assign("exp1", "s1", authorized=False)
        assert off["assigned"] is False
        assert (await svc.live_test_itt("exp1"))["status"] == "unavailable"
        # Deterministic: same subject always lands in the same arm.
        first = await svc.live_test_assign("exp1", "s1", generic_share=0.49, authorized=True)
        again = await svc.live_test_assign("exp1", "s1", generic_share=0.49, authorized=True)
        assert first["arm"] == again["arm"] and again["reused"] is True
        assert first["draw"] == pytest.approx(bucket("live-test-b", "exp1", "s1", "leader"))
        await db.commit()
    # Assign many subjects, link outcomes, analyse ITT (unused stay in arm).
    arms = {}
    for i in range(20):
        pub_id = await add_pub(factory, user_id, 50 + i, 200)
        async with factory() as db:
            svc = CompletionReportsService(db, user_id)
            assigned = await svc.live_test_assign(
                "exp2", f"subj{i}", generic_share=0.49, authorized=True, publication_id=pub_id
            )
            arms[assigned["arm"]] = arms.get(assigned["arm"], 0) + 1
            if i % 2 == 0:
                await svc.live_test_record_use("exp2", f"subj{i}", used=False)
            await db.commit()
    assert set(arms) == {"engine", "generic"}
    async with factory() as db:
        itt = await CompletionReportsService(db, user_id).live_test_itt("exp2")
    assert itt["status"] == "available"
    assert sum(a["assigned"] for a in itt["arms"].values()) == 20
    assert sum(a["with_mature_outcome"] for a in itt["arms"].values()) == 20
    assert itt["median_ratio_difference_engine_minus_generic"] == pytest.approx(0.0)


# ------------------------------------------------------------------- F143
async def test_f143_forecasts_calibrated_from_history_only(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        empty = await svc.forecast()
        assert empty["status"] == "unavailable" and empty["probability"] is None
        assert (await svc.forecast(kind="brand_response"))["status"] == "unavailable"
        assert (await svc.forecast(kind="invoice_paid"))["status"] == "unavailable"
    await seed_history(factory, user_id)  # 7 of 8 above baseline
    future_pub = await add_pub(factory, user_id, 99, 0, with_outcome=False)
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        result = await svc.forecast(publication_id=future_pub)
        assert result["status"] == "available" and result["n"] == 8
        assert result["probability"] == pytest.approx(8 / 10)  # Laplace (7+1)/(8+2)
        assert result["persisted"] is True
        assert result["calibration"]["resolved"] == 0
        await db.commit()
    # Resolve the forecast with a mature outcome -> calibration bin appears.
    async with factory() as db:
        db.add(
            Outcome(
                user_id=user_id,
                publication_id=future_pub,
                checkpoint="d7",
                observed_at=BASE + timedelta(days=120),
                data={"metrics": {"play_count": 300}, "provenance": "meta", "mature": True},
            )
        )
        await db.commit()
        result = await CompletionReportsService(db, user_id).forecast()
    assert result["calibration"]["resolved"] == 1
    assert result["calibration"]["bins"][0]["observed_rate"] == 1.0
    assert result["calibration"]["brier_score"] is not None


async def test_f143_brand_and_revenue_probabilities(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    async with factory() as db:
        db.add(
            BrandLead(
                user_id=user_id,
                brand_key="acme",
                stage="contacted",
                data={
                    "brand_name": "Acme",
                    "currency": "GBP",
                    "outreach": [{"kind": "sent"}] * 10 + [{"kind": "response"}] * 4,
                    "history": [],
                },
            )
        )
        for i in range(8):
            invoice = Invoice(
                user_id=user_id,
                number=i + 1,
                currency="GBP",
                status="sent",
                total_minor=10000,
                due_date=date(2026, 12, 1),
                data={},
                issued_at=BASE,
            )
            db.add(invoice)
            await db.flush()
            if i < 6:
                db.add(
                    PaymentEvent(
                        user_id=user_id,
                        invoice_id=invoice.id,
                        event_key=f"pay{i}",
                        kind="payment",
                        amount_minor=10000,
                        data={},
                    )
                )
        await db.commit()
        svc = CompletionReportsService(db, user_id)
        response = await svc.forecast(kind="brand_response")
        assert response["probability"] == pytest.approx(5 / 12)
        revenue = await svc.forecast(kind="invoice_paid", amount_minor=20000)
        assert revenue["probability"] == pytest.approx(7 / 10)
        assert revenue["expected_value_minor"] == pytest.approx(14000)


# ------------------------------------------------------- F124/F125/F126/7
async def test_f124_f125_reports_immutable_late_finishers_scheduler(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    start, end = date(2026, 11, 2), date(2026, 11, 8)  # Mon-Sun
    pub_id = await add_pub(factory, user_id, 1, 200, published=datetime(2026, 11, 3, tzinfo=UTC))
    late_pub = await add_pub(
        factory, user_id, 2, 0, with_outcome=False, published=datetime(2026, 11, 4, tzinfo=UTC)
    )
    async with factory() as db:
        svc = CompletionReportsService(db, user_id)
        built = await svc.build_period_report("weekly", start, end)
        assert set(built["sections"]) == {
            f"W{i}_{name}"
            for i, name in enumerate(
                [
                    "activity",
                    "outcomes",
                    "baseline_lift",
                    "engine_vs_original",
                    "patterns",
                    "audience_peer",
                    "brand_revenue",
                    "decisions",
                ],
                start=1,
            )
        }
        issued = await svc.issue_period_report("weekly", start, end)
        await db.commit()
        again = await svc.issue_period_report("weekly", start, end)
        assert again["reused"] is True
        assert again["snapshot_hash"] == issued["snapshot_hash"]
        monthly = await svc.build_period_report("monthly", date(2026, 11, 1), date(2026, 11, 30))
        assert "M1_activity" in monthly["sections"]
        assert "M8_decisions" in monthly["sections"]
    # Late finisher arrives after issue: addendum only, snapshot unchanged.
    async with factory() as db:
        db.add(
            Outcome(
                user_id=user_id,
                publication_id=late_pub,
                checkpoint="d7",
                observed_at=datetime(2026, 11, 11, tzinfo=UTC),
                data={"metrics": {"play_count": 150}, "provenance": "meta", "mature": True},
            )
        )
        await db.commit()
        svc = CompletionReportsService(db, user_id)
        maturity = await svc.report_maturity("weekly", start, end)
        await db.commit()
        assert maturity["snapshot_hash"] == issued["snapshot_hash"]
        assert maturity["late_finishers"][0]["publication_id"] == late_pub
        assert maturity["addendum"]["snapshot_rewritten"] is False
        assert maturity["missing_outcomes"] == 0
        scheduled = await svc.run_scheduled_reports(today=date(2026, 12, 14))
        await db.commit()
        assert scheduled["issued"]["weekly"]["period"] == ["2026-12-07", "2026-12-13"]
        assert scheduled["issued"]["monthly"]["period"] == ["2026-11-01", "2026-11-30"]
        rerun = await svc.run_scheduled_reports(today=date(2026, 12, 14))
        assert rerun["issued"]["weekly"]["reused"] is True
        await db.commit()
    assert pub_id


async def test_f126_f127_period_summaries(harness):
    _, factory, _ = harness
    user_id, _ = await make_user(factory)
    start, end = date(2026, 11, 1), date(2026, 11, 30)
    await add_pub(factory, user_id, 1, 200, published=datetime(2026, 11, 3, tzinfo=UTC))
    async with factory() as db:
        # Audience suppressed below 5 distinct commenters.
        for i in range(3):
            db.add(
                CommentRecord(
                    user_id=user_id,
                    post_id="p1",
                    external_id=f"c{i}",
                    account_pseudonym=f"anon{i}",
                    text="hi",
                    published_at=datetime(2026, 11, 5, tzinfo=UTC),
                    classification={"sentiment": "positive", "intent": "question"},
                )
            )
        lead = BrandLead(
            user_id=user_id,
            brand_key="acme",
            stage="agreed",
            data={
                "brand_name": "Acme",
                "currency": "GBP",
                "history": [{"from": "lead", "to": "agreed", "at": "2026-11-10T00:00:00+00:00"}],
                "outreach": [
                    {"kind": "sent", "occurred_on": "2026-11-09"},
                    {"kind": "response", "occurred_on": "2026-11-10"},
                ],
            },
        )
        db.add(lead)
        await db.flush()
        invoice = Invoice(
            user_id=user_id,
            lead_id=lead.id,
            number=1,
            currency="GBP",
            status="sent",
            total_minor=50000,
            due_date=date(2026, 12, 1),
            data={},
            issued_at=datetime(2026, 11, 15, tzinfo=UTC),
        )
        db.add(invoice)
        await db.flush()
        payment = PaymentEvent(
            user_id=user_id,
            invoice_id=invoice.id,
            event_key="pay1",
            kind="payment",
            amount_minor=50000,
            data={},
        )
        db.add(payment)
        await db.flush()
        payment.created_at = datetime(2026, 11, 20, tzinfo=UTC)
        await db.commit()
        svc = CompletionReportsService(db, user_id)
        summaries = await svc.period_summaries(start, end)
        assert summaries["origin_counts"] == {"daily3_untouched": 1}
        assert summaries["no_post_period"] is False
        assert "2026-11-01" in summaries["no_post_days"]
        assert summaries["audience_summary"]["status"].startswith("suppressed")
        assert summaries["peer_summary"]["status"] == "unavailable"
        brand = await svc.brand_period_summary(start, end)
        assert brand["stage_moves"] == {"agreed": 1}
        assert brand["outreach_sent"] == 1 and brand["responses"] == 1
        assert brand["revenue_by_currency"]["GBP"]["invoiced_minor"] == 50000
        assert brand["revenue_by_currency"]["GBP"]["received_minor"] == 50000
        empty = await svc.period_summaries(date(2026, 10, 1), date(2026, 10, 31))
        assert empty["no_post_period"] is True
