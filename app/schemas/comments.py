from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator

from app.schemas.audit import StrictModel
from app.schemas.inputs import Input


class CommentInput(Input):
    id: str = Field(min_length=1, max_length=160)
    account_id: str = Field(min_length=1, max_length=160)
    text: str = Field(max_length=10000)
    likes: int | None = Field(default=None, ge=0)
    created_at: datetime
    creator: bool = False
    hidden: bool = False
    spam: bool = False

    @field_validator("created_at")
    @classmethod
    def timestamp(cls, value):
        if value.tzinfo is None:
            raise ValueError("Include timezone offset")
        return value


class CommentImport(Input):
    comments: list[CommentInput] = Field(max_length=5000)
    post_caption: str = Field(default="", max_length=10000)
    completeness: Literal["partial", "complete"] = "partial"


class CommentLabel(StrictModel):
    id: str
    sentiment: Literal["positive", "neutral", "negative", "unclear"]
    target: Literal["creator", "post", "subject", "other", "unclear"]
    intent: Literal["request", "praise", "criticism", "question", "other"]
    confidence: float = Field(ge=0, le=1)
    request_summary: str | None
    sarcasm_uncertain: bool


class CommentLabels(StrictModel):
    labels: list[CommentLabel] = Field(max_length=50)


class RequestAction(Input):
    action: Literal["answered", "undo", "reopen"]
    answer_idea_id: str | None = None


class RequestCluster(StrictModel):
    topic: str
    comment_ids: list[str]


class RequestClusters(StrictModel):
    groups: list[RequestCluster] = Field(max_length=20)
