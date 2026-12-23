from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from app.schemas.audit import StrictModel
from app.schemas.inputs import Input
from app.schemas.negative import NegativeReframe, no_creator_blame

Format = Literal["reel", "carousel", "static", "story"]
Objective = Literal["grow", "engage", "both"]
Lane = Literal["own", "leader", "trend"]


class RegisterInput(Input):
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(default="", max_length=100)
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=12, max_length=128)
    timezone: str = "Europe/London"
    consent_version: str = Field(min_length=1, max_length=100)

    @field_validator("email")
    @classmethod
    def email_address(cls, value):
        from email_validator import validate_email

        return validate_email(value, check_deliverability=False).normalized.lower()

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Use an IANA timezone") from None
        return value


class LoginInput(Input):
    email: str
    password: str = Field(max_length=128)


class CreatorProfileInput(Input):
    creator_name: str = Field(min_length=1, max_length=200)
    username: str = Field(max_length=100)
    country: str = Field(min_length=2, max_length=100)
    content_areas: list[str] = Field(min_length=1, max_length=10)
    primary_platforms: list[Literal["instagram"]] = Field(default=["instagram"], min_length=1)
    goals: list[
        Literal["followers", "engagement", "personal_brand", "monetize", "product", "brand_deals"]
    ] = Field(min_length=1, max_length=6)
    timezone: str = "Europe/London"
    language: str = Field(default="auto", max_length=100)
    strategy: Literal["balanced", "grow", "engage", "both"] = "balanced"
    ambition: Literal["consistent", "grow_fast", "viral"] = "consistent"
    time_available_minutes: int = Field(default=30, ge=5, le=480)
    constraints: list[str] = Field(default_factory=list, max_length=30)
    leader_tier: Literal["mega", "macro", "mid", "micro"] | None = None
    tone: str = Field(default="", max_length=1000)
    paused: bool = False
    # Default ON: Daily 3 must generate every day for active creators.
    # (Was False, so day-1 bootstrap worked and nothing enqueued day 2.)
    daily_auto_generate: bool = True
    # Default ON: daily Stories must generate every day, same as Daily 3.
    daily_story_auto_generate: bool = True
    daily_story_count: Literal[2, 3] = 3
    daily_delivery_time: str = Field(default="09:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    holiday_until: date | None = None
    photo_upload_id: str | None = None

    @field_validator("creator_name", "country", "username", "language", "tone", mode="before")
    @classmethod
    def trimmed_text(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("content_areas")
    @classmethod
    def unique_areas(cls, value):
        result: list[str] = []
        for item in value:
            text = item.strip()
            if not text or len(text) > 100:
                raise ValueError("Content areas must be nonblank and at most 100 characters")
            if text.casefold() not in {v.casefold() for v in result}:
                result.append(text)
        return result

    @field_validator("timezone")
    @classmethod
    def timezone_value(cls, value):
        return RegisterInput.valid_timezone(value)


class OnboardingProgressInput(Input):
    current_step: int = Field(ge=1, le=4)
    dashboard_ready: bool = False
    follower_ranges: dict[str, str] = Field(default_factory=dict, max_length=6)
    posting_frequencies: dict[str, str] = Field(default_factory=dict, max_length=6)

    @model_validator(mode="after")
    def completion_step(self):
        if self.dashboard_ready and self.current_step != 4:
            raise ValueError("Dashboard entry belongs to onboarding step 4")
        return self


class IdeaEditInput(Input):
    expected_version: int = Field(ge=1)
    changes: dict = Field(min_length=1, max_length=30)
    unlock: list[str] = Field(default_factory=list, max_length=30)


class LockInput(Input):
    expected_version: int = Field(ge=1)
    fields: list[str] = Field(max_length=30)


class HookSelectionInput(Input):
    expected_version: int = Field(ge=1)
    option: int = Field(ge=0, le=2)
    unlock: list[str] = Field(default_factory=list, max_length=3)


class IterateInput(Input):
    expected_version: int = Field(ge=1)
    instruction: str = Field(default="", max_length=2000)
    voice_transcript: str = Field(default="", max_length=2000)
    chips: list[str] = Field(default_factory=list, max_length=8)
    fields: list[str] = Field(default_factory=list, max_length=30)
    clarification: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def direction(self):
        if not self.instruction.strip() and not self.voice_transcript.strip() and not self.chips:
            raise ValueError("Supply instruction or steering chips")
        return self


class SteeringPreferenceInput(Input):
    element: str = Field(max_length=60)
    chip: str = Field(max_length=100)
    action: Literal["accept", "ignore", "clear"]


class MergeInput(Input):
    expected_version: int = Field(ge=1)
    selections: dict[str, int] = Field(min_length=1, max_length=30)


class RestoreInput(Input):
    expected_version: int = Field(ge=1)
    restore_version: int = Field(ge=1)
    unlock: list[str] = Field(default_factory=list, max_length=30)


class IdeaActionInput(Input):
    action: Literal[
        "use",
        "save",
        "not_for_me",
        "not_now",
        "archive",
        "restore",
        "in_development",
        "ready_to_film",
        "ready_to_post",
    ]


class ScheduleInput(Input):
    planned_at: datetime

    @field_validator("planned_at")
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None:
            raise ValueError("Include timezone offset")
        return value


class PlanInput(Input):
    start_date: date
    end_date: date
    publishing_days: list[int] = Field(min_length=1, max_length=7)
    approach: Literal["batch", "flexible"] = "batch"
    quantities: dict[Literal["reel", "carousel", "static"], int]
    trend_formats: list[Literal["reel", "carousel", "static"]] = Field(default_factory=list)
    platforms: list[Literal["instagram", "tiktok"]] = Field(
        default=["instagram"], min_length=1, max_length=2
    )

    @model_validator(mode="after")
    def plan_rules(self):
        if not 1 <= (self.end_date - self.start_date).days + 1 <= 31:
            raise ValueError("Plan must span 1 to 31 days inclusive")
        if len(set(self.publishing_days)) != len(self.publishing_days) or any(
            d not in range(7) for d in self.publishing_days
        ):
            raise ValueError("Use unique weekdays 0 Monday to 6 Sunday")
        if any(n < 0 for n in self.quantities.values()):
            raise ValueError("Format quantities cannot be negative")
        if len(set(self.platforms)) != len(self.platforms):
            raise ValueError("Use each platform at most once")
        if self.approach == "batch" and self.trend_formats:
            raise ValueError("Batch plans cannot reserve trend slots")
        return self


class ExtendPlanInput(Input):
    end_date: date
    quantities: dict[Literal["reel", "carousel", "static"], int]
    trend_formats: list[Literal["reel", "carousel", "static"]] = Field(default_factory=list)


class SlotPatchInput(Input):
    publish_date: date | None = None
    format: Literal["reel", "carousel", "static"] | None = None
    platforms: list[Literal["instagram", "tiktok"]] | None = Field(
        default=None, min_length=1, max_length=2
    )

    @field_validator("platforms")
    @classmethod
    def unique_platforms(cls, value):
        if value is not None and len(set(value)) != len(value):
            raise ValueError("Use each platform at most once")
        return value

    status: Literal["idea_ready", "in_production", "ready_to_publish", "published"] | None = None


class SlotGenerateInput(Input):
    evergreen: bool = False
    replacement: bool = False
    instruction: str = Field(default="", max_length=2000)
    format: Literal["reel", "carousel", "static"] | None = None


class EvidenceInput(Input):
    lane: Lane
    external_id: str = Field(min_length=1, max_length=160)
    format: Format = "reel"
    caption: str = Field(default="", max_length=10000)
    transcript: str | None = Field(default=None, max_length=100000)
    metrics: dict[str, float | None] = Field(default_factory=dict)
    observed_at: datetime
    expires_at: datetime | None = None
    source_url: str = Field(max_length=2000)
    acquisition: Literal["apify", "meta", "creator_upload", "verified_import"]
    support_accounts: int = Field(default=0, ge=0)
    previous_views: float | None = Field(default=None, ge=0)
    previous_observed_at: datetime | None = None
    topic: str = Field(default="", max_length=500)
    authorized: bool

    @field_validator("metrics")
    @classmethod
    def valid_metrics(cls, value):
        import math

        if any(v is not None and (not math.isfinite(v) or v < 0) for v in value.values()):
            raise ValueError("Metrics must be finite nonnegative observations or null")
        return value

    @field_validator("observed_at", "expires_at", "previous_observed_at")
    @classmethod
    def timestamps(cls, value):
        if value is not None and value.tzinfo is None:
            raise ValueError("Include timezone offset")
        return value


class DraftInput(Input):
    version: int = Field(ge=1)
    transcript: str = Field(min_length=1, max_length=100000)
    transcript_source: Literal["creator_supplied", "provider"] = "creator_supplied"
    save: bool = False


class DraftUploadInput(Input):
    version: int = Field(ge=1)
    upload_id: str
    save: bool = False


class PublicationInput(Input):
    platform_post_id: str = Field(min_length=1, max_length=160)
    idea_id: str | None = None
    version: int | None = Field(default=None, ge=1)
    origin: Literal[
        "daily3_untouched", "daily3_edited", "creator_refined", "creator_original", "unknown"
    ] = "unknown"
    published_at: datetime

    @field_validator("published_at")
    @classmethod
    def timestamp(cls, value):
        if value.tzinfo is None:
            raise ValueError("Include timezone offset")
        return value


class ObservationInput(Input):
    checkpoint: Literal["early", "d7", "d28"]
    observed_at: datetime
    metrics: dict[str, float | None]

    @field_validator("metrics")
    @classmethod
    def metric_values(cls, value):
        return EvidenceInput.valid_metrics(value)

    @field_validator("observed_at")
    @classmethod
    def observation_timestamp(cls, value):
        return PublicationInput.timestamp(value)


class Citation(StrictModel):
    source_id: str
    metric: str | None = None
    value: float | None = None


class Slide(StrictModel):
    number: int = Field(ge=1)
    role: Literal["opening", "body", "payoff", "cta"]
    text: str
    visual_direction: str
    alt_text: str


class CarouselPackage(StrictModel):
    title: str
    angle: str
    hook: str
    alternative_hooks: list[str] = Field(min_length=2, max_length=2)
    slides: list[Slide] = Field(min_length=2, max_length=20)
    caption: str
    cta: str
    accessibility: str

    @model_validator(mode="after")
    def ordered(self):
        if [s.number for s in self.slides] != list(range(1, len(self.slides) + 1)):
            raise ValueError("Every ordered slide must be present exactly once")
        if self.slides[0].role != "opening" or self.slides[-1].role != "cta":
            raise ValueError("Carousel needs opening and final CTA")
        return self


class StaticPackage(StrictModel):
    title: str
    angle: str
    hook: str
    alternative_hooks: list[str] = Field(min_length=2, max_length=2)
    visual_concept: str
    composition: str
    on_screen_text: str
    caption: str
    cta: str
    alt_text: str


class StoryFrame(StrictModel):
    order: int = Field(ge=1)
    text: str
    visual_direction: str
    interaction: Literal["none", "poll", "question", "link", "slider"]


class StoryPackage(StrictModel):
    title: str
    angle: str
    hook: str
    alternative_hooks: list[str] = Field(min_length=2, max_length=2)
    frames: list[StoryFrame] = Field(min_length=2, max_length=4)
    caption: str
    cta: str
    guidance_tier: Literal["own_story_evidence", "general"]

    @model_validator(mode="after")
    def ordered(self):
        if [f.order for f in self.frames] != list(range(1, len(self.frames) + 1)):
            raise ValueError("Story frames must be complete and ordered")
        return self


class EngineIdea(StrictModel):
    format: Format
    lane: Lane
    objective: Objective
    category: Literal["hook", "format", "topic", "timing", "audio", "negative"]
    rationale: str
    evidence: list[Citation] = Field(min_length=1)
    content: dict
    limitations: list[str]
    negative_reframe: NegativeReframe | None = None

    @model_validator(mode="after")
    def package(self, info: ValidationInfo):
        from app.schemas.audit import ContentPiece

        schemas: dict[str, type[BaseModel]] = {
            "reel": ContentPiece,
            "carousel": CarouselPackage,
            "static": StaticPackage,
            "story": StoryPackage,
        }
        if self.format not in schemas:
            raise ValueError("Unsupported production format")
        schemas[self.format].model_validate(self.content)
        source = (info.context or {}).get("source", {})
        selected_category = (source.get("selected_concept") or {}).get("category")
        if selected_category and selected_category != self.category:
            raise ValueError("Preserve the selected recommendation category")
        if self.category == "negative":
            if self.negative_reframe is None:
                raise ValueError(
                    "Negative recommendations need an explicit stop-doing and alternative frame"
                )
            no_creator_blame({"content": self.content, "rationale": self.rationale})
        elif self.negative_reframe is not None:
            raise ValueError("Only negative recommendations use a stop-doing frame")
        cited_ids = {citation.source_id for citation in self.evidence}
        if (
            source
            and self.category == "negative"
            and not any(
                item.get("id") in cited_ids and item.get("qualification") == "qualified_negative"
                for item in source.get("evidence", [])
            )
        ):
            raise ValueError("Negative-pattern recommendations require qualified negative evidence")
        if (
            source
            and self.format == "story"
            and self.content.get("guidance_tier") == "own_story_evidence"
            and not any(
                self.lane == "own"
                and item.get("id") in cited_ids
                and item.get("format") == "story"
                and item.get("qualification") == "qualified_positive"
                for item in source.get("evidence", [])
            )
        ):
            raise ValueError("Own Story performance claims require qualified own Story evidence")
        for field in ("format", "lane", "objective"):
            if field in source and source[field] != getattr(self, field):
                raise ValueError(f"Preserve the exact requested {field}")
        if isinstance(source.get("evidence"), list):
            from app.core.errors import AppError
            from app.services.engine_policy import validate_references

            try:
                referenced_ids = {citation.source_id for citation in self.evidence}
                if self.category != "negative" and any(
                    item.get("id") in referenced_ids
                    and (
                        item.get("known_negative")
                        or item.get("qualification") == "qualified_negative"
                    )
                    for item in source["evidence"]
                ):
                    raise ValueError("Known negative evidence may support avoidance/reframing only")
                validate_references(self.model_dump(mode="json"), source["evidence"])
            except AppError as exc:
                raise ValueError(exc.message) from None
        return self


class DraftAlignmentFinding(StrictModel):
    element: Literal["hook", "premise", "talking_points", "payoff", "cta"]
    assigned_path: list[str | int] = Field(min_length=1, max_length=8)
    assigned_quote: str = Field(min_length=1, max_length=3000)
    draft_quote: str | None = Field(default=None, max_length=3000)
    verdict: Literal["kept", "changed", "omitted", "not_assessable"]
    explanation: str = Field(min_length=1, max_length=3000)


class DraftAssessment(StrictModel):
    alignment: list[DraftAlignmentFinding] = Field(min_length=1, max_length=30)
    kept: list[str]
    changed: list[str]
    omitted: list[str]
    strengths: list[str]
    fixes: list[str] = Field(max_length=5)
    limitations: list[str]

    @model_validator(mode="after")
    def grounded_alignment(self, info: ValidationInfo):
        source = (info.context or {}).get("source", {})
        if isinstance(source.get("assigned_brief"), dict) and isinstance(
            source.get("draft_transcript"), str
        ):
            from app.core.errors import AppError
            from app.services.draft_validation import validate_alignment

            try:
                validate_alignment(self, source["assigned_brief"], source["draft_transcript"])
            except AppError as exc:
                raise ValueError(exc.message) from None
            for verdict, field in (
                ("kept", "kept"),
                ("changed", "changed"),
                ("omitted", "omitted"),
            ):
                setattr(
                    self,
                    field,
                    [
                        f"{item.element}: {item.explanation}"
                        for item in self.alignment
                        if item.verdict == verdict
                    ],
                )
        return self


class Candidate(StrictModel):
    title: str
    angle: str
    hook: str
    outline: list[str] = Field(min_length=2, max_length=8)
    cta: str
    category: Literal["hook", "format", "topic", "timing", "audio", "negative"]
    rationale: str
    evidence: list[Citation] = Field(min_length=1)
    negative_reframe: NegativeReframe | None = None
    fits: dict[
        Literal["reel", "carousel", "static", "story"],
        Literal["strong", "acceptable", "weak", "invalid"],
    ]

    @model_validator(mode="after")
    def negative_frame(self):
        if self.category == "negative":
            if self.negative_reframe is None:
                raise ValueError("Provide a stop-doing frame and a concrete alternative")
            no_creator_blame(self.model_dump())
        elif self.negative_reframe is not None:
            raise ValueError("Non-negative candidates cannot claim a stop-doing frame")
        return self


class CandidateBatch(StrictModel):
    lane: Lane
    candidates: list[Candidate] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def grounded_candidates(self, info: ValidationInfo):
        source = (info.context or {}).get("source", {})
        if source.get("lane") and self.lane != source["lane"]:
            raise ValueError("Candidate batch must preserve the requested source lane")
        if isinstance(source.get("evidence"), list):
            from app.core.errors import AppError
            from app.services.engine_policy import validate_references

            for candidate in self.candidates:
                cited_ids = {citation.source_id for citation in candidate.evidence}
                if candidate.category != "negative" and any(
                    item.get("id") in cited_ids
                    and (
                        item.get("known_negative")
                        or item.get("qualification") == "qualified_negative"
                    )
                    for item in source["evidence"]
                ):
                    raise ValueError(
                        "Known negative examples cannot support positive recommendations"
                    )
                if candidate.category == "negative" and not any(
                    item.get("id") in cited_ids
                    and item.get("qualification") == "qualified_negative"
                    for item in source["evidence"]
                ):
                    raise ValueError("Negative candidates require qualified negative evidence")
                try:
                    validate_references(candidate.model_dump(mode="json"), source["evidence"])
                except AppError as exc:
                    raise ValueError(exc.message) from None
        return self


class PublishAsset(Input):
    kind: Literal["image", "video"]
    url: str = Field(max_length=3000)


class PublishInput(Input):
    version: int = Field(ge=1)
    approved: Literal[True]
    scheduled_at: datetime
    assets: list[PublishAsset] = Field(min_length=1, max_length=20)
    mode: Literal["automatic", "manual"] = "automatic"

    @field_validator("scheduled_at")
    @classmethod
    def timestamp(cls, value):
        return PublicationInput.timestamp(value)


class OriginalIdeaInput(Input):
    original: str = Field(min_length=1, max_length=20000)
    format: Literal["reel", "carousel", "static"] = "reel"
    instruction: str = Field(
        default="Improve clarity and execution while preserving the premise", max_length=2000
    )
