from datetime import timedelta
from unittest.mock import AsyncMock

from sqlalchemy import select

from app.core.config import get_settings
from app.models.engine import MediaUpload
from app.models.entities import AuditRun, User, now
from app.services.uploads import transcribe
from app.workers.jobs import run_step
from tests.conftest import register
from tests.test_engine import idea_seed


async def test_transcript_upload_is_owned_and_expiry_rejected_before_job(
    harness, monkeypatch, tmp_path
):
    client, factory, redis = harness
    monkeypatch.setenv("ENGINE_UPLOAD_ROOT", str(tmp_path))
    get_settings.cache_clear()
    owner, _ = await register(client)
    other, _ = await register(client, "other")
    response = await client.post(
        "/api/v1/uploads",
        headers=owner,
        files={"file": ("draft.txt", b"A real supplied transcript.", "text/plain")},
    )
    assert response.status_code == 201, response.text
    upload = response.json()["id"]
    assert (await client.get("/api/v1/uploads/" + upload, headers=other)).status_code == 404
    unauthorized = await client.post(
        "/api/v1/uploads/" + upload + "/transcription",
        headers={**other, "Idempotency-Key": "other-transcription"},
    )
    assert unauthorized.status_code == 404
    queued = await client.post(
        "/api/v1/uploads/" + upload + "/transcription",
        headers={**owner, "Idempotency-Key": "owned-transcription"},
    )
    assert queued.status_code == 202, queued.text
    await run_step({"redis": redis}, queued.json()["job_id"], "ENGINE")
    result = (await client.get("/api/v1/analysis/" + queued.json()["job_id"], headers=owner)).json()
    assert (
        result["status"] == "completed"
        and result["result"]["transcript"] == "A real supplied transcript."
    )
    async with factory() as db:
        row = await db.get(MediaUpload, upload)
        row.expires_at = now() - timedelta(seconds=1)
        await db.commit()
        before = len((await db.scalars(select(AuditRun))).all())
    expired = await client.post(
        "/api/v1/uploads/" + upload + "/transcription",
        headers={**owner, "Idempotency-Key": "expired-transcription"},
    )
    assert expired.status_code == 410
    async with factory() as db:
        assert len((await db.scalars(select(AuditRun))).all()) == before


async def test_audio_transcription_cache_prevents_repeated_inference(
    harness, monkeypatch, tmp_path
):
    client, factory, _ = harness
    monkeypatch.setenv("ENGINE_UPLOAD_ROOT", str(tmp_path))
    get_settings.cache_clear()
    headers, _ = await register(client)
    response = await client.post(
        "/api/v1/uploads",
        headers=headers,
        files={"file": ("draft.wav", b"test audio fixture", "audio/wav")},
    )
    upload = response.json()["id"]

    async def decode(source, target, mime, settings):
        import wave

        with wave.open(str(target), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b"\x00\x00" * 16000)

    monkeypatch.setattr("app.services.uploads.prepare_audio", decode)
    inference = AsyncMock(
        return_value=(
            "Clear hook. Save this.",
            {"adapter": "local_whisper", "model": "small", "segments": []},
        )
    )
    monkeypatch.setattr("app.services.speech.local_transcribe", inference)
    async with factory() as db:
        user = await db.scalar(select(User))
        first = await transcribe(db, user.id, upload, None)
        repeat = await transcribe(db, user.id, upload, None)
        assert first == repeat == ("Clear hook. Save this.", "provider")
        assert inference.await_count == 1
        row = await db.get(MediaUpload, upload)
        assert row.data["transcription"]["asset_fingerprint"] == row.fingerprint
    assert not list(tmp_path.glob("*.speech.wav"))


async def test_pre_post_invalid_version_rejected_before_audio_work(harness, monkeypatch, tmp_path):
    client, factory, _ = harness
    monkeypatch.setenv("ENGINE_UPLOAD_ROOT", str(tmp_path))
    get_settings.cache_clear()
    headers, _ = await register(client)
    idea = await idea_seed(factory)
    response = await client.post(
        "/api/v1/uploads",
        headers=headers,
        files={"file": ("draft.wav", b"test audio fixture", "audio/wav")},
    )
    decode = AsyncMock()
    monkeypatch.setattr("app.services.uploads.prepare_audio", decode)
    result = await client.post(
        f"/api/v1/content-ideas/{idea}/pre-post/upload",
        headers={**headers, "Idempotency-Key": "invalid-assignment"},
        json={"version": 99, "upload_id": response.json()["id"]},
    )
    assert result.status_code == 404, result.text
    decode.assert_not_called()
