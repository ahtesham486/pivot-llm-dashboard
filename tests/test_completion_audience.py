"""Slice D: audience/comments/Reignite completion (service-level)."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import (
    AudienceRequest,
    CommentRecord,
    IdeaState,
    IngestedPost,
    Outcome,
    Publication,
    SourceEvidence,
)
from app.models.entities import AuditRun, ContentIdea, InstagramAccount, Reel, User, now
from app.services import completion_audience as svc
from tests.conftest import register

APIFY_OFF = SimpleNamespace(apify_enabled=False, apify_token=SecretStr(""), apify_effective=False)
APIFY_ON = SimpleNamespace(apify_enabled=True, apify_token=SecretStr("tok"), apify_effective=True)


async def _user_id(factory):
    async with factory() as db:
        return (await db.scalar(select(User))).id


async def _seed_reels(factory, user_id, values, *, days_ago=10):
    ids = []
    async with factory() as db:
        for i, value in enumerate(values):
            reel = Reel(
                user_id=user_id,
                shortcode=f"SC{i}",
                owner_type="self",
                data={
                    "view_count": value,
                    "likes_count": value // 10,
                    "timestamp": (now() - timedelta(days=days_ago + i)).isoformat(),
                },
            )
            db.add(reel)
            await db.flush()
            ids.append(reel.id)
        await db.commit()
    return ids


def _comment(
    user_id,
    post,
    i,
    sentiment="positive",
    target="post",
    intent="praise",
    confidence=0.9,
    account=None,
    summary=None,
):
    return CommentRecord(
        user_id=user_id,
        post_id=post,
        external_id=f"c{i}",
        account_pseudonym=svc.pseudonymise_commenter(user_id, account or f"acct{i}"),
        text=f"comment {i}",
        likes=i,
        published_at=now() - timedelta(hours=i),
        classification={
            "sentiment": sentiment,
            "target": target,
            "intent": intent,
            "confidence": confidence,
            "request_summary": summary,
            "sarcasm_uncertain": False,
        },
        deleted=False,
    )


async def _seed_comments(factory, rows):
    async with factory() as db:
        db.add_all(rows)
        await db.commit()
        return [r.id for r in rows]


# --- F034 -----------------------------------------------------------------


async def test_spike_detection_consent_gate_and_no_auto_send(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    ids = await _seed_reels(factory, uid, [1000, 1100, 900, 1050, 950, 1000, 20000])
    async with factory() as db:
        detection = await svc.detect_viral_spikes(db, uid)
        assert len(detection["spikes"]) == 1
        spike = detection["spikes"][0]
        assert spike["reel_id"] == ids[-1] and spike["multiple_of_baseline"] > 10
        # No consent -> job creates nothing.
        result = await svc.run_spike_proposal_job(db, uid)
        assert result["status"] == "consent_off" and result["proposals_created"] == []
        await svc.set_spike_consent(db, uid, enabled=True)
        result = await svc.run_spike_proposal_job(db, uid)
        assert len(result["proposals_created"]) == 1
        proposal = result["proposals_created"][0]
        assert proposal["status"] == "proposed"
        assert proposal["payload"]["auto_send"] is False
        assert proposal["payload"]["requires_creator_approval"] is True
        # Idempotent re-run, then decision lifecycle.
        assert (await svc.run_spike_proposal_job(db, uid))["proposals_created"] == []
        decided = await svc.decide_spike_proposal(db, uid, ids[-1], approve=True)
        assert decided["status"] == "approved"
        with pytest.raises(AppError):
            await svc.decide_spike_proposal(db, uid, ids[-1], approve=False)


async def test_spike_needs_baseline(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    await _seed_reels(factory, uid, [100, 100000])
    async with factory() as db:
        detection = await svc.detect_viral_spikes(db, uid)
        assert detection["spikes"] == [] and detection["posts_evaluated"] == 0


# --- F010 / F030 ------------------------------------------------------------


async def test_calibrated_scoring_withheld_then_calibrated(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    await _seed_reels(factory, uid, [1000] * 6)
    async with factory() as db:
        result = await svc.reignite_calibrated_scoring(db, uid)
        assert result["calibrated_score"] is None
        assert result["state"] == "insufficient_outcomes"
        for i in range(4):
            pub = Publication(
                user_id=uid,
                platform_post_id=f"p{i}",
                origin="reignite",
                published_at=now(),
                baseline={},
                data={"artifact_type": "reignite", "winner_reel_id": "w1"},
            )
            db.add(pub)
            await db.flush()
            db.add(
                Outcome(
                    user_id=uid,
                    publication_id=pub.id,
                    checkpoint="d7",
                    observed_at=now(),
                    data={"view_count": 3000},
                )
            )
        await db.commit()
        result = await svc.reignite_calibrated_scoring(db, uid)
        assert result["state"] == "calibrated_from_outcomes"
        assert 50 < result["calibrated_score"] < 100
        assert result["score_ci"][0] <= result["calibrated_score"] <= result["score_ci"][1]
        assert result["per_winner_median_ratio"]["w1"] == pytest.approx(3.0)


async def test_variation_export(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    async with factory() as db:
        run = AuditRun(user_id=uid, kind="reignite")
        db.add(run)
        await db.flush()
        idea = ContentIdea(user_id=uid, run_id=run.id, position=0, data={"title": "Hook v2"})
        db.add(idea)
        await db.flush()
        db.add(
            IdeaState(
                user_id=uid,
                idea_id=idea.id,
                metadata_json={
                    "artifact_type": "reignite",
                    "winner_reel_id": "w1",
                    "core_concept": "core",
                    "target": "trial_manual",
                    "variation_extras": {
                        "title": "T",
                        "angle": "A",
                        "change_axis": "hook",
                        "difference": "new opening",
                        "thumbnail_text": "WOW",
                        "editing_style": "fast cuts",
                        "sound_type": "trending",
                    },
                },
            )
        )
        await db.commit()
        package = await svc.export_variation_package(db, uid, idea.id)
        assert package["packaging_extras"]["thumbnail_text"] == "WOW"
        assert "manual export only" in package["markdown"]
        assert len(package["checksum_sha256"]) == 64
        with pytest.raises(AppError):
            await svc.export_variation_package(db, uid, "missing")


# --- F069 -------------------------------------------------------------------


async def test_collection_plan_apify_gate_and_ingested_new_posts(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    await _seed_reels(factory, uid, [100] * 3, days_ago=2)
    async with factory() as db:
        account = await db.scalar(select(InstagramAccount))
        db.add(
            IngestedPost(
                user_id=uid,
                account_id=account.id,
                provider_user_id="ig",
                media_id="m-new",
                format="reel",
                published_at=now() - timedelta(days=1),
                data={"shortcode": "NEW1"},
            )
        )
        await db.commit()
        off = await svc.dispatch_comment_collection(db, uid, settings=APIFY_OFF)
        assert off["status"] == "unavailable" and off["jobs"] == []
        assert off["collection_mode"] == "metadata_only"
        assert off["scraping_performed"] is False
        on = await svc.plan_comment_collection(db, uid, settings=APIFY_ON)
        reasons = {e["post_id"]: e["reason"] for e in on["entries"]}
        assert reasons["NEW1"] == "new_post_ingested"
        assert on["dispatchable"] == len(on["entries"]) == 4
        assert all(e["job"]["function"] == "comments_collect" for e in on["entries"])


# --- F072 / F073 --------------------------------------------------------------


async def _seed_negative_post(factory, uid, post="P1", negative=40, positive=10):
    rows = [
        _comment(uid, post, i, sentiment="negative", target="creator", intent="criticism")
        for i in range(negative)
    ]
    rows += [_comment(uid, post, 1000 + i) for i in range(positive)]
    return await _seed_comments(factory, rows)


async def test_audience_estimate_wilson_and_population_assumptions(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    await _seed_negative_post(factory, uid)
    async with factory() as db:
        est = await svc.audience_estimate(db, uid, "P1")
        ci = est["proportions"]["negative_creator_post"]
        assert ci["estimate"] == pytest.approx(0.8) and ci["sample_size"] == 50
        assert ci["ci_low"] < 0.8 < ci["ci_high"] and "wilson" in ci["method"]
        assert est["population_estimate"] is None  # no population size given
        assert est["sampling_confidence"]["sample_size"] == 50
        assert est["attention_insights"]["distinct_commenters_pseudonymised"] == 50
        est2 = await svc.audience_estimate(db, uid, "P1", population_size=1000)
        pop = est2["population_estimate"]
        assert pop["estimated_negative_creator_post_comments"] == pytest.approx(800)
        assert pop["assumptions"] and pop["ci_count_low"] < 800 < pop["ci_count_high"]


async def test_safeguard_workflow_recheck_admin_override(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    await _seed_negative_post(factory, uid)
    async with factory() as db:
        result = await svc.evaluate_negative_safeguard(db, uid, "P1")
        assert result["status"] == "safeguard_triggered" and result["triggered"]
        with pytest.raises(AppError) as exc:
            await svc.premium_recheck(db, uid, "P1", is_premium=False)
        assert exc.value.code == "PREMIUM_REQUIRED"
        recheck = await svc.premium_recheck(db, uid, "P1", is_premium=True)
        assert recheck["premium_recheck"]["second_model_used"] is False
        assert recheck["status"] == "safeguard_triggered"
        overridden = await svc.creator_override_safeguard(
            db, uid, "P1", reason="campaign context explains the spike"
        )
        assert overridden["status"] == "creator_overridden"
        reviewed = await svc.admin_review_safeguard(
            db, uid, "P1", admin_actor="admin1", decision="dismiss"
        )
        assert reviewed["status"] == "admin_dismissed"
        assert len(reviewed["history"]) >= 4


async def test_safeguard_insufficient_sample(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    await _seed_negative_post(factory, uid, post="P2", negative=5, positive=0)
    async with factory() as db:
        result = await svc.evaluate_negative_safeguard(db, uid, "P2")
        assert result["status"] == "insufficient_sample" and not result["triggered"]


# --- F071 -------------------------------------------------------------------


async def test_gold_set_calibration(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    rows = [_comment(uid, "P1", i, sentiment="positive") for i in range(8)]
    rows += [_comment(uid, "P1", 100 + i, sentiment="positive") for i in range(2)]
    ids = await _seed_comments(factory, rows)
    async with factory() as db:
        items = [{"comment_id": cid, "sentiment": "positive"} for cid in ids[:8]]
        items += [{"comment_id": cid, "sentiment": "negative"} for cid in ids[8:]]
        await svc.add_gold_labels(db, uid, items)
        result = await svc.evaluate_classifier_calibration(db, uid)
        field = result["fields"]["sentiment"]
        assert field["accuracy"] == pytest.approx(0.8)
        assert field["confusion"]["negative"]["positive"] == 2
        assert field["per_class"]["positive"]["recall"] == pytest.approx(1.0)
        assert result["calibration"]["expected_calibration_error"] >= 0
        with pytest.raises(AppError):
            await svc.add_gold_labels(db, uid, [{"comment_id": "nope", "sentiment": "positive"}])


# --- F074 / F075 --------------------------------------------------------------


async def _seed_request(factory, uid, topic, supporters, status="open", age_days=0):
    rows = [
        _comment(
            uid,
            "P1",
            hash((topic, i)) % 100000,
            intent="request",
            summary=topic,
            account=f"{topic}-{i}",
        )
        for i in range(supporters)
    ]
    ids = await _seed_comments(factory, rows)
    async with factory() as db:
        req = AudienceRequest(
            user_id=uid,
            topic=topic,
            status=status,
            support_ids=ids,
            data={"distinct_accounts": supporters},
        )
        db.add(req)
        await db.flush()
        if age_days:
            req.created_at = now() - timedelta(days=age_days)
        await db.commit()
        return req.id, ids


async def test_top_themes_eligibility(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    await _seed_request(factory, uid, "more tutorials", 9)
    await _seed_request(factory, uid, "live sessions", 6)
    await _seed_request(factory, uid, "tiny ask", 3)
    async with factory() as db:
        result = await svc.top_request_themes(db, uid)
        assert [t["topic"] for t in result["top_themes"]] == ["more tutorials", "live sessions"]
        assert result["excluded"][0]["reason"] == "insufficient_distinct_supporters"


async def test_request_lifecycle_and_expiry(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    req_id, comment_ids = await _seed_request(factory, uid, "tutorials", 6)
    old_id, _ = await _seed_request(factory, uid, "old ask", 6, age_days=120)
    async with factory() as db:
        with pytest.raises(AppError):
            await svc.transition_request(
                db, uid, req_id, action="verify_answer", verification_method="creator_confirmation"
            )
        answered = await svc.transition_request(
            db, uid, req_id, action="answer_manual", concept="tutorial series"
        )
        assert answered["status"] == "answered"
        verified = await svc.transition_request(
            db,
            uid,
            req_id,
            action="verify_answer",
            verification_method="comment_evidence",
            evidence_comment_ids=comment_ids[:2],
        )
        assert verified["status"] == "verified"
        assert (await svc.transition_request(db, uid, req_id, action="undo"))["status"] == "open"
        await svc.transition_request(db, uid, req_id, action="answer_manual", concept="again")
        reopened = await svc.transition_request(db, uid, req_id, action="reopen")
        assert reopened["status"] == "reopened"
        assert len(reopened["history"]) == 5
        swept = await svc.sweep_expired_requests(db, uid, expiry_days=90)
        assert swept["expired"] == [old_id]


# --- F076 -------------------------------------------------------------------


async def test_brand_view_never_exposes_identity_and_suppresses_small(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    await _seed_negative_post(factory, uid, negative=10, positive=10)
    await _seed_comments(factory, [_comment(uid, "SMALL", 1)])
    async with factory() as db:
        view = await svc.brand_audience_view(db, uid, "P1")
        assert view["identity_exposed"] is False and not view["suppressed"]
        svc.assert_brand_safe(view)  # must not raise
        import json

        blob = json.dumps(view)
        assert "acct" not in blob and "pseudonym" not in blob
        small = await svc.brand_audience_view(db, uid, "SMALL")
        assert small["suppressed"] and small["proportions"] is None
        with pytest.raises(AppError):
            svc.assert_brand_safe({"nested": [{"account_pseudonym": "x"}]})
        # Pseudonyms are hashes, never the raw account id.
        pseudo = svc.pseudonymise_commenter(uid, "real.user")
        assert "real.user" not in pseudo and len(pseudo) == 64


async def test_delete_comment_audit_and_demotion(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    req_id, ids = await _seed_request(factory, uid, "tutorials", 5)
    async with factory() as db:
        result = await svc.delete_comment_with_audit(db, uid, ids[0])
        assert result["deleted"] and result["demoted_request_ids"] == [req_id]
        audit = await svc.retention_audit(db, uid)
        assert audit["deleted_with_text_remaining"] == 0
        assert audit["raw_account_ids_stored"] is False


# --- F077 -------------------------------------------------------------------


async def test_external_evidence_origin_separation_and_ledger(harness):
    client, factory, _ = harness
    await register(client)
    uid = await _user_id(factory)
    async with factory() as db:
        evidence = SourceEvidence(user_id=uid, lane="leader", external_id="ext1", data={})
        db.add(evidence)
        await db.commit()
        off = await svc.plan_external_comment_evidence(
            db,
            uid,
            origin="leader",
            external_post_id="L1",
            source_evidence_id=evidence.id,
            comment_limit=100,
            estimated_unit_cost_usd=0.01,
            settings=APIFY_OFF,
        )
        assert off["status"] == "unavailable_metadata_only" and off["job"] is None
        assert off["record_origin"] == "leader_corpus" and off["origin"] == "leader"
        assert off["estimated_cost_usd"] == pytest.approx(1.0)
        on = await svc.plan_external_comment_evidence(
            db, uid, origin="trend", external_post_id="T1", settings=APIFY_ON
        )
        assert on["status"] == "queued_for_worker" and on["job"] is not None
        await svc.record_external_evidence_result(
            db,
            uid,
            origin="trend",
            external_post_id="T1",
            comments_collected=80,
            actual_cost_usd=0.5,
        )
        ledger = await svc.cost_ledger(db, uid)
        assert ledger["by_origin"]["trend"]["actual_usd"] == pytest.approx(0.5)
        assert ledger["by_origin"]["trend"]["comments_collected"] == 80
        assert ledger["by_origin"]["leader_corpus"]["estimated_usd"] == pytest.approx(1.0)
        with pytest.raises(AppError):
            await svc.plan_external_comment_evidence(
                db, uid, origin="own", external_post_id="X", settings=APIFY_ON
            )


def test_wilson_interval_edges():
    assert svc.wilson_interval(0, 0) is None
    ci = svc.wilson_interval(0, 10)
    assert ci["estimate"] == 0 and ci["ci_low"] == 0 and ci["ci_high"] > 0
    narrow = svc.wilson_interval(50, 100, population=110)
    wide = svc.wilson_interval(50, 100)
    assert (narrow["ci_high"] - narrow["ci_low"]) < (wide["ci_high"] - wide["ci_low"])
