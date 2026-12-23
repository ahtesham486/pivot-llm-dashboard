"""Tests for the Dec 4, 2026 v8 fix: the slow parts from the v7 live run.

Live failure 1, run 12:20-12:23 UTC: ingest batch took ~3 min instead of
~43 s. Three analysis calls finished by 12:21:00 (14-18 s each). The
fourth: gpt-4.1-mini, latency 125,183 ms, completion_tokens=8000,
finish_reason=length, cost $0.013561 — the model generated 8000 tokens
of nested JSON and was cut off mid-object (content tail is endless
closing braces). Its repair failed too (13.6 s); the fallback
gpt-4o-mini succeeded in 7.1 s on 2494 total tokens, so the same
analysis fits in ~600 completion tokens — the 8000-token output was
pure rambling. The Analysis schema's aggregate lists (themes,
hook_patterns, formats, strengths, weaknesses, recommendations,
limitations) had no size bound at all, and the prompt asked for them
with no caps. Fix: cap the lists in the prompt, and skip the repair
round when a call ends finish_reason=length (a repair re-sends the
broken output and cannot fix a truncation) — go straight to fallback.

Live failure 2, same run: SUGGEST took 41.05 s (v6: 8.62 s). The v7
reel check took ~34 s and verified only 1 of 4 handles; 3 came back
unverified (coachlegendary, oliviapalermo, daveramsey) with no reason
logged, so daveramsey was suggested again as unverified. Fix: log the
failure reason per handle, cache reel-check outcomes per handle in
Redis for 24 h so repeat suggests skip Apify entirely, and bound the
per-handle check at 40 s (a healthy metadata-only fetch took ~10-30 s
live). The reel actor stays the only check: the profile actor is a
full actor run too, and the Instagram Graph API only covers the
connected user's own account.

Mocked LLM transport / mocked Apify / fake Redis only, never a live key.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.core.errors import ScrapeError
from app.schemas.audit import Analysis, InfluencerSuggestions
from app.services.llm import LLMClient
from app.services.pipeline import (
    SUGGEST_REEL_CHECK_CACHE_TTL_SECONDS,
    SUGGEST_REEL_CHECK_TIMEOUT_SECONDS,
    Pipeline,
    _reel_check_cache_key,
    filter_handles_with_public_reels,
)

ANALYSIS_BODY = {
    "detected_language": "English",
    "reel_breakdowns": [],
    "themes": [{"text": "Short theme", "evidence": ["ev-1"]}],
    "hook_patterns": [],
    "formats": [],
    "strengths": [],
    "weaknesses": [],
    "recommendations": [],
    "limitations": [],
}


def _mock_db():
    return Mock(
        commit=AsyncMock(),
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=Mock(all=Mock(return_value=[]))),
    )


def _response(content, *, model="gpt-4.1-mini", finish_reason="stop", completion=600):
    return {
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": 1900,
            "completion_tokens": completion,
            "total_tokens": 1900 + completion,
        },
        "model": model,
    }


class _RecordingLogger:
    def __init__(self):
        self.events = []

    def info(self, event, **kwargs):
        self.events.append((event, kwargs))

    def warning(self, event, **kwargs):
        self.events.append((event, kwargs))

    def error(self, event, **kwargs):
        self.events.append((event, kwargs))

    def debug(self, event, **kwargs):
        self.events.append((event, kwargs))


# ---------------------------------------------------------------------------
# Fix 1: truncated output skips the repair round and goes to fallback
# ---------------------------------------------------------------------------


async def test_truncated_analysis_goes_straight_to_fallback_without_repair(
    monkeypatch,
):
    logger = _RecordingLogger()
    monkeypatch.setattr(
        "app.services.llm.structlog.get_logger", lambda *args, **kwargs: logger
    )
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(
        client, "_models_for", lambda task: ["gpt-4.1-mini", "gpt-4o-mini"]
    )
    truncated = _response(
        '{"detected_language": "English", "themes": [{"text": "x',
        finish_reason="length",
        completion=8000,
    )
    valid = _response(json.dumps(ANALYSIS_BODY), model="gpt-4o-mini")
    client.request = AsyncMock(side_effect=[truncated, valid])
    result = await client.generate("analysis", {}, Analysis)
    assert isinstance(result, Analysis)
    assert result.detected_language == "English"
    # Exactly two calls: primary (truncated) then fallback. No repair call
    # in between — the old code spent a third call re-sending the broken
    # 8000-token output, and live it failed too.
    assert client.request.await_count == 2
    first_model = client.request.await_args_list[0].args[1]["model"]
    second_model = client.request.await_args_list[1].args[1]["model"]
    assert first_model == "gpt-4.1-mini"
    assert second_model == "gpt-4o-mini"
    truncated_events = [
        kwargs
        for event, kwargs in logger.events
        if event == "output_truncated"
    ]
    assert len(truncated_events) == 1
    assert truncated_events[0]["task"] == "analysis"
    assert truncated_events[0]["model"] == "gpt-4.1-mini"
    assert truncated_events[0]["completion_tokens"] == 8000


async def test_non_length_validation_failure_still_gets_one_repair(monkeypatch):
    logger = _RecordingLogger()
    monkeypatch.setattr(
        "app.services.llm.structlog.get_logger", lambda *args, **kwargs: logger
    )
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4.1-mini"])
    broken = _response("not json at all", finish_reason="stop")
    valid = _response(json.dumps(ANALYSIS_BODY))
    client.request = AsyncMock(side_effect=[broken, valid])
    result = await client.generate("analysis", {}, Analysis)
    assert isinstance(result, Analysis)
    # Initial + exactly one repair on the same model; the length
    # fast-path must not swallow ordinary validation failures.
    assert client.request.await_count == 2
    assert all(
        call.args[1]["model"] == "gpt-4.1-mini"
        for call in client.request.await_args_list
    )
    assert not any(event == "output_truncated" for event, _ in logger.events)


def test_analysis_prompt_caps_aggregate_lists():
    from pathlib import Path

    text = (Path("app/prompts/analysis.v1.md")).read_text(encoding="utf-8")
    assert "at most 5 items" in text
    assert "at most 5 limitations" in text
    assert "well under 2000 completion tokens" in text


# ---------------------------------------------------------------------------
# Fix 2: reel check logs reasons, caches per handle, still drops clean zero
# ---------------------------------------------------------------------------


class _FakeRedis:
    """Dict-backed Redis stand-in; get returns bytes like the real client."""

    def __init__(self):
        self.store = {}

    async def get(self, key):
        value = self.store.get(key)
        return value.encode() if isinstance(value, str) else value

    async def set(self, key, value, ex=None):
        self.store[key] = value if isinstance(value, str) else value.decode()


def _suggest_pipeline_v8(monkeypatch, reels_by_handle, redis, calls=None):
    """Pipeline with web search returning two handles and a mocked Apify
    reel check, sharing the given fake Redis so cache behaviour is
    observable. reels_by_handle maps handle -> list of reels (empty = no
    public reels) or an exception to raise for that handle."""

    async def _reels(self, username, limit=10, **kwargs):
        if calls is not None:
            calls.append(username)
        outcome = reels_by_handle.get(username, [])
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(
        "app.services.pipeline.ApifyService.get_recent_reels", _reels
    )

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return AsyncMock()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("app.db.session.Session", _FakeSession)
    pipeline = object.__new__(Pipeline)
    pipeline.run = SimpleNamespace(id="suggest-v8-test", user_id="synthetic-user")
    pipeline.db = AsyncMock()
    pipeline.redis = redis
    pipeline.scraper = AsyncMock()
    pipeline.questionnaire = AsyncMock(return_value=({"niche": "fitness"}, []))
    pipeline.llm = AsyncMock()
    pipeline.llm.web_search.return_value = {
        "text": "Try @fitcoach and @ghostcoach",
        "urls": [
            "https://www.instagram.com/fitcoach/",
            "https://www.instagram.com/ghostcoach/",
        ],
    }
    pipeline.llm.generate.return_value = InfluencerSuggestions(
        suggestions=[
            {
                "username": "fitcoach",
                "name": "Fit Coach",
                "reason": "Fitness content",
                "relevance": 90,
            },
            {
                "username": "ghostcoach",
                "name": "Ghost Coach",
                "reason": "Fitness content",
                "relevance": 80,
            },
        ]
    )
    return pipeline


def test_reel_check_timeout_is_bounded_above_healthy_range():
    # Healthy metadata-only fetches took ~10-30 s live; 40 s keeps
    # headroom for a healthy slow check while cutting a stalled actor
    # run 20 s earlier than the old 60 s bound.
    assert SUGGEST_REEL_CHECK_TIMEOUT_SECONDS == 40
    assert SUGGEST_REEL_CHECK_CACHE_TTL_SECONDS == 24 * 3600


async def test_failed_reel_check_logs_reason_and_keeps_handle(monkeypatch):
    logger = _RecordingLogger()
    monkeypatch.setattr(
        "app.services.pipeline.structlog.get_logger",
        lambda *args, **kwargs: logger,
    )
    pipeline = _suggest_pipeline_v8(
        monkeypatch,
        {"fitcoach": ScrapeError("Apify unavailable"), "ghostcoach": []},
        _FakeRedis(),
    )
    result, warnings = await pipeline.suggest()
    assert warnings == []
    assert [row["username"] for row in result["candidates"]] == ["fitcoach"]
    check_events = [
        kwargs for event, kwargs in logger.events if event == "suggest_reel_check"
    ]
    assert len(check_events) == 1
    reasons = check_events[0]["unverified_reasons"]
    assert reasons["fitcoach"].startswith("ScrapeError: ")
    assert "Apify unavailable" in reasons["fitcoach"]
    assert "Traceback" not in json.dumps(reasons)


async def test_repeat_suggest_uses_cache_and_makes_zero_apify_calls(monkeypatch):
    redis = _FakeRedis()
    calls = []
    pipeline = _suggest_pipeline_v8(
        monkeypatch,
        {"fitcoach": [Mock(shortcode="abc123")], "ghostcoach": []},
        redis,
        calls,
    )
    result, _ = await pipeline.suggest()
    assert [row["username"] for row in result["candidates"]] == ["fitcoach"]
    assert sorted(calls) == ["fitcoach", "ghostcoach"]
    # Second suggest, same Redis: both outcomes are cached, so no live
    # Apify call at all — the v7 run paid ~34 s here.
    pipeline2 = _suggest_pipeline_v8(
        monkeypatch,
        {"fitcoach": [Mock(shortcode="abc123")], "ghostcoach": []},
        redis,
        calls,
    )
    result2, _ = await pipeline2.suggest()
    assert [row["username"] for row in result2["candidates"]] == ["fitcoach"]
    assert sorted(calls) == ["fitcoach", "ghostcoach"]


async def test_cached_false_drops_handle_without_live_call(monkeypatch):
    redis = _FakeRedis()
    redis.store[_reel_check_cache_key("ghostcoach")] = json.dumps(
        {"has_reels": False, "checked_at": "2026-12-04T12:00:00+00:00"}
    )
    calls = []
    pipeline = _suggest_pipeline_v8(
        monkeypatch,
        {"fitcoach": [Mock(shortcode="abc123")], "ghostcoach": []},
        redis,
        calls,
    )
    result, _ = await pipeline.suggest()
    assert [row["username"] for row in result["candidates"]] == ["fitcoach"]
    # Only the uncached handle was live-checked.
    assert calls == ["fitcoach"]


async def test_filter_still_drops_clean_zero_reel_handles():
    async def check(handle):
        return [Mock(shortcode="x")] if handle == "realcoach" else []

    kept, dropped, unverified, reasons = await filter_handles_with_public_reels(
        check, ["realcoach", "ghostcoach"]
    )
    assert kept == ["realcoach"]
    assert dropped == ["ghostcoach"]
    assert unverified == []
    assert reasons == {}


async def test_filter_marks_timeout_and_error_with_reason():
    async def slow(handle):
        import asyncio

        await asyncio.sleep(5)

    kept, dropped, unverified, reasons = await filter_handles_with_public_reels(
        slow, ["slowcoach"], timeout_seconds=0.05
    )
    assert kept == []
    assert dropped == []
    assert unverified == ["slowcoach"]
    assert reasons["slowcoach"].startswith("TimeoutError: ")

    async def failing(handle):
        raise ScrapeError("boom")

    _, _, unverified2, reasons2 = await filter_handles_with_public_reels(
        failing, ["badcoach"]
    )
    assert unverified2 == ["badcoach"]
    assert reasons2["badcoach"] == "ScrapeError: boom"
