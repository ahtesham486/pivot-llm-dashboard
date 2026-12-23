import base64
from datetime import timedelta
from io import BytesIO

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from app.core.config import get_settings
from app.models.engine import MediaUpload
from app.schemas.vision import ImageFacts, SequenceFacts
from app.workers.jobs import run_step
from tests.conftest import register


def picture(color, text):
    image = Image.new("RGB", (600, 800), color)
    ImageDraw.Draw(image).text((40, 40), text, fill="black")
    output = BytesIO()
    exif = Image.Exif()
    exif[315] = "private fixture metadata"
    image.save(output, format="JPEG", exif=exif)
    return output.getvalue()


async def test_static_carousel_reorder_cache_incomplete_expiry_and_ownership(
    harness, monkeypatch, tmp_path
):
    client, factory, redis = harness
    monkeypatch.setenv("ENGINE_UPLOAD_ROOT", str(tmp_path))
    get_settings.cache_clear()
    headers, _ = await register(client)
    uploads = []
    for color, text in [("white", "FIRST"), ("yellow", "SECOND")]:
        result = await client.post(
            "/api/v1/uploads",
            headers=headers,
            files={"file": ("fixture.jpg", picture(color, text), "image/jpeg")},
        )
        assert result.status_code == 201
        uploads.append(result.json()["id"])
    calls = []

    async def generate(self, task, data, schema, memory=None, images=None):
        calls.append(task)
        if task == "image_facts":
            assert images and images[0]["data_url"].startswith("data:image/jpeg;base64,")
            decoded = Image.open(BytesIO(base64.b64decode(images[0]["data_url"].split(",", 1)[1])))
            assert not decoded.getexif()
            return ImageFacts(
                asset_key=data["asset_key"],
                media_kind="poster",
                visible_text=[],
                focal_position="center",
                text_density="low",
                contrast="high",
                hierarchy=["Title"],
                visible_subjects=["Fixture"],
                inferred_purpose="teach",
                observations=[],
                limitations=[],
            )
        return SequenceFacts(
            frames=[
                {
                    "position": i + 1,
                    "asset_key": a["asset_key"],
                    "role": "opening" if i == 0 else "cta",
                    "contribution": "Known fixture",
                }
                for i, a in enumerate(data["assets"])
            ],
            narrative_flow="Ordered fixtures",
            missing_context=[] if data["complete"] else ["Missing slides"],
            limitations=[],
        )

    monkeypatch.setattr("app.services.llm.LLMClient.generate", generate)

    async def review(ids, fmt, expected, key):
        response = await client.post(
            "/api/v1/visual-reviews",
            headers={**headers, "Idempotency-Key": key},
            json={
                "format": fmt,
                "upload_ids": ids,
                "expected_count": expected,
                "allow_external_analysis": True,
            },
        )
        assert response.status_code == 202, response.text
        await run_step({"redis": redis}, response.json()["job_id"], "ENGINE")
        job = (
            await client.get("/api/v1/analysis/" + response.json()["job_id"], headers=headers)
        ).json()
        assert job["status"] == "completed", job
        return job["result"]

    first = await review(uploads[:1], "static", 1, "static-fixture-review")
    assert calls == ["image_facts"]
    complete = await review(uploads, "carousel", 2, "carousel-fixture-review")
    assert calls.count("image_facts") == 2 and calls.count("carousel_sequence") == 1
    reversed_result = await review(
        list(reversed(uploads)), "carousel", 2, "reordered-fixture-review"
    )
    assert calls.count("image_facts") == 2 and calls.count("carousel_sequence") == 2
    assert complete["assets"][0]["asset_key"] == reversed_result["assets"][1]["asset_key"]
    incomplete = await review(uploads[:1], "carousel", 3, "incomplete-fixture-review")
    assert incomplete["status"] == "incomplete_sequence" and not incomplete["learning_eligible"]
    other, _ = await register(client, "other-visual")
    assert (
        await client.get("/api/v1/visual-reviews/" + first["review_id"], headers=other)
    ).status_code == 404
    async with factory() as db:
        row = await db.get(MediaUpload, uploads[0])
        row.expires_at = row.expires_at - timedelta(days=31)
        await db.commit()
    assert (
        await client.get("/api/v1/visual-reviews/" + first["review_id"], headers=headers)
    ).status_code == 410


def test_sequence_validator_rejects_wrong_source_order():
    with pytest.raises(ValidationError):
        SequenceFacts.model_validate(
            {
                "frames": [
                    {"position": 1, "asset_key": "B", "role": "opening", "contribution": "x"}
                ],
                "narrative_flow": "x",
                "missing_context": [],
                "limitations": [],
            },
            context={"source": {"assets": [{"asset_key": "A"}]}},
        )
