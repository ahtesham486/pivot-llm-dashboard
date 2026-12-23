from datetime import date, datetime
from typing import Literal

from pydantic import Field, model_validator

from app.schemas.audit import StrictModel
from app.schemas.engine import Citation
from app.schemas.inputs import Input


class LeadInput(Input):
    brand_name: str = Field(min_length=1, max_length=200)
    opportunity_type: Literal["paid", "gifted", "affiliate", "ambassador"]
    contact: str = Field(default="", max_length=1000)
    notes: str = Field(default="", max_length=5000)
    currency: str = Field(default="GBP", pattern=r"^[A-Z]{3}$")
    expected_minor: int = Field(default=0, ge=0, le=1_000_000_000)
    previous_approach_acknowledged: bool = False


class LeadStageInput(Input):
    stage: Literal[
        "discovered",
        "lead",
        "pitch_prepared",
        "contacted",
        "follow_up",
        "negotiation",
        "agreed",
        "campaign",
        "delivered",
        "completed",
        "lost",
    ]
    confirmed: bool = False
    note: str = Field(default="", max_length=3000)
    agreed_minor: int | None = Field(default=None, ge=0, le=1_000_000_000)


class CommunicationInput(Input):
    kind: Literal["pitch_draft", "sent", "response", "follow_up", "note"]
    channel: Literal["email", "dm", "manual"] = "manual"
    text: str = Field(min_length=1, max_length=10000)
    occurred_on: date
    next_action_on: date | None = None


class CampaignInput(Input):
    title: str = Field(min_length=1, max_length=300)
    deliverables: list[str] = Field(min_length=1, max_length=50)
    deadline: date


class InvoiceItem(Input):
    description: str = Field(min_length=1, max_length=1000)
    quantity: int = Field(ge=1, le=10000)
    unit_minor: int = Field(ge=0, le=100_000_000)


class InvoiceInput(Input):
    lead_id: str | None = None
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    due_date: date
    items: list[InvoiceItem] = Field(min_length=1, max_length=100)
    tax_minor: int = Field(default=0, ge=0, le=100_000_000)
    discount_minor: int = Field(default=0, ge=0, le=100_000_000)
    creator_billing: str = Field(min_length=1, max_length=3000)
    brand_billing: str = Field(min_length=1, max_length=3000)
    payment_terms: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def total(self):
        amount = (
            sum(i.quantity * i.unit_minor for i in self.items)
            + self.tax_minor
            - self.discount_minor
        )
        if not 0 <= amount <= 1_000_000_000:
            raise ValueError("Invoice total must be 0 to 1,000,000,000 minor units")
        return self


class InvoiceActionInput(Input):
    action: Literal["issue", "payment", "refund", "credit_note", "cancel", "write_off"]
    amount_minor: int | None = Field(default=None, gt=0, le=1_000_000_000)
    original_payment_id: str | None = None
    note: str = Field(default="", max_length=3000)


class ConfigurationInput(Input):
    expected_version: int = Field(ge=0)
    value: dict


class EntitlementInput(Input):
    user_id: str
    plan_key: str = Field(min_length=1, max_length=100)
    features: list[str] = Field(max_length=100)
    expires_at: datetime | None = None


class TrendQualificationInput(Input):
    supporting_ids: list[str] = Field(min_length=3, max_length=100)
    niche_relevance_verified: bool
    saturation: Literal["rising", "stable", "declining", "saturated", "unknown"]
    review_note: str = Field(min_length=10, max_length=3000)


class CapabilityInput(Input):
    user_id: str
    name: Literal[
        "media",
        "metrics",
        "comments",
        "stories",
        "leader",
        "trend",
        "publish_reel",
        "publish_carousel",
        "publish_static",
        "trial_feature",
        "trial_publish",
        "trial_metrics",
    ]
    status: Literal["proven", "unproven", "blocked"]
    proof_reference: str = Field(min_length=10, max_length=2000)
    max_items: int | None = Field(default=None, ge=1, le=20)
    account_id: str | None = Field(
        default=None,
        description="Required for proven Trial flags; use the current connected account ID. Each flag requires its own platform proof.",
    )


class PitchInput(Input):
    instruction: str = Field(default="Draft a concise personalized first approach", max_length=2000)


class PitchDraft(StrictModel):
    subject: str
    message: str
    content_concept: str
    rationale: str
    evidence: list[Citation] = Field(min_length=1)
