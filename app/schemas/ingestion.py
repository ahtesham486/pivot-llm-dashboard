from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator

from app.schemas.foundations import StrictInput


class SyncInput(StrictInput):
    mode: Literal["bootstrap", "discover", "reconnect"] = "discover"
    force: bool = False


class CaptionTopic(StrictInput):
    topic: str = Field(min_length=1, max_length=120)
    quote: str = Field(min_length=1, max_length=1000)


class CaptionFacts(StrictInput):
    topics: list[CaptionTopic] = Field(max_length=12)
    hook_text: str | None = Field(default=None, max_length=2000)
    cta_text: str | None = Field(default=None, max_length=2000)
    limitations: list[str] = Field(max_length=12)

    @model_validator(mode="after")
    def source_quotes(self, info: ValidationInfo):
        if info.context is not None:
            text = info.context.get("source", {}).get("caption", "")
            if any(
                quote not in text
                for quote in [
                    *[t.quote for t in self.topics],
                    *[v for v in [self.hook_text, self.cta_text] if v],
                ]
            ):
                raise ValueError("Caption facts must quote the supplied caption exactly")
        return self


class AnalysisMigrationInput(StrictInput):
    target_revision: str = Field(min_length=1, max_length=80)


class SyncView(BaseModel):
    account_id: str
    provider_user_id: str
    status: str
    data: dict[str, Any]


class PostView(BaseModel):
    id: str
    media_id: str
    format: str
    published_at: datetime
    data: dict[str, Any]


class PostList(BaseModel):
    items: list[PostView]
    next_cursor: str | None = None


class MatchInput(StrictInput):
    confirm_inference: bool = False


class MatchIntent(StrictInput):
    idea_id: str = Field(min_length=1, max_length=36)
    version: int = Field(ge=1)


class MatchIntentView(BaseModel):
    id: str
    idea_id: str
    version: int
    account_id: str
    provider_user_id: str
    expires_at: datetime
    publication_confirmed: bool


class MatchView(BaseModel):
    publication_id: str
    status: str
    candidates: list[dict[str, Any]]
    selected: dict[str, Any] | None = None
    thresholds: dict[str, float]


class PublicationReceipt(BaseModel):
    id: str
    origin: str
    verified: bool
    baseline: dict[str, Any]


class PublicationItem(PublicationReceipt):
    platform_post_id: str
    idea_id: str | None
    version: int | None
    published_at: datetime


class PublicationPage(BaseModel):
    items: list[PublicationItem]
    offset: int
    limit: int


class AttributionReceipt(BaseModel):
    id: str
    idea_id: str | None
    version: int | None
    origin: str
    verified: bool
    issued_reports_rewritten: bool


class ObservationReceipt(BaseModel):
    id: str
    checkpoint: str
    data: dict[str, Any]


class ObservationView(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    checkpoint: str
    observed_at: datetime
    metrics: dict[str, float | None] = Field(default_factory=dict)
    provenance: str = "unverified_legacy"
    mature: bool | None = None
    learning_eligible: bool = False


class ObservationsView(BaseModel):
    publication_id: str
    baseline: dict[str, Any]
    observations: list[ObservationView]


class PublicationBaselineView(BaseModel):
    publication_id: str
    frozen_at_publication: dict[str, Any]
    available_checkpoints: list[str]
    historical_reconstruction: bool
    causal_uplift_claim: bool


class MeasurementView(BaseModel):
    version: str
    platform: str
    formats: list[str]
    observation_basis: str
    source_compatibility: str
    counters: dict[str, str]
    rates: dict[str, dict[str, str]]
    missing_value: None = None
    comparability: list[str]
    confidence: str
    inferred_metrics: bool


class OnboardingView(BaseModel):
    progress: dict[str, Any] = Field(default_factory=dict)
    ingestion: dict[str, int]
    steps: list[dict[str, Any]]
    platforms: list[dict[str, Any]]
    leading_creators: dict[str, Any]
    analysis: dict[str, Any] | None
    unsupported_platforms: list[str]
    policy_version: str


class NativeAssetsView(BaseModel):
    model_config = ConfigDict(extra="allow")
    assets: list[dict[str, Any]]
    complete: bool
