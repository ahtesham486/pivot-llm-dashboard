import re
from typing import Literal

from pydantic import Field, model_validator

from app.schemas.audit import StrictModel


def no_creator_blame(value):
    def leaves(node, text_only=False):
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for key, item in node.items():
                if not text_only or key == "text":
                    yield from leaves(item, False)
                elif isinstance(item, (list, dict)):
                    yield from leaves(item, True)
        elif isinstance(node, list):
            for item in node:
                yield from leaves(item, text_only)

    text = (" ".join(leaves(value)) + " " + " ".join(leaves(value, True))).casefold()
    if re.search(
        r"\byou(?:\s+are|'re|’re)\s+(?:a\s+)?(?:failure|loser|worthless)\b|\b(?:aap|ap|tum)\s+(?:nakam|nakaam|bekaar)\s+(?:ho|hai|hain)\b",
        text,
    ):
        raise ValueError(
            "Describe the underperforming content mechanism, never label the creator a failure"
        )


class NegativeReframe(StrictModel):
    stop_doing: str = Field(min_length=10, max_length=2000)
    alternative: str = Field(min_length=10, max_length=2000)
    mechanism_explanation: str = Field(min_length=10, max_length=2000)
    creator_blame: Literal[False]

    @model_validator(mode="after")
    def corrective(self):
        if self.stop_doing.strip().casefold() == self.alternative.strip().casefold():
            raise ValueError("The alternative must differ from the behavior to stop")
        no_creator_blame(self.model_dump())
        return self
