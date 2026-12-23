from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.inputs import Input


class BrandMission(Input):
    lead_id: str
    idea_id: str
    version: int = Field(ge=1)
    contextual_post_at: datetime
    contact_on: date
    alignment_reason: str = Field(min_length=10, max_length=2000)

    @field_validator("contextual_post_at")
    @classmethod
    def timezone_required(cls, value):
        if value.tzinfo is None:
            raise ValueError("A timezone-aware contextual post time is required")
        return value


class WeeklyMissionInput(Input):
    week_start: date
    missions: list[BrandMission] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def valid_week(self):
        if self.week_start.weekday() != 0:
            raise ValueError("week_start must be Monday")
        if len({item.lead_id for item in self.missions}) != len(self.missions):
            raise ValueError("Each brand appears once per weekly mission plan")
        if len({item.idea_id for item in self.missions}) != len(self.missions):
            raise ValueError("Each contextual post must have a distinct brand mission")
        for item in self.missions:
            if not self.week_start <= item.contact_on <= self.week_start + timedelta(days=6):
                raise ValueError("Contact dates must fall within the selected week")
        return self


class MissionStep(BaseModel):
    lead_id: str
    brand_name: str
    idea_id: str
    version: int
    contextual_post_at: datetime
    calendar_post_at: datetime | None
    contact_on: date
    alignment_reason: str
    state: Literal[
        "prepare_contextual_post",
        "wait_for_contact_day",
        "ready_for_manual_contact",
        "creator_recorded_contact",
        "closed",
        "source_unavailable",
    ]
    publication_id: str | None
    warnings: list[str]


class FollowUp(BaseModel):
    lead_id: str
    brand_name: str
    communication_id: str
    due_on: date
    overdue: bool
    provenance: Literal["creator_recorded"] = "creator_recorded"


class MissionPlanView(BaseModel):
    mission_plan_id: str
    week_start: date
    target_brands: int
    missions: list[MissionStep]
    due_follow_ups: list[FollowUp]
    automatically_sent: Literal[False] = False


class MissionPlanList(BaseModel):
    plans: list[MissionPlanView]
