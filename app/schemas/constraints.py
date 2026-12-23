from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.inputs import Input


class ConstraintDecision(Input):
    confirmed: Literal[True]
    action: Literal["add", "remove"]
    constraint: str = Field(min_length=1, max_length=1000)

    @field_validator("constraint")
    @classmethod
    def nonblank(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Supply the exact constraint to confirm")
        return value


class ConstraintState(BaseModel):
    constraints: list[str]
    temporary_steering_is_persistent: Literal[False] = False


class ConstraintDecisionResult(BaseModel):
    decision_id: str
    constraints: list[str]
    changed: bool
    scope: Literal["future_generation_and_iteration"]
