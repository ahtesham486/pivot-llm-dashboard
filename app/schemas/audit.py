from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Finding(StrictModel):
    text: str = Field(min_length=1, max_length=10000)
    evidence: list[str] = Field(min_length=1)


class ReelBreakdown(StrictModel):
    shortcode: str
    title: str
    description: str
    views: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    duration_seconds: float | None = None
    transcript_available: bool
    rank_in_sample: int | None = Field(default=None, ge=1)
    view_metric_source: Literal["play_count", "view_count", "unavailable"] = "unavailable"
    hook: Finding
    script_summary: Finding
    cta: Finding
    why_it_ranked: Finding


class Analysis(StrictModel):
    detected_language: Literal["Urdu", "Roman Urdu", "Arabic", "English", "mixed", "unknown"]
    reel_breakdowns: list[ReelBreakdown] = Field(default_factory=list)
    themes: list[Finding]
    hook_patterns: list[Finding]
    formats: list[Finding]
    strengths: list[Finding]
    weaknesses: list[Finding]
    recommendations: list[Finding]
    limitations: list[str]

    @model_validator(mode="after")
    def exact_source_coverage(self, info: ValidationInfo):
        if info.context is None:
            return self
        source = (info.context or {}).get("source", {})
        targets = list(source.get("reels") or [])
        for leader in source.get("influencers") or []:
            targets.extend(leader.get("reels") or [])
        expected = {row["shortcode"] for row in targets if row.get("shortcode")}
        actual = [row.shortcode for row in self.reel_breakdowns]
        if len(actual) != len(set(actual)) or set(actual) != expected:
            raise ValueError("reel_breakdowns must include each supplied shortcode exactly once")
        return self


class InfluencerSuggestion(StrictModel):
    username: str = Field(min_length=1, max_length=100)
    name: str = ""
    reason: str = Field(min_length=1, max_length=2000)
    relevance: int = Field(ge=0, le=100)


class InfluencerSuggestions(StrictModel):
    suggestions: list[InfluencerSuggestion] = Field(min_length=1, max_length=3)


class Beat(StrictModel):
    start_seconds: int = Field(ge=0)
    end_seconds: int = Field(gt=0)
    role: Literal["hook", "body", "payoff", "cta"]
    text: str = Field(min_length=1, max_length=10000)


class HashtagGroup(StrictModel):
    size: Literal["big", "mid", "niche"]
    tags: list[str]
    reasoning: str


class ContentPiece(StrictModel):
    title: str = Field(min_length=1, max_length=500)
    angle: str = Field(min_length=1, max_length=2000)
    why_it_will_work: Finding
    hook: str = Field(min_length=1, max_length=2000)
    alternative_hooks: list[str] = Field(min_length=2, max_length=2)
    script: list[Beat] = Field(min_length=4)
    shot_list: list[str] = Field(min_length=1)
    on_screen_text: list[str] = Field(min_length=1)
    audio_music_suggestion: str = Field(min_length=1)
    cta: str = Field(min_length=1)
    caption: str = Field(min_length=1)
    description: str = Field(min_length=1)
    hashtags: list[HashtagGroup]
    best_posting_time_suggestion: str
    estimated_duration_seconds: int = Field(gt=0, le=600)
    difficulty: Literal["easy", "medium", "hard"]
    references: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def script_timing(self):
        if any(
            not text.strip()
            for text in [
                *self.shot_list,
                *self.on_screen_text,
                *self.alternative_hooks,
                *self.references,
            ]
        ):
            raise ValueError("Production lists cannot contain blank entries")
        if (
            self.script[0].role != "hook"
            or self.script[0].start_seconds != 0
            or self.script[0].end_seconds != 3
        ):
            raise ValueError("Script must begin with a 0–3 second hook")
        previous_end = 0
        for beat in self.script:
            if beat.end_seconds <= beat.start_seconds or beat.start_seconds < previous_end:
                raise ValueError("Script beats must be chronological and non-overlapping")
            previous_end = beat.end_seconds
        if previous_end > self.estimated_duration_seconds:
            raise ValueError("Script exceeds estimated duration")
        if not {"hook", "body", "payoff", "cta"}.issubset({beat.role for beat in self.script}):
            raise ValueError("Script requires hook, body, payoff and CTA")
        if {group.size for group in self.hashtags} != {"big", "mid", "niche"}:
            raise ValueError("Include big, mid and niche hashtag groups")
        return self


class Scores(StrictModel):
    hooks: int = Field(ge=0, le=100)
    consistency: int = Field(ge=0, le=100)
    engagement: int = Field(ge=0, le=100)
    content_market_fit: int = Field(ge=0, le=100)
    cta: int = Field(ge=0, le=100)
    hashtags_seo: int = Field(ge=0, le=100)


class Summary(StrictModel):
    score: int = Field(ge=0, le=100)
    sub_scores: Scores
    assessment: Finding


class PlanItem(StrictModel):
    day: int = Field(ge=1, le=30)
    action: str
    evidence: list[str] = Field(min_length=1)


class Audit(StrictModel):
    language: str
    summary: Summary
    strengths: list[Finding]
    weaknesses: list[Finding]
    opportunities: list[Finding]
    quick_wins: list[Finding]
    thirty_day_plan: list[PlanItem] = Field(alias="30_day_plan", min_length=1)
    influencer_insights: list[Finding]
    content_ideas: list[ContentPiece] = Field(min_length=3, max_length=3)
    limitations: list[str]


class DeepDiveItem(StrictModel):
    shortcode: str
    transcript_available: bool
    hook_first_three_seconds: Finding
    structure: Finding
    pacing: Finding
    retention_risks: list[Finding]
    cta_quality: Finding
    improvements: list[Finding]


class DeepDive(StrictModel):
    reels: list[DeepDiveItem]
    limitations: list[str]


class ContentIdeasBundle(StrictModel):
    """Exactly three ready-to-shoot pieces with full production fields."""

    language: str
    ideas: list[ContentPiece] = Field(min_length=3, max_length=3)
    limitations: list[str]


class Recommendations(StrictModel):
    answer: str
    recommendations: list[Finding]
    limitations: list[str]


class MemoryFact(StrictModel):
    fact_key: str = Field(max_length=200)
    kind: Literal[
        "profile_fact", "preference", "performance_insight", "content_history", "feedback", "goal"
    ]
    content: str = Field(max_length=2000)
    importance: int = Field(ge=1, le=5)


class MemoryExtraction(StrictModel):
    facts: list[MemoryFact] = Field(max_length=30)
    summary: str = Field(max_length=4000)
