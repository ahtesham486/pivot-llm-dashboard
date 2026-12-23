from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.commercial import CampaignInput, CommunicationInput, LeadInput


class LeadRecordData(LeadInput):
    model_config = ConfigDict(extra="allow")
    agreed_minor: int | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)
    outreach: list[dict[str, Any]] = Field(default_factory=list)


class LeadView(BaseModel):
    id: str
    stage: str
    data: LeadRecordData
    created_at: datetime


class LeadList(BaseModel):
    items: list[LeadView]


class CommunicationView(CommunicationInput):
    id: str
    provenance: Literal["creator_recorded"]
    automatically_sent: Literal[False]


class CampaignView(BaseModel):
    id: str
    lead_id: str
    status: str
    data: CampaignInput
