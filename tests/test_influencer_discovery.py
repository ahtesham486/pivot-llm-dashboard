from app.services.influencer_discovery import (
    discovery_search_prompt,
    extract_instagram_handles,
    handle_from_instagram_url,
    normalize_handle,
)


async def test_suggest_verifies_public_reels_and_retains_result_contract(monkeypatch):
    # v7: suggest still starts from OpenAI web search, but every candidate
    # handle is verified with one metadata-only Apify reel fetch (limit=1,
    # no transcript, no profile fetch) before ranking — live, Dec 4 2026,
    # daveramsey was suggested, selected, and then failed bootstrap with
    # SCRAPE_ERROR "No public reels were returned for this account".
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.schemas.audit import InfluencerSuggestions
    from app.services.pipeline import Pipeline

    pipeline = object.__new__(Pipeline)
    pipeline.run = SimpleNamespace(id="suggest-test", user_id="synthetic-user")
    pipeline.db = AsyncMock()
    pipeline.redis = AsyncMock()
    pipeline.scraper = AsyncMock()
    pipeline.questionnaire = AsyncMock(return_value=({"niche": "fitness"}, []))
    pipeline.llm = AsyncMock()
    pipeline.llm.web_search.return_value = {
        "text": "Try @firstcoach and @secondcoach", "urls": ["https://www.instagram.com/secondcoach/"],
    }
    pipeline.llm.generate.return_value = InfluencerSuggestions(suggestions=[
        {"username": "secondcoach", "name": "Coach", "reason": "Fitness content", "relevance": 90},
    ])
    reel_check = AsyncMock(return_value=[{"shortcode": "abc123"}])
    monkeypatch.setattr(
        "app.services.pipeline.ApifyService.get_recent_reels", reel_check
    )
    profile_fetch = AsyncMock(side_effect=AssertionError("Suggestion must not fetch profiles"))
    monkeypatch.setattr(
        "app.services.pipeline.ApifyService.get_profile", profile_fetch
    )
    result, warnings = await pipeline.suggest()
    assert warnings == []
    assert result["candidates"][0]["username"] == "secondcoach"
    assert result["candidates"][0]["source"] == "openai_web_search"
    assert result["candidates"][0]["followers"] is None
    assert result["analysis"]["suggestions"][0]["username"] == "secondcoach"
    assert not pipeline.scraper.mock_calls
    assert not pipeline.db.mock_calls
    # One metadata-only reel check per candidate handle (secondcoach cited
    # first, then firstcoach from the search text).
    assert reel_check.await_count == 2
    profile_fetch.assert_not_awaited()
    pipeline.llm.web_search.assert_awaited_once()


async def test_suggest_does_not_invent_candidates_when_search_has_no_handles():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.pipeline import Pipeline

    pipeline = object.__new__(Pipeline)
    pipeline.run = SimpleNamespace(id="empty-suggest")
    pipeline.questionnaire = AsyncMock(return_value=({"niche": "fitness"}, []))
    pipeline.llm = AsyncMock()
    pipeline.llm.web_search.return_value = {"text": "No suitable profiles", "urls": []}
    result, warnings = await pipeline.suggest()
    assert result["candidates"] == [] and result["analysis"]["suggestions"] == []
    assert warnings == ["LEADER_DISCOVERY_UNAVAILABLE"]
    pipeline.llm.generate.assert_not_awaited()


async def test_suggest_api_worker_and_polling_keep_async_contract(harness, monkeypatch, capsys):
    from unittest.mock import AsyncMock

    from sqlalchemy import select

    from app.core.config import get_settings
    from app.models.entities import Questionnaire, User
    from app.schemas.audit import InfluencerSuggestions
    from app.workers.jobs import run_step
    from tests.conftest import register

    client, factory, redis = harness
    monkeypatch.setenv("API_DEBUG_LOGGING", "true")
    monkeypatch.setenv("INFLUENCER_SUGGESTIONS_ENABLED", "true")
    get_settings.cache_clear()
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        db.add(Questionnaire(user_id=user.id, data={"niche": "fitness"}))
        await db.commit()
    monkeypatch.setattr("app.services.llm.LLMClient.web_search", AsyncMock(return_value={
        "text": "Fitness creator @coachone", "urls": ["https://www.instagram.com/coachone/"],
    }))
    monkeypatch.setattr("app.services.llm.LLMClient.generate", AsyncMock(return_value=
        InfluencerSuggestions(suggestions=[
            {"username": "coachone", "name": "Coach", "reason": "Fitness", "relevance": 90},
        ])
    ))
    scrape_search = AsyncMock(side_effect=AssertionError("Suggestion must not scrape"))
    profile_fetch = AsyncMock(side_effect=AssertionError("Suggestion must not scrape profiles"))
    monkeypatch.setattr("app.services.pipeline.ApifyService.search", scrape_search)
    monkeypatch.setattr("app.services.pipeline.ApifyService.get_profile", profile_fetch)
    # v7: one metadata-only reel check per candidate handle (limit=1, no
    # transcript) — the handle must prove it has public reels.
    reel_check = AsyncMock(return_value=[{"shortcode": "abc123"}])
    monkeypatch.setattr(
        "app.services.pipeline.ApifyService.get_recent_reels", reel_check
    )
    response = await client.post("/api/v1/influencers/suggest", headers=headers)
    assert response.status_code == 202, response.text
    assert set(response.json()) == {"job_id", "status"}
    job_id = response.json()["job_id"]
    await run_step({"redis": redis}, job_id, "SUGGEST")
    completed = await client.get(f"/api/v1/jobs/{job_id}", headers=headers)
    assert completed.status_code == 200, completed.text
    data = completed.json()
    assert data["status"] == "completed", data
    assert data["result"]["candidates"][0]["username"] == "coachone"
    assert data["result"]["analysis"]["suggestions"][0]["username"] == "coachone"
    scrape_search.assert_not_awaited()
    profile_fetch.assert_not_awaited()
    logs = capsys.readouterr().out
    assert "job_debug_result" in logs and "api_debug_response_body" in logs
    assert job_id in logs and "coachone" in logs
    assert headers["Authorization"].split()[1] not in logs


def test_extracts_exact_profile_urls_and_rejects_reserved_paths():
    text = """
    Good: https://www.instagram.com/earnovalab/
    Also @pivot.creators and https://instagram.com/ali.coach
    Bad: https://www.instagram.com/reel/ABC123/
    Bad: https://www.instagram.com/explore/tags/pakistan/
    Bad: https://www.instagram.com/p/XYZ/
    """
    urls = [
        "https://www.instagram.com/earnovalab/?utm_source=openai",
        "https://www.instagram.com/reel/ABC123/",
        "https://www.ft.com/not-instagram",
    ]
    handles = extract_instagram_handles(text, *urls)
    assert "earnovalab" in handles
    assert "pivot.creators" in handles
    assert "ali.coach" in handles
    assert "reel" not in {h.lower() for h in handles}
    assert "explore" not in {h.lower() for h in handles}


def test_handle_from_instagram_url_strict():
    assert handle_from_instagram_url("https://www.instagram.com/Saad_Siraj/") == "Saad_Siraj"
    assert handle_from_instagram_url("https://www.instagram.com/reels/foo/") is None
    assert normalize_handle("explore") is None


def test_discovery_prompt_includes_niche_and_locale():
    prompt = discovery_search_prompt(
        {
            "niche": "finance",
            "sub_niche": "side hustle",
            "target_audience": {"location": "Pakistan", "language": "Roman Urdu"},
        },
        current_year=2026,
    )
    assert "finance" in prompt
    assert "Pakistan" in prompt
    assert "Roman Urdu" in prompt
    assert "StarNgage" in prompt
    assert "https://www.instagram.com/USERNAME/" in prompt
