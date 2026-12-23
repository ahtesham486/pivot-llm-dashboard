from datetime import date
from typing import Literal

from pydantic import Field, model_validator

from app.schemas.inputs import Input


class SeriesInput(Input):
    title: str = Field(min_length=1, max_length=300)
    premise: str = Field(min_length=1, max_length=3000)
    episode_titles: list[str] = Field(min_length=1, max_length=30)
    occasion_id: str | None = None


class EpisodeAction(Input):
    action: Literal["complete", "undo", "skip", "pause"]
    idea_id: str | None = None


class OccasionInput(Input):
    title: str = Field(min_length=1, max_length=300)
    start_date: date
    end_date: date
    countries: list[str] = Field(default_factory=list, max_length=200)
    languages: list[str] = Field(default_factory=list, max_length=100)
    confirmed: bool
    sensitive: bool = False
    source_url: str = Field(max_length=2000)


class OccasionPreference(Input):
    action: Literal["follow", "mute", "off", "on"]


class CreativeRequest(Input):
    lane: Literal["own", "leader", "trend"] = "own"
    format: Literal["reel", "carousel", "static"] = "reel"
    objective: Literal["grow", "engage", "both"] = "both"
    brief: str = Field(default="", max_length=10000)
    effort: Literal["quick", "standard", "pro"] = "standard"
    series_id: str | None = None
    occasion_id: str | None = None


class AttributionCorrection(Input):
    confirmed: Literal[True]
    idea_id: str | None = None
    version: int | None = Field(default=None, ge=1)
    origin: Literal["creator_original", "unknown"] = "unknown"

    @model_validator(mode="after")
    def exact_version(self):
        if bool(self.idea_id) != (self.version is not None):
            raise ValueError("Select an idea and its exact saved version together, or clear both")
        return self
