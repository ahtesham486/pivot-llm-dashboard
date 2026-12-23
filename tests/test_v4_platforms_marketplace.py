"""Slice D v4: F048 platform insights/Snapchat/matrix + F036 marketplace
self-service auth, assignments and Stripe Connect (all provider HTTP mocked;
nothing live, nothing fabricated)."""

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.completion  # noqa: F401
import app.models.engine  # noqa: F401
import app.models.platform  # noqa: F401
from app.api.completion_platforms import router as platforms_router
from app.api.deps import get_current_user
from app.api.v4_marketplace import router as marketplace_router
from app.core.errors import AppError
from app.core.security import token as make_token
from app.db.session import get_db
from app.models.entities import Base, User
from app.services import completion_leaders as leaders
from app.services import completion_platforms as svc
from app.services import v4_marketplace as market
from app.services.billing import sign_test_payload
from app.services.social_platforms import platform_registry


def transport(handler):
    return httpx.MockTransport(handler)


def jr(payload, status=200):
    return httpx.Response(status, json=payload)


def _clear_proxy(monkeypatch):
    for name in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)


# --- F048: scope-gated insights ----------------------------------------------


def _threads_handler(calls):
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/insights"):
            return jr(
                {
                    "data": [
                        {"name": "views", "values": [{"value": 900}]},
                        {"name": "likes", "values": [{"value": 40}]},
                        {"name": "replies", "values": [{"value": 5}]},
                        {"name": "reposts", "values": [{"value": 3}]},
                        {"name": "quotes", "values": [{"value": 1}]},
                        {"name": "shares", "values": [{"value": 7}]},
                    ]
                }
            )
        if request.url.path.endswith("/threads_insights"):
            return jr(
                {
                    "data": [
                        {"name": "followers_count", "values": [{"value": 1234}]},
                        {"name": "views", "values": [{"value": 5000}]},
                    ]
                }
            )
        if request.url.path.endswith("/threads"):
            return jr(
                {
                    "data": [
                        {
                            "id": "th1",
                            "media_type": "VIDEO",
                            "text": "clip",
                            "permalink": "https://threads.net/t/1",
                            "timestamp": "2026-12-01T09:00:00Z",
                        }
                    ],
                    "paging": {},
                }
            )
        return jr({"id": "u1", "username": "creator", "name": "Creator"})

    return handler


async def test_threads_insights_null_with_reason_without_scope():
    calls = []
    result = await svc.fetch_platform(
        "threads",
        env={"THREADS_ACCESS_TOKEN": "tok"},
        transport=transport(_threads_handler(calls)),
    )
    assert result["status"] == "ok"
    item = result["content"][0]
    assert item["metrics"]["views"] is None
    assert "insights_scope_not_declared_granted" in item["metrics_unavailable_reason"]
    assert "threads_manage_insights" in item["metrics_unavailable_reason"]
    assert not any(c.endswith("/insights") for c in calls)  # not even called
    assert result["detail"]["insights"]["allowed"] is False


@respx.mock
async def test_threads_insights_filled_when_scope_declared(monkeypatch):
    _clear_proxy(monkeypatch)

    def handler(request):
        return _threads_handler([])(request)

    respx.route(host="graph.threads.net").mock(side_effect=handler)
    result = await svc.fetch_platform(
        "threads",
        env={
            "THREADS_ACCESS_TOKEN": "tok",
            "THREADS_GRANTED_SCOPES": "threads_basic,threads_manage_insights",
        },
    )
    item = result["content"][0]
    assert item["metrics"] == {
        "views": 900,
        "likes": 40,
        "comments": 5,
        "shares": 7,
        "saves": None,
    }
    assert item["metrics_unavailable_reason"] is None
    assert item["metrics_detail"]["reposts"] == 3
    assert result["account"]["followers"] == 1234
    assert result["account"]["insights"]["views"] == 5000


async def test_threads_insights_provider_denied_degrades_to_null_reason():
    def handler(request):
        if request.url.path.endswith("/insights"):
            return jr({"error": {"message": "permission"}}, 403)
        return _threads_handler([])(request)

    result = await svc.fetch_platform(
        "threads",
        env={"THREADS_ACCESS_TOKEN": "tok", "THREADS_INSIGHTS_ENABLED": "true"},
        transport=transport(handler),
    )
    assert result["status"] == "ok"  # fetch survives insights denial
    assert result["content"][0]["metrics"]["views"] is None
    assert (
        "insights_provider_denied_http_403" in (result["content"][0]["metrics_unavailable_reason"])
    )


async def test_linkedin_social_actions_metrics_scope_gated():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/userinfo"):
            return jr({"sub": "person1", "name": "Creator"})
        if "/socialActions/" in request.url.path:
            return jr(
                {
                    "likesSummary": {"totalLikes": 21},
                    "commentsSummary": {"totalFirstLevelComments": 4},
                }
            )
        return jr(
            {
                "elements": [
                    {"id": "urn:li:share:1", "commentary": "hi", "createdAt": 1765000000000}
                ],
                "paging": {"total": 1},
            }
        )

    no_scope = await svc.fetch_platform(
        "linkedin",
        env={"LINKEDIN_API_ACCESS_TOKEN": "tok"},
        transport=transport(handler),
    )
    assert no_scope["content"][0]["metrics"]["likes"] is None
    assert "r_member_social" in no_scope["content"][0]["metrics_unavailable_reason"]
    assert not any("socialActions" in c for c in calls)

    with_scope = await svc.fetch_platform(
        "linkedin",
        env={
            "LINKEDIN_API_ACCESS_TOKEN": "tok",
            "LINKEDIN_GRANTED_SCOPES": "openid r_member_social",
        },
        transport=transport(handler),
    )
    item = with_scope["content"][0]
    assert item["metrics"]["likes"] == 21 and item["metrics"]["comments"] == 4
    assert item["metrics"]["views"] is None  # not exposed by endpoint
    assert "not_exposed" in item["metrics_unavailable_reason"]


async def test_pinterest_analytics_scope_gated():
    def handler(request):
        if request.url.path.endswith("/user_account"):
            return jr({"username": "creator", "follower_count": 55, "pin_count": 8})
        if request.url.path.endswith("/user_account/analytics"):
            return jr({"summary_metrics": {"IMPRESSION": 1000, "SAVE": 30}})
        if request.url.path.endswith("/analytics"):
            return jr(
                {
                    "daily_metrics": [
                        {
                            "date": "2026-12-01",
                            "metrics": {
                                "IMPRESSION": 10,
                                "SAVE": 2,
                                "REACTION": 3,
                                "COMMENT": 1,
                                "OUTBOUND_CLICK": 4,
                                "PIN_CLICK": 6,
                            },
                        },
                        {
                            "date": "2026-12-02",
                            "metrics": {
                                "IMPRESSION": 5,
                                "SAVE": 1,
                                "REACTION": 1,
                                "COMMENT": 0,
                                "OUTBOUND_CLICK": 1,
                                "PIN_CLICK": 2,
                            },
                        },
                    ]
                }
            )
        return jr(
            {
                "items": [
                    {
                        "id": "pin1",
                        "title": "Idea",
                        "created_at": "2026-12-01T00:00:00Z",
                        "media": {"media_type": "image"},
                    }
                ],
                "bookmark": None,
            }
        )

    no_scope = await svc.fetch_platform(
        "pinterest",
        env={"PINTEREST_API_ACCESS_TOKEN": "tok"},
        transport=transport(handler),
    )
    assert no_scope["content"][0]["metrics"]["views"] is None
    assert "insights_scope_not_declared" in (no_scope["content"][0]["metrics_unavailable_reason"])

    with_scope = await svc.fetch_platform(
        "pinterest",
        env={
            "PINTEREST_API_ACCESS_TOKEN": "tok",
            "PINTEREST_GRANTED_SCOPES": "pins:read,user_accounts:read",
        },
        transport=transport(handler),
    )
    item = with_scope["content"][0]
    assert item["metrics"] == {
        "views": 15,
        "likes": 4,
        "comments": 1,
        "shares": 5,
        "saves": 3,
    }
    assert item["metrics_detail"]["pin_click"] == 8
    assert with_scope["account"]["insights"]["impression"] == 1000


# --- F048: Snapchat + Apify route + matrix ------------------------------------


def _snap_handler(calls):
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/insights"):
            return jr(
                {
                    "insights": {"profile_views": 777, "story_views": 555},
                    "content_insights": [{"id": "s1", "view_count": 321, "like_count": 9}],
                }
            )
        if request.url.path.endswith("/stories"):
            return jr(
                {"stories": [{"id": "s1", "title": "Story", "created_at": "2026-12-01T00:00:00Z"}]}
            )
        return jr(
            {"public_profile": {"id": "prof1", "username": "creator", "subscriber_count": 321}}
        )

    return handler


async def test_snapchat_unverified_insights_gated_and_product_flag():
    calls = []
    result = await svc.fetch_platform(
        "snapchat",
        account_ref="prof1",
        env={"SNAPCHAT_API_ACCESS_TOKEN": "tok"},
        transport=transport(_snap_handler(calls)),
    )
    assert result["status"] == "ok"
    assert result["account"]["product_confirmation_required"] is True
    assert "snapchat_insights_unverified" in (result["account"]["insights_unavailable_reason"])
    assert result["content"][0]["metrics"]["views"] is None
    assert not any(c.endswith("/insights") for c in calls)
    assert result["detail"]["product_confirmation_required"] is True

    enabled = await svc.fetch_platform(
        "snapchat",
        account_ref="prof1",
        env={"SNAPCHAT_API_ACCESS_TOKEN": "tok", "SNAPCHAT_INSIGHTS_ENABLED": "true"},
        transport=transport(_snap_handler([])),
    )
    assert enabled["account"]["insights"]["profile_views"] == 777
    assert enabled["content"][0]["metrics"]["views"] == 321
    assert enabled["content"][0]["metrics_unavailable_reason"] is None


async def test_snapchat_apify_route_only_when_actor_configured():
    unconfigured = await svc.fetch_platform(
        "snapchat", account_ref="creator", source_path="apify", env={}
    )
    assert unconfigured["status"] == "unavailable"
    assert "APIFY_SNAPCHAT_ACTOR_ID" in unconfigured["detail"]["missing_env"]

    env = {"APIFY_ENABLED": "true", "APIFY_TOKEN": "tok", "APIFY_SNAPCHAT_ACTOR_ID": "actor/snap"}

    async def runner(actor, payload, kind, limit):
        assert actor == "actor/snap"
        return [{"id": "sp1", "caption": "hi", "view_count": 44, "like_count": 2}]

    result = await svc.fetch_platform(
        "snapchat",
        account_ref="creator",
        source_path="apify",
        env=env,
        apify_runner=runner,
    )
    assert result["status"] == "ok"
    assert result["content"][0]["metrics"]["views"] == 44
    assert result["content"][0]["source_path"] == "apify"


def test_completeness_matrix_truthful():
    matrix = svc.completeness_matrix({})
    rows = {r["platform"]: r for r in matrix["platforms"]}
    assert len(rows) == 9 and matrix["fabricated"] is False
    assert rows["instagram"]["live_tested"] is True
    for name in ("youtube", "tiktok", "x", "facebook"):
        assert rows[name]["metrics"]["mode"] == "in_payload"
        assert rows[name]["live_tested"] is False
    for name in ("threads", "linkedin", "pinterest"):
        assert rows[name]["metrics"]["mode"] == "scope_gated_endpoint"
        assert rows[name]["metrics"]["insights_allowed"] is False
        assert any("GRANTED_SCOPES" in m for m in rows[name]["missing_external_inputs"])
    snap = rows["snapchat"]
    assert snap["product_confirmation_required"] is True
    assert snap["verification"] == "unverified_no_general_creator_api"
    assert any("PRODUCT CONFIRMATION" in m for m in snap["missing_external_inputs"])

    configured = svc.completeness_matrix(
        {"THREADS_ACCESS_TOKEN": "t", "THREADS_INSIGHTS_ENABLED": "true"}
    )
    threads = {r["platform"]: r for r in configured["platforms"]}["threads"]
    assert threads["official_configured"] is True
    assert threads["metrics"]["insights_allowed"] is True

    registry = {r["platform"]: r for r in platform_registry()}
    assert registry["tiktok"]["implemented"] is False  # account-connect IG-only
    assert registry["snapchat"]["product_confirmation_required"] is True
    assert "adapter_code_complete" in registry["threads"]["ingestion"]


# --- F036 fixtures -------------------------------------------------------------


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        user = User(username="creator")
        session.add(user)
        await session.commit()
        yield session, factory, user.id
    await engine.dispose()


async def _register(db, email="dana@example.com", **overrides):
    kwargs = {
        "email": email,
        "password": "correct-horse-1",
        "display_name": "Coach Dana",
        "expertise": ["fitness"],
        "languages": ["en"],
        "rate_minor": 2500,
        "currency": "GBP",
        "capacity": 2,
    }
    kwargs.update(overrides)
    return await market.register_reviewer_self_service(db, **kwargs)


# --- F036: auth ----------------------------------------------------------------


async def test_reviewer_self_service_auth_role_scoped(db_session):
    db, _factory, _uid = db_session
    reviewer = await _register(db)
    assert reviewer["role"] == "marketplace_reviewer"
    assert "password_hash" not in reviewer
    # Same record the admin marketplace sees (auto-match compatible).
    listing = await leaders.list_reviewers(db, niche="fitness")
    assert listing["reviewers"][0]["reviewer_id"] == reviewer["reviewer_id"]

    with pytest.raises(AppError) as exc:
        await _register(db)  # duplicate email
    assert exc.value.status == 409
    with pytest.raises(AppError) as exc:
        await market.login_reviewer(db, email="dana@example.com", password="wrong-password")
    assert exc.value.status == 401

    tokens = await market.login_reviewer(db, email="Dana@Example.com", password="correct-horse-1")
    assert tokens["role"] == "marketplace_reviewer"
    row = await market.authenticate_reviewer(db, tokens["access_token"])
    assert row.key == reviewer["reviewer_id"]

    # Creator access token rejected; reviewer token is not a creator token.
    creator_token = make_token("some-user", "access", 900)
    with pytest.raises(AppError) as exc:
        await market.authenticate_reviewer(db, creator_token)
    assert exc.value.status == 401
    from app.core.security import decode

    with pytest.raises(AppError):
        decode(tokens["access_token"], "access")

    # Refresh rotates (single-use), logout revokes.
    refreshed = await market.refresh_reviewer_token(db, refresh_token=tokens["refresh_token"])
    assert refreshed["access_token"] != tokens["access_token"]
    with pytest.raises(AppError):
        await market.refresh_reviewer_token(db, refresh_token=tokens["refresh_token"])
    await market.logout_reviewer(db, refresh_token=refreshed["refresh_token"])
    with pytest.raises(AppError):
        await market.refresh_reviewer_token(db, refresh_token=refreshed["refresh_token"])


async def test_reviewer_profile_availability_and_suspension(db_session):
    db, _factory, _uid = db_session
    reviewer = await _register(db)
    rid = reviewer["reviewer_id"]
    updated = await market.update_reviewer_profile(
        db, rid, display_name="Dana M", rate_minor=3000, expertise=["Fitness", "Yoga"]
    )
    assert updated["display_name"] == "Dana M" and updated["expertise"] == ["fitness", "yoga"]

    paused = await market.set_reviewer_availability(
        db,
        rid,
        available=False,
        weekly_hours=[{"day": "monday", "start": "09:00", "end": "17:00"}],
        timezone="Europe/London",
    )
    assert paused["status"] == "paused" and paused["available"] is False
    assert (await leaders.list_reviewers(db))["reviewers"] == []  # out of auto-match
    back = await market.set_reviewer_availability(db, rid, available=True)
    assert back["status"] == "active"

    await leaders.set_reviewer_status(db, rid, "suspended")
    with pytest.raises(AppError) as exc:
        await market.set_reviewer_availability(db, rid, available=True)
    assert exc.value.status == 403
    with pytest.raises(AppError):
        await market.login_reviewer(db, email="dana@example.com", password="correct-horse-1")


# --- F036: assignments ----------------------------------------------------------


async def test_assignment_claim_accept_decline_complete(db_session):
    db, _factory, user_id = db_session
    reviewer = await _register(db)
    rid = reviewer["reviewer_id"]
    other = await _register(db, email="sam@example.com", display_name="Sam")
    request = await leaders.create_review_request(
        db, user_id, topic="Review my hook", niche="fitness", language="en"
    )
    open_reqs = await market.list_open_requests(db, rid)
    assert [r["request_id"] for r in open_reqs["open_requests"]] == [request["request_id"]]
    assert "user_id" not in open_reqs["open_requests"][0]

    claimed = await market.claim_assignment(db, rid, request["request_id"])
    assert claimed["status"] == "assigned" and claimed["acceptance"] == "pending"
    assert claimed["payment_mode"] == "external_only"
    with pytest.raises(AppError):  # cannot complete before accept
        await market.complete_assignment(db, rid, request["request_id"], feedback="x")
    with pytest.raises(AppError) as exc:  # not yours
        await market.accept_assignment(db, other["reviewer_id"], request["request_id"])
    assert exc.value.status == 403

    declined = await market.decline_assignment(db, rid, request["request_id"], reason="busy")
    assert declined["status"] == "requested" and declined["reviewer_id"] is None
    assert (await market.list_open_requests(db, rid))["open_requests"] == []
    with pytest.raises(AppError):  # decliner cannot re-claim
        await market.claim_assignment(db, rid, request["request_id"])

    await market.claim_assignment(db, other["reviewer_id"], request["request_id"])
    accepted = await market.accept_assignment(db, other["reviewer_id"], request["request_id"])
    assert accepted["status"] == "in_progress"
    again = await market.accept_assignment(db, other["reviewer_id"], request["request_id"])
    assert again["status"] == "in_progress"  # idempotent
    done = await market.complete_assignment(
        db, other["reviewer_id"], request["request_id"], feedback="Strong hook", score=8
    )
    assert done["status"] == "completed" and done["feedback_recorded"] is True
    mine = await market.list_assignments(db, other["reviewer_id"], status="completed")
    assert len(mine["assignments"]) == 1


# --- F036: Stripe Connect --------------------------------------------------------


CONNECT_ENV = {
    "STRIPE_CONNECT_ENABLED": "true",
    "STRIPE_SECRET_KEY": "sk_test_x",
    "STRIPE_CONNECT_REFRESH_URL": "https://app.example/connect/refresh",
    "STRIPE_CONNECT_RETURN_URL": "https://app.example/connect/return",
    "STRIPE_CONNECT_WEBHOOK_SECRET": "whsec_connect",
}


async def _completed_assignment(db, user_id, rid):
    request = await leaders.create_review_request(
        db, user_id, topic="Review", niche="fitness", language="en"
    )
    await market.claim_assignment(db, rid, request["request_id"])
    await market.accept_assignment(db, rid, request["request_id"])
    await market.complete_assignment(db, rid, request["request_id"], feedback="Good")
    return request["request_id"]


async def test_stripe_connect_unconfigured_honest_503_external_label(db_session):
    db, _factory, user_id = db_session
    reviewer = await _register(db)
    rid = reviewer["reviewer_id"]
    status = market.stripe_connect_status({})
    assert status["configured"] is False and status["payment_mode"] == "external_only"
    assert "STRIPE_CONNECT_ENABLED" in status["missing_env"]

    with pytest.raises(AppError) as exc:
        await market.start_connect_onboarding(db, rid, env={})
    assert exc.value.status == 503
    assert exc.value.details["payment_mode"] == "external_only"

    request_id = await _completed_assignment(db, user_id, rid)
    with pytest.raises(AppError) as exc:
        await market.create_payout(db, rid, request_id, env={})
    assert exc.value.status == 503

    # Workflow still usable: external payment recorded + labelled.
    paid = await leaders.set_review_payment_state(
        db, request_id, payment_state="paid_external", payment_ref_external="bank-1"
    )
    assert paid["payment_state"] == "paid_external"
    view = await market.marketplace_payment_status(db, rid, env={})
    assert view["payment_mode"] == "external_only"
    assert "external_only" in view["external_payment_label"]


@respx.mock
async def test_stripe_connect_onboarding_payout_webhook_idempotent(db_session, monkeypatch):
    _clear_proxy(monkeypatch)
    db, _factory, user_id = db_session
    reviewer = await _register(db)
    rid = reviewer["reviewer_id"]
    calls = []

    def stripe_handler(request):
        calls.append((request.method, request.url.path, request.headers.get("idempotency-key")))
        if request.url.path == "/v1/accounts":
            return jr({"id": "acct_123", "type": "express"})
        if request.url.path == "/v1/account_links":
            return jr({"url": "https://connect.stripe.example/setup", "expires_at": 1893456000})
        if request.url.path == "/v1/accounts/acct_123":
            return jr(
                {
                    "id": "acct_123",
                    "charges_enabled": True,
                    "payouts_enabled": True,
                    "details_submitted": True,
                    "requirements": {"currently_due": []},
                }
            )
        if request.url.path == "/v1/transfers":
            return jr({"id": "tr_123", "amount": 2500, "currency": "gbp"})
        return jr({"error": "unexpected"}, 404)

    respx.route(host="api.stripe.com").mock(side_effect=stripe_handler)

    onboarding = await market.start_connect_onboarding(db, rid, env=CONNECT_ENV)
    assert onboarding["stripe_account_id"] == "acct_123"
    assert onboarding["onboarding_url"].startswith("https://connect.stripe.example/")
    # Second call reuses the account (no duplicate account creation).
    await market.start_connect_onboarding(db, rid, env=CONNECT_ENV)
    assert [c[1] for c in calls].count("/v1/accounts") == 1

    connect = await market.refresh_connect_status(db, rid, env=CONNECT_ENV)
    assert connect["onboarding_state"] == "complete"
    assert connect["payouts_enabled"] is True

    request_id = await _completed_assignment(db, user_id, rid)
    payout = await market.create_payout(db, rid, request_id, env=CONNECT_ENV)
    assert payout["state"] == "transfer_created"
    assert payout["amount_minor"] == 2500 and payout["stripe_transfer_id"] == "tr_123"
    assert payout["duplicate"] is False
    transfer_calls = [c for c in calls if c[1] == "/v1/transfers"]
    assert transfer_calls[0][2] == f"marketplace-payout-{request_id}"

    again = await market.create_payout(db, rid, request_id, env=CONNECT_ENV)
    assert again["duplicate"] is True and again["payout_id"] == payout["payout_id"]
    assert [c[1] for c in calls].count("/v1/transfers") == 1  # no double pay

    event = {
        "id": "evt_payout_1",
        "type": "payout.paid",
        "data": {"object": {"id": "po_1", "metadata": {"request_id": request_id}}},
    }
    applied = await market.handle_connect_event(db, event)
    assert applied == {"duplicate": False, "applied": True, "type": "payout.paid"}
    duplicate = await market.handle_connect_event(db, event)
    assert duplicate["duplicate"] is True and duplicate["applied"] is False

    view = await market.marketplace_payment_status(db, rid, env=CONNECT_ENV)
    assert view["payment_mode"] == "stripe_connect"
    assert view["payouts"][0]["state"] == "paid"

    # account.updated webhook updates onboarding state by metadata.
    restricted = {
        "id": "evt_acct_1",
        "type": "account.updated",
        "data": {
            "object": {
                "id": "acct_123",
                "charges_enabled": False,
                "payouts_enabled": False,
                "details_submitted": True,
                "requirements": {
                    "currently_due": ["individual.id_number"],
                    "disabled_reason": "requirements.past_due",
                },
                "metadata": {"reviewer_id": rid},
            }
        },
    }
    assert (await market.handle_connect_event(db, restricted))["applied"] is True
    me = await market.get_reviewer(db, rid)
    assert me["stripe_connect"]["onboarding_state"] == "restricted"


# --- Routers ---------------------------------------------------------------------


@pytest.fixture
async def api_client(db_session):
    _db, factory, user_id = db_session
    app = FastAPI()
    app.include_router(platforms_router, prefix="/api/v1")
    app.include_router(marketplace_router, prefix="/api/v1")

    @app.exception_handler(AppError)
    async def app_error_handler(_request, exc: AppError):
        return JSONResponse(
            status_code=exc.status,
            content={"code": exc.code, "message": exc.message, **exc.details},
        )

    async def db_override():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user] = lambda: type("U", (), {"id": user_id})()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, factory, user_id


async def test_router_matrix_and_marketplace_flow(api_client, monkeypatch):
    client, factory, user_id = api_client
    matrix = await client.get("/api/v1/platforms-completion/completeness-matrix")
    assert matrix.status_code == 200
    assert len(matrix.json()["platforms"]) == 9

    status = await client.get("/api/v1/marketplace/status")
    assert status.json()["reviewer_self_service_auth"] is True

    registered = await client.post(
        "/api/v1/marketplace/reviewers/register",
        json={
            "email": "dana@example.com",
            "password": "correct-horse-1",
            "display_name": "Coach Dana",
            "expertise": ["fitness"],
            "languages": ["en"],
            "rate_minor": 2500,
        },
    )
    assert registered.status_code == 201
    headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
    assert "password_hash" not in registered.text

    me = await client.get("/api/v1/marketplace/reviewers/me", headers=headers)
    assert me.status_code == 200 and me.json()["email"] == "dana@example.com"
    no_auth = await client.get("/api/v1/marketplace/reviewers/me")
    assert no_auth.status_code == 401
    creator = {"Authorization": f"Bearer {make_token(user_id, 'access', 900)}"}
    assert (
        await client.get("/api/v1/marketplace/reviewers/me", headers=creator)
    ).status_code == 401

    async with factory() as db:
        request = await leaders.create_review_request(
            db, user_id, topic="Review hook", niche="fitness", language="en"
        )
    rid_path = request["request_id"]
    for action, body in (("claim", None), ("accept", None)):
        r = await client.post(
            f"/api/v1/marketplace/assignments/{rid_path}/{action}", headers=headers, json=body
        )
        assert r.status_code == 200, r.text
    r = await client.post(
        f"/api/v1/marketplace/assignments/{rid_path}/complete",
        headers=headers,
        json={"feedback": "Tighten CTA"},
    )
    assert r.json()["status"] == "completed"

    # Stripe unconfigured in this env -> honest 503, external-only label.
    for name in (
        "STRIPE_CONNECT_ENABLED",
        "STRIPE_SECRET_KEY",
        "STRIPE_CONNECT_REFRESH_URL",
        "STRIPE_CONNECT_RETURN_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    from app.core.config import get_settings

    get_settings.cache_clear()
    payout = await client.post(
        f"/api/v1/marketplace/assignments/{rid_path}/payout", headers=headers, json={}
    )
    assert payout.status_code == 503
    assert payout.json()["payment_mode"] == "external_only"
    pay_status = await client.get(
        "/api/v1/marketplace/reviewers/me/payment-status", headers=headers
    )
    assert pay_status.json()["payment_mode"] == "external_only"
    get_settings.cache_clear()


async def test_router_connect_webhook_signature(api_client, monkeypatch):
    client, _factory, _uid = api_client
    monkeypatch.setenv("STRIPE_CONNECT_WEBHOOK_SECRET", "whsec_connect")
    event = {
        "id": "evt_router_1",
        "type": "account.updated",
        "data": {"object": {"id": "acct_unknown", "metadata": {}}},
    }
    body, sig = sign_test_payload(event, "whsec_connect")
    ok = await client.post(
        "/api/v1/marketplace/stripe-connect/webhook",
        content=body,
        headers={"Stripe-Signature": sig},
    )
    assert ok.status_code == 200 and ok.json()["duplicate"] is False
    again = await client.post(
        "/api/v1/marketplace/stripe-connect/webhook",
        content=body,
        headers={"Stripe-Signature": sig},
    )
    assert again.json()["duplicate"] is True
    bad = await client.post(
        "/api/v1/marketplace/stripe-connect/webhook",
        content=body,
        headers={"Stripe-Signature": "t=1,v1=bad"},
    )
    assert bad.status_code == 400
