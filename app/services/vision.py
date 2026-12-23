"""Owned image understanding with per-asset and order-sensitive sequence caches."""

import base64
import hashlib
from io import BytesIO

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.api.deps import owned
from app.core.config import get_settings
from app.core.errors import AppError
from app.models.engine import EngineEvent, MediaUpload
from app.models.entities import now, uid
from app.schemas.vision import ImageFacts, SequenceFacts, VisualReviewInput
from app.services.analysis_provenance import call_provenance
from app.services.engine_policy import aware, fingerprint
from app.services.llm import PROMPTS, LLMClient
from app.services.uploads import upload_path


def prepare_image(path):
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(path) as source:
            if source.format not in {"PNG", "JPEG"}:
                raise AppError("UNSUPPORTED_IMAGE", "Use a JPEG or PNG image", 415)
            if source.width * source.height > 20_000_000:
                raise AppError(
                    "IMAGE_TOO_LARGE", "Image exceeds the 20-megapixel decoding limit", 413
                )
            source.load()
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.thumbnail((1280, 1280))
            output = BytesIO()
            image.save(output, format="JPEG", quality=85, optimize=True)
            payload = output.getvalue()
            return {
                "asset_key": hashlib.sha256(payload).hexdigest(),
                "width": image.width,
                "height": image.height,
                "data_url": "data:image/jpeg;base64," + base64.b64encode(payload).decode(),
            }
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        raise AppError("INVALID_IMAGE", "Image could not be safely decoded", 422) from None


async def image_uploads(db, user_id, upload_ids):
    rows = []
    for upload_id in upload_ids:
        row = await owned(db, MediaUpload, upload_id, user_id)
        if aware(row.expires_at) <= now():
            raise AppError("UPLOAD_EXPIRED", "An image upload expired", 410)
        if row.mime_type not in {"image/jpeg", "image/png"}:
            raise AppError("UNSUPPORTED_IMAGE", "Select JPEG or PNG uploads", 415)
        if not upload_path(row.storage_key).is_file():
            raise AppError("ASSET_UNAVAILABLE", "An uploaded image is unavailable", 409)
        rows.append(row)
    return rows


async def review_images(db, user_id, run_id, body: VisualReviewInput):
    rows = await image_uploads(db, user_id, body.upload_ids)
    client = LLMClient(db, user_id, run_id)
    model = get_settings().model_analysis
    from app.services.foundation_controls import routed_models

    models, route_version = await routed_models(db, "vision", client._models_for("image_facts"))
    schema_digest = fingerprint(ImageFacts.model_json_schema())
    prompt_version = hashlib.sha256(
        (PROMPTS / "system.v1.md").read_bytes() + (PROMPTS / "image_facts.v1.md").read_bytes()
    ).hexdigest()
    assets: list[dict] = []
    for row in rows:
        prepared = await run_in_threadpool(prepare_image, upload_path(row.storage_key))
        descriptor = {key: prepared[key] for key in ["asset_key", "width", "height"]}
        key = "visual-asset:" + fingerprint(
            [descriptor, models, route_version, schema_digest, prompt_version]
        )
        cache = await db.scalar(
            select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
        )
        if cache:
            effective_provenance = cache.data.get(
                "effective_provenance", {"receipt_status": "legacy_not_recorded"}
            )
            facts = ImageFacts.model_validate(cache.data["facts"], context={"source": descriptor})
            expires = max(cache.data.get("expires_at", ""), aware(row.expires_at).isoformat())
            cache.data = {**cache.data, "expires_at": expires}
        else:
            started = now()
            result = await client.generate(
                "image_facts", descriptor, ImageFacts, images=[{"data_url": prepared["data_url"]}]
            )
            facts = ImageFacts.model_validate(result.model_dump(), context={"source": descriptor})
            effective_provenance = await call_provenance(
                db, user_id, run_id, "image_facts", started
            )
            db.add(
                EngineEvent(
                    user_id=user_id,
                    event_key=key,
                    kind="visual_asset",
                    subject_id=row.id,
                    data={
                        "facts": facts.model_dump(),
                        "source": descriptor,
                        "model_requested": model,
                        "prompt_version": prompt_version,
                        "route_version": route_version,
                        "model_candidates": models,
                        "schema_digest": schema_digest,
                        "effective_provenance": effective_provenance,
                        "exif_transmitted": False,
                        "expires_at": aware(row.expires_at).isoformat(),
                    },
                )
            )
            await db.commit()
        assets.append(
            {
                "position": body.source_positions[len(assets)]
                if body.source_positions
                else len(assets) + 1,
                "upload_id": row.id,
                **descriptor,
                "facts": facts.model_dump(),
                "field_provenance": {
                    name: {
                        **effective_provenance,
                        "model_candidates": models,
                        "route_version": route_version,
                        "prompt_version": prompt_version,
                        "schema_digest": schema_digest,
                    }
                    for name in ImageFacts.model_fields
                },
            }
        )
    complete = len(assets) == body.expected_count
    sequence = None
    sequence_provenance = {}
    if body.format == "carousel":
        source = {
            "assets": [
                {"position": a["position"], "asset_key": a["asset_key"], "facts": a["facts"]}
                for a in assets
            ],
            "complete": complete,
            "expected_count": body.expected_count,
            "missing_positions": sorted(
                set(range(1, body.expected_count + 1)) - set(body.source_positions)
            )
            if body.source_positions
            else None,
        }
        version = hashlib.sha256(
            (PROMPTS / "system.v1.md").read_bytes()
            + (PROMPTS / "carousel_sequence.v1.md").read_bytes()
        ).hexdigest()
        key = "visual-sequence:" + fingerprint(
            [source, models, route_version, SequenceFacts.model_json_schema(), version]
        )
        cached = await db.scalar(
            select(EngineEvent).where(EngineEvent.user_id == user_id, EngineEvent.event_key == key)
        )
        if cached:
            sequence_provenance = cached.data.get("provenance", {})
            sequence = SequenceFacts.model_validate(
                cached.data["facts"], context={"source": source}
            )
            expires = max(
                cached.data.get("expires_at", ""),
                min(aware(row.expires_at) for row in rows).isoformat(),
            )
            cached.data = {**cached.data, "expires_at": expires}
        else:
            sequence_started = now()
            generated = await client.generate("carousel_sequence", source, SequenceFacts)
            sequence_provenance = {
                "model_candidates": models,
                "route_version": route_version,
                "prompt_digest": version,
                "schema_digest": fingerprint(SequenceFacts.model_json_schema()),
                **await call_provenance(db, user_id, run_id, "carousel_sequence", sequence_started),
            }
            sequence = SequenceFacts.model_validate(
                generated.model_dump(), context={"source": source}
            )
            db.add(
                EngineEvent(
                    user_id=user_id,
                    event_key=key,
                    kind="visual_sequence",
                    subject_id=user_id,
                    data={
                        "facts": sequence.model_dump(),
                        "provenance": sequence_provenance,
                        "expires_at": min(aware(row.expires_at) for row in rows).isoformat(),
                    },
                )
            )
            await db.commit()
    data = {
        "format": body.format,
        "status": "complete_supplied_sequence" if complete else "incomplete_sequence",
        "assets": assets,
        "sequence": sequence.model_dump() if sequence else None,
        "sequence_field_provenance": {
            name: sequence_provenance for name in SequenceFacts.model_fields
        }
        if sequence
        else {},
        "provided_count": len(assets),
        "expected_count": body.expected_count,
        "completeness_provenance": "creator_supplied_count_and_order",
        "confidence_calibrated": False,
        "performance_claims_verified": False,
        "learning_eligible": False,
        "expires_at": min(aware(row.expires_at) for row in rows).isoformat(),
        "limitations": [
            "OCR and composition are model observations, not measured performance.",
            "Unreadable regions may be omitted; creator review is required.",
        ]
        + (
            []
            if complete
            else ["Missing slides block full-sequence conclusions; missing positions are unknown."]
        ),
    }
    event = EngineEvent(
        user_id=user_id,
        event_key="visual-result:" + uid(),
        kind="visual_result",
        subject_id=user_id,
        data=data,
    )
    db.add(event)
    await db.flush()
    return {"review_id": event.id, **data}
