"""Tests for the Dec 4, 2026 optimization: real cost logging, per-task
caps, temperature 0, compact repair, one fallback, evidence compaction,
and stage-based job progress.

These tests use a mocked LLM transport (AsyncMock on client.request),
never a live key — the same pattern as test_llm.py's first test. They
deliberately avoid respx: the sandbox sets HTTP_PROXY/HTTPS_PROXY and
the respx-based repair test already fails on the untouched repo in
this environment for that reason (pre-existing, environmental).
"""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.models.entities import AuditRun, User
from app.schemas.audit import Recommendations
from app.services.llm import LLMClient, _is_reasoning_model
from app.services.llm_payload import compact_evidence_payload
from app.services.llm_pricing import cost_usd, max_completion_tokens_for
from app.workers.jobs import _set_step_progress
from tests.conftest import register

VALID_BODY = {
    "answer": "Try a tutorial",
    "recommendations": [],
    "limitations": ["No history"],
}


def _mock_db():
    return Mock(
        commit=AsyncMock(),
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(return_value=Mock(all=Mock(return_value=[]))),
    )


def _valid_response(model="gpt-4o-mini"):
    return {
        "choices": [
            {
                "message": {"content": json.dumps(VALID_BODY)},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        "model": model,
    }


def test_pricing_costs_are_real_usd():
    # 10k prompt + 2k completion on gpt-4.1-mini: 0.0040 + 0.0032.
    assert cost_usd("gpt-4.1-mini", 10_000, 2_000) == pytest.approx(0.0072)
    assert cost_usd("gpt-4o-mini", 1_000_000, 1_000_000) == pytest.approx(0.75)
    assert cost_usd("gpt-5.4-mini", 1_000_000, 0) == pytest.approx(0.75)
    # Unknown models stay None on purpose — a made-up price is worse.
    assert cost_usd("unknown-model-xyz", 100, 100) is None


def test_per_task_caps():
    assert max_completion_tokens_for("engine_idea") == 12000
    assert max_completion_tokens_for("subject_audit") == 3000
    assert max_completion_tokens_for("memory") == 2000
    # Unlisted tasks keep the old shared 8000 cap; they do not halve.
    assert max_completion_tokens_for("weekly_strategy") == 8000
    assert max_completion_tokens_for("something_new") == 8000


def test_reasoning_models_skip_temperature():
    assert _is_reasoning_model("gpt-5-mini") is True
    assert _is_reasoning_model("gpt-5.4-mini") is True
    assert _is_reasoning_model("gpt-4.1-mini") is False
    assert _is_reasoning_model("gpt-4o-mini") is False


def test_evidence_compaction_trims_text_keeps_ids_and_metrics():
    data = {
        "evidence": [
            {
                "id": "ev-1",
                "caption": "x" * 2000,
                "transcript": "y" * 5000,
                "topic": "t" * 500,
                "metrics": {
                    "view_count": 123,
                    "likes_count": 5,
                    "observed_percentile": 80,
                    "weird_key": 9,
                },
                "qualification": "qualified_positive",
                "pattern_guard": {"pattern_id": "p1"},
                "content_observations": ["o" * 400] * 8,
            }
        ]
    }
    out = compact_evidence_payload(data)
    item = out["evidence"][0]
    assert len(item["caption"]) <= 501
    assert len(item["transcript"]) <= 801
    assert item["id"] == "ev-1"
    assert item["qualification"] == "qualified_positive"
    assert item["pattern_guard"] == {"pattern_id": "p1"}
    assert item["metrics"] == {
        "view_count": 123,
        "likes_count": 5,
        "observed_percentile": 80,
    }
    assert len(item["content_observations"]) == 5
    # The original payload is untouched (deepcopy).
    assert len(data["evidence"][0]["caption"]) == 2000


async def test_generate_sets_temperature_zero_and_per_task_cap(monkeypatch):
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-4o-mini"])
    client.request = AsyncMock(side_effect=[_valid_response()])
    result = await client.generate("recommendations", {}, Recommendations)
    assert result.answer == "Try a tutorial"
    payload = client.request.await_args.args[1]
    assert payload["temperature"] == 0
    assert payload["max_completion_tokens"] == 8000
    assert "max_tokens" not in payload
    # Real cost on the logged row: 100 prompt + 50 completion on gpt-4o-mini.
    call = client.db.add.call_args[0][0]
    assert call.usage["cost"] == pytest.approx(0.000045)
    assert call.usage["finish_reason"] == "stop"
    assert call.success is True


async def test_generate_omits_temperature_for_reasoning_models(monkeypatch):
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["gpt-5-mini"])
    client.request = AsyncMock(side_effect=[_valid_response("gpt-5-mini")])
    result = await client.generate("recommendations", {}, Recommendations)
    assert result.answer == "Try a tutorial"
    payload = client.request.await_args.args[1]
    assert "temperature" not in payload
    call = client.db.add.call_args[0][0]
    assert call.usage["cost"] == pytest.approx(0.000125)


async def test_compact_repair_keeps_reasoning_and_sends_tail_only(monkeypatch):
    reasoning = [{"type": "reasoning.encrypted", "data": "opaque"}]
    broken = "x" * 5000
    invalid = {
        "choices": [{"message": {"content": broken, "reasoning_details": reasoning}}],
        "usage": {"total_tokens": 5},
    }
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["primary"])
    client.request = AsyncMock(side_effect=[invalid, _valid_response()])
    result = await client.generate("recommendations", {}, Recommendations)
    assert result.answer == "Try a tutorial"
    assert client.request.await_count == 2
    messages = client.request.await_args.args[1]["messages"]
    assert messages[2]["role"] == "assistant"
    assert messages[2]["reasoning_details"] == reasoning
    assert "Previous output withheld" in messages[2]["content"]
    assert len(messages[2]["content"]) < 200
    assert broken not in messages[2]["content"]
    assert "Validation issues:" in messages[-1]["content"]
    assert messages[-1]["content"].endswith("x" * 300)
    assert broken not in messages[-1]["content"]


async def test_one_repair_plus_one_fallback_is_the_max(monkeypatch):
    invalid = {"choices": [{"message": {"content": "{}"}}]}
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["primary", "fallback"])
    client.request = AsyncMock(side_effect=[invalid, invalid, invalid, invalid])
    with pytest.raises(AppError) as error:
        await client.generate("recommendations", {}, Recommendations)
    assert error.value.code == "LLM_INVALID_OUTPUT"
    assert client.request.await_count == 4


async def test_transport_failure_log_keeps_http_status(monkeypatch):
    error = AppError(
        "LLM_UNAVAILABLE",
        "Language model request failed (HTTP 401)",
        502,
        http_status=401,
        body="Incorrect API key",
        error_type="provider_error",
    )
    client = LLMClient(_mock_db(), "synthetic-user")
    monkeypatch.setattr(client, "_models_for", lambda task: ["primary", "fallback"])
    client.request = AsyncMock(side_effect=[error, _valid_response()])
    result = await client.generate("recommendations", {}, Recommendations)
    assert result.answer == "Try a tutorial"
    first_call = client.db.add.call_args_list[0][0][0]
    assert first_call.success is False
    assert first_call.usage["error"]["http_status"] == 401
    assert first_call.usage["error"]["body"] == "Incorrect API key"


async def test_step_progress_moves_forward_and_keeps_real_stage(harness):
    client, factory, _ = harness
    await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        run = AuditRun(
            user_id=user.id,
            kind="engine",
            status="running",
            steps={
                "ENGINE": {
                    "status": "running",
                    "progress": 10,
                    "stage": "claimed",
                    "attempts": 1,
                }
            },
            context={"action": "daily3"},
        )
        db.add(run)
        await db.commit()
        run_id = run.id
    await _set_step_progress(run_id, "ENGINE", 50, "candidates_ready")
    async with factory() as db:
        run = await db.get(AuditRun, run_id)
        assert run.steps["ENGINE"]["progress"] == 50
        assert run.steps["ENGINE"]["stage"] == "candidates_ready"
    # Never moves backward.
    await _set_step_progress(run_id, "ENGINE", 25, "evidence_ready")
    async with factory() as db:
        run = await db.get(AuditRun, run_id)
        assert run.steps["ENGINE"]["progress"] == 50
    # The time-based watcher ("working") never overwrites a real stage.
    await _set_step_progress(run_id, "ENGINE", 55, "working")
    async with factory() as db:
        run = await db.get(AuditRun, run_id)
        assert run.steps["ENGINE"]["progress"] == 50
        assert run.steps["ENGINE"]["stage"] == "candidates_ready"
