import re
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Audience(Input):
    age: str = Field(max_length=100)
    gender: str = Field(max_length=100)
    location: str = Field(max_length=200)
    language: str = Field(max_length=100)


class QuestionnaireInput(Input):
    niche: str = Field(min_length=1, max_length=200, title="Your content niche")
    sub_niche: str = Field(default="", max_length=200, title="Sub-niche")
    category: str = Field(min_length=1, max_length=200, title="Creator category")
    target_audience: Audience = Field(title="Target audience")
    goals: list[Literal["followers", "leads", "sales", "brand_deals"]] = Field(
        min_length=1, max_length=4, title="Your goals"
    )
    monetization_status: str = Field(max_length=500, title="How you earn from content")
    posts_per_week: int = Field(ge=1, le=50, title="Posting capacity per week")
    tone: str = Field(min_length=1, max_length=500, title="Tone and personality")
    camera_boundaries: str = Field(max_length=1000, title="What you will and won't show on camera")
    disliked_content: str = Field(default="", max_length=1000, title="Content you dislike")
    competitors: list[str] = Field(default_factory=list, max_length=10, title="Competitors")
    products_services: str = Field(default="", max_length=2000, title="Products or services")
    cta_preference: Literal["follow", "DM", "link", "WhatsApp", "other"] = Field(
        title="Preferred call to action"
    )
    output_language: Literal["auto", "Urdu", "Roman Urdu", "Arabic", "English", "mixed"] = Field(
        default="auto", title="Audit language"
    )


class HandleInput(Input):
    username: str = Field(pattern=r"^[A-Za-z0-9._]{1,30}$")


class LeaderSelectionInput(Input):
    usernames: list[str] = Field(min_length=1, max_length=3)

    @field_validator("usernames")
    @classmethod
    def handles(cls, values):
        result = [
            HandleInput(username=value.strip().lstrip("@")).username.lower() for value in values
        ]
        if len(result) != len(set(result)):
            raise ValueError("Choose distinct Instagram handles")
        return result


class ReelsInput(Input):
    limit: int = Field(default=50, ge=1, le=50)
    force_refresh: bool = False


class DeepDiveInput(Input):
    reel_shortcodes: list[str] = Field(default_factory=list, max_length=3)
    count: int = Field(default=3, ge=1, le=3)
    force_refresh: bool = False

    @field_validator("reel_shortcodes")
    @classmethod
    def codes(cls, values):
        if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", v) for v in values):
            raise ValueError("Use reel shortcodes, not arbitrary URLs")
        return values


class ForceRefreshInput(Input):
    force_refresh: bool = False


class AuditInput(Input):
    wait_for_questionnaire: bool = False
    force_refresh: bool = False


class RegenerateInput(Input):
    instruction: str = Field(default="Create a fresh variation", max_length=1000)


class FeedbackInput(Input):
    status: Literal["used", "liked", "disliked", "posted"]
    posted_reel_url: str | None = None
    note: str = Field(default="", max_length=1000)

    @field_validator("posted_reel_url")
    @classmethod
    def instagram_url(cls, value):
        if value is None:
            return None
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"instagram.com", "www.instagram.com"}
            or not re.fullmatch(r"/reel/[A-Za-z0-9_-]+/?", parsed.path)
        ):
            raise ValueError("Use a public HTTPS Instagram reel URL")
        return "https://www.instagram.com" + parsed.path.rstrip("/") + "/"


class MemoryPatch(Input):
    content: str = Field(min_length=1, max_length=2000)
    importance: int = Field(default=3, ge=1, le=5)


class RecommendationInput(Input):
    question: str = Field(
        default="Generate 3 ready-to-shoot reels for me this week",
        max_length=2000,
        description="Creative focus / planning question for the 3 full content ideas",
    )


class JobAccepted(BaseModel):
    job_id: str
    status: str


class AuditAccepted(BaseModel):
    audit_id: str
    status: str


class RunView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    kind: str
    status: str
    steps: dict
    warnings: list[str]
    cost_totals: dict
