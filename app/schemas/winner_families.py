from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, model_validator

from app.schemas.audit import StrictModel
from app.schemas.inputs import Input


class WinnerFamilyInput(Input):
    metric: Literal[
        "likes_count", "comments_count", "play_count", "view_count", "saves_count", "shares_count"
    ] = "likes_count"


class FamilyMember(StrictModel):
    reel_id: str
    quote: str = Field(min_length=3, max_length=2000)


class WinnerFamily(StrictModel):
    theme: str = Field(min_length=1, max_length=1000)
    repeatable_structure: str = Field(min_length=1, max_length=3000)
    members: list[FamilyMember] = Field(min_length=2, max_length=50)
    differentiation_axes: list[str] = Field(min_length=2, max_length=5)


class FamilyClassification(StrictModel):
    families: list[WinnerFamily] = Field(max_length=25)
    ungrouped_reel_ids: list[str] = Field(max_length=50)
    limitations: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def coverage(self, info: ValidationInfo):
        source = (info.context or {}).get("source", {})
        if "examples" not in source:
            return self
        examples = {row["reel_id"]: row for row in source["examples"]}
        ids = list(self.ungrouped_reel_ids)
        for family in self.families:
            for member in family.members:
                if (
                    member.reel_id not in examples
                    or member.quote not in examples[member.reel_id]["source_text"]
                ):
                    raise ValueError("Each family member needs an exact quote from its source")
                ids.append(member.reel_id)
        if len(ids) != len(set(ids)) or set(ids) != set(examples):
            raise ValueError(
                "Cover every supplied example exactly once, grouped or explicitly ungrouped"
            )
        return self


class WinnerFamilySnapshot(BaseModel):
    snapshot_id: str
    status: Literal["classified", "insufficient_mature_examples"]
    metric: str
    checkpoint: Literal["d7"] = "d7"
    observed_examples: int
    classification: FamilyClassification
    qualification: Literal["descriptive_above_frozen_personal_reference_not_proven_pattern"]
