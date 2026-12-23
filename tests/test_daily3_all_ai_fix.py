"""Tests for the Dec 4, 2026 v4 fix: own-lane card wrongly labelled starter
+ missing hashtag groups.

Live failure, job c5283284 (DB llm_calls, all 5 failed engine_idea rows
identical): path [], type "value_error", "Value error, Include big, mid
and niche hashtag groups". ContentPiece's script_timing validator requires
the hashtag group sizes to be exactly {"big", "mid", "niche"}, but the
engine_idea prompt NEVER mentions hashtags, so gpt-4o-mini often returns
only two groups or a duplicated size; the repair fixed it 2 of 3 times and
the fallback model fixed the last lane — 5 of 8 engine_idea calls wasted.
The earlier cross-lane-references guess for this run was disproven by that
DB query: the failed calls' references each held one grounded id.

The same run's own card "The Mountain Metaphor" IS a real AI-generated
card (mountain-metaphor rationale, 4 own evidence sources, specific beats
and shots), but it carried starter=true and the starter label only because
generate() copied payload["starter"] — True whenever the own lane has no
qualified_positive evidence — onto every successful AI card. The user wants
all 3 Daily 3 cards to be AI cards (own profile / influencer / trend), so
the starter badge must mean "deterministic fallback template" only.

The fix re-groups the model's own hashtag tags into exactly big/mid/niche
before validation (same grounding pattern as the DNA and references fixes),
tells the prompt and the repair note the three-group rule, and makes
generate() label only the deterministic fallback as starter. Validators are
NOT changed. The v3 empty-references fill stays untouched.

Mocked LLM transport / harness DB only, never a live key — same pattern as
tests/test_engine_idea_references_fix.py and tests/test_daily3_fix.py.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.errors import AppError
from app.models.entities import User
from app.schemas.engine import EngineIdea
from app.services.generation import GenerationService
from app.services.llm import (
    LLMClient,
    ground_engine_idea_hashtags,
)

EVIDENCE_ID = "57987d4a-64b6-42fa-a10a-92be4f5d9b3e"
EVIDENCE_ID_2 = "9c1b211c-c6e8-4f33-bcc3-27e9b9b0c95c"

THREE_GROUPS = [
    {"size": "big", "tags": ["#onlineearning", "#makemoneyonline"], "reasoning": "Reach"},
    {"size": "mid", "tags": ["#reels", "#sidehustle"], "reasoning": "Category"},
    {"size": "niche", "tags": ["#ownideas"], "reasoning": "Lane niche"},
]

# The exact live shape: only two groups, no "mid".
TWO_GROUPS = [
    {"size": "big", "tags": ["#onlineearning", "#makemoneyonline", "#workfromhome"], "reasoning": "Reach"},
    {"size": "niche", "tags": ["#ownideas", "#studentearning"], "reasoning": "Lane niche"},
]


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
        "evidence": [
            {"id": EVIDENCE_ID, "topic": "Online earning"},
            {"id": EVIDENCE_ID_2, "topic": "Online earning"},
        ],
    }


def _content(hashtags):
    return {
        "title": "The Mountain Metaphor",
        "angle": "Heading towards the mountains instead of earning online",
        "why_it_will_work": {
            "text": "Grounded in the supplied evidence.",
            "evidence": [EVIDENCE_ID],
        },
        "hook": "Are you heading towards the mountains instead of earning online?",
        "alternative_hooks": ["Hook two for this idea", "Hook three for this idea"],
        "script": [
            {
                "start_seconds": 0,
                "end_seconds": 3,
                "role": "hook",
                "text": "Are you heading towards the mountains instead of earning online?",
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
        "on_screen_text": ["The Mountain Metaphor"],
        "audio_music_suggestion": "Original speech",
        "cta": "Follow for the next breakdown.",
        "caption": "The Mountain Metaphor. Built from your own evidence.",
        "description": "Heading towards the mountains instead of earning online",
        "hashtags": hashtags,
        "best_posting_time_suggestion": "Post when your audience is usually active.",
        "estimated_duration_seconds": 24,
        "difficulty": "easy",
        "references": [EVIDENCE_ID],
    }


def _engine_idea_body(hashtags, citations=None):
    return {
        "format": "reel",
        "lane": "own",
        "objective": "both",
        "category": "topic",
        "rationale": "Grounded in the supplied evidence.",
        "evidence": (
            citations if citations is not None else [{"source_id": EVIDENCE_ID}]
        ),
        "content": _content(hashtags),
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


def test_grounding_regroups_two_groups_into_three():
    parsed = _engine_idea_body([dict(g) for g in TWO_GROUPS])
    rebuilt = ground_engine_idea_hashtags(parsed)
    assert rebuilt is not None
    assert [g["size"] for g in rebuilt] == ["big", "mid", "niche"]
    assert [tag for g in rebuilt for tag in g["tags"]] == [
        "#onlineearning",
        "#makemoneyonline",
        "#workfromhome",
        "#ownideas",
        "#studentearning",
    ]
    assert all(g["tags"] for g in rebuilt)


def test_grounding_leaves_exact_three_groups_alone():
    parsed = _engine_idea_body([dict(g) for g in THREE_GROUPS])
    assert ground_engine_idea_hashtags(parsed) is None


def test_grounding_does_not_invent_tags_when_too_few():
    parsed = _engine_idea_body(
        [{"size": "big", "tags": ["#onlineearning"], "reasoning": "Reach"}]
    )
    assert ground_engine_idea_hashtags(parsed) is None
    parsed = _engine_idea_body([{"size": "big", "tags": [], "reasoning": "Reach"}])
    assert ground_engine_idea_hashtags(parsed) is None


async def test_generate_with_two_hashtag_groups_validates_in_one_call(monkeypatch):
    # The exact live failure: only big + niche groups used to raise
    # "Include big, mid and niche hashtag groups" and burn a repair.
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(
        side_effect=[_response(_engine_idea_body([dict(g) for g in TWO_GROUPS]))]
    )
    result = await client.generate("engine_idea", _data(), EngineIdea)
    assert [g["size"] for g in result.content["hashtags"]] == ["big", "mid", "niche"]
    assert [tag for g in result.content["hashtags"] for tag in g["tags"]] == [
        "#onlineearning",
        "#makemoneyonline",
        "#workfromhome",
        "#ownideas",
        "#studentearning",
    ]
    assert client.request.await_count == 1


async def test_generate_with_three_hashtag_groups_passes_untouched(monkeypatch):
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(
        side_effect=[_response(_engine_idea_body([dict(g) for g in THREE_GROUPS]))]
    )
    result = await client.generate("engine_idea", _data(), EngineIdea)
    assert [g["size"] for g in result.content["hashtags"]] == ["big", "mid", "niche"]
    assert result.content["hashtags"][0]["tags"] == ["#onlineearning", "#makemoneyonline"]
    assert client.request.await_count == 1


async def test_generate_with_too_few_hashtag_tags_fails_honestly(monkeypatch):
    # No tags are invented: the call must fail validation (initial +
    # one repair) and surface LLM_INVALID_OUTPUT for the fallback path.
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    body = _engine_idea_body(
        [{"size": "big", "tags": ["#onlineearning"], "reasoning": "Reach"}]
    )
    client.request = AsyncMock(side_effect=[_response(body), _response(body)])
    with pytest.raises(AppError) as excinfo:
        await client.generate("engine_idea", _data(), EngineIdea)
    assert excinfo.value.code == "LLM_INVALID_OUTPUT"
    assert client.request.await_count == 2


def test_engine_idea_prompt_names_the_three_hashtag_groups():
    prompt = (
        Path(__file__).resolve().parent.parent
        / "app"
        / "prompts"
        / "engine_idea.v1.md"
    ).read_text()
    assert 'content.hashtags MUST be exactly three groups with sizes "big", "mid" and "niche"' in prompt
    assert "never duplicate a size" in prompt


def test_repair_prompt_names_hashtag_groups():
    prompt = (
        Path(__file__).resolve().parent.parent
        / "app"
        / "prompts"
        / "repair.v1.md"
    ).read_text()
    assert "return exactly three groups big, mid and niche" in prompt


async def test_generate_own_ai_card_is_not_labelled_starter(harness, monkeypatch):
    # Own evidence has no qualified_positive item, so payload["starter"]
    # is True — but a successful AI card must still not carry the badge.
    _, factory, _ = harness
    async with factory() as db:
        user = User(username="daily3-all-ai")
        db.add(user)
        await db.commit()
        user_id = user.id
    evidence = [
        {
            "id": EVIDENCE_ID,
            "topic": "Online earning",
            "format": "reel",
            "qualification": "observed_sample_not_proven_pattern",
            "caption": "Online earning through simple tasks",
        },
        {
            "id": EVIDENCE_ID_2,
            "topic": "Online earning",
            "format": "reel",
            "qualification": "observed_sample_not_proven_pattern",
            "caption": "Students earning without skills",
        },
    ]
    idea = EngineIdea.model_validate(
        _engine_idea_body(
            [dict(g) for g in THREE_GROUPS],
            citations=[{"source_id": EVIDENCE_ID}],
        ),
        context={"source": _data()},
    )
    async with factory() as db:
        gen = GenerationService(db, user_id)
        gen.learning_prompt_context = AsyncMock(return_value={})
        gen.llm.generate = AsyncMock(return_value=idea)
        monkeypatch.setattr(
            "app.services.identity.enforce_subjects",
            AsyncMock(
                return_value={
                    "screening": "source_quoted_subject_inventory",
                    "mentions": [],
                    "risk_overlays": [],
                    "uncertainty": True,
                    "guarantee": False,
                }
            ),
        )
        result = await gen.generate("own", "reel", frozen_evidence=evidence)
    assert result["lane"] == "own"
    assert result["starter"] is False
    assert "starter_label" not in result


def test_fallback_idea_still_labelled_starter():
    gen = GenerationService(Mock(), "synthetic-user")
    evidence = [{"id": EVIDENCE_ID, "topic": "The Mountain Metaphor"}]
    idea = gen._fallback_idea("own", "reel", "both", evidence)
    assert idea["starter"] is True
    assert idea["starter_label"] == "Starter pack"
