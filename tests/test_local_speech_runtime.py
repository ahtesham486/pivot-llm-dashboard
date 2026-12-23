"""Opt-in real local CPU inference; no external speech/provider requests."""

import os
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.entities import AuditRun
from app.workers.jobs import run_step
from tests.conftest import register


@pytest.mark.skipif(
    os.getenv("TEST_LOCAL_SPEECH") != "1", reason="Explicit local model runtime check"
)
async def test_real_local_speech_through_owned_upload_job(harness, monkeypatch, tmp_path):
    client, factory, redis = harness
    monkeypatch.setenv("ENGINE_UPLOAD_ROOT", str(tmp_path))
    monkeypatch.setenv("TRANSCRIPTION_PROVIDER", "local")
    get_settings.cache_clear()
    headers, _ = await register(client)
    audio = Path(".local/speech-smoke.wav")
    assert audio.is_file(), "Generate the local synthetic fixture before opting in"
    uploaded = await client.post(
        "/api/v1/uploads",
        headers=headers,
        files={"file": ("speech.wav", audio.read_bytes(), "audio/wav")},
    )
    assert uploaded.status_code == 201, uploaded.text
    queued = await client.post(
        f"/api/v1/uploads/{uploaded.json()['id']}/transcription",
        headers={**headers, "Idempotency-Key": "real-local-speech"},
    )
    assert queued.status_code == 202, queued.text
    await run_step({"redis": redis}, queued.json()["job_id"], "ENGINE")
    async with factory() as db:
        run = await db.scalar(select(AuditRun))
        assert run.status == "completed", run.steps
        text = run.context["result"]["transcript"].casefold()
        assert "lighting" in text and "follow" in text
