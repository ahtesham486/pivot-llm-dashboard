"""Tests for the Dec 4, 2026 v9 fix: rationale numbers, category and
limitations grounding, and a reel check that actually drops.

Live failure 1, run 05c0b478 (DB llm_calls, 4 failed engine_candidates
rows identical): path [], value_error, "Value error, Rationale contains
a number without an exact metric citation". validate_references requires
every number in the rationale to be an exact cited metric value, but the
model writes follower/play counts from memory; the initial, repair,
fallback initial and fallback repair all failed the same way. Fix:
strip uncited numbers from the rationale before validation (same
grounding family as the v3 references and v4 hashtags fixes) and tell
the candidates prompt to drop uncited numbers rather than writing them.

Live failure 2, same run (DB llm_calls, 4 failed engine_idea rows, four
different reasons): path ["category"] literal_error (model returned a
category outside the six allowed values, twice), path [] "Preserve the
selected recommendation category" (model changed the category), and
path ["limitations"] missing "Field required" (model omitted the field).
Fix: force the category to the selected recommendation's category from
the frozen request, and default a missing limitations field to [].

Live failure 3, same run (suggest 32.5 s, kept=2, dropped=0,
unverified=4): all 4 unverified reasons were identical ScrapeError "No
public reels were returned for this account" — apify.py raises that
error whenever zero reels survive, including when the duration filter
removes them all, so a clean [] return never happens and the v7 filter's
drop path never fired live. Fix: the reel check now requests limit=5
and retries once on exactly that error; a persistent empty result
returns [] (dropped), any other error still raises (unverified/kept).

Mocked LLM transport / mocked Apify only, never a live key.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.core.errors import ScrapeError
from app.schemas.audit import InfluencerSuggestions
from app.schemas.engine import CandidateBatch, EngineIdea
from app.services.llm import (
    LLMClient,
    ground_engine_idea_category,
    ground_rationale_numbers,
)
from app.services.pipeline import Pipeline, filter_handles_with_public_reels

EVIDENCE_ID = "57987d4a-64b6-42fa-a10a-92be4f5d9b3e"
NO_REELS = "No public reels were returned for this account"


def _mock_db():
    return Mock(
        commit=AsyncMock(),
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=Mock(all=Mock(return_value=[]))),
    )


def _response(body, model="gpt-4o-mini"):
    return {
        "choices": [
            {"message": {"content": json.dumps(body)}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        "model": model,
    }


# ---------------------------------------------------------------------------
# EngineIdea body (same valid shape as test_engine_idea_references_fix.py)
# ---------------------------------------------------------------------------


def _content(refs):
    return {
        "title": "Late to the Game",
        "angle": "Highlighting the urgency of learning online earning",
        "why_it_will_work": {
            "text": "Grounded in the supplied evidence.",
            "evidence": [EVIDENCE_ID],
        },
        "hook": "Stop scrolling — Late to the Game",
        "alternative_hooks": ["Hook two for this idea", "Hook three for this idea"],
        "script": [
            {
                "start_seconds": 0,
                "end_seconds": 3,
                "role": "hook",
                "text": "Stop scrolling — Late to the Game",
            },
            {
                "start_seconds": 3,
                "end_seconds": 12,
                "role": "body",
                "text": "Say the first step out loud and show it on screen as you do it.",
            },
            {
                "start_seconds": 12,
                "end_seconds": 20,
                "role": "payoff",
                "text": "Try it once today and note what changed.",
            },
            {
                "start_seconds": 20,
                "end_seconds": 24,
                "role": "cta",
                "text": "Follow for the next breakdown and comment your step.",
            },
        ],
        "shot_list": ["Face-to-camera opener"],
        "on_screen_text": ["Late to the Game"],
        "audio_music_suggestion": "Original speech",
        "cta": "Follow for the next breakdown.",
        "caption": "Late to the Game. Built from your own evidence.",
        "description": "Highlighting the urgency of learning online earning",
        "hashtags": [
            {"size": "big", "tags": ["#onlineearning"], "reasoning": "Reach"},
            {"size": "mid", "tags": ["#reels"], "reasoning": "Category"},
            {"size": "niche", "tags": ["#ownideas"], "reasoning": "Lane niche"},
        ],
        "best_posting_time_suggestion": "Post when your audience is usually active.",
        "estimated_duration_seconds": 24,
        "difficulty": "easy",
        "references": refs,
    }


def _engine_idea_body(category="topic", rationale="Grounded in the supplied evidence.",
                      citations=None, limitations="present"):
    body = {
        "format": "reel",
        "lane": "own",
        "objective": "both",
        "category": category,
        "rationale": rationale,
        "evidence": (
            citations if citations is not None else [{"source_id": EVIDENCE_ID}]
        ),
        "content": _content([EVIDENCE_ID]),
        "negative_reframe": None,
    }
    if limitations != "absent":
        body["limitations"] = ["No direct performance metrics available."]
    return body


def _engine_idea_data():
    return {
        "format": "reel",
        "lane": "own",
        "objective": "both",
        "evidence": [
            {"id": EVIDENCE_ID, "topic": "Online earning", "metrics": {"play_count": 11}},
        ],
        "selected_concept": {"category": "topic"},
    }


# ---------------------------------------------------------------------------
# CandidateBatch body
# ---------------------------------------------------------------------------


def _candidate(rationale, citations=None):
    return {
        "title": "Concept title",
        "angle": "A clear angle",
        "hook": "A hook line",
        "outline": ["First step", "Second step"],
        "cta": "Follow for more",
        "category": "topic",
        "rationale": rationale,
        "evidence": (
            citations
            if citations is not None
            else [{"source_id": EVIDENCE_ID, "metric": "play_count", "value": 11}]
        ),
        "negative_reframe": None,
        "fits": {
            "reel": "strong",
            "carousel": "acceptable",
            "static": "weak",
            "story": "strong",
        },
    }


def _candidates_data():
    return {
        "lane": "own",
        "evidence": [
            {"id": EVIDENCE_ID, "metrics": {"play_count": 11}},
        ],
    }


def _batch(*rationales):
    return {"lane": "own", "candidates": [_candidate(r) for r in rationales]}


# ---------------------------------------------------------------------------
# Fix 1 — rationale numbers
# ---------------------------------------------------------------------------


def test_grounding_strips_uncited_numbers_and_keeps_cited_ones():
    item = _candidate("Grew to 76175 followers with play count 11")
    assert ground_rationale_numbers(item) == 1
    assert item["rationale"] == "Grew to followers with play count 11"


def test_grounding_strips_comma_grouped_uncited_number_as_one_token():
    item = _candidate("Reached 76,175 views this week")
    assert ground_rationale_numbers(item) == 1
    assert "76,175" not in item["rationale"]
    assert item["rationale"] == "Reached views this week"


def test_grounding_leaves_rationale_with_only_cited_numbers_alone():
    item = _candidate("Play count 11 and nothing else")
    assert ground_rationale_numbers(item) == 0
    assert item["rationale"] == "Play count 11 and nothing else"


async def test_generate_candidates_with_uncited_number_validates_in_one_call(monkeypatch):
    # The exact live failure: rationale "76175 followers" failed
    # "Rationale contains a number without an exact metric citation"
    # on all 4 attempts (initial, repair, fallback, fallback repair).
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(
        side_effect=[
            _response(
                _batch(
                    "Grew to 76175 followers with play count 11",
                    "Play count 11 and steady growth",
                    "Play count 11 again",
                )
            )
        ]
    )
    result = await client.generate("engine_candidates", _candidates_data(), CandidateBatch)
    assert result.candidates[0].rationale == "Grew to followers with play count 11"
    assert "76175" not in result.candidates[0].rationale
    assert client.request.await_count == 1


async def test_generate_engine_idea_keeps_cited_number_untouched(monkeypatch):
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(
        side_effect=[
            _response(
                _engine_idea_body(
                    rationale="Play count 11 and steady growth",
                    citations=[{"source_id": EVIDENCE_ID, "metric": "play_count", "value": 11}],
                )
            )
        ]
    )
    result = await client.generate("engine_idea", _engine_idea_data(), EngineIdea)
    assert result.rationale == "Play count 11 and steady growth"
    assert client.request.await_count == 1


# ---------------------------------------------------------------------------
# Fix 2 — category + limitations
# ---------------------------------------------------------------------------


def test_grounding_forces_invalid_category_to_selected_one():
    parsed = _engine_idea_body(category="engagement")
    fixed = ground_engine_idea_category(parsed, _engine_idea_data())
    assert fixed == ["category"]
    assert parsed["category"] == "topic"


def test_grounding_defaults_missing_limitations_to_empty_list():
    parsed = _engine_idea_body(limitations="absent")
    fixed = ground_engine_idea_category(parsed, _engine_idea_data())
    assert fixed == ["limitations"]
    assert parsed["limitations"] == []


def test_grounding_leaves_category_alone_when_no_selected_concept():
    parsed = _engine_idea_body(category="engagement")
    assert ground_engine_idea_category(parsed, {"evidence": []}) == []
    assert parsed["category"] == "engagement"


async def test_generate_with_invalid_category_validates_in_one_call(monkeypatch):
    # The exact live failure: path ["category"], literal_error,
    # "Input should be 'hook', 'format', 'topic', 'timing', 'audio'
    # or 'negative'" — twice, on both models.
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(
        side_effect=[_response(_engine_idea_body(category="engagement"))]
    )
    result = await client.generate("engine_idea", _engine_idea_data(), EngineIdea)
    assert result.category == "topic"
    assert client.request.await_count == 1


async def test_generate_with_missing_limitations_validates_in_one_call(monkeypatch):
    # The exact live failure: path ["limitations"], missing,
    # "Field required".
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(
        side_effect=[_response(_engine_idea_body(limitations="absent"))]
    )
    result = await client.generate("engine_idea", _engine_idea_data(), EngineIdea)
    assert result.limitations == []
    assert client.request.await_count == 1


# ---------------------------------------------------------------------------
# Fix 3 — reel check actually drops
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return AsyncMock()

    async def __aexit__(self, *args):
        return False


class _FakeRedis:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value


def _reel_pipeline(monkeypatch, script):
    """Pipeline whose Apify reel check pops one scripted outcome per
    call for each handle: a list of reels, or an exception to raise."""
    calls = []

    async def _reels(self, username, limit=10, **kwargs):
        calls.append((username, limit))
        outcomes = script.get(username, [])
        outcome = outcomes.pop(0) if outcomes else []
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr("app.services.pipeline.ApifyService.get_recent_reels", _reels)
    monkeypatch.setattr("app.db.session.Session", _FakeSession)
    pipeline = object.__new__(Pipeline)
    pipeline.run = SimpleNamespace(id="reel-v9-test", user_id="synthetic-user")
    pipeline.db = AsyncMock()
    pipeline.redis = _FakeRedis()
    return pipeline, calls


async def test_reel_check_retries_no_reels_error_then_drops(monkeypatch):
    # The exact live failure: scrape() raises ScrapeError("No public
    # reels...") instead of returning [], so the filter never dropped.
    # First call raises, retry returns [] -> dropped, not unverified.
    pipeline, calls = _reel_pipeline(
        monkeypatch, {"ghostcoach": [ScrapeError(NO_REELS), []]}
    )
    result = await pipeline._reel_check("ghostcoach")
    assert result == []
    assert len(calls) == 2
    assert calls[0][1] == 5  # limit=5, not 1: one long reel no longer empties it
    assert pipeline._reel_check_retried == ["ghostcoach"]
    kept, dropped, unverified, _reasons = await filter_handles_with_public_reels(
        pipeline._reel_check, ["ghostcoach"]
    )
    assert dropped == ["ghostcoach"]
    assert unverified == []


async def test_reel_check_retry_recovers_when_second_call_finds_reels(monkeypatch):
    reel = Mock(shortcode="abc123")
    pipeline, calls = _reel_pipeline(
        monkeypatch, {"fitcoach": [ScrapeError(NO_REELS), [reel]]}
    )
    result = await pipeline._reel_check("fitcoach")
    assert result == [reel]
    assert len(calls) == 2
    kept, dropped, unverified, _reasons = await filter_handles_with_public_reels(
        pipeline._reel_check, ["fitcoach"]
    )
    # Second suggest uses the cache: zero live calls.
    assert kept == ["fitcoach"]
    assert dropped == [] and unverified == []
    assert len(calls) == 2


async def test_reel_check_other_error_still_unverified_without_retry(monkeypatch):
    pipeline, calls = _reel_pipeline(
        monkeypatch, {"fitcoach": [ScrapeError("Apify unavailable")]}
    )
    kept, dropped, unverified, reasons = await filter_handles_with_public_reels(
        pipeline._reel_check, ["fitcoach"]
    )
    assert unverified == ["fitcoach"]
    assert dropped == []
    assert reasons["fitcoach"].startswith("ScrapeError: ")
    assert len(calls) == 1  # no retry for a non-no-reels error
    assert getattr(pipeline, "_reel_check_retried", []) == []


class _RecordingLogger:
    def __init__(self):
        self.events = []

    def __getattr__(self, level):
        def _record(event, **kwargs):
            self.events.append((event, kwargs))

        return _record


async def test_suggest_logs_retried_handles_and_drops_them(monkeypatch):
    logger = _RecordingLogger()
    monkeypatch.setattr(
        "app.services.pipeline.structlog.get_logger",
        lambda *args, **kwargs: logger,
    )
    pipeline, calls = _reel_pipeline(
        monkeypatch,
        {
            "fitcoach": [[Mock(shortcode="abc123")]],
            "ghostcoach": [ScrapeError(NO_REELS), []],
        },
    )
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
            {"username": "fitcoach", "name": "Fit Coach", "reason": "Fitness", "relevance": 90},
            {"username": "ghostcoach", "name": "Ghost Coach", "reason": "Fitness", "relevance": 80},
        ]
    )
    result, warnings = await pipeline.suggest()
    assert [row["username"] for row in result["candidates"]] == ["fitcoach"]
    check_events = [
        kwargs for event, kwargs in logger.events if event == "suggest_reel_check"
    ]
    assert len(check_events) == 1
    assert check_events[0]["dropped_usernames"] == ["ghostcoach"]
    assert check_events[0]["retried_after_no_reels"] == ["ghostcoach"]


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


def test_prompts_name_the_new_rules():
    prompts = Path(__file__).resolve().parent.parent / "app" / "prompts"

    def _flat(name):
        # Prompt lines wrap mid-phrase; normalize whitespace first.
        return " ".join((prompts / name).read_text().split())

    candidates = _flat("engine_candidates.v1.md")
    assert "drop the number from the rationale rather than writing it" in candidates
    idea = _flat("engine_idea.v1.md")
    assert "category MUST be exactly the selected recommendation's category" in idea
    assert "an empty list is acceptable, omitting the field is not" in idea
    repair = _flat("repair.v1.md")
    assert "drop that number from the rationale rather than writing it" in repair
    assert "use exactly the selected recommendation's category" in repair
