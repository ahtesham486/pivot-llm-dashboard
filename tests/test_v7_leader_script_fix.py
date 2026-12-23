"""Tests for the Dec 4, 2026 v7 fix: only influencers with public reels are
shown, and script beats must carry all four roles.

Live failure 1, run de62df31 (DB llm_calls): suggest returned daveramsey,
the user selected him, bootstrap failed SCRAPE_ERROR "No public reels were
returned for this account", leader_content_analyzed=false — yet the Daily 3
leader card "Engaging Online Earning Tips" was generated from synthetic
placeholder evidence starter:leader:6cd51c09 (metric null, value null,
confidence low). Pipeline.suggest() never checked whether a handle has
public reels. Fix: verify each candidate handle with one metadata-only
Apify reel fetch (limit=1, no transcript) in parallel before ranking, drop
handles with zero public reels, and — second layer — never seed the
starter:leader placeholder when a leader was explicitly selected but has
no reels; the orchestrator blocks that lane visibly instead.

Live failure 2, same run (DB llm_calls, both failed engine_idea rows
identical): path [], value_error, "Script requires hook, body, payoff and
CTA". The validator requires all four roles in the script, the prompt
already names them, but the model still dropped a role on the
biggest-prompt lane and the repair failed the same way. Fix: ground known
synonym roles (outro -> cta, intro -> hook, main -> body, takeaway ->
payoff) before validation — same family as the v3 references and v4
hashtags fixes — and strengthen the prompt and repair note. No beat and
no beat text is ever invented.

Mocked LLM transport / mocked Apify only, never a live key.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from app.core.errors import AppError, ScrapeError
from app.schemas.audit import InfluencerSuggestions
from app.schemas.engine import EngineIdea
from app.services.generation import GenerationService
from app.services.llm import LLMClient, ground_engine_idea_script_roles
from app.services.pipeline import Pipeline

EVIDENCE_ID = "57987d4a-64b6-42fa-a10a-92be4f5d9b3e"


# ---------------------------------------------------------------------------
# Suggest: public-reel verification
# ---------------------------------------------------------------------------


def _suggest_pipeline(monkeypatch, reels_by_handle):
    """Pipeline with web search returning two handles and a mocked Apify
    reel check: reels_by_handle maps handle -> list of reels (empty = no
    public reels) or an exception to raise for that handle."""

    async def _reels(self, username, limit=10, **kwargs):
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
    pipeline.run = SimpleNamespace(id="suggest-v7-test", user_id="synthetic-user")
    pipeline.db = AsyncMock()
    pipeline.redis = AsyncMock()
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


async def test_suggest_keeps_handle_with_reels_and_drops_handle_without(monkeypatch):
    pipeline = _suggest_pipeline(
        monkeypatch,
        {"fitcoach": [Mock(shortcode="abc123")], "ghostcoach": []},
    )
    result, warnings = await pipeline.suggest()
    assert warnings == []
    assert [row["username"] for row in result["candidates"]] == ["fitcoach"]
    assert [row["username"] for row in result["analysis"]["suggestions"]] == [
        "fitcoach"
    ]
    # The ranker never saw the dropped handle.
    ranked = pipeline.llm.generate.await_args.args[1]["candidates"]
    assert [row["username"] for row in ranked] == ["fitcoach"]


async def test_suggest_returns_empty_with_warning_when_no_handle_has_reels(monkeypatch):
    pipeline = _suggest_pipeline(monkeypatch, {"fitcoach": [], "ghostcoach": []})
    result, warnings = await pipeline.suggest()
    assert result["candidates"] == []
    assert result["analysis"]["suggestions"] == []
    assert "LEADER_NO_PUBLIC_REELS" in warnings
    assert "No suggested influencer has public reels" in result["analysis"][
        "limitations"
    ][0]
    # The unfiltered list must never leak through, and the ranker must not
    # spend a call on handles that cannot be scraped.
    pipeline.llm.generate.assert_not_awaited()


async def test_suggest_keeps_handle_when_reel_check_fails(monkeypatch):
    # An Apify outage must not empty suggest: a failed check leaves the
    # handle unverified (kept), only a clean zero-reel result drops one.
    pipeline = _suggest_pipeline(
        monkeypatch,
        {
            "fitcoach": ScrapeError("Apify unavailable"),
            "ghostcoach": [],
        },
    )
    result, warnings = await pipeline.suggest()
    assert warnings == []
    assert [row["username"] for row in result["candidates"]] == ["fitcoach"]


# ---------------------------------------------------------------------------
# Leader lane: no synthetic placeholder when a leader is selected but
# has no reels
# ---------------------------------------------------------------------------


async def _leader_setup(harness, monkeypatch, *, selected):
    from tests.test_stage_one import setup

    client, factory, redis, headers, _ = await setup(harness, monkeypatch, [])
    async with factory() as db:
        from app.models.engine import CreatorProfile
        from app.models.entities import Influencer, Questionnaire, User

        user = await db.scalar(select(User))
        db.add(Questionnaire(user_id=user.id, data={"niche": "fitness"}))
        db.add(
            CreatorProfile(
                user_id=user.id, data={"content_areas": ["fitness", "coaching"]}
            )
        )
        if selected:
            db.add(
                Influencer(
                    user_id=user.id,
                    username="daveramsey",
                    profile={"username": "daveramsey", "_pivot_active": True},
                )
            )
        await db.commit()
        return factory, user.id


async def test_leader_lane_blocked_when_selected_leader_has_no_reels(harness, monkeypatch):
    factory, user_id = await _leader_setup(harness, monkeypatch, selected=True)
    async with factory() as db:
        gen = GenerationService(db, user_id)
        assert await gen.evidence("leader") == []
        assert gen.blocked_evidence_reasons["leader"] == "no_public_reels"


async def test_leader_placeholder_still_seeds_when_no_leader_selected(harness, monkeypatch):
    # v4 F090: placeholder seeding removed — no leader selected means an
    # honestly empty lane with a recorded reason, never fabricated evidence.
    factory, user_id = await _leader_setup(harness, monkeypatch, selected=False)
    async with factory() as db:
        gen = GenerationService(db, user_id)
        items = await gen.evidence("leader")
        assert items == []
        assert gen.blocked_evidence_reasons.get("leader")


# ---------------------------------------------------------------------------
# Script roles: synonym grounding
# ---------------------------------------------------------------------------


def _mock_db():
    return Mock(
        commit=AsyncMock(),
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=Mock(all=Mock(return_value=[]))),
    )


def _data():
    return {
        "format": "reel",
        "lane": "own",
        "objective": "both",
        "evidence": [{"id": EVIDENCE_ID, "topic": "Online earning"}],
    }


def _script(roles):
    # Four beats ending exactly at estimated_duration_seconds (24).
    windows = [(0, 3), (3, 12), (12, 20), (20, 24)]
    return [
        {
            "start_seconds": windows[index][0],
            "end_seconds": windows[index][1],
            "role": role,
            "text": f"Spoken lines for the {role} beat.",
        }
        for index, role in enumerate(roles)
    ]


def _content(roles):
    return {
        "title": "Late to the Game",
        "angle": "Highlighting the urgency of learning online earning",
        "why_it_will_work": {
            "text": "Grounded in the supplied evidence.",
            "evidence": [EVIDENCE_ID],
        },
        "hook": "Stop scrolling — Late to the Game",
        "alternative_hooks": ["Hook two for this idea", "Hook three for this idea"],
        "script": _script(roles),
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
        "references": [EVIDENCE_ID],
    }


def _engine_idea_body(roles):
    return {
        "format": "reel",
        "lane": "own",
        "objective": "both",
        "category": "topic",
        "rationale": "Grounded in the supplied evidence.",
        "evidence": [{"source_id": EVIDENCE_ID}],
        "content": _content(roles),
        "limitations": ["No direct performance metrics available."],
        "negative_reframe": None,
    }


def _response(body, model="gpt-4o-mini"):
    return {
        "choices": [
            {"message": {"content": json.dumps(body)}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        "model": model,
    }


def test_grounding_renames_outro_to_cta_and_leaves_complete_scripts_alone():
    parsed = _engine_idea_body(["hook", "body", "payoff", "outro"])
    renames = ground_engine_idea_script_roles(parsed)
    assert renames == [("outro", "cta")]
    assert [beat["role"] for beat in parsed["content"]["script"]] == [
        "hook",
        "body",
        "payoff",
        "cta",
    ]
    complete = _engine_idea_body(["hook", "body", "payoff", "cta"])
    assert ground_engine_idea_script_roles(complete) is None


def test_grounding_returns_none_when_a_role_is_genuinely_missing():
    # No synonym to rename: the output must fail honestly, not gain an
    # invented beat.
    parsed = _engine_idea_body(["hook", "body", "payoff"])
    assert ground_engine_idea_script_roles(parsed) is None
    assert [beat["role"] for beat in parsed["content"]["script"]] == [
        "hook",
        "body",
        "payoff",
    ]


async def test_generate_with_outro_beat_validates_in_one_call(monkeypatch):
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(
        side_effect=[_response(_engine_idea_body(["hook", "body", "payoff", "outro"]))]
    )
    result = await client.generate("engine_idea", _data(), EngineIdea)
    assert [beat["role"] for beat in result.content["script"]] == [
        "hook",
        "body",
        "payoff",
        "cta",
    ]
    assert client.request.await_count == 1


async def test_generate_with_missing_role_fails_honestly(monkeypatch):
    # The exact live failure: no beat is invented, so the call fails
    # validation (initial + one repair) and surfaces LLM_INVALID_OUTPUT
    # for the fallback path.
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    body = _engine_idea_body(["hook", "body", "payoff"])
    client.request = AsyncMock(side_effect=[_response(body), _response(body)])
    with pytest.raises(AppError) as excinfo:
        await client.generate("engine_idea", _data(), EngineIdea)
    assert excinfo.value.code == "LLM_INVALID_OUTPUT"
    assert client.request.await_count == 2


def test_engine_idea_prompt_requires_exactly_four_script_beats():
    prompt = (
        Path(__file__).resolve().parent.parent
        / "app"
        / "prompts"
        / "engine_idea.v1.md"
    ).read_text()
    assert "exactly four beats, one per role" in prompt
    assert "hook, body, payoff, cta" in prompt


def test_repair_prompt_names_script_roles():
    repair = (
        Path(__file__).resolve().parent.parent / "app" / "prompts" / "repair.v1.md"
    ).read_text()
    assert "If a validation failure names script roles" in repair
    assert "exactly four beats with roles hook, body, payoff and cta" in repair
