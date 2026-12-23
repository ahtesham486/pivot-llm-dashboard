from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.core.errors import AppError
from app.models.engine import IngestedPost
from app.models.entities import InstagramAccount, User, now
from app.schemas.understanding import EvaluationInput, SpeechFacts, UnderstandingInput
from app.services.understanding import (
    UnderstandingService,
    admission,
    contrasting,
    evaluate,
    speech_source,
)
from tests.conftest import register
from tests.test_foundations import admin_headers

FACTS = {
    "observations": [
        {
            "kind": "hook",
            "description": "Spoken introduction",
            "quote": "Learn lighting",
            "segment_index": 0,
            "confidence": "medium",
        }
    ],
    "languages": ["English"],
    "limitations": [],
}
SOURCE = {
    "transcript": "Learn lighting. Follow for more.",
    "segments": [
        {"start_seconds": 0, "end_seconds": 2, "text": "Learn lighting. Follow for more."}
    ],
}


@pytest.mark.parametrize("change", ["quote", "index", "untimed"])
def test_temporal_grounding_rejects_invented_speech_or_time(change):
    from copy import deepcopy

    data = deepcopy(FACTS)
    source = dict(SOURCE)
    if change == "quote":
        data["observations"][0]["quote"] = "Invented"
    elif change == "index":
        data["observations"][0]["segment_index"] = 20
    else:
        source["segments"] = []
    with pytest.raises(ValidationError):
        SpeechFacts.model_validate(data, context={"source": source})


def test_speech_intervals_multilingual_and_unknown_timing():
    source = speech_source(
        "السلام عليكم. Hello.",
        {
            "segments": [
                {"start_seconds": 0, "end_seconds": 2, "text": "السلام عليكم."},
                {"start_seconds": 2, "end_seconds": 3, "text": "Hello."},
            ],
            "duration_seconds": 3,
        },
    )
    assert len(source["segments"]) == 2
    with pytest.raises(AppError):
        speech_source(
            "Hello.",
            {
                "segments": [{"start_seconds": 2, "end_seconds": 4, "text": "Hello."}],
                "duration_seconds": 3,
            },
        )


async def seeded(harness, count=1):
    client, factory, redis = harness
    headers, _ = await register(client)
    async with factory() as db:
        user = await db.scalar(select(User))
        account = await db.scalar(select(InstagramAccount))
        ids = []
        for i in range(count):
            row = IngestedPost(
                user_id=user.id,
                account_id=account.id,
                provider_user_id=account.ig_user_id,
                media_id=str(i),
                format="reel",
                published_at=now() - timedelta(days=i),
                data={
                    "availability": "active",
                    "admission": "full_analysis",
                    "analysis_state": "complete",
                    "native": {"like_count": i},
                    "analysis_result": {
                        "reel": {
                            "transcript": SOURCE["transcript"],
                            "speech_provenance": {"segments": SOURCE["segments"]},
                        }
                    },
                },
            )
            db.add(row)
            await db.flush()
            ids.append(row.id)
        await db.commit()
    return headers, ids


async def test_admission_timed_analysis_cache_repost_and_isolation(harness, monkeypatch):
    client, factory, redis = harness
    headers, ids = await seeded(harness, 2)
    generate = AsyncMock(return_value=SpeechFacts.model_validate(FACTS))
    monkeypatch.setattr("app.services.llm.LLMClient.generate", generate)
    async with factory() as db:
        user = await db.scalar(select(User))
        service = UnderstandingService(db, user.id)
        result = await service.analyze(
            UnderstandingInput(post_id=ids[0], allow_external_analysis=True)
        )
        assert result["data"]["observations"][0]["start_seconds"] == 0
        assert result["data"]["visual_video_understanding"] is False
        again = await service.analyze(
            UnderstandingInput(post_id=ids[1], allow_external_analysis=True)
        )
        assert again["data"]["source"]["post_id"] == ids[1]
        assert again["id"] != result["id"]
        assert generate.await_count == 1
        await db.commit()
    other, _ = await register(client, "other")
    assert (
        await client.get("/api/v1/analysis/content/" + result["id"], headers=other)
    ).status_code == 404
    assert (
        await client.get("/api/v1/analysis/content/" + result["id"], headers=headers)
    ).status_code == 200
    assert (await client.get("/api/v1/analysis/admission/" + ids[0], headers=headers)).json()[
        "tier"
    ] == "mid"


async def test_contrasting_deep_preserves_ordinary_analysis(harness, monkeypatch):
    _, factory, _ = harness
    _, ids = await seeded(harness, 8)
    monkeypatch.setattr(
        "app.services.llm.LLMClient.generate",
        AsyncMock(return_value=SpeechFacts.model_validate(FACTS)),
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        rows = (await db.scalars(select(IngestedPost))).all()
        selected, reasons = contrasting(rows, 5)
        assert len(selected) == 5 and len(set(reasons)) == 5
        assert any("high" in r for r in reasons.values()) and any(
            "low" in r for r in reasons.values()
        )
        before = [r.data["analysis_result"] for r in rows]
        result = await UnderstandingService(db, user.id).deep_batch(5)
        assert result["ordinary_analysis_preserved"] is True
        assert [r.data["analysis_result"] for r in rows] == before
        rows[0].data = {**rows[0].data, "admission": "metadata_overflow"}
        assert admission(rows[0])["tier"] == "metadata"


async def test_gold_versions_schema_failures_drift_and_admin_boundaries(harness, monkeypatch):
    client, factory, _ = harness
    headers, _ = await register(client)
    admin = {**headers, **admin_headers(monkeypatch), "Idempotency-Key": "gold-one"}
    body = {
        "name": "Human labelled fixture",
        "revision": "1",
        "provenance": "Synthetic test text, owned labels",
        "authorized_for_evaluation": True,
        "cases": [{"case_id": "one", "schema_name": "speech", "source": SOURCE, "expected": FACTS}],
    }
    assert (
        await client.post("/api/v1/admin/analysis/gold-sets", headers=headers, json=body)
    ).status_code == 403
    gold = await client.post("/api/v1/admin/analysis/gold-sets", headers=admin, json=body)
    assert gold.status_code == 201, gold.text
    async with factory() as db:
        user = await db.scalar(select(User))
        baseline = await evaluate(
            db,
            user.id,
            EvaluationInput(
                gold_id=gold.json()["id"],
                model="fixture",
                prompt_revision="v1",
                predictions={"one": FACTS},
            ),
        )
        assert baseline["data"]["exact_match_rate"] == 1
        degraded = await evaluate(
            db,
            user.id,
            EvaluationInput(
                gold_id=gold.json()["id"],
                model="fixture",
                prompt_revision="v2",
                predictions={"one": {"invalid": True}},
                baseline_evaluation_id=baseline["id"],
            ),
        )
        assert degraded["data"]["drift_detected"] is True
        assert degraded["data"]["confidence_calibrated"] is False
        with pytest.raises(AppError):
            await evaluate(
                db,
                user.id,
                EvaluationInput(
                    gold_id=gold.json()["id"], model="fixture", prompt_revision="v1", predictions={}
                ),
            )


async def test_speech_disable_policy_and_text_alternative(harness, monkeypatch, tmp_path):
    client, factory, _ = harness
    headers, _ = await register(client)
    admin = {**headers, **admin_headers(monkeypatch)}
    response = await client.put(
        "/api/v1/admin/analysis/speech-policy", headers=admin, json={"provider": "disabled"}
    )
    assert response.status_code == 200
    assert (await client.get("/api/v1/analysis/speech-capability", headers=headers)).json()[
        "provider"
    ] == "disabled"
    import wave
    from io import BytesIO

    from app.core.config import get_settings
    from app.services.uploads import transcribe

    monkeypatch.setenv("ENGINE_UPLOAD_ROOT", str(tmp_path))
    get_settings.cache_clear()
    stream = BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\0\0" * 16000)
    uploaded = await client.post(
        "/api/v1/uploads",
        headers=headers,
        files={"file": ("silence.wav", stream.getvalue(), "audio/wav")},
    )
    supplied = await client.post(
        "/api/v1/uploads",
        headers=headers,
        files={"file": ("script.txt", b"Creator supplied transcript", "text/plain")},
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        with pytest.raises(AppError) as error:
            await transcribe(db, user.id, uploaded.json()["id"], None)
        assert error.value.code == "SPEECH_DISABLED"
        text, source = await transcribe(db, user.id, supplied.json()["id"], None)
        assert text == "Creator supplied transcript" and source == "creator_supplied"


async def test_silent_input_remains_valid_without_invented_visuals(harness, monkeypatch):
    from app.models.engine import MediaUpload

    client, factory, _ = harness
    await register(client)
    monkeypatch.setattr(
        "app.services.uploads.transcribe",
        AsyncMock(side_effect=AppError("NO_SPEECH", "Silent input", 422)),
    )
    model = AsyncMock()
    monkeypatch.setattr("app.services.llm.LLMClient.generate", model)
    async with factory() as db:
        user = await db.scalar(select(User))
        upload = MediaUpload(
            user_id=user.id,
            storage_key="silent.wav",
            mime_type="audio/wav",
            size_bytes=1,
            fingerprint="a" * 64,
            expires_at=now() + timedelta(days=1),
            data={},
        )
        db.add(upload)
        await db.flush()
        result = await UnderstandingService(db, user.id).analyze(
            UnderstandingInput(upload_id=upload.id, allow_external_analysis=True)
        )
        assert result["data"]["status"] == "no_intelligible_speech"
        assert result["data"]["visual_video_understanding"] is False
        model.assert_not_called()


async def test_ingestion_worker_links_speech_review_before_generation_evidence(
    harness, monkeypatch
):
    from app.models.engine import SourceEvidence
    from app.models.entities import AuditRun
    from app.schemas.audit import Analysis
    from app.services.generation import GenerationService
    from app.workers.jobs import run_step

    _, factory, redis = harness
    _, ids = await seeded(harness)
    monkeypatch.setattr(
        "app.services.apify.ApifyService.get_reel_transcripts", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "app.services.native_speech.native_speech",
        AsyncMock(
            return_value=(
                SOURCE["transcript"],
                {"segments": SOURCE["segments"], "duration_seconds": 2},
            )
        ),
    )
    ordinary = Analysis(
        detected_language="English",
        reel_breakdowns=[],
        themes=[],
        hook_patterns=[],
        formats=[],
        strengths=[],
        weaknesses=[],
        recommendations=[],
        limitations=["Synthetic ordinary result"],
    )
    monkeypatch.setattr("app.services.pipeline.Pipeline.analyze", AsyncMock(return_value=ordinary))
    monkeypatch.setattr(
        "app.services.llm.LLMClient.generate",
        AsyncMock(return_value=SpeechFacts.model_validate(FACTS)),
    )
    async with factory() as db:
        user = await db.scalar(select(User))
        post = await db.get(IngestedPost, ids[0])
        post.data = {
            **post.data,
            "analysis_state": "pending",
            "analysis_revision": "v1",
            "caption_version": 1,
            "publication_id": "synthetic-native-id",
            "native": {
                "permalink": "https://www.instagram.com/reel/owned_reel/",
                "caption": "Lighting",
            },
        }
        db.add(
            SourceEvidence(
                user_id=user.id,
                external_id=post.media_id,
                lane="own",
                format="reel",
                eligible=True,
                data={"acquisition": "meta", "source_url": post.data["native"]["permalink"]},
            )
        )
        run = AuditRun(
            user_id=user.id,
            kind="engine",
            status="queued",
            context={"action": "ingest_content", "ingested_post_id": post.id},
            steps={"ENGINE": {"status": "pending", "progress": 0, "attempts": 0}},
        )
        db.add(run)
        await db.commit()
        run_id, user_id = run.id, user.id
    await run_step({"redis": redis}, run_id, "ENGINE")
    async with factory() as db:
        root = await db.get(AuditRun, run_id)
        assert root.status == "completed", root.steps
        assert await GenerationService(db, user_id).evidence("own") == []
        child = await db.scalar(
            select(AuditRun).where(
                AuditRun.context["action"].as_string() == "content_understanding"
            )
        )
        assert child is not None
        child_id = child.id
    await run_step({"redis": redis}, child_id, "ENGINE")
    async with factory() as db:
        child = await db.get(AuditRun, child_id)
        assert child.status == "completed", child.steps
        evidence = await GenerationService(db, user_id).evidence("own")
        assert len(evidence) == 1 and evidence[0]["content_observations"]


async def test_owned_image_upload_uses_shared_understanding_worker(harness, monkeypatch, tmp_path):
    from app.core.config import get_settings
    from app.models.entities import AuditRun
    from app.schemas.vision import ImageFacts
    from app.workers.jobs import run_step
    from tests.test_vision import picture

    client, factory, redis = harness
    monkeypatch.setenv("ENGINE_UPLOAD_ROOT", str(tmp_path))
    get_settings.cache_clear()
    headers, _ = await register(client)

    async def image_model(self, task, source, schema, **kwargs):
        assert task == "image_facts"
        return ImageFacts(
            asset_key=source["asset_key"],
            media_kind="poster",
            visible_text=[{"text": "Follow", "confidence": "high"}],
            cta_text="Follow",
            focal_position="center",
            text_density="low",
            contrast="high",
            hierarchy=["CTA"],
            visible_subjects=[],
            inferred_purpose="promote",
            observations=[],
            limitations=[],
        )

    monkeypatch.setattr("app.services.llm.LLMClient.generate", image_model)
    uploaded = await client.post(
        "/api/v1/uploads",
        headers=headers,
        files={"file": ("poster.jpg", picture("white", "Follow"), "image/jpeg")},
    )
    queued = await client.post(
        "/api/v1/analysis/content",
        headers={**headers, "Idempotency-Key": "image-understanding"},
        json={"upload_id": uploaded.json()["id"], "allow_external_analysis": True},
    )
    assert queued.status_code == 202, queued.text
    await run_step({"redis": redis}, queued.json()["job_id"], "ENGINE")
    async with factory() as db:
        run = await db.get(AuditRun, queued.json()["job_id"])
        assert run.status == "completed", run.steps
        result = run.context["result"]
        assert result["data"]["assets"][0]["facts"]["cta_text"] == "Follow"
    assert (
        await client.get("/api/v1/analysis/content/" + result["id"], headers=headers)
    ).status_code == 200
