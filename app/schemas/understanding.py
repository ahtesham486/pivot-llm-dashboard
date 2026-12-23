"""Stage 2 contracts: interpretations must point to observed source text."""

import math
from typing import Any, Literal

from pydantic import Field, ValidationInfo, model_validator

from app.schemas.foundations import StrictInput


class SpeechSegment(StrictInput):
    start_seconds: float = Field(ge=0)
    end_seconds: float = Field(gt=0)
    text: str = Field(min_length=1, max_length=10000)

    @model_validator(mode="after")
    def interval(self):
        if self.end_seconds <= self.start_seconds:
            raise ValueError("Segment must have a positive observed interval")
        return self


class SpeechObservation(StrictInput):
    kind: Literal["hook", "body", "cta", "payoff", "topic", "spoken_action"]
    description: str = Field(min_length=1, max_length=3000)
    quote: str = Field(min_length=1, max_length=3000)
    segment_index: int | None = Field(default=None, ge=0)
    confidence: Literal["low", "medium", "high", "unknown"]


class SpeechFacts(StrictInput):
    observations: list[SpeechObservation] = Field(max_length=80)
    languages: list[str] = Field(max_length=12)
    limitations: list[str] = Field(max_length=20)

    @model_validator(mode="after")
    def grounding(self, info: ValidationInfo):
        if info.context is None:
            return self
        source = info.context.get("source", {})
        segments = source.get("segments", [])
        for observation in self.observations:
            if observation.quote not in source.get("transcript", ""):
                raise ValueError("Every observation must quote observed speech")
            if observation.segment_index is not None:
                if (
                    observation.segment_index >= len(segments)
                    or observation.quote not in segments[observation.segment_index]["text"]
                ):
                    raise ValueError("Timestamp claims require an exact observed segment")
        return self


class UnderstandingInput(StrictInput):
    post_id: str | None = Field(default=None, max_length=36)
    upload_id: str | None = Field(default=None, max_length=36)
    allow_external_analysis: Literal[True]

    @model_validator(mode="after")
    def one_source(self):
        if bool(self.post_id) == bool(self.upload_id):
            raise ValueError("Choose exactly one current-account post or owned upload")
        return self


class DeepFinding(StrictInput):
    observation: str = Field(min_length=1, max_length=3000)
    quote: str = Field(min_length=1, max_length=3000)


class DeepFacts(StrictInput):
    findings: list[DeepFinding] = Field(max_length=30)
    hypotheses: list[str] = Field(max_length=12)
    limitations: list[str] = Field(max_length=20)

    @model_validator(mode="after")
    def grounding(self, info: ValidationInfo):
        if info.context is not None and any(
            f.quote not in info.context.get("source", {}).get("source_text", "")
            for f in self.findings
        ):
            raise ValueError("Deep interpretation must quote ordinary observed facts")
        return self


class DeepBatchInput(StrictInput):
    count: int = Field(default=8, ge=5, le=10)


class UnderstandingView(StrictInput):
    id: str
    kind: str
    data: dict[str, Any]


class UnderstandingPage(StrictInput):
    items: list[UnderstandingView]


class GoldCase(StrictInput):
    case_id: str = Field(min_length=1, max_length=80)
    schema_name: Literal["speech", "image", "sequence"]
    source: dict[str, Any]
    expected: dict[str, Any]


class GoldInput(StrictInput):
    name: str = Field(min_length=1, max_length=100)
    revision: str = Field(min_length=1, max_length=80)
    provenance: str = Field(min_length=1, max_length=1000)
    authorized_for_evaluation: Literal[True]
    cases: list[GoldCase] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_cases(self):
        if len({c.case_id for c in self.cases}) != len(self.cases):
            raise ValueError("Gold case IDs must be unique")
        return self


class EvaluationInput(StrictInput):
    gold_id: str
    model: str = Field(min_length=1, max_length=200)
    prompt_revision: str = Field(min_length=1, max_length=100)
    predictions: dict[str, dict[str, Any]]
    baseline_evaluation_id: str | None = None
    permitted_exact_match_drop: float = Field(default=0, ge=0, le=1)


class AdmissionView(StrictInput):
    post_id: str
    tier: Literal["metadata", "mid", "deep"]
    reason: str
    expensive_video_visual_analysis: bool = False


def finite_seconds(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )
