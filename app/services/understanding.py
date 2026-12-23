"""Cost-bounded, source-grounded Stage 2 understanding and evaluation."""

import hashlib
from copy import deepcopy
from datetime import timedelta

from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from app.api.deps import owned
from app.core.config import get_settings
from app.core.errors import AppError
from app.models.engine import EngineEvent, IngestedPost, MediaUpload, SourceEvidence
from app.models.entities import now, uid
from app.schemas.understanding import SpeechFacts, SpeechSegment, finite_seconds
from app.schemas.vision import ImageFacts, SequenceFacts
from app.services.engine_policy import aware, fingerprint
from app.services.ingestion import IngestionService
from app.services.llm import PROMPTS, LLMClient

VERSION = "understanding-v1"
SCHEMAS: dict[str, type[BaseModel]] = {
    "speech": SpeechFacts,
    "image": ImageFacts,
    "sequence": SequenceFacts,
}


def speech_source(text, provenance):
    segments = []
    last = 0.0
    for raw in provenance.get("segments", []):
        piece = SpeechSegment.model_validate(
            {k: raw[k] for k in ["start_seconds", "end_seconds", "text"]}
        )
        if piece.start_seconds < last or piece.text not in text:
            raise AppError(
                "INVALID_SPEECH_TIMING",
                "Speech segments must be ordered and quote the transcript",
                422,
            )
        duration = provenance.get("duration_seconds")
        if finite_seconds(duration) and piece.end_seconds > duration + 0.1:
            raise AppError("INVALID_SPEECH_TIMING", "Speech segment exceeds observed duration", 422)
        segments.append(piece.model_dump())
        last = piece.end_seconds
    return {
        "transcript": text,
        "segments": segments,
        "language": provenance.get("language", "unknown"),
        "duration_seconds": provenance.get("duration_seconds"),
    }


def admission(post):
    active = post.data.get("availability") == "active"
    admitted = post.data.get("admission") == "full_analysis"
    return {
        "post_id": post.id,
        "tier": "mid" if active and admitted else "metadata",
        "reason": "admitted_current_content"
        if active and admitted
        else "removed_or_overflow_metadata_only",
        "expensive_video_visual_analysis": False,
    }


def contrasting(posts, count=8):
    eligible = [
        p
        for p in posts
        if p.data.get("availability") == "active" and p.data.get("analysis_state") == "complete"
    ]
    selected: list[IngestedPost] = []
    reasons: dict[str, str] = {}

    def add(row, reason):
        if row.id not in reasons and len(selected) < count:
            selected.append(row)
            reasons[row.id] = reason

    # Rank within each format and exact counter; never compare views with likes.
    for fmt in sorted({p.format for p in eligible}):
        group = [p for p in eligible if p.format == fmt]
        observed = [p for p in group if finite_seconds(p.data.get("native", {}).get("like_count"))]
        ranked = sorted(observed, key=lambda p: (p.data["native"]["like_count"], p.id))
        if ranked:
            add(ranked[-1], "within_format_high_observed_likes_not_causal")
            add(ranked[0], "within_format_low_observed_likes_not_causal")
        uncertain = sorted(
            group,
            key=lambda p: (-len(p.data.get("analysis_result", {}).get("limitations", [])), p.id),
        )
        if uncertain:
            add(uncertain[0], "uncertainty_and_format_diversity")
    for row in sorted(eligible, key=lambda p: p.id):
        add(row, "remaining_diverse_complete_example")
    return selected, reasons


class UnderstandingService:
    def __init__(self, db, user_id, run_id=None, redis=None):
        self.db, self.user_id, self.run_id, self.redis = db, user_id, run_id, redis

    async def current_post(self, post_id):
        row = await owned(self.db, IngestedPost, post_id, self.user_id)
        account = await IngestionService(self.db, self.user_id).account()
        if (row.account_id, row.provider_user_id) != (account.id, account.ig_user_id):
            raise AppError("ACCOUNT_CONTEXT_CHANGED", "Select current-account content", 409)
        return row

    async def record(self, kind, subject, data, key=None):
        row = EngineEvent(
            user_id=self.user_id,
            kind=kind,
            subject_id=subject,
            event_key=key or kind + ":" + uid(),
            data=data,
        )
        self.db.add(row)
        await self.db.flush()
        if (
            kind == "content_understanding"
            and data.get("status") == "complete_transcript_scope"
            and not data.get("deep_pass")
        ):
            post = await self.db.get(IngestedPost, subject)
            if post and post.user_id == self.user_id:
                source = await self.db.scalar(
                    select(SourceEvidence).where(
                        SourceEvidence.user_id == self.user_id,
                        SourceEvidence.lane == "own",
                        SourceEvidence.external_id == post.media_id,
                    )
                )
                if source and source.data.get("provider_user_id") == post.provider_user_id:
                    source.data = {
                        **source.data,
                        "understanding_review_id": row.id,
                        "understanding_state": data["status"],
                        "understanding_observations": data.get("observations", [])[:10],
                    }
        return {"id": row.id, "kind": kind, "data": data}

    async def analyze(self, body, *, deep=False):
        upload = None
        if body.post_id:
            post = await self.current_post(body.post_id)
            decision = admission(post)
            if decision["tier"] == "metadata":
                return await self.record(
                    "content_understanding",
                    post.id,
                    {"status": "metadata_only", "admission": decision, "version": VERSION},
                )
            result = post.data.get("analysis_result", {})
            if post.format != "reel":
                if deep:
                    from app.schemas.understanding import DeepFacts

                    def strings(value):
                        if isinstance(value, str):
                            return [value]
                        if isinstance(value, dict):
                            return [s for v in value.values() for s in strings(v)]
                        if isinstance(value, list):
                            return [s for v in value for s in strings(v)]
                        return []

                    observed = {
                        "assets": [a.get("facts", {}) for a in result.get("assets", [])],
                        "sequence": result.get("sequence"),
                    }
                    if not observed["assets"] and not observed["sequence"]:
                        return await self.record(
                            "content_understanding",
                            post.id,
                            {
                                "status": "ordinary_image_analysis_required",
                                "ordinary_analysis_preserved": True,
                                "version": VERSION,
                            },
                        )
                    source = {
                        "source_text": "\n".join(strings(observed)),
                        "ordinary_facts": observed,
                    }
                    output = await LLMClient(self.db, self.user_id, self.run_id).generate(
                        "deep_facts", source, DeepFacts
                    )
                    checked = DeepFacts.model_validate(
                        output.model_dump(), context={"source": source}
                    )
                    return await self.record(
                        "content_understanding",
                        post.id,
                        {
                            "version": VERSION,
                            "status": "complete_deep_observation_scope",
                            "source": {
                                "post_id": post.id,
                                "provider_user_id": post.provider_user_id,
                            },
                            "deep_facts": checked.model_dump(),
                            "deep_pass": True,
                            "ordinary_analysis_preserved": True,
                            "confidence_calibrated": False,
                            "expires_at": (now() + timedelta(days=30)).isoformat(),
                        },
                    )
                return await self.record(
                    "content_understanding",
                    post.id,
                    {
                        "version": VERSION,
                        "status": result.get("status", "pending_native_image_analysis"),
                        "modality": post.format,
                        "ordinary_analysis": deepcopy(result),
                        "deep_pass": deep,
                        "visual_video_understanding": False,
                    },
                )
            reel = result.get("reel", {})
            text = reel.get("transcript") or ""
            provenance = reel.get("speech_provenance") or {}
            subject = post.id
            source_reference = {
                "post_id": post.id,
                "account_id": post.account_id,
                "provider_user_id": post.provider_user_id,
                "analysis_revision": post.data.get("analysis_revision"),
            }
        else:
            from app.services.uploads import transcribe

            upload = await owned(self.db, MediaUpload, body.upload_id, self.user_id)
            subject = upload.id
            source_reference = {"upload_id": upload.id, "asset_fingerprint": upload.fingerprint}
            if upload.mime_type.startswith("image/"):
                from app.schemas.vision import VisualReviewInput
                from app.services.vision import review_images

                visual = await review_images(
                    self.db,
                    self.user_id,
                    self.run_id,
                    VisualReviewInput(
                        format="static",
                        upload_ids=[upload.id],
                        expected_count=1,
                        allow_external_analysis=True,
                    ),
                )
                return await self.record(
                    "content_understanding",
                    subject,
                    {
                        **visual,
                        "version": VERSION,
                        "source": source_reference,
                        "visual_video_understanding": False,
                    },
                )
            try:
                text, _ = await transcribe(self.db, self.user_id, upload.id, self.run_id)
            except AppError as exc:
                if exc.code != "NO_SPEECH":
                    raise
                return await self.record(
                    "content_understanding",
                    subject,
                    {
                        "version": VERSION,
                        "status": "no_intelligible_speech",
                        "source": source_reference,
                        "visual_video_understanding": False,
                        "limitations": [
                            "Silent or unintelligible audio does not establish absent visual content."
                        ],
                    },
                )
            provenance = upload.data.get("transcription", {})
        if not text.strip():
            return await self.record(
                "content_understanding",
                subject,
                {
                    "version": VERSION,
                    "status": "speech_unavailable",
                    "source": source_reference,
                    "visual_video_understanding": False,
                },
            )
        source = speech_source(text, provenance)
        settings = get_settings()
        from app.services.foundation_controls import routed_models

        models, route_version = await routed_models(
            self.db, "analysis", [settings.model_analysis, *settings.llm_model_fallbacks.split(",")]
        )
        revision = {
            "schema_version": VERSION,
            "schema_digest": fingerprint(SpeechFacts.model_json_schema()),
            "prompt_digest": hashlib.sha256(
                (PROMPTS / "speech_facts.v1.md").read_bytes()
                + (PROMPTS / "system.v1.md").read_bytes()
            ).hexdigest(),
            "model_candidates": models,
            "route_version": route_version,
        }
        key = "speech-understanding:" + fingerprint([source, revision, deep])
        cached = await self.db.scalar(
            select(EngineEvent).where(
                EngineEvent.user_id == self.user_id, EngineEvent.event_key == key
            )
        )
        if cached:
            from datetime import datetime

            if (
                cached.data.get("expires_at")
                and aware(datetime.fromisoformat(cached.data["expires_at"])) <= now()
            ):
                await self.db.delete(cached)
                await self.db.flush()
                cached = None
        if cached:
            SpeechFacts.model_validate(cached.data["facts"], context={"source": source})
            # A separate receipt preserves this post/upload even for identical reposts.
            return await self.record(
                "content_understanding",
                subject,
                {**cached.data, "source": source_reference, "reused_analysis_id": cached.id},
            )
        started = now()
        result = await LLMClient(self.db, self.user_id, self.run_id).generate(
            "speech_facts",
            {**source, "analysis_depth": "deep" if deep else "ordinary"},
            SpeechFacts,
        )
        facts = SpeechFacts.model_validate(result.model_dump(), context={"source": source})
        from app.services.analysis_provenance import call_provenance

        revision.update(
            await call_provenance(self.db, self.user_id, self.run_id, "speech_facts", started)
        )
        observations = []
        for item in facts.observations:
            segment = (
                source["segments"][item.segment_index] if item.segment_index is not None else None
            )
            observations.append(
                {
                    **item.model_dump(),
                    "start_seconds": segment["start_seconds"] if segment else None,
                    "end_seconds": segment["end_seconds"] if segment else None,
                    "provenance": revision,
                }
            )
        data = {
            "version": VERSION,
            "status": "complete_transcript_scope",
            "source": source_reference,
            "source_fingerprint": fingerprint(source),
            "facts": facts.model_dump(),
            "observations": observations,
            "deep_pass": deep,
            "provenance": revision,
            "timing_available": bool(source["segments"]),
            "speech_timing": source["segments"],
            "component_states": {
                name: "observed_in_speech"
                if any(o.kind == name for o in facts.observations)
                else "not_detected_in_available_speech"
                for name in ["hook", "cta", "payoff"]
            },
            "whitespace_tokens_per_media_minute": len(text.split())
            * 60
            / source["duration_seconds"]
            if finite_seconds(source["duration_seconds"]) and source["duration_seconds"] > 0
            else None,
            "pacing_basis": "whitespace_tokens_per_observed_media_duration_not_visual_cut_pacing",
            "visual_video_understanding": False,
            "ocr": {"status": "unsupported_video_visual_scope"},
            "scenes": {"status": "unsupported_video_visual_scope"},
            "visible_actions": {"status": "unsupported_video_visual_scope"},
            "confidence_calibrated": False,
            "expires_at": aware(upload.expires_at).isoformat()
            if upload
            else (now() + timedelta(days=30)).isoformat(),
            "limitations": [
                "Spoken claims do not verify visible actions.",
                "No cut timing, visual pacing or originality is inferred from transcripts.",
            ],
        }
        return await self.record("content_understanding", subject, data, key)

    async def deep_batch(self, count=8):
        from app.schemas.understanding import UnderstandingInput

        service = IngestionService(self.db, self.user_id)
        account = await service.account()
        selected, reasons = contrasting(await service.posts(account), count)
        if len(selected) < 5:
            return {
                "status": "insufficient_complete_examples",
                "available": len(selected),
                "required_minimum": 5,
                "ordinary_analysis_preserved": True,
            }
        results = []
        for post in selected:
            result = await self.analyze(
                UnderstandingInput(post_id=post.id, allow_external_analysis=True), deep=True
            )
            results.append(
                {
                    "post_id": post.id,
                    "selection_reason": reasons[post.id],
                    "review_id": result["id"],
                    "status": result["data"]["status"],
                }
            )
            await self.db.commit()
        return {
            "status": "completed"
            if all(r["status"].startswith("complete_") for r in results)
            else "completed_with_gaps",
            "results": results,
            "ordinary_analysis_preserved": True,
            "performance_basis": "observed_lifetime_likes_within_format_not_mature_success",
        }


def validate_case(case, prediction):
    return (
        SCHEMAS[case["schema_name"]]
        .model_validate(prediction, context={"source": case["source"]})
        .model_dump(mode="json")
    )


async def save_gold(db, user_id, body):
    cases = body.model_dump(mode="json")["cases"]
    for case in cases:
        validate_case(case, case["expected"])
    existing = await db.scalar(
        select(EngineEvent).where(
            EngineEvent.user_id == user_id,
            EngineEvent.kind == "analysis_gold",
            EngineEvent.data["name"].as_string() == body.name,
            EngineEvent.data["revision"].as_string() == body.revision,
        )
    )
    if existing:
        if existing.data["fingerprint"] != fingerprint(cases):
            raise AppError(
                "GOLD_VERSION_CONFLICT", "Use a new revision for changed gold labels", 409
            )
        return {"id": existing.id, "kind": existing.kind, "data": existing.data}
    return await UnderstandingService(db, user_id).record(
        "analysis_gold",
        user_id,
        {
            **body.model_dump(mode="json"),
            "schema_version": VERSION,
            "fingerprint": fingerprint(cases),
        },
    )


async def evaluate(db, user_id, body):
    gold = await owned(db, EngineEvent, body.gold_id, user_id)
    if gold.kind != "analysis_gold" or gold.data.get("schema_version") != VERSION:
        raise AppError("GOLD_SCHEMA_INCOMPATIBLE", "Use a current versioned gold set", 409)
    cases = gold.data["cases"]
    if set(body.predictions) != {c["case_id"] for c in cases}:
        raise AppError("EVALUATION_COVERAGE", "Supply exactly every gold case once", 422)
    results = []
    for case in cases:
        try:
            actual = validate_case(case, body.predictions[case["case_id"]])
            expected = validate_case(case, case["expected"])
            results.append(
                {
                    "case_id": case["case_id"],
                    "schema_valid": True,
                    "exact_match": actual == expected,
                }
            )
        except (ValidationError, ValueError):
            results.append(
                {"case_id": case["case_id"], "schema_valid": False, "exact_match": False}
            )
    rate = sum(r["exact_match"] for r in results) / len(results)
    drift, reference = None, None
    if body.baseline_evaluation_id:
        baseline = await owned(db, EngineEvent, body.baseline_evaluation_id, user_id)
        if (
            baseline.kind != "analysis_evaluation"
            or baseline.data.get("gold_fingerprint") != gold.data["fingerprint"]
            or baseline.data.get("schema_version") != VERSION
        ):
            raise AppError(
                "DRIFT_REFERENCE_INCOMPATIBLE", "Compare the same gold cases and schema", 409
            )
        reference = baseline.data["exact_match_rate"]
        drift = reference - rate > body.permitted_exact_match_drop
    return await UnderstandingService(db, user_id).record(
        "analysis_evaluation",
        gold.id,
        {
            "schema_version": VERSION,
            "gold_id": gold.id,
            "gold_fingerprint": gold.data["fingerprint"],
            "model": body.model,
            "prompt_revision": body.prompt_revision,
            "case_results": results,
            "exact_match_rate": rate,
            "baseline_rate": reference,
            "drift_detected": drift,
            "minimum_sample_guarantee": False,
            "confidence_calibrated": False,
            "basis": "submitted_predictions_exact_schema_and_label_match_not_semantic_accuracy",
            "live_provider_execution": False,
        },
    )
