from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator

from app.schemas.audit import StrictModel
from app.schemas.inputs import Input


class VisualReviewInput(Input):
    format: Literal["static", "carousel"]
    upload_ids: list[str] = Field(min_length=1, max_length=20)
    expected_count: int = Field(ge=1, le=20)
    source_positions: list[int] | None = Field(default=None, max_length=20)
    allow_external_analysis: Literal[True]

    @model_validator(mode="after")
    def coherent_sequence(self):
        if len(set(self.upload_ids)) != len(self.upload_ids):
            raise ValueError("Select distinct uploaded assets in display order")
        if self.expected_count < len(self.upload_ids):
            raise ValueError("Expected count cannot be smaller than supplied assets")
        if self.source_positions is not None and (
            len(self.source_positions) != len(self.upload_ids)
            or self.source_positions != sorted(set(self.source_positions))
            or any(
                position < 1 or position > self.expected_count for position in self.source_positions
            )
        ):
            raise ValueError(
                "Source positions must match upload order and lie within the expected sequence"
            )
        if self.format == "static" and (len(self.upload_ids) != 1 or self.expected_count != 1):
            raise ValueError("Static review requires exactly one image")
        return self


class VisualReviewView(BaseModel):
    model_config = ConfigDict(extra="allow")
    review_id: str
    format: Literal["static", "carousel"]
    status: str
    assets: list[dict[str, Any]]
    sequence: dict[str, Any] | None
    provided_count: int
    expected_count: int
    confidence_calibrated: bool
    learning_eligible: bool
    expires_at: datetime


class VisibleText(StrictModel):
    text: str = Field(min_length=1, max_length=3000)
    confidence: Literal["low", "medium", "high"]


class NativeVisualReviewInput(Input):
    allow_external_analysis: Literal[True]


class ImageMark(StrictModel):
    kind: Literal["platform_watermark", "brand_mark", "uncertain_mark"]
    name: str = Field(min_length=1, max_length=200)
    visible_text: str | None = Field(default=None, max_length=1000)
    region: str = Field(min_length=1, max_length=500)
    evidence: str = Field(min_length=1, max_length=1000)
    confidence: Literal["low", "medium", "high"]


class ImageFacts(StrictModel):
    asset_key: str
    media_kind: Literal["photo", "poster", "screenshot", "illustration", "mixed", "unknown"]
    visible_text: list[VisibleText] = Field(max_length=100)
    cta_text: str | None = Field(default=None, max_length=3000)
    focal_position: Literal["left", "center", "right", "full_frame", "multiple", "unknown"]
    text_density: Literal["low", "medium", "high", "unknown"]
    contrast: Literal["low", "medium", "high", "unknown"]
    hierarchy: list[str] = Field(max_length=10)
    visible_subjects: list[str] = Field(max_length=30)
    inferred_purpose: Literal["teach", "announce", "promote", "story", "entertain", "unknown"]
    observations: list[str] = Field(max_length=20)
    limitations: list[str]
    watermark_assessment: Literal["checked", "not_checkable"] = "not_checkable"
    marks: list[ImageMark] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def source_identity(self, info: ValidationInfo):
        source = (info.context or {}).get("source", {})
        if source.get("asset_key") and self.asset_key != source["asset_key"]:
            raise ValueError("Use the exact supplied asset_key")
        if self.marks and self.watermark_assessment != "checked":
            raise ValueError("Marks require a completed visible-image assessment")
        ocr = "\n".join(item.text for item in self.visible_text)
        if self.cta_text and self.cta_text not in ocr:
            raise ValueError("Visible CTA must quote recorded OCR exactly")
        for mark in self.marks:
            if mark.visible_text and mark.visible_text not in ocr:
                raise ValueError("Mark text must quote recorded visible OCR exactly")
        return self


class SequenceFrame(StrictModel):
    position: int = Field(ge=1, le=20)
    asset_key: str
    role: Literal["opening", "body", "payoff", "cta", "transition", "unknown"]
    contribution: str = Field(max_length=3000)


class SequenceFacts(StrictModel):
    frames: list[SequenceFrame] = Field(min_length=1, max_length=20)
    narrative_flow: str = Field(max_length=5000)
    missing_context: list[str] = Field(max_length=10)
    limitations: list[str]

    @model_validator(mode="after")
    def exact_order(self, info: ValidationInfo):
        source = (info.context or {}).get("source", {})
        assets = source.get("assets")
        if isinstance(assets, list) and [(row.position, row.asset_key) for row in self.frames] != [
            (item.get("position", i + 1), item["asset_key"]) for i, item in enumerate(assets)
        ]:
            raise ValueError("Preserve every supplied asset and its exact display order")
        return self
