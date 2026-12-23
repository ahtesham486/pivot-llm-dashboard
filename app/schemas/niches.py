from typing import Literal

from pydantic import Field, ValidationInfo, model_validator

from app.schemas.audit import StrictModel


class NicheLabel(StrictModel):
    source_id: str
    category: str = Field(min_length=1, max_length=100)
    support_quote: str | None = Field(default=None, max_length=1000)
    model_confidence: Literal["low", "medium", "high", "unknown"]


class NicheLabels(StrictModel):
    labels: list[NicheLabel] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def grounded(self, info: ValidationInfo):
        if info.context is None:
            return self
        sources = {
            row["id"]: row["text"] for row in info.context.get("source", {}).get("posts", [])
        }
        ids = [row.source_id for row in self.labels]
        if len(ids) != len(set(ids)) or set(ids) != set(sources):
            raise ValueError("Label each supplied post exactly once; never add a source")
        for row in self.labels:
            row.category = " ".join(row.category.casefold().split())
            if row.category == "unclassified":
                if row.support_quote is not None:
                    raise ValueError("Unclassified posts have no support quote")
            elif not row.support_quote or row.support_quote not in sources[row.source_id]:
                raise ValueError("Every category needs an exact quote from its own post text")
        return self
