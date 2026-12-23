"""Slice F: F036/F046/F144 + F028/F043/F044/F083/F084/F085/F086."""

import json
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import Entitlement, IngestedPost, SourceEvidence
from app.models.entities import Influencer, InstagramAccount, Reel, User, now
from app.models.platform import LeaderProfile, TaxonomyNode
from app.services import completion_leaders as svc


async def make_user(factory, username="creator1"):
    async with factory() as db:
        user = User(username=username)
        db.add(user)
        await db.commit()
        return user.id


async def seed_leader(
    factory, username="secretleader", tier="macro", areas=("fitness",), status="approved", **kw
):
    async with factory() as db:
        row = LeaderProfile(
            username=username,
            display_name="Secret Leader Name",
            tier=tier,
            status=status,
            content_areas=list(areas),
            source_url=f"https://instagram.com/{username}",
            screening_notes=kw.pop("screening_notes", "screened"),
            **kw,
        )
        db.add(row)
        await db.commit()
        return row.id


def evidence(user_id, lane, external, text, owner=None, days_ago=1, **data):
    payload = {
        "caption": text,
        "published_at": (now() - timedelta(days=days_ago)).isoformat(),
        **data,
    }
    if owner:
        payload["owner_username"] = owner
    return SourceEvidence(
        user_id=user_id,
        lane=lane,
        external_id=external,
        format="reel",
        data=payload,
        observed_at=now() - timedelta(days=days_ago),
    )


# --- F086 redaction + F028 segmentation ---------------------------------------


async def test_redaction_and_audit_hide_corpus_identity(harness):
    _, factory, _ = harness
    user_id = await make_user(factory)
    await seed_leader(factory)
    async with factory() as db:
        db.add(
            Influencer(
                user_id=user_id, username="secretleader", profile={"name": "Secret Leader Name"}
            )
        )
        db.add(Reel(user_id=user_id, shortcode="ABC123xyz", owner_type="influencer", data={}))
        await db.commit()
        payload = {
            "text": "Copy @secretleader (Secret Leader Name) "
            "https://instagram.com/secretleader and reel ABC123xyz",
            "username": "secretleader",
            "source_url": "https://instagram.com/secretleader",
            "nested": [{"owner_username": "secretleader"}],
        }
        audit = await svc.audit_creator_payload(db, user_id, payload)
        assert audit["clean"] is False and audit["violations"]
        assert "secretleader" not in json.dumps(audit)  # audit itself leaks nothing
        redacted = await svc.redact_creator_payload(db, user_id, payload)
        blob = json.dumps(redacted).casefold()
        assert "secretleader" not in blob and "secret leader name" not in blob
        assert "abc123xyz" not in blob
        assert (await svc.audit_creator_payload(db, user_id, redacted))["clean"] is True


async def test_tier_segmentation_niche_fingerprint_no_identity(harness):
    _, factory, _ = harness
    await make_user(factory)
    async with factory() as db:
        node = TaxonomyNode(kind="industry", slug="fitness", name="Fitness")
        db.add(node)
        await db.flush()
        node_id = node.id
        await db.commit()
    await seed_leader(
        factory,
        "macrofit",
        "macro",
        ("fitness",),
        taxonomy_ids=[node_id],
        data={"followers_count": 750_000},
    )
    await seed_leader(factory, "microcook", "micro", ("cooking",))
    async with factory() as db:
        result = await svc.leader_tier_segmentation(
            db, niche_weights={"fitness": 80.0, "cooking": 20.0}, preferred_tier="mid"
        )
        blob = json.dumps(result)
        assert "macrofit" not in blob and "microcook" not in blob
        segments = {s["tier"]: s for s in result["segments"]}
        assert segments["macro"]["matched_count"] == 1
        entry = segments["macro"]["leaders"][0]
        assert entry["niche_fingerprint_matched_share_percent"] == 80.0
        assert entry["tier_distance_from_preferred"] == 1
        assert entry["taxonomy"][0]["name"] == "Fitness"
        assert entry["recorded_tier_check"]["tier"] == "macro"
        admin = await svc.leader_tier_segmentation(db, include_identity=True)
        assert "macrofit" in json.dumps(admin)
    assert svc.classify_tier(None)["tier"] is None
    assert svc.classify_tier(2_000_000)["tier"] == "mega"


# --- F043 rotation / F083 import+assign+principles -----------------------------


async def test_monthly_rotation_due_and_flow(harness):
    _, factory, _ = harness
    await seed_leader(factory, "expiredone", expires_at=now() - timedelta(days=1))
    await seed_leader(
        factory, "candidateone", status="candidate", screening_notes="notes", areas=("fitness",)
    )
    async with factory() as db:
        assert (await svc.rotation_due(db))["due"] is True
        result = await svc.run_monthly_rotation(db, actor="admin")
        assert result["ran"] and result["expired"] == 1
        assert result["advanced_to_screening"] == 1
        assert result["auto_approval"] is False
        again = await svc.run_monthly_rotation(db, actor="admin")
        assert again["ran"] is False and again["due"] is False
        rows = {r.username: r.status for r in (await db.scalars(select(LeaderProfile))).all()}
        assert rows == {"expiredone": "expired", "candidateone": "screening"}


async def test_corpus_import_coverage_and_assign_from_corpus(harness):
    _, factory, _ = harness
    user_id = await make_user(factory)
    async with factory() as db:
        result = await svc.import_corpus_seed(
            db,
            [
                {
                    "username": "FitLeader",
                    "tier": "mid",
                    "content_areas": ["fitness"],
                    "screening_notes": "checked",
                },
                {"username": "bad handle!"},
            ],
            target_per_niche=50,
        )
        assert result["created"] == 1 and result["skipped_invalid"] == 1
        assert result["auto_approved"] == 0
        niche = result["coverage"]["niches"][0]
        assert niche["approved"] == 0 and niche["approved_shortfall"] == 50
        # approve manually (admin decision), then assign reads corpus, not config
        row = await db.scalar(select(LeaderProfile))
        row.status = "approved"
        await db.commit()
        assigned = await svc.assign_from_corpus(
            db,
            user_id,
            profile={
                "content_areas": ["fitness"],
                "niche_weights": {"fitness": 100.0},
                "leader_tier": "mid",
            },
        )
        assert assigned["selected"] == 1 and assigned["source"] == "leader_profile_corpus"
        assert "fitleader" not in json.dumps(assigned).casefold()
        influencer = await db.scalar(select(Influencer))
        assert influencer.profile["curation"]["source"] == "leader_profile_corpus"


async def test_deep_principles_from_stored_evidence_only(harness):
    _, factory, _ = harness
    user_id = await make_user(factory)
    leader_id = await seed_leader(factory, "principleleader")
    async with factory() as db:
        for i in range(4):
            db.add(
                evidence(
                    user_id,
                    "leader",
                    f"p{i}",
                    "How to train? Comment below #fitness save this",
                    owner="principleleader",
                )
            )
        await db.commit()
        result = await svc.extract_leader_principles(db, leader_id)
        assert result["evidence_sample_count"] == 4
        kinds = {p["kind"] for p in result["principles"]}
        assert {"question_hook", "how_to_hook", "comment_cta"} <= kinds
        assert all(p["evidence_ids"] for p in result["principles"])
        assert result["method"] == "deterministic_pattern_extraction_v1"
        assert "principleleader" not in json.dumps(result)
        empty_id = await seed_leader(factory, "noevidence")
        empty = await svc.extract_leader_principles(db, empty_id)
        assert empty["principles"] == [] and empty["evidence_sample_count"] == 0


# --- F084 fingerprint/gap, F085 trends, F044 refresh ---------------------------


async def test_fingerprint_and_qualified_gap(harness):
    _, factory, _ = harness
    user_id = await make_user(factory)
    async with factory() as db:
        influencer = Influencer(user_id=user_id, username="gapleader", profile={})
        db.add(influencer)
        await db.flush()
        influencer_id = influencer.id
        for i in range(5):
            db.add(evidence(user_id, "own", f"own{i}", "my day in the gym today"))
            db.add(
                evidence(
                    user_id,
                    "leader",
                    f"lead{i}",
                    "How to squat? Comment your form #fitness",
                    owner="gapleader",
                )
            )
        await db.commit()
        fp = await svc.influencer_fingerprint(db, user_id, influencer_id)
        assert fp["fingerprint"]["sample_count"] == 5
        assert "gapleader" not in json.dumps(fp)
        gap = await svc.qualified_gap_comparison(db, user_id, influencer_id)
        assert gap["qualified"] is True and gap["gaps"]
        assert "gapleader" not in json.dumps(gap)
        strict = await svc.qualified_gap_comparison(db, user_id, influencer_id, min_sample=10)
        assert strict["qualified"] is False and strict["gaps"] == []


async def test_trend_scores_eligible_and_insufficient_support(harness):
    _, factory, _ = harness
    user_id = await make_user(factory)
    async with factory() as db:
        for i in range(3):
            db.add(
                evidence(
                    user_id,
                    "trend",
                    f"t{i}",
                    "fitness challenge tips",
                    owner=f"owner{i}",
                    days_ago=0,
                    topic="fitness",
                    authorized=True,
                    metrics={"views": 5000},
                    previous_metrics={"views": 1000},
                    previous_observed_at=(now() - timedelta(hours=10)).isoformat(),
                )
            )
        db.add(
            evidence(
                user_id,
                "trend",
                "solo1",
                "obscure thing",
                owner="onlyone",
                days_ago=0,
                topic="obscure",
                authorized=True,
                metrics={"views": 10},
            )
        )
        await db.commit()
        result = await svc.trend_scores(db, user_id, niche_terms=["fitness"])
        topics = {t["topic"]: t for t in result["topics"]}
        fit = topics["fitness"]
        assert fit["eligible"] is True and fit["support_accounts"] == 3
        assert fit["velocity_views_per_hour"] == pytest.approx(400.0)
        assert fit["composite_index"] is not None and fit["relevance_share"] == 1.0
        solo = topics["obscure"]
        assert solo["eligible"] is False and solo["composite_index"] is None
        assert "insufficient_independent_support" in solo["reasons"]


async def test_fingerprint_refresh_cadence_and_new_post_trigger(harness):
    _, factory, _ = harness
    user_id = await make_user(factory)
    async with factory() as db:
        account = InstagramAccount(
            user_id=user_id,
            ig_user_id="ig1",
            username="creator1",
            account_type="BUSINESS",
            encrypted_token="x",
            expires_at=now() + timedelta(days=30),
            profile={},
        )
        db.add(account)
        await db.flush()
        assert (await svc.fingerprint_refresh_due(db, user_id))["due"] is True
        await svc.record_fingerprint_refresh(db, user_id, fingerprint_hash="abc")
        due = await svc.fingerprint_refresh_due(db, user_id, new_post_threshold=2)
        assert due["due"] is False
        for i in range(2):
            db.add(
                IngestedPost(
                    user_id=user_id,
                    account_id=account.id,
                    provider_user_id="ig1",
                    media_id=f"m{i}",
                    format="reel",
                    published_at=now(),
                    data={"caption": "learn this guide step by step"},
                )
            )
        await db.commit()
        due = await svc.fingerprint_refresh_due(db, user_id, new_post_threshold=2)
        assert due["due"] is True and due["reason"] == "new_post_threshold_reached"
        no_fn = await svc.refresh_fingerprint_if_due(db, user_id, new_post_threshold=2)
        assert no_fn["refreshed"] is False and "action_required" in no_fn

        async def fake_refresh(db_, user_id_):
            return {"fingerprint": "newhash"}

        done = await svc.refresh_fingerprint_if_due(
            db, user_id, refresh_fn=fake_refresh, new_post_threshold=2
        )
        assert done["refreshed"] is True
        assert done["recorded"]["tone_profile"]["tone_markers"]


# --- F036 marketplace -----------------------------------------------------------


async def test_human_review_marketplace_workflow(harness):
    _, factory, _ = harness
    user_id = await make_user(factory)
    async with factory() as db:
        reviewer = await svc.register_reviewer(
            db,
            display_name="Coach Dana",
            expertise=["fitness"],
            languages=["en"],
            rate_minor=2500,
            capacity=1,
        )
        request = await svc.create_review_request(
            db, user_id, topic="Review my reel hook", niche="fitness", language="en"
        )
        assert request["payment_state"] == "unpaid_external"
        assert request["payment_processed_in_app"] is False
        assigned = await svc.assign_review(db, request["request_id"])  # auto-match
        assert assigned["reviewer_id"] == reviewer["reviewer_id"]
        # capacity: second request cannot auto-match the full reviewer
        second = await svc.create_review_request(
            db, user_id, topic="Another", niche="fitness", language="en"
        )
        with pytest.raises(AppError) as exc:
            await svc.assign_review(db, second["request_id"])
        assert exc.value.code == "NO_REVIEWER_MATCH"
        completed = await svc.complete_review(
            db, request["request_id"], feedback="Strong hook, tighten CTA"
        )
        assert completed["status"] == "completed"
        await svc.rate_review(db, user_id, request["request_id"], rating=5)
        paid = await svc.set_review_payment_state(
            db,
            request["request_id"],
            payment_state="paid_external",
            payment_ref_external="bank-ref-1",
        )
        assert paid["payment_processed_in_app"] is False
        listing = await svc.list_reviewers(db, niche="fitness")
        entry = listing["reviewers"][0]
        assert entry["rating_average"] == 5.0 and entry["rating_count"] == 1
        assert entry["completed_reviews"] == 1


# --- F046 tracked lane ------------------------------------------------------------


async def test_premium_tracked_lane_entitlement_swap_and_refresh(harness):
    _, factory, _ = harness
    user_id = await make_user(factory)
    async with factory() as db:
        with pytest.raises(AppError) as exc:
            await svc.add_tracked_account(db, user_id, username="someone")
        assert exc.value.code == "FEATURE_NOT_INCLUDED"
        db.add(
            Entitlement(
                user_id=user_id,
                plan_key="premium",
                data={
                    "features": ["tracked_accounts"],
                    "quotas": {
                        "tracked_accounts_max": 2,
                        "tracked_accounts_swaps_per_month": 1,
                        "tracked_refresh_cadence_hours": 12,
                    },
                },
            )
        )
        await db.commit()
        first = await svc.add_tracked_account(db, user_id, username="@Alpha")
        assert first["lane"] == "premium_tracked"
        assert first["username_origin"] == "user_supplied"
        await svc.add_tracked_account(db, user_id, username="beta")
        with pytest.raises(AppError) as exc:
            await svc.add_tracked_account(db, user_id, username="gamma")
        assert exc.value.code == "TRACKED_LIMIT_REACHED"
        swapped = await svc.swap_tracked_account(
            db, user_id, first["tracked_id"], new_username="gamma"
        )
        assert swapped["username"] == "gamma" and swapped["swaps_used_this_month"] == 1
        with pytest.raises(AppError) as exc:
            await svc.swap_tracked_account(db, user_id, swapped["tracked_id"], new_username="delta")
        assert exc.value.code == "TRACKED_SWAP_LIMIT_REACHED"
        due = await svc.due_tracked_refreshes(db, user_id)
        assert due["due_count"] == 2
        refreshed = await svc.record_tracked_refresh(
            db,
            user_id,
            swapped["tracked_id"],
            evidence_origin="stored_evidence",
            evidence_summary={"posts": 3},
        )
        assert refreshed["next_refresh_at"] > refreshed["last_refreshed_at"]
        assert (await svc.due_tracked_refreshes(db, user_id))["due_count"] == 1


# --- F144 profile analysis ---------------------------------------------------------


async def test_profile_analysis_consent_gating_and_rate_limit(harness, monkeypatch):
    _, factory, _ = harness
    user_id = await make_user(factory)
    async with factory() as db:
        with pytest.raises(AppError) as exc:
            await svc.request_profile_analysis(db, user_id, username="target", consent=False)
        assert exc.value.code == "CONSENT_REQUIRED"
        blocked = await svc.request_profile_analysis(
            db,
            user_id,
            username="target",
            consent=True,
            consent_text_version="v1",
            source_path="apify",
        )
        # Apify unconfigured in tests: honest blocked, no fabricated metrics
        assert blocked["status"] == "blocked"
        assert blocked["analysis"]["metrics"] is None
        assert blocked["consent"]["granted"] is True
        db.add(evidence(user_id, "leader", "pa1", "How to cook? Save this #food", owner="target"))
        await db.commit()
        done = await svc.request_profile_analysis(
            db, user_id, username="target", consent=True, consent_text_version="v1"
        )
        assert done["status"] == "completed"
        assert done["evidence_origin"] == "stored_evidence"
        assert done["analysis"]["fingerprint"]["sample_count"] == 1
        withdrawn = await svc.withdraw_profile_analysis_consent(db, user_id, done["analysis_id"])
        assert withdrawn["analysis_purged"] is True
        await svc.request_profile_analysis(db, user_id, username="other1", consent=True)
        await svc.request_profile_analysis(db, user_id, username="other2", consent=True)
        with pytest.raises(AppError) as exc:
            await svc.request_profile_analysis(db, user_id, username="other3", consent=True)
        assert exc.value.code == "RATE_LIMITED"


# --- API surface ---------------------------------------------------------------------


async def test_api_routers(harness):
    _, factory, _ = harness
    user_id = await make_user(factory)
    await seed_leader(factory, "apileader")
    from fastapi.responses import JSONResponse

    from app.api.admin import admin_access
    from app.api.completion_leaders import admin_router, router
    from app.api.deps import get_current_user
    from app.db.session import get_db
    from app.models.entities import User as UserModel

    app = FastAPI()

    @app.exception_handler(AppError)
    async def _err(request, exc):
        return JSONResponse({"error": {"code": exc.code}}, status_code=exc.status)

    app.include_router(router, prefix="/api/v1")
    app.include_router(admin_router, prefix="/api/v1")

    async def db_override():
        async with factory() as session:
            yield session

    async def user_override():
        async with factory() as session:
            return await session.get(UserModel, user_id)

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = user_override
    app.dependency_overrides[admin_access] = lambda: "admin"
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.get("/api/v1/leaders-completion/tiers")
        assert r.status_code == 200 and "apileader" not in r.text
        r = await client.post(
            "/api/v1/leaders-completion/review-requests",
            json={"topic": "Check hook", "niche": "fitness"},
        )
        assert r.status_code == 201
        r = await client.post(
            "/api/v1/admin/leaders-completion/reviewers",
            json={"display_name": "Rev", "expertise": ["fitness"], "languages": ["en"]},
        )
        assert r.status_code == 201
        r = await client.post(
            "/api/v1/leaders-completion/profile-analysis",
            json={"username": "someone", "consent": False},
        )
        assert r.status_code == 422 and r.json()["error"]["code"] == "CONSENT_REQUIRED"
        r = await client.get("/api/v1/leaders-completion/tracked")
        assert r.status_code == 200 and r.json()["entitlement"]["entitled"] is False
