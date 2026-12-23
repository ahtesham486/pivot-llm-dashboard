from typing import Literal

from pydantic import Field, HttpUrl, ValidationInfo, model_validator

from app.schemas.audit import StrictModel
from app.schemas.inputs import Input


class DiscoveryFieldsInput(Input):
    display_name: str | None = Field(default=None, max_length=200)
    biography: str | None = Field(default=None, max_length=3000)
    website: HttpUrl | None = None


class DiscoveryInput(Input):
    version: int = Field(ge=1)
    confirmed_location: str | None = Field(default=None, min_length=1, max_length=200)
    visible_description: str | None = Field(default=None, min_length=1, max_length=3000)


class GroundedWording(StrictModel):
    text: str = Field(min_length=1, max_length=500)
    source_id: str
    quote: str = Field(min_length=1, max_length=1000)


class DiscoveryPackage(StrictModel):
    keywords: list[GroundedWording] = Field(min_length=1, max_length=10)
    on_screen_wording: list[GroundedWording] = Field(min_length=1, max_length=5)
    hashtags: list[GroundedWording] = Field(max_length=5)
    alt_text: str | None = Field(max_length=2000)
    location: str | None = Field(max_length=200)
    guidance_tier: Literal["content_grounded_general"]
    limitations: list[str] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def grounded(self, info: ValidationInfo):
        source = (info.context or {}).get("source")
        if not source:
            return self
        texts = source["texts"]
        for item in self.keywords + self.on_screen_wording + self.hashtags:
            if item.source_id not in texts or item.quote not in texts[item.source_id]:
                raise ValueError("Each suggestion requires an exact quote from a supplied source")
        tags = [item.text.casefold() for item in self.hashtags]
        if len(tags) != len(set(tags)):
            raise ValueError("Duplicate hashtags are not permitted")
        banned = {"#f4f", "#followforfollow", "#likeforlike", "#l4l", "#follow4follow"}
        if any(
            not tag.startswith("#") or not tag[1:].replace("_", "").isalnum() or tag in banned
            for tag in tags
        ):
            raise ValueError("Use relevant, single, non-spam hashtags")
        if self.location != source.get("confirmed_location"):
            raise ValueError("Location must match creator-confirmed location, or be null")
        if self.alt_text and not source.get("visible_description"):
            raise ValueError("Alt text requires a creator-supplied description of the actual image")
        return self
