from typing import Any, Literal

from pydantic import Field, ValidationInfo, field_validator, model_validator

from app.schemas.foundations import StrictInput

IdentityKind = Literal[
    "voice", "tone", "subjects", "formats", "visual_identity", "inferred_constraint"
]


class IdentityObservation(StrictInput):
    kind: IdentityKind
    value: str = Field(min_length=1, max_length=1000)
    source_id: str
    quote: str = Field(min_length=1, max_length=1500)
    confidence: Literal["low", "medium", "high", "unknown"]


class IdentityInference(StrictInput):
    observations: list[IdentityObservation] = Field(max_length=50)
    limitations: list[str] = Field(max_length=15)

    @model_validator(mode="after")
    def grounded(self, info: ValidationInfo):
        if info.context is not None:
            sources = {r["id"]: r for r in info.context.get("source", {}).get("sources", [])}
            for item in self.observations:
                source = sources.get(item.source_id)
                if not source or item.quote not in source["text"]:
                    raise ValueError("Identity observations need an exact owned source quote")
                if (
                    item.kind == "visual_identity"
                    and source.get("modality") != "image_observations"
                ):
                    raise ValueError("Visual identity requires actual image observations")
        return self


class IdentityCorrection(StrictInput):
    confirmed: Literal[True]
    expected_version: int = Field(ge=0)
    values: dict[Literal["voice", "tone", "subjects", "formats", "visual_identity"], list[str]]

    @model_validator(mode="after")
    def bounded(self):
        if len(self.values) > 5 or any(
            len(v) > 20 or any(not s.strip() or len(s) > 1000 for s in v)
            for v in self.values.values()
        ):
            raise ValueError("Use at most 20 nonblank values per identity dimension")
        return self


class NicheCorrection(StrictInput):
    confirmed: Literal[True]
    expected_source_fingerprint: str
    changes: dict[str, str | None]

    @model_validator(mode="after")
    def bounded(self):
        if (
            not self.changes
            or len(self.changes) > 50
            or any(v is not None and (not v.strip() or len(v) > 100) for v in self.changes.values())
        ):
            raise ValueError("Correct at most 50 owned categories; null clears an override")
        return self


class DayPreference(StrictInput):
    ambition: Literal["consistent", "grow_fast", "viral"]
    time_available_minutes: int = Field(ge=5, le=480)


class ProtectedSubject(StrictInput):
    subject_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    kind: Literal["dish", "ingredient", "recipe", "venue", "product", "person", "other"]
    name: str = Field(min_length=1, max_length=200)

    @field_validator("name")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("A subject needs a nonblank name")
        return value.strip()


class SubjectRegistry(StrictInput):
    confirmed: Literal[True]
    expected_version: int = Field(ge=0)
    subjects: list[ProtectedSubject] = Field(max_length=50)

    @model_validator(mode="after")
    def unique(self):
        if len({s.subject_id for s in self.subjects}) != len(self.subjects):
            raise ValueError("Subject identifiers must be unique")
        return self


class SubjectDerivative(StrictInput):
    confirmed: Literal[True]
    expected_version: int = Field(ge=1)
    subjects: list[ProtectedSubject] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def unique(self):
        if len({s.subject_id for s in self.subjects}) != len(self.subjects):
            raise ValueError("Subject identifiers must be unique")
        return self


class RiskMention(StrictInput):
    kind: Literal["dish", "ingredient", "recipe", "venue", "product", "person", "other"]
    name: str = Field(min_length=1, max_length=200)
    quote: str = Field(min_length=1, max_length=1500)

    @field_validator("name")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("A subject mention needs a name")
        return value.strip()


class RiskSignal(StrictInput):
    category: Literal["food", "health", "finance", "legal"]
    quote: str = Field(min_length=1, max_length=1500)


class ConstraintConflict(StrictInput):
    constraint: str
    quote: str = Field(min_length=1, max_length=1500)


class SubjectAudit(StrictInput):
    mentions: list[RiskMention] = Field(max_length=100)
    risk_signals: list[RiskSignal] = Field(default_factory=list, max_length=20)
    constraint_conflicts: list[ConstraintConflict] = Field(default_factory=list, max_length=30)
    uncertainty: list[str] = Field(max_length=10)

    @model_validator(mode="after")
    def source(self, info: ValidationInfo):
        if info.context is not None:
            text = info.context.get("source", {}).get("content_text", "")
            for mention in self.mentions:
                if (
                    mention.quote not in text
                    or mention.name.casefold() not in mention.quote.casefold()
                ):
                    raise ValueError("Subject audit must quote actual generated text")
            if any(signal.quote not in text for signal in self.risk_signals):
                raise ValueError("Risk overlays need actual content quotations")
            if any(
                c.quote not in text
                or c.constraint
                not in info.context.get("source", {}).get("persistent_constraints", [])
                for c in self.constraint_conflicts
            ):
                raise ValueError(
                    "Constraint conflicts must reference an existing confirmed constraint and actual content"
                )
        return self


class IdentityView(StrictInput):
    data: dict[str, Any]


class CreatorProfileView(StrictInput):
    data: dict[str, Any]
    timezone: str
    consent_version: str | None = None


class NicheMixView(StrictInput):
    status: Literal["available", "not_inferred"]
    data: dict[str, Any] | None


class DiscoveryAuditView(StrictInput):
    account_id: str | None
    fields: list[dict[str, Any]]
    niches: list[str]
    niche_provenance: str
    creator_fields_updated_at: str | None
    platform_observed_at: str | None
    search_rank: None = None
    discovery_gaps: list[str]
    limitations: list[str]


class DiscoveryFieldsReceipt(StrictInput):
    snapshot_id: str
    fields: dict[str, Any]
    provenance: str
    instagram_profile_updated: Literal[False]


class NicheRiskProfile(StrictInput):
    parent: str | None = Field(default=None, max_length=100)
    aliases: list[str] = Field(default_factory=list, max_length=30)
    guidance: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def bounded_text(self):
        if any(not s.strip() or len(s) > 1000 for s in [*self.aliases, *self.guidance]):
            raise ValueError("Profile guidance and aliases must be bounded nonblank strings")
        return self


class RiskPolicy(StrictInput):
    expected_version: int = Field(ge=0)
    profiles: dict[str, NicheRiskProfile] = Field(default_factory=dict)
    overlays: dict[str, list[str]] = Field(default_factory=dict)
    prohibited_phrases: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def limits(self):
        if len(self.profiles) > 100 or len(self.overlays) > 30 or len(self.prohibited_phrases) > 30:
            raise ValueError("Policy exceeds profile/overlay limits")
        if any(
            len(v) > 100 or any(not s.strip() or len(s) > 200 for s in v)
            for v in [*self.overlays.values(), *self.prohibited_phrases.values()]
        ):
            raise ValueError("Use bounded, explicit nonblank risk phrases")
        parents = {
            name.casefold(): value.parent.casefold() if value.parent else None
            for name, value in self.profiles.items()
        }
        if len(parents) != len(self.profiles) or any(
            not name.strip() or len(name) > 100 for name in parents
        ):
            raise ValueError("Use distinct nonblank niche profile names")
        for name in parents:
            seen = set()
            cursor: str | None = name
            while cursor is not None and cursor in parents:
                if cursor in seen:
                    raise ValueError("Niche parent profiles cannot form a cycle")
                seen.add(cursor)
                cursor = parents[cursor]
        return self
