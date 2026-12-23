"""Stage zero controls. Administrator declarations are not calibration guarantees."""

import math
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    @field_validator("*", check_fields=False)
    @classmethod
    def reject_placeholders(cls, value):
        if isinstance(value, str) and value.strip().startswith(("REPLACE_", "{{")):
            raise ValueError("Replace template placeholders with real reviewed values")
        return value


class BenchmarkInput(StrictInput):
    workload: Literal[
        "analysis",
        "vision",
        "classification",
        "brief",
        "writing",
        "memory",
        "embedding",
        "transcription",
        "acquisition_profile",
        "acquisition_reel",
        "acquisition_comment",
    ]
    candidate: str = Field(min_length=1, max_length=160)
    reference: str = Field(min_length=1, max_length=160)
    dataset_reference: str = Field(min_length=1, max_length=300)
    protocol_reference: str = Field(min_length=1, max_length=300)
    sample_count: int = Field(ge=1)
    # Measured paired quality outcomes, not model self-rated confidence.
    candidate_passes: int = Field(ge=0)
    reference_passes: int = Field(ge=0)
    minimum_pass_rate: float = Field(ge=0, le=1)
    maximum_regression: float = Field(ge=0, le=1)
    expires_at: datetime

    @model_validator(mode="after")
    def counts(self):
        if max(self.candidate_passes, self.reference_passes) > self.sample_count:
            raise ValueError("Pass counts cannot exceed evaluated sample count")
        if self.expires_at.tzinfo is None:
            raise ValueError("Expiry needs timezone")
        return self


class RouteInput(StrictInput):
    expected_version: int = Field(ge=0)
    primary: str = Field(min_length=1, max_length=160)
    fallbacks: list[str] = Field(default_factory=list, max_length=5)
    benchmark_ids: list[str] = Field(min_length=1, max_length=6)


class PolicyInput(StrictInput):
    expected_version: int = Field(ge=0)
    reference: str = Field(min_length=1, max_length=300)
    expires_at: datetime
    # Numerical rules are explicit values approved by the administrator.
    rules: dict[str, Any] = Field(default_factory=dict)
    features: dict[str, bool] = Field(default_factory=dict)
    required_rules: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def expiry(self):
        if self.expires_at.tzinfo is None:
            raise ValueError("Expiry needs timezone")
        for feature, keys in self.required_rules.items():
            if self.features.get(feature) and any(
                not isinstance(self.rules.get(key), (int, float))
                or isinstance(self.rules.get(key), bool)
                or not math.isfinite(self.rules[key])
                for key in keys
            ):
                raise ValueError("Enabled features must have all their required numerical rules")
        for feature in {"collective_ranking", "exploration", "live_test", "forecasts"}:
            if self.features.get(feature) and not self.required_rules.get(feature):
                raise ValueError(
                    "Experimental features require explicit approved rule dependencies"
                )
        return self


class ConsentInput(StrictInput):
    purpose: Literal["processing", "collective_learning"]
    policy_version: int = Field(ge=1)
    granted: bool


class DisplayInput(StrictInput):
    daily_set_id: str = Field(min_length=1, max_length=36)
    request_key: str = Field(min_length=8, max_length=100)


class RecordView(BaseModel):
    id: str
    kind: str
    created_at: datetime
    subject_id: str | None = None
    data: dict[str, Any]


class RecordsView(BaseModel):
    items: list[RecordView]
    next_cursor: str | None = None


class ConfigurationView(BaseModel):
    key: str
    version: int
    value: dict[str, Any] | None


class JobControlView(BaseModel):
    id: str
    status: str
    kind: str
    steps: dict[str, Any]
    warnings: list[str]
    cost_totals: dict[str, Any]
    result: dict[str, Any] | None = None
    retry_budget: dict[str, int] = Field(default_factory=dict)


class JobListView(BaseModel):
    items: list[JobControlView]
    next_cursor: str | None = None


class UsageView(BaseModel):
    since: datetime
    platform: str
    account_id: str | None = None
    measured: dict[str, Any]
    truncated: bool


class PrivacyView(BaseModel):
    purposes: dict[str, Any]
    policy: ConfigurationView
    issued_report_policy: str


class CleanupView(BaseModel):
    uploads: int
    derived_rows: int
    source_evidence_disabled: int


class AssetDeletionView(BaseModel):
    upload_id: str
    status: Literal["deleted"] = "deleted"
    derived_rows: int
    disk_cleanup_pending: bool


class DeletionQueueView(BaseModel):
    pending_assets: int
    oldest_created_at: datetime | None
    maximum_attempts: int


class AdapterView(BaseModel):
    adapters: list[dict[str, Any]]
    routes: list[ConfigurationView]
    secrets_exposed: Literal[False] = False


class Allocation(StrictInput):
    user_id: str = Field(min_length=1, max_length=36)
    fraction: float = Field(gt=0, le=1)


class SharedCostInput(StrictInput):
    reference: str = Field(min_length=1, max_length=300)
    request_key: str = Field(min_length=8, max_length=100)
    cost_usd: float = Field(ge=0)
    category: Literal["shared_corpus", "storage", "infrastructure", "media"]
    allocations: list[Allocation] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def total(self):
        if len({a.user_id for a in self.allocations}) != len(self.allocations):
            raise ValueError("Use one allocation per user")
        if abs(sum(a.fraction for a in self.allocations) - 1) > 1e-9:
            raise ValueError("Allocation fractions must sum to one")
        return self


class SharedCostView(BaseModel):
    reference: str
    allocated_cost_usd: float
    allocation_count: int
    replayed: bool
