from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel


class PublishingApproval(BaseModel):
    id: str
    status: str
    scheduled_at: datetime
    approved_version: int
    mode: Literal["manual", "automatic"]


class PublishingSummary(BaseModel):
    id: str
    idea_id: str
    version: int
    status: str
    scheduled_at: datetime
    error: Any = None
    platform_post_id: str | None = None


class PublishingList(BaseModel):
    items: list[PublishingSummary]


class PublishingDetail(BaseModel):
    id: str
    idea_id: str
    version: int
    status: str
    scheduled_at: datetime
    data: dict[str, Any]


class PublishingCancellation(BaseModel):
    id: str
    status: Literal["cancelled"]
    submitted: Literal[False]


class TrialCapabilityView(BaseModel):
    account_id: str | None
    feature: bool
    publish: bool
    metrics: bool
    automatic_publishing: Literal[False]
    delivery_mode: Literal["manual_plan_and_export"]
    proof_policy: str


class CapabilityView(BaseModel):
    name: str
    status: str
    proof: dict[str, Any]


class PublishingCapabilities(BaseModel):
    platform: Literal["instagram"]
    capabilities: list[CapabilityView]
    missing_is_unproven: Literal[True]
    trial: TrialCapabilityView
