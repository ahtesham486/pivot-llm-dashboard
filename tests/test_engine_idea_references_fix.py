"""Tests for the Dec 4, 2026 v3 fix: engine_idea content.references = [].

Live failure, job 6fca8083 (DB llm_calls): 11 of 12 engine_idea calls
failed with path ["references"], type "too_short", "List should have at
least 1 item after validation, not 0". The model returns
content.references = [], and ContentPiece.references has min_length=1.
Validation runs inside llm.generate BEFORE generation.py overwrites
references from the evidence citations, and the prompt never told the
model references must be non-empty — so the repair failed identically
every time and the job fell back to the deterministic starter card.
The fix grounds references from the frozen evidence before validation
(same pattern as the creator_identity grounding), tells the prompt and
the repair note to fill references, and makes the starter fallback
script actionable instead of generic.

Mocked LLM transport only, never a live key — same pattern as
tests/test_llm_optimized.py.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from app.schemas.engine import EngineIdea
from app.services.generation import GenerationService
from app.services.llm import LLMClient, ground_engine_idea_references

EVIDENCE_ID = "57987d4a-64b6-42fa-a10a-92be4f5d9b3e"
EVIDENCE_ID_2 = "9c1b211c-c6e8-4f33-bcc3-27e9b9b0c95c"
INVENTED_ID = "00000000-0000-0000-0000-000000000000"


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


def _engine_idea_body(refs, citations=None):
    return {
        "format": "reel",
        "lane": "own",
        "objective": "both",
        "category": "topic",
        "rationale": "Grounded in the supplied evidence.",
        "evidence": (
            citations if citations is not None else [{"source_id": EVIDENCE_ID}]
        ),
        "content": _content(refs),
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


def test_grounding_fills_empty_references_from_cited_evidence():
    parsed = _engine_idea_body([])
    filled = ground_engine_idea_references(parsed, _data())
    assert filled == [EVIDENCE_ID]


def test_grounding_replaces_invented_reference_id():
    parsed = _engine_idea_body(
        [INVENTED_ID], citations=[{"source_id": EVIDENCE_ID_2}]
    )
    filled = ground_engine_idea_references(parsed, _data())
    assert filled == [EVIDENCE_ID_2]


def test_grounding_leaves_grounded_references_alone():
    parsed = _engine_idea_body([EVIDENCE_ID_2])
    assert ground_engine_idea_references(parsed, _data()) is None


async def test_generate_with_empty_references_validates_and_fills(monkeypatch):
    # The exact live failure: content.references = [] used to raise
    # "List should have at least 1 item after validation, not 0".
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(
        side_effect=[_response(_engine_idea_body([]))]
    )
    result = await client.generate("engine_idea", _data(), EngineIdea)
    assert result.content["references"] == [EVIDENCE_ID]
    assert client.request.await_count == 1


async def test_generate_with_invented_reference_replaces_it(monkeypatch):
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(
        side_effect=[
            _response(
                _engine_idea_body(
                    [INVENTED_ID], citations=[{"source_id": EVIDENCE_ID_2}]
                )
            )
        ]
    )
    result = await client.generate("engine_idea", _data(), EngineIdea)
    assert result.content["references"] == [EVIDENCE_ID_2]
    assert INVENTED_ID not in result.content["references"]


def test_engine_idea_prompt_requires_non_empty_references():
    prompt = (
        Path(__file__).resolve().parent.parent
        / "app"
        / "prompts"
        / "engine_idea.v1.md"
    ).read_text()
    assert "content.references MUST contain at least one exact evidence[].id" in prompt
    assert "never return an empty references list" in prompt
    assert "full word-for-word spoken lines" in prompt


def test_fallback_reel_script_is_actionable():
    gen = GenerationService(Mock(), "synthetic-user")
    evidence = [{"id": EVIDENCE_ID, "topic": "Late to the Game"}]
    idea = gen._fallback_idea("own", "reel", "both", evidence)
    script = idea["content"]["script"]
    assert [beat["role"] for beat in script] == ["hook", "body", "payoff", "cta"]
    assert script[0]["start_seconds"] == 0 and script[0]["end_seconds"] == 3
    assert script[-1]["end_seconds"] == idea["content"]["estimated_duration_seconds"] == 24
    body = next(beat for beat in script if beat["role"] == "body")
    assert len(body["text"]) > 40
    assert "say the first step" in body["text"].lower()
    assert len(idea["content"]["shot_list"]) == 4
    assert len(idea["content"]["on_screen_text"]) == 4
    assert idea["content"]["references"] == [EVIDENCE_ID]
