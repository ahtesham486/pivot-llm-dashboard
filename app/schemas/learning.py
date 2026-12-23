from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, model_validator

from app.schemas.audit import StrictModel
from app.schemas.inputs import Input
from app.schemas.performance import Denominator, Metric

Mode = Literal["peer_led", "blended", "own_led"]
Qualification = Literal["qualified_positive", "qualified_negative", "unproven", "ineligible"]
EvidenceClass = Literal["Eligible", "Ineligible", "Unproven", "Proven-negative"]


class LearningPolicy(Input):
    approved: Literal[True]
    approval_reference: str = Field(min_length=10, max_length=2000)
    expires_at: datetime
    minimum_positive_clusters: int = Field(ge=3, le=50)
    minimum_negative_clusters: int = Field(ge=1, le=50)
    negative_max_percentile: float = Field(ge=0, lt=50, allow_inf_nan=False)
    maximum_evidence_age_days: int = Field(ge=8, le=730)
    repeat_similarity_threshold: float = Field(gt=0, le=1, allow_inf_nan=False)
    blended_enter: int = Field(ge=1, le=100)
    blended_exit: int = Field(ge=0, le=100)
    own_enter: int = Field(ge=2, le=100)
    own_exit: int = Field(ge=1, le=100)
    transition_observations: int = Field(ge=1, le=20)
    blended_prior_weight: float = Field(gt=0, lt=1, allow_inf_nan=False)
    own_prior_weight: float = Field(gt=0, le=1, allow_inf_nan=False)
    classifier_models: list[str] = Field(min_length=1, max_length=20)
    classifier_prompt_version: str = Field(pattern=r"^sha256:[0-9a-f]{24}$")
    classifier_validation_reference: str = Field(min_length=10, max_length=2000)
    mode_evidence_rule: Literal["disjoint_qualified_source_sets"]
    mode_observation_unit: Literal["creator_local_day_or_changed_qualified_evidence"]

    @model_validator(mode="after")
    def policy(self):
        if self.expires_at.tzinfo is None:
            raise ValueError("Policy expiry needs a timezone")
        if not self.blended_exit < self.blended_enter <= self.own_exit < self.own_enter:
            raise ValueError("Require ordered, distinct entry/exit thresholds for hysteresis")
        if self.own_prior_weight <= self.blended_prior_weight:
            raise ValueError("Own-led prior weight must exceed blended weight")
        if any(
            model in {"openrouter/free", "openrouter/auto", "auto"}
            for model in self.classifier_models
        ):
            raise ValueError(
                "Approve actual classifier model identities, not automatic routing aliases"
            )
        for value in (self.approval_reference, self.classifier_validation_reference):
            if value.startswith(("REPLACE_", "{{")):
                raise ValueError("Record actual approval and classifier-validation references")
        return self


class PatternMember(Input):
    publication_id: str
    quote: str = Field(min_length=12, max_length=2000)


class PatternInput(Input):
    label: str = Field(min_length=3, max_length=300)
    description: str = Field(min_length=10, max_length=3000)
    feature: Literal["topic", "hook", "cta", "structure", "format"]
    format: Literal["reel", "carousel", "static", "story"]
    metric: Metric
    denominator: Denominator
    members: list[PatternMember] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def distinct(self):
        if len({row.publication_id for row in self.members}) != len(self.members):
            raise ValueError("Each source post can occur once per pattern")
        return self


class PatternLifecycle(Input):
    active: bool
    reason: str = Field(min_length=10, max_length=2000)


class SemanticMember(StrictModel):
    publication_id: str
    supported: bool
    quote: str | None = Field(max_length=300)
    cluster: str = Field(min_length=1, max_length=100)


class PatternSemantics(StrictModel):
    members: list[SemanticMember] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def source_bound(self, info: ValidationInfo):
        examples = (info.context or {}).get("source", {}).get("examples")
        if examples is None:
            return self
        lookup = {item["publication_id"]: item["text"] for item in examples}
        ids = [item.publication_id for item in self.members]
        if len(ids) != len(set(ids)) or set(ids) != set(lookup):
            raise ValueError("Cover every supplied source exactly once")
        for row in self.members:
            if row.supported and (not row.quote or row.quote not in lookup[row.publication_id]):
                raise ValueError("Supported membership needs an exact source quote")
        return self


class PatternView(BaseModel):
    account_id: str
    provider_user_id: str
    pattern_id: str
    label: str
    feature: str
    format: str
    metric: str
    denominator: str
    evidence_class: EvidenceClass
    qualification: Qualification
    confidence: Literal["qualified_observational_not_causal", "unproven"]
    source_ids: list[str]
    source_evidence_ids: list[str]
    source_quotes: list[str] = Field(default_factory=list)
    cohort_version: int | None = None
    independent_clusters: int
    observed_percentile: float | None
    last_observed_at: str | None
    source_fingerprint: str
    expires_at: str | None
    exclusions: list[str]
    performance_policy_version: int | None
    learning_policy_version: int | None
    collective_reliability: dict | None = None
    historical_objective_score_snapshot_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def qualification_contract(self):
        if self.qualification.startswith("qualified_"):
            minimum = 3 if self.qualification == "qualified_positive" else 1
            if (
                self.independent_clusters < minimum
                or len(set(self.source_ids)) != self.independent_clusters
                or self.observed_percentile is None
                or self.cohort_version is None
                or not self.expires_at
                or self.learning_policy_version is None
                or self.performance_policy_version is None
            ):
                raise ValueError(
                    "Qualified patterns require independent, mature, scoped source proof"
                )
        return self


class LearningState(BaseModel):
    account_id: str | None
    provider_user_id: str | None = None
    mode: Literal["peer_led", "blended", "own_led"]
    proposed_mode: Literal["peer_led", "blended", "own_led"]
    transition_confirmations: int
    positive_patterns: int
    prior_weight: float
    patterns: list[PatternView]
    exclusions: list[str]


class PatternReceipt(BaseModel):
    pattern_id: str
    status: Literal["registered_unproven"] = "registered_unproven"


class PatternDetail(BaseModel):
    pattern_id: str
    root_pattern_id: str
    parent_id: str | None
    definition: PatternInput
    current_qualification: PatternView | None


class DiscoveryInput(Input):
    format: Literal["reel", "carousel", "static", "story"] = "reel"
    metric: Metric = "likes_count"
    denominator: Denominator = "frozen_followers"


class PatternDiscovery(StrictModel):
    patterns: list[PatternInput] = Field(max_length=10)

    @model_validator(mode="after")
    def grounded(self, info: ValidationInfo):
        source = (info.context or {}).get("source", {})
        if "examples" not in source:
            return self
        examples = {row["publication_id"]: row["text"] for row in source["examples"]}
        for pattern in self.patterns:
            if any(
                getattr(pattern, field) != source[field]
                for field in ("format", "metric", "denominator")
            ):
                raise ValueError("Preserve the requested format, metric and denominator")
            for member in pattern.members:
                if (
                    member.publication_id not in examples
                    or member.quote not in examples[member.publication_id]
                ):
                    raise ValueError("Proposals require exact supplied own-source quotes")
        return self


class CreatorDNAView(BaseModel):
    identity: dict
    qualified_performance_patterns: list[PatternView]
    multi_niche_profile: dict | None
    mode: str
    evidence_run_id: str | None
    limitations: list[str]


class LearningPolicyView(BaseModel):
    version: int
    active: bool
    policy: LearningPolicy | None
    current_prompt_version: str


class LifecycleReceipt(BaseModel):
    pattern_id: str
    active: bool
