from typing import Literal

from pydantic import Field, ValidationInfo, model_validator

from app.schemas.audit import StrictModel
from app.schemas.inputs import Input


class ReigniteInput(Input):
    winner_id: str
    count: int = Field(default=3, ge=1, le=5)
    objective: Literal["grow", "engage", "both"] = "both"
    target: Literal["regular", "trial_manual"] = "regular"
    family_snapshot_id: str | None = None
    family_index: int | None = Field(default=None, ge=0, le=24)

    @model_validator(mode="after")
    def family_pair(self):
        if (self.family_snapshot_id is None) != (self.family_index is None):
            raise ValueError("Select both family snapshot and family index, or neither")
        return self


class Variation(StrictModel):
    title: str = Field(min_length=1, max_length=500)
    angle: str = Field(min_length=1, max_length=2000)
    change_axis: Literal["hook", "framing", "structure", "demonstration", "cta"]
    difference: str = Field(min_length=10, max_length=3000)
    thumbnail_text: str = Field(min_length=1, max_length=300)
    editing_style: str = Field(min_length=1, max_length=2000)
    sound_type: str = Field(min_length=1, max_length=1000)


class ReignitePlan(StrictModel):
    core_concept: str = Field(min_length=1, max_length=3000)
    source_quote: str = Field(min_length=3, max_length=3000)
    variations: list[Variation] = Field(min_length=1, max_length=5)
    limitations: list[str]

    @model_validator(mode="after")
    def grounded(self, info: ValidationInfo):
        source = (info.context or {}).get("source", {})
        if "source_text" in source and self.source_quote not in source["source_text"]:
            raise ValueError("Anchor the core concept with an exact original source quote")
        if "count" in source and len(self.variations) != source["count"]:
            raise ValueError("Return exactly the requested number of variations")
        if len({(v.title.casefold(), v.angle.casefold()) for v in self.variations}) != len(
            self.variations
        ):
            raise ValueError("Variations must have distinct treatments")
        return self
