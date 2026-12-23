from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.inputs import Input

Metric = Literal[
    "play_count",
    "view_count",
    "reach",
    "likes_count",
    "comments_count",
    "saves_count",
    "shares_count",
    "attributed_follows",
    "sales_count",
    "subscription_conversions",
]
Denominator = Literal["none", "frozen_followers", "reach", "view_count", "play_count"]
Objective = Literal[
    "views", "follower_growth", "sales", "brand_deal_fitness", "subscription_conversion"
]

DIRECT_METRICS = {
    "views": {"play_count", "view_count", "reach"},
    "follower_growth": {"attributed_follows"},
    "sales": {"sales_count"},
    "brand_deal_fitness": {"reach", "likes_count", "comments_count", "saves_count", "shares_count"},
    "subscription_conversion": {"subscription_conversions"},
}


class ScoreWeight(Input):
    metric: Metric
    denominator: Denominator
    weight: float = Field(gt=0, le=1, allow_inf_nan=False)


class PerformancePolicy(Input):
    approved: Literal[True]
    approval_reference: str = Field(min_length=10, max_length=2000)
    expires_at: datetime
    winsor_lower: float = Field(ge=0, lt=0.5, allow_inf_nan=False)
    winsor_upper: float = Field(gt=0.5, le=1, allow_inf_nan=False)
    minimum_reference_posts: int = Field(ge=3, le=50)
    minimum_cohort_creators: int = Field(ge=3, le=10000)
    maximum_posts_per_creator: int = Field(ge=1, le=100)
    minimum_own_posts: int = Field(ge=3, le=500)
    maximum_follower_snapshot_age_hours: float = Field(gt=0, le=8760, allow_inf_nan=False)
    minimum_objective_weight_coverage: float = Field(gt=0, le=1, allow_inf_nan=False)
    objectives: dict[Objective, list[ScoreWeight]]

    @field_validator("approval_reference")
    @classmethod
    def genuine_reference(cls, value):
        if value.strip().startswith(("REPLACE_", "{{")):
            raise ValueError("Replace the template with an actual approval record reference")
        return value

    @model_validator(mode="after")
    def complete(self):
        if self.expires_at.tzinfo is None:
            raise ValueError("Policy expiry requires a timezone")
        expected = {
            "views",
            "follower_growth",
            "sales",
            "brand_deal_fitness",
            "subscription_conversion",
        }
        if set(self.objectives) != expected:
            raise ValueError("Explicit approved weights are required for every supported objective")
        for objective, weights in self.objectives.items():
            if (
                not weights
                or len(weights) > 10
                or abs(sum(row.weight for row in weights) - 1) > 1e-6
            ):
                raise ValueError("Each objective needs 1-10 weights summing to one")
            if len({(row.metric, row.denominator) for row in weights}) != len(weights):
                raise ValueError("Duplicate objective metric/denominator pairs")
            if not any(weight.metric in DIRECT_METRICS[objective] for weight in weights):
                raise ValueError(
                    f"{objective} requires its actual objective metric; engagement is not sales or follower attribution"
                )
        if self.maximum_posts_per_creator < self.minimum_own_posts:
            raise ValueError("Per-creator cap must support the approved own-post minimum")
        return self


class CohortObservation(Input):
    creator_key: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    source_id: str = Field(min_length=1, max_length=200)
    published_at: datetime
    observed_at: datetime
    value: float = Field(ge=0, allow_inf_nan=False)
    denominator_value: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    denominator_observed_at: datetime | None = None

    @model_validator(mode="after")
    def mature(self):
        if self.published_at.tzinfo is None or self.observed_at.tzinfo is None:
            raise ValueError("Cohort observation timestamps require timezones")
        age = (self.observed_at - self.published_at).total_seconds() / 86400
        if not 7 <= age < 8:
            raise ValueError("Cohort observations must actually be captured at D7")
        if self.denominator_observed_at and self.denominator_observed_at.tzinfo is None:
            raise ValueError("Denominator timestamp requires a timezone")
        return self


class CohortImport(Input):
    platform: Literal["instagram"] = "instagram"
    format: Literal["reel", "carousel", "static", "story"]
    metric: Metric
    denominator: Denominator
    metric_definition: Literal["meta-native-counters-v1"]
    access_authorized: Literal[True]
    access_reference: str = Field(min_length=10, max_length=2000)
    expires_at: datetime
    observations: list[CohortObservation] = Field(min_length=3, max_length=10000)
    # Local creator contributions must be explicitly linked for withdrawal.
    contributor_user_ids: list[str] = Field(default_factory=list, max_length=10000)

    @field_validator("access_reference")
    @classmethod
    def genuine_access_reference(cls, value):
        if value.strip().startswith(("REPLACE_", "{{")):
            raise ValueError("Supply an actual authorized corpus access record reference")
        return value

    @model_validator(mode="after")
    def valid_sources(self):
        if self.expires_at.tzinfo is None:
            raise ValueError("Access expiry requires a timezone")
        if len({row.source_id for row in self.observations}) != len(self.observations):
            raise ValueError("Every cohort source must be unique")
        for row in self.observations:
            if self.denominator != "none" and row.denominator_value is None:
                raise ValueError("Normalized cohorts require observed denominators")
            if self.denominator == "frozen_followers" and (
                row.denominator_observed_at is None
                or row.denominator_observed_at > row.published_at
            ):
                raise ValueError(
                    "Follower denominator must be known at publication, never reconstructed"
                )
            if (
                self.denominator not in {"none", "frozen_followers"}
                and row.denominator_observed_at != row.observed_at
            ):
                raise ValueError(
                    "Post counters used as denominators must have the same observation time"
                )
        return self


class NormalizeInput(Input):
    checkpoint: Literal["d7", "d28"] = "d7"
    metric: Metric = "likes_count"
    denominator: Denominator = "none"


class SuccessScoreInput(Input):
    objective: Objective
    checkpoint: Literal["d7", "d28"] = "d7"


class NormalizedResult(BaseModel):
    publication_id: str
    checkpoint: str
    metric: str
    denominator: str
    status: Literal["available", "unavailable"]
    observed_value: float | None = None
    denominator_value: float | None = None
    normalized_value: float | None = None
    clipped_value: float | None = None
    reference_median: float | None = None
    personal_index: float | None = None
    collective_percentile: float | None = None
    cohort_version: int | None = None
    cohort_provenance: Literal["admin_recorded_authorized_import"] | None = None
    reference_sample_count: int = 0
    policy_version: int | None = None
    outcome_id: str | None = None
    exclusions: list[str] = Field(default_factory=list)
    causal_uplift_claim: Literal[False] = False


class SuccessScoreResult(BaseModel):
    publication_id: str
    objective: str
    format_scoring_objective: str
    objective_measurement: Literal["direct_observed_metric", "observed_engagement_proxy"]
    status: Literal["available", "unavailable"]
    score: float | None
    covered_weight: float
    components: list[dict]
    policy_version: int | None
    snapshot_id: str | None = None
    score_basis: Literal["weighted_observed_cohort_percentile_not_prediction"] = (
        "weighted_observed_cohort_percentile_not_prediction"
    )
    exclusions: list[str]


class CohortSummary(BaseModel):
    key: str
    version: int
    creators: int
    included_posts: int
    capped_posts: int
    breakpoints: dict[str, float]
    serving_authorized_until: datetime
    provenance: Literal["admin_recorded_authorized_import"] = "admin_recorded_authorized_import"


class ReliabilityResult(BaseModel):
    status: Literal["available", "unavailable"]
    percentile: float | None = None
    own_post_count: int
    cohort_creators: int = 0
    cohort_provenance: Literal["admin_recorded_authorized_import"] | None = None
    checkpoint: Literal["d7"] = "d7"
    denominator: Literal["frozen_followers"] = "frozen_followers"
    policy_version: int | None
    separate_from_personal_dna: Literal[True] = True
    estimate_scope: Literal["permitted_cohort_descriptive_percentile"] = (
        "permitted_cohort_descriptive_percentile"
    )
    exclusions: list[str]


class PolicyView(BaseModel):
    version: int
    active: bool
    policy: PerformancePolicy | None


class PerformanceRevocation(Input):
    confirmed: Literal[True]
    reason: str = Field(min_length=10, max_length=2000)


class RevocationResult(BaseModel):
    key: str
    version: int
    active: Literal[False] = False
