from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from app.schemas.engine import Citation
from app.schemas.negative import NegativeReframe


class DailyCardView(BaseModel):
    model_config = ConfigDict(extra="allow")
    idea_id: str
    lane: Literal["own", "leader", "trend"]
    format: Literal["reel", "carousel", "static", "story"]
    objective: Literal["grow", "engage", "both"]
    content: dict[str, Any]
    category: str | None = None
    negative_reframe: NegativeReframe | None = None
    evidence: list[Citation] | None = None


class DailySetView(BaseModel):
    model_config = ConfigDict(extra="allow")
    day: date
    cards: list[DailyCardView]
    status: str | None = None
    complete: bool | None = None
    provider_user_id: str | None = None
    learning_mode_at_selection: str | None = None
