from typing import Literal

from pydantic import Field, ValidationInfo, model_validator

from app.schemas.audit import StrictModel
from app.schemas.engine import StoryPackage
from app.schemas.inputs import Input


class SupportInput(Input):
    version: int = Field(ge=1)


class SupportAction(StrictModel):
    timing: Literal["before_post", "first_hour", "later"]
    action: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=2000)


class DistributionSupport(StrictModel):
    share_trigger: str = Field(min_length=1, max_length=2000)
    save_value: str = Field(min_length=1, max_length=2000)
    cover_options: list[str] = Field(min_length=2, max_length=3)
    first_hour: list[SupportAction] = Field(min_length=2, max_length=8)
    limitations: list[str]


class DailyStoriesInput(Input):
    count: Literal[2, 3] = 3


class StoryBoostInput(SupportInput):
    count: Literal[2, 3, 4] = 3


class StoryBoost(StrictModel):
    purpose: Literal["teaser", "launch", "follow_up", "audience_question"]
    story: StoryPackage


class StoryBoostBatch(StrictModel):
    ideas: list[StoryBoost] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def distinct(self, info: ValidationInfo):
        source = (info.context or {}).get("source", {})
        if source.get("count") and len(self.ideas) != source["count"]:
            raise ValueError("Return the requested number of standalone Story Boost ideas")
        if len({idea.purpose for idea in self.ideas}) != len(self.ideas):
            raise ValueError("Each Story Boost must have a different purpose")
        if len({idea.story.title.strip().casefold() for idea in self.ideas}) != len(self.ideas):
            raise ValueError("Story Boost titles must differ")
        if any(idea.story.guidance_tier != "general" for idea in self.ideas):
            raise ValueError("Story performance evidence is unavailable; label general guidance")
        return self
