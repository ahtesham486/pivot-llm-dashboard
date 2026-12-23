import json
from unittest.mock import AsyncMock, Mock

import httpx
import respx

from app.core.config import get_settings
from app.schemas.audit import Recommendations
from app.services.llm import LLMClient


async def test_generate_commits_before_provider_wait(monkeypatch):
    order = []

    async def commit():
        order.append("commit")

    async def request(path, payload):
        order.append("request")
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "answer": "Use the saved reel.",
                                "recommendations": [
                                    {"text": "Keep the hook.", "evidence": ["reel-1"]}
                                ],
                                "limitations": ["Sample only."],
                            }
                        )
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    client = LLMClient(
        Mock(
            commit=AsyncMock(side_effect=commit),
            add=Mock(),
            scalar=AsyncMock(return_value=None),
            scalars=AsyncMock(return_value=Mock(all=Mock(return_value=[]))),
        ),
        "synthetic-user",
    )
    monkeypatch.setattr(client, "_models_for", lambda task: ["primary"])
    client.request = AsyncMock(side_effect=request)
    result = await client.generate("recommendations", {}, Recommendations)
    assert result.answer == "Use the saved reel."
    assert order[0] == "commit"
    assert order.index("request") > order.index("commit")


async def test_fallback_outage_does_not_retry_exhausted_invalid_output(monkeypatch):
    import pytest

    from app.core.errors import AppError

    client = LLMClient(
        Mock(
            commit=AsyncMock(),
            scalar=AsyncMock(return_value=None),
            scalars=AsyncMock(return_value=Mock(all=Mock(return_value=[]))),
        ),
        "synthetic-user",
    )
    monkeypatch.setattr(client, "_models_for", lambda task: ["primary", "fallback"])
    invalid = {"choices": [{"message": {"content": "{}"}}]}
    # New budget: 1 initial + 1 repair per model. Primary burns both on
    # invalid output, fallback fails transport once: 3 calls total, and
    # the exhausted validation still wins over the transport error.
    client.request = AsyncMock(
        side_effect=[invalid, invalid, AppError("LLM_UNAVAILABLE", "offline", 503)]
    )
    with pytest.raises(AppError) as error:
        await client.generate("recommendations", {}, Recommendations)
    assert error.value.code == "LLM_INVALID_OUTPUT"
    assert client.request.await_count == 3


@respx.mock
async def test_repair_preserves_reasoning_and_auth(monkeypatch):
    # respx mocks the transport, so proxy env is irrelevant here — but a
    # NO_PROXY containing bare IPv6 entries (this VM: "::1", "fd8b:...::1")
    # makes httpx 0.29 raise InvalidURL while *constructing* the shared
    # AsyncClient, before any mock is reached (documented sandbox issue in
    # CODEX-INSTRUCTIONS.md). Isolate from host proxy config and reset the
    # process-wide pooled client so it is rebuilt proxy-free, then dropped.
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
    from app.services.http_pool import close_http_client

    await close_http_client()
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_REASONING_ENABLED", "false")
    get_settings.cache_clear()
    reasoning = [{"type": "reasoning.encrypted", "data": "opaque"}]
    route = respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "bad", "reasoning_details": reasoning}}],
                    "usage": {"total_tokens": 5},
                },
            ),
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "answer": "Try a tutorial",
                                        "recommendations": [],
                                        "limitations": ["No history"],
                                    }
                                )
                            }
                        }
                    ]
                },
            ),
        ]
    )
    db = Mock(
        commit=AsyncMock(),
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=Mock(all=Mock(return_value=[]))),
    )
    result = await LLMClient(db, "u").generate("recommendations", {}, Recommendations)
    assert result.answer == "Try a tutorial"
    second = json.loads(route.calls[1].request.content)
    assert second["messages"][2]["reasoning_details"] == reasoning
    assert all(
        json.loads(call.request.content)["reasoning"] == {"enabled": False} for call in route.calls
    )
    assert "Validation issues:" in second["messages"][-1]["content"]
    assert all(call.request.headers["Authorization"] == "Bearer fake-key" for call in route.calls)
    assert db.add.call_count == 2
    await close_http_client()
    get_settings.cache_clear()


def test_structured_contract_requires_all_source_reels_and_typed_production_content():
    from app.schemas.audit import Analysis, ContentPiece
    from app.schemas.engine import EngineIdea
    from app.services.llm import output_contract

    analysis = output_contract(Analysis, {"reels": [{"shortcode": "A"}, {"shortcode": "B"}]})
    assert analysis["properties"]["reel_breakdowns"]["minItems"] == 2
    assert analysis["properties"]["reel_breakdowns"]["maxItems"] == 2
    assert analysis["$defs"]["ReelBreakdown"]["properties"]["shortcode"]["enum"] == ["A", "B"]
    package = output_contract(
        EngineIdea,
        {
            "content_schema": ContentPiece.model_json_schema(),
            "evidence": [{"id": "source-A"}, {"id": "source-B"}],
        },
    )
    assert package["properties"]["content"]["additionalProperties"] is False
    assert "script" in package["properties"]["content"]["required"]
    assert "Beat" in package["$defs"]
    assert package["$defs"]["Citation"]["properties"]["source_id"]["enum"] == [
        "source-A",
        "source-B",
    ]


def test_model_validation_rejects_invented_sources_and_draft_quotes_inside_repair_boundary():
    import pytest
    from pydantic import ValidationError

    from app.schemas.engine import DraftAssessment, EngineIdea
    from tests.test_pipeline import IDEA

    raw = {
        "lane": "own",
        "format": "reel",
        "objective": "both",
        "category": "topic",
        "rationale": "Observed mechanism",
        "evidence": [{"source_id": "invented"}],
        "content": IDEA,
        "limitations": [],
    }
    context = {
        "source": {
            "lane": "own",
            "format": "reel",
            "objective": "both",
            "evidence": [{"id": "actual", "metrics": {"views": 100}}],
        }
    }
    with pytest.raises(ValidationError):
        EngineIdea.model_validate(raw, context=context)
    draft = {
        "alignment": [
            {
                "element": "hook",
                "assigned_path": ["hook"],
                "assigned_quote": "Assigned hook",
                "draft_quote": "Invented dialogue",
                "verdict": "kept",
                "explanation": "Opening retained",
            }
        ],
        "kept": [],
        "changed": [],
        "omitted": [],
        "strengths": [],
        "fixes": [],
        "limitations": [],
    }
    with pytest.raises(ValidationError):
        DraftAssessment.model_validate(
            draft,
            context={
                "source": {
                    "assigned_brief": {"hook": "Assigned hook"},
                    "draft_transcript": "Different delivered speech",
                }
            },
        )
