"""Slice H tests: multi-platform adapters (mocked HTTP), per-platform
DNA/evidence/Daily3 isolation, voice merge/intent/transcription/TTS gating,
generated graphics, and the /platforms-completion router."""

import base64
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models.completion  # noqa: F401
import app.models.engine  # noqa: F401
import app.models.platform  # noqa: F401
from app.api.completion_platforms import router
from app.api.deps import get_current_user
from app.core.errors import AppError
from app.db.session import get_db
from app.models.entities import Base, User
from app.models.platform import PlatformAccount, PlatformContent, SubscriptionPlan, UserSubscription
from app.services import completion_platforms as svc


def transport(handler):
    return httpx.MockTransport(handler)


def json_response(payload, status=200):
    return httpx.Response(status, json=payload)


# --- Adapter success normalization (mocked HTTP) -----------------------------


async def test_youtube_fetch_normalizes_and_paginates():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/channels"):
            return json_response(
                {
                    "items": [
                        {
                            "id": "UC123",
                            "snippet": {"title": "Chan", "customUrl": "@chan"},
                            "statistics": {"subscriberCount": "1200", "videoCount": "9"},
                            "contentDetails": {"relatedPlaylists": {"uploads": "UU123"}},
                        }
                    ]
                }
            )
        if request.url.path.endswith("/playlistItems"):
            if request.url.params.get("pageToken"):
                return json_response(
                    {
                        "items": [
                            {
                                "snippet": {
                                    "title": "Second",
                                    "publishedAt": "2026-12-01T00:00:00Z",
                                    "resourceId": {"videoId": "v2"},
                                }
                            }
                        ]
                    }
                )
            return json_response(
                {
                    "nextPageToken": "tok2",
                    "items": [
                        {
                            "snippet": {
                                "title": "First",
                                "publishedAt": "2026-12-02T00:00:00Z",
                                "resourceId": {"videoId": "v1"},
                            }
                        }
                    ],
                }
            )
        if request.url.path.endswith("/videos"):
            return json_response(
                {
                    "items": [
                        {
                            "id": "v1",
                            "statistics": {
                                "viewCount": "500",
                                "likeCount": "40",
                                "commentCount": "3",
                            },
                        },
                        {"id": "v2", "statistics": {"viewCount": "50"}},
                    ]
                }
            )
        return json_response({}, 404)

    env = {"GOOGLE_YOUTUBE_API_KEY": "test-key"}
    result = await svc.fetch_platform(
        "youtube", account_ref="@chan", limit=2, env=env, transport=transport(handler)
    )
    assert result["status"] == "ok" and result["available"]
    assert result["account"]["followers"] == 1200
    assert [c["external_id"] for c in result["content"]] == ["v1", "v2"]
    assert result["content"][0]["metrics"] == {
        "views": 500,
        "likes": 40,
        "comments": 3,
        "shares": None,
        "saves": None,
    }
    assert result["content"][1]["metrics"]["likes"] is None  # never invented
    assert result["pages_fetched"] == 2


async def test_tiktok_fetch_normalizes():
    def handler(request):
        assert request.headers["authorization"] == "Bearer tok"
        if "user/info" in request.url.path:
            return json_response(
                {
                    "data": {
                        "user": {
                            "open_id": "tt1",
                            "display_name": "Creator",
                            "follower_count": 900,
                            "following_count": 10,
                            "video_count": 4,
                        }
                    },
                    "error": {"code": "ok"},
                }
            )
        return json_response(
            {
                "data": {
                    "has_more": False,
                    "videos": [
                        {
                            "id": "tv1",
                            "title": "Hook",
                            "create_time": 1765000000,
                            "view_count": 1000,
                            "like_count": 90,
                            "comment_count": 5,
                            "share_count": 2,
                        }
                    ],
                },
                "error": {"code": "ok"},
            }
        )

    result = await svc.fetch_platform(
        "tiktok", env={"TIKTOK_API_BEARER_TOKEN": "tok"}, transport=transport(handler)
    )
    assert result["status"] == "ok"
    assert result["account"]["external_id"] == "tt1"
    item = result["content"][0]
    assert item["format"] == "video" and item["metrics"]["views"] == 1000
    assert item["published_at"].startswith("2025-")


async def test_x_fetch_normalizes():
    def handler(request):
        if "/by/username/" in request.url.path:
            return json_response(
                {
                    "data": {
                        "id": "42",
                        "username": "creator",
                        "name": "Creator",
                        "public_metrics": {
                            "followers_count": 300,
                            "following_count": 5,
                            "tweet_count": 12,
                        },
                    }
                }
            )
        return json_response(
            {
                "data": [
                    {
                        "id": "t1",
                        "text": "hello",
                        "created_at": "2026-12-01T10:00:00Z",
                        "public_metrics": {
                            "impression_count": 800,
                            "like_count": 20,
                            "reply_count": 2,
                            "retweet_count": 1,
                        },
                    }
                ],
                "meta": {},
            }
        )

    result = await svc.fetch_platform(
        "x", account_ref="@creator", env={"X_API_BEARER_TOKEN": "tok"}, transport=transport(handler)
    )
    assert result["status"] == "ok"
    assert result["account"]["username"] == "creator"
    assert result["content"][0]["metrics"]["shares"] == 1


async def test_facebook_and_threads_fetch_normalize():
    def fb(request):
        if request.url.path.endswith("/posts"):
            return json_response(
                {
                    "data": [
                        {
                            "id": "p1",
                            "message": "post",
                            "created_time": "2026-12-01T09:00:00Z",
                            "permalink_url": "https://facebook.com/p1",
                            "shares": {"count": 4},
                            "reactions": {"summary": {"total_count": 30}},
                            "comments": {"summary": {"total_count": 6}},
                        }
                    ],
                    "paging": {},
                }
            )
        return json_response(
            {"id": "page1", "name": "Page", "username": "page", "followers_count": 700}
        )

    result = await svc.fetch_platform(
        "facebook",
        account_ref="page1",
        env={"META_GRAPH_ACCESS_TOKEN": "tok"},
        transport=transport(fb),
    )
    assert result["status"] == "ok"
    assert result["content"][0]["metrics"]["likes"] == 30
    assert result["content"][0]["metrics"]["views"] is None

    def th(request):
        if request.url.path.endswith("/threads"):
            return json_response(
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
        return json_response({"id": "u1", "username": "creator", "name": "Creator"})

    result = await svc.fetch_platform(
        "threads", env={"THREADS_ACCESS_TOKEN": "tok"}, transport=transport(th)
    )
    assert result["status"] == "ok"
    assert result["content"][0]["format"] == "video"
    assert result["content"][0]["metrics"]["views"] is None  # insights separate


async def test_linkedin_pinterest_snapchat_fetch_normalize():
    def li(request):
        if request.url.path.endswith("/userinfo"):
            return json_response({"sub": "person1", "name": "Creator"})
        return json_response(
            {
                "elements": [
                    {"id": "urn:li:share:1", "commentary": "insight", "createdAt": 1765000000000}
                ],
                "paging": {"total": 1},
            }
        )

    result = await svc.fetch_platform(
        "linkedin", env={"LINKEDIN_API_ACCESS_TOKEN": "tok"}, transport=transport(li)
    )
    assert result["status"] == "ok"
    assert result["content"][0]["text"] == "insight"
    assert result["content"][0]["metrics"]["likes"] is None

    def pin(request):
        if request.url.path.endswith("/user_account"):
            return json_response({"username": "creator", "follower_count": 55, "pin_count": 8})
        return json_response(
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

    result = await svc.fetch_platform(
        "pinterest", env={"PINTEREST_API_ACCESS_TOKEN": "tok"}, transport=transport(pin)
    )
    assert result["status"] == "ok"
    assert result["content"][0]["format"] == "image"
    assert result["account"]["followers"] == 55

    def snap(request):
        if request.url.path.endswith("/stories"):
            return json_response(
                {
                    "stories": [
                        {
                            "id": "s1",
                            "title": "Story",
                            "view_count": 123,
                            "created_at": "2026-12-01T00:00:00Z",
                        }
                    ]
                }
            )
        return json_response(
            {"public_profile": {"id": "prof1", "username": "creator", "subscriber_count": 321}}
        )

    result = await svc.fetch_platform(
        "snapchat",
        account_ref="prof1",
        env={"SNAPCHAT_API_ACCESS_TOKEN": "tok"},
        transport=transport(snap),
    )
    assert result["status"] == "ok"
    assert result["account"]["followers"] == 321
    assert result["content"][0]["metrics"]["views"] == 123


# --- Unconfigured / provider error / Apify route ------------------------------


@pytest.mark.parametrize(
    "platform",
    ["youtube", "tiktok", "x", "facebook", "threads", "linkedin", "pinterest", "snapchat"],
)
async def test_unconfigured_platform_is_honest_503(platform):
    result = await svc.fetch_platform(platform, account_ref="someone", env={})
    assert result["status"] == "unavailable"
    assert result["http_status"] == 503
    assert result["content"] == [] and result["account"] is None
    assert result["fabricated"] is False
    assert result["detail"]["missing_env_any_of"]


async def test_provider_error_is_mapped_not_fabricated():
    def handler(request):
        return json_response({"error": {"message": "bad token"}}, 401)

    result = await svc.fetch_platform(
        "x", account_ref="creator", env={"X_API_BEARER_TOKEN": "bad"}, transport=transport(handler)
    )
    assert result["status"] == "provider_error"
    assert result["http_status"] == 502
    assert result["detail"]["provider_status"] == 401
    assert result["content"] == []

    def limited(request):
        return json_response({"error": "slow down"}, 429)

    result = await svc.fetch_platform(
        "tiktok", env={"TIKTOK_API_BEARER_TOKEN": "tok"}, transport=transport(limited)
    )
    assert result["http_status"] == 429
    assert result["detail"]["retryable"] is True


async def test_apify_route_config_delegation_and_runner():
    # Unconfigured actor -> honest unavailable.
    result = await svc.fetch_platform("tiktok", account_ref="creator", source_path="apify", env={})
    assert result["status"] == "unavailable"
    assert "APIFY_TIKTOK_ACTOR_ID" in result["detail"]["missing_env"]

    env = {"APIFY_ENABLED": "true", "APIFY_TOKEN": "tok", "APIFY_TIKTOK_ACTOR_ID": "actor/tiktok"}
    # Configured but no runner -> delegated, never direct scraping.
    result = await svc.fetch_platform("tiktok", account_ref="creator", source_path="apify", env=env)
    assert result["status"] == "delegated"
    assert result["detail"]["apify_route"]["direct_scraping"] is False

    seen = {}

    async def runner(actor, payload, kind, limit):
        seen.update(actor=actor, payload=payload, kind=kind, limit=limit)
        return [
            {"id": "a1", "caption": "hi", "likesCount": 12, "timestamp": "2026-12-01T00:00:00Z"}
        ]

    result = await svc.fetch_platform(
        "tiktok", account_ref="creator", limit=5, source_path="apify", env=env, apify_runner=runner
    )
    assert result["status"] == "ok"
    assert seen["actor"] == "actor/tiktok" and seen["limit"] == 5
    assert result["content"][0]["source_path"] == "apify"
    assert result["content"][0]["metrics"]["likes"] == 12


def test_registry_and_addon_gating():
    registry = svc.registry(env={})
    platforms = {p["platform"]: p for p in registry["platforms"]}
    assert platforms["instagram"]["addon_required"] is False
    for name in (
        "youtube",
        "tiktok",
        "x",
        "facebook",
        "threads",
        "linkedin",
        "pinterest",
        "snapchat",
    ):
        assert platforms[name]["status"] == "code_complete_env_gated_unconfigured"
        assert platforms[name]["addon_required"] is True
    assert svc.platform_addon_capability("tiktok", ["creator"])["gate"] == "deny_addon_not_entitled"
    assert (
        svc.platform_addon_capability("tiktok", ["creator", "multi_platform"])["entitled"] is True
    )
    assert svc.platform_addon_capability("instagram", [])["gate"] == "allow_included"
    assert svc.platform_addon_capability("x", None)["gate"] == "unknown_check_entitlement"
    with pytest.raises(AppError) as exc:
        svc.require_platform_addon("youtube", ["creator"])
    assert exc.value.status == 403


# --- Per-platform DNA / evidence / Daily3 isolation ---------------------------


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session, factory
    await engine.dispose()


async def _seed_two_platforms(db):
    user = User(username="creator")
    db.add(user)
    await db.flush()
    db.add_all(
        [
            PlatformAccount(
                user_id=user.id,
                platform="tiktok",
                external_id="tt1",
                username="creator",
                data={"followers": 900},
            ),
            PlatformAccount(
                user_id=user.id,
                platform="youtube",
                external_id="UC1",
                username="@creator",
                data={"followers": 1200},
            ),
            PlatformContent(
                user_id=user.id,
                platform="tiktok",
                external_id="tv1",
                lane="own",
                format="video",
                data={"title": "TT own", "metrics": {"views": 1000}},
            ),
            PlatformContent(
                user_id=user.id,
                platform="tiktok",
                external_id="tv2",
                lane="leader",
                format="video",
                data={"title": "TT leader", "metrics": {"views": 5000}},
            ),
            PlatformContent(
                user_id=user.id,
                platform="youtube",
                external_id="yv1",
                lane="own",
                format="video",
                data={"title": "YT own", "metrics": {"views": 200}},
            ),
        ]
    )
    await db.commit()
    return user


async def test_platform_dna_evidence_daily3_isolation(db_session):
    db, _factory = db_session
    user = await _seed_two_platforms(db)

    tt_dna = await svc.build_platform_dna(db, user.id, "tiktok")
    yt_dna = await svc.build_platform_dna(db, user.id, "youtube")
    await db.commit()
    assert tt_dna["content_count"] == 2 and yt_dna["content_count"] == 1
    assert tt_dna["accounts"][0]["followers"] == 900
    assert yt_dna["accounts"][0]["followers"] == 1200
    assert tt_dna["metrics"]["views"]["median"] == 3000.0
    assert tt_dna["fingerprint"] != yt_dna["fingerprint"]
    assert (await svc.latest_platform_dna(db, user.id, "tiktok"))["platform"] == "tiktok"

    own = await svc.evidence_lane(db, user.id, "tiktok", "own")
    assert [i["external_id"] for i in own["items"]] == ["tv1"]
    trend = await svc.evidence_lane(db, user.id, "youtube", "trend")
    assert trend["count"] == 0 and trend["truthful_empty"] is True

    bundle = await svc.daily3_lane_evidence(db, user.id, "youtube")
    assert bundle["account_key"] == "youtube:default"
    assert bundle["blocked_lanes"] == ["leader", "trend"]
    assert [i["external_id"] for i in bundle["evidence"]["own"]["items"]] == ["yv1"]

    await svc.record_daily3_package(
        db, user.id, "tiktok", "2026-12-13", {"lanes": {"own": ["tv1"]}}
    )
    await db.commit()
    assert (await svc.get_daily3_package(db, user.id, "tiktok", "2026-12-13"))["package"]["lanes"][
        "own"
    ] == ["tv1"]
    assert await svc.get_daily3_package(db, user.id, "youtube", "2026-12-13") is None


async def test_persist_fetch_upserts_normalized_rows(db_session):
    db, _factory = db_session
    user = User(username="persist")
    db.add(user)
    await db.flush()
    envelope = {
        "platform": "x",
        "status": "ok",
        "source_path": "official",
        "lane": "own",
        "account": {"external_id": "42", "username": "creator", "followers": 300},
        "content": [
            {
                "external_id": "t1",
                "format": "post",
                "lane": "own",
                "published_at": "2026-12-01T10:00:00+00:00",
                "metrics": {"views": 800},
            }
        ],
    }
    first = await svc.persist_fetch(db, user.id, envelope)
    second = await svc.persist_fetch(db, user.id, envelope)
    await db.commit()
    assert first == {"persisted": True, "accounts": 1, "content": 1}
    assert second["content"] == 1  # upsert, not duplicate
    lane = await svc.evidence_lane(db, user.id, "x", "own")
    assert lane["count"] == 1
    unavailable = await svc.persist_fetch(db, user.id, {"platform": "x", "status": "unavailable"})
    assert unavailable["persisted"] is False


# --- Voice (F004/F142) ---------------------------------------------------------


def test_voice_merge_combines_text_transcript_and_chips():
    merged = svc.merge_voice_steering(
        "Focus on beginners",
        "make the hook shorter please",
        chips=["shorter", "shorter", "bogus"],
        elements=["hook"],
    )
    assert (
        merged["combined_instruction"]
        == "Focus on beginners\nVoice steering: make the hook shorter please"
    )
    assert merged["chips"] == ["shorter"]
    assert merged["rejected_chips"] == ["bogus"]
    assert merged["sources"] == ["text", "voice", "chips"]
    assert merged["suggested_chips_from_voice"] == {"hook": ["shorter"]}

    voice_only = svc.merge_voice_steering("", "  simpler   please ", [], ["script"])
    assert voice_only["combined_instruction"] == "simpler please"
    assert svc.merge_voice_steering("", "", [])["empty"] is True


def test_voice_intent_parsing_and_clarification():
    assert svc.parse_voice_intent("give me today's daily 3 ideas")["intent"] == "generate_daily3"
    assert svc.parse_voice_intent("why was this rejected?")["intent"] == "explain"
    vague = svc.parse_voice_intent("kuch bhi kar do")
    assert vague["requires_clarification"] is True
    assert vague["intent"] == "clarify"


async def test_voice_transcription_and_tts_env_gating():
    unconfigured = await svc.transcribe_voice(b"audio", env={})
    assert unconfigured["http_status"] == 503
    assert unconfigured["transcript"] is None
    assert (await svc.synthesize_voice("hello", env={}))["http_status"] == 503

    def transcribe_handler(request):
        assert b"voice.webm" in request.content
        return json_response({"text": "make it shorter", "language": "en"})

    result = await svc.transcribe_voice(
        b"audio-bytes",
        env={
            "VOICE_TRANSCRIPTION_API_URL": "https://stt.example/v1",
            "VOICE_TRANSCRIPTION_API_KEY": "k",
            "VOICE_TRANSCRIPTION_MODEL": "whisper-1",
        },
        transport=transport(transcribe_handler),
    )
    assert result["available"] and result["transcript"] == "make it shorter"

    def tts_handler(request):
        return httpx.Response(200, content=b"mp3-bytes", headers={"content-type": "audio/mpeg"})

    spoken = await svc.synthesize_voice(
        "Your Daily 3 is ready",
        env={"VOICE_TTS_API_URL": "https://tts.example/v1", "VOICE_TTS_API_KEY": "k"},
        transport=transport(tts_handler),
    )
    assert spoken["available"]
    assert base64.b64decode(spoken["audio_base64"]) == b"mp3-bytes"

    def failing(request):
        return json_response({"error": "nope"}, 500)

    failed = await svc.synthesize_voice(
        "hi", env={"VOICE_TTS_API_URL": "https://tts.example/v1"}, transport=transport(failing)
    )
    assert failed["status"] == "provider_error" and failed["http_status"] == 502


# --- Generated graphics (F142) --------------------------------------------------


def test_graphics_svg_contains_data_escapes_and_is_deterministic():
    graphic = svc.render_social_graphic(
        template="stat_card",
        headline='Growth <script>alert(1)</script> & "wins"',
        subtext="Recorded this month",
        brand_name="Creator & Co",
        handle="@creator",
        platform="tiktok",
        stats=[{"label": "recorded posts", "value": 42}, {"label": "followers", "value": "900"}],
        colors={"background": "#000000", "accent": "not-a-color"},
    )
    svg = graphic["svg"]
    assert "&lt;script&gt;" in svg and "<script>" not in svg
    assert "Creator &amp; Co" in svg
    assert ">42<" in svg and "recorded posts" in svg
    assert "Generated graphic" in svg and graphic["generated"] is True
    assert "#F59E0B" in svg  # invalid accent fell back to default
    again = svc.render_social_graphic(
        template="stat_card",
        headline='Growth <script>alert(1)</script> & "wins"',
        subtext="Recorded this month",
        brand_name="Creator & Co",
        handle="@creator",
        platform="tiktok",
        stats=[{"label": "recorded posts", "value": 42}, {"label": "followers", "value": "900"}],
        colors={"background": "#000000", "accent": "not-a-color"},
    )
    assert again["svg"] == svg and again["sha256"] == graphic["sha256"]

    with pytest.raises(AppError):
        svc.render_social_graphic(template="stat_card", headline="No stats")
    with pytest.raises(AppError):
        svc.render_social_graphic(
            template="quote_card", headline="x", env={"GRAPHICS_GENERATION_ENABLED": "false"}
        )


def test_graphic_from_dna_uses_recorded_values_only():
    snapshot = {
        "platform": "tiktok",
        "content_count": 2,
        "formats": {"video": 2},
        "accounts": [{"followers": 900}],
        "metrics": {"views": {"median": 3000.0}},
    }
    graphic = svc.graphic_from_dna(snapshot, brand_name="Creator")
    assert "Tiktok Creator DNA" in graphic["svg"]
    assert ">2<" in graphic["svg"] and ">900<" in graphic["svg"]
    assert "Generated graphic" in graphic["svg"]


# --- Router ---------------------------------------------------------------------


@pytest.fixture
async def api_client(db_session):
    _db, factory = db_session
    async with factory() as session:
        user = await _seed_two_platforms(session)
        user_id = user.id
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")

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
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=user_id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, factory, user_id


async def test_router_registry_voice_status_and_graphics(api_client):
    client, _factory, _uid = api_client
    registry = await client.get("/api/v1/platforms-completion/registry")
    assert registry.status_code == 200
    assert len(registry.json()["platforms"]) == 9

    voice = await client.get("/api/v1/platforms-completion/voice/status")
    assert voice.status_code == 200  # not shadowed by /{platform}/status
    assert "transcription" in voice.json()

    merged = await client.post(
        "/api/v1/platforms-completion/voice/merge",
        json={
            "instruction": "Beginners",
            "voice_transcript": "make hook shorter",
            "chips": ["shorter"],
            "elements": ["hook"],
        },
    )
    assert merged.status_code == 200
    assert "Voice steering:" in merged.json()["combined_instruction"]

    graphic = await client.post(
        "/api/v1/platforms-completion/graphics/render",
        json={"headline": "Hello <b>world</b>", "brand_name": "Creator"},
    )
    assert graphic.status_code == 200
    assert "&lt;b&gt;" in graphic.json()["svg"]

    dna_graphic = await client.post(
        "/api/v1/platforms-completion/graphics/from-dna/tiktok", json={"brand_name": "Creator"}
    )
    assert dna_graphic.status_code == 200
    assert dna_graphic.json()["dna_platform"] == "tiktok"


async def test_router_fetch_gating_and_unconfigured_503(api_client, monkeypatch):
    client, factory, user_id = api_client
    monkeypatch.delenv("TIKTOK_API_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("TIKTOK_ACCESS_TOKEN", raising=False)

    # Default beta entitlement has no multi_platform -> add-on gate (F047).
    denied = await client.post(
        "/api/v1/platforms-completion/tiktok/fetch", json={"account_ref": "creator"}
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == "FEATURE_NOT_INCLUDED"

    capability = await client.get("/api/v1/platforms-completion/tiktok/addon-capability")
    assert capability.status_code == 200
    assert capability.json()["gate"] == "deny_addon_not_entitled"

    # Grant the add-on via a plan, then unconfigured provider -> honest 503.
    async with factory() as session:
        plan = SubscriptionPlan(key="pro", name="Pro", features=["creator", "multi_platform"])
        session.add(plan)
        await session.flush()
        session.add(
            UserSubscription(user_id=user_id, plan_id=plan.id, plan_key="pro", status="active")
        )
        await session.commit()

    capability = await client.get("/api/v1/platforms-completion/tiktok/addon-capability")
    assert capability.json()["gate"] == "allow_addon_entitled"

    unavailable = await client.post(
        "/api/v1/platforms-completion/tiktok/fetch", json={"account_ref": "creator"}
    )
    assert unavailable.status_code == 503
    detail = unavailable.json()["detail"]
    assert detail["status"] == "unavailable" and detail["fabricated"] is False


async def test_router_dna_evidence_daily3_roundtrip(api_client):
    client, _factory, _uid = api_client
    built = await client.post("/api/v1/platforms-completion/youtube/dna/build")
    assert built.status_code == 200
    assert built.json()["content_count"] == 1  # youtube rows only, not tiktok

    evidence = await client.get("/api/v1/platforms-completion/youtube/evidence?lane=own")
    assert [i["external_id"] for i in evidence.json()["items"]] == ["yv1"]

    scope = await client.get("/api/v1/platforms-completion/youtube/daily3/scope")
    assert scope.json()["lanes"]["own"] == "daily3:youtube:own"

    saved = await client.post(
        "/api/v1/platforms-completion/youtube/daily3/package",
        json={"day": "2026-12-13", "package": {"lanes": {"own": ["yv1"]}}},
    )
    assert saved.status_code == 200
    fetched = await client.get("/api/v1/platforms-completion/youtube/daily3/package?day=2026-12-13")
    assert fetched.json()["package"]["lanes"]["own"] == ["yv1"]
    missing = await client.get("/api/v1/platforms-completion/tiktok/daily3/package?day=2026-12-13")
    assert missing.status_code == 404
