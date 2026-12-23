from datetime import date
from typing import Literal

from pydantic import Field, ValidationInfo, field_validator, model_validator

from app.schemas.audit import StrictModel
from app.schemas.inputs import Input


class WeeklyStrategyInput(Input):
    week_start: date
    available_minutes: list[int] = Field(min_length=7, max_length=7)
    goal: Literal["grow", "engage", "both"] = "both"
    notes: str = Field(default="", max_length=2000)

    @field_validator("week_start")
    @classmethod
    def monday(cls, value):
        if value.weekday() != 0:
            raise ValueError("week_start must be a Monday")
        return value

    @field_validator("available_minutes")
    @classmethod
    def budgets(cls, value):
        if any(minutes < 0 or minutes > 480 for minutes in value):
            raise ValueError("Each daily budget must be between zero and 480 minutes")
        return value


class StrategyDay(StrictModel):
    day: date
    action: Literal["post", "prepare", "rest"]
    objective: Literal["grow", "engage", "both"]
    effort: Literal["quick", "standard", "pro"] | None
    planned_minutes: int = Field(ge=0, le=480)
    format_tests: list[Literal["reel", "carousel", "static", "story"]] = Field(max_length=4)
    direction: str = Field(min_length=1, max_length=2000)


class WeeklyStrategy(StrictModel):
    goal: Literal["grow", "engage", "both"]
    goals: list[str] = Field(min_length=1, max_length=5)
    days: list[StrategyDay] = Field(min_length=7, max_length=7)
    limitations: list[str]

    @model_validator(mode="after")
    def respect_week_and_time(self, info: ValidationInfo):
        from datetime import timedelta

        source = (info.context or {}).get("source", {})
        if "week_start" not in source:
            return self
        start = date.fromisoformat(str(source["week_start"]))
        if [row.day for row in self.days] != [start + timedelta(days=i) for i in range(7)]:
            raise ValueError("Return Monday through Sunday exactly once in order")
        if self.goal != source["goal"]:
            raise ValueError("Preserve the creator's weekly goal")
        for index, day in enumerate(self.days):
            if day.planned_minutes > source["available_minutes"][index]:
                raise ValueError("Daily effort cannot exceed the creator's available minutes")
            if len(set(day.format_tests)) != len(day.format_tests):
                raise ValueError("Do not repeat a format test within a day")
            if day.action == "rest":
                if day.planned_minutes or day.effort is not None or day.format_tests:
                    raise ValueError(
                        "Rest days have zero minutes, no effort tier and no format tests"
                    )
            elif day.effort is None or day.planned_minutes == 0:
                raise ValueError("Active days need an effort tier and a nonzero time estimate")
        return self
