from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


Recommendation = Literal["strong_apply", "apply", "review", "skip"]
Confidence = Literal["high", "medium", "low"]


class JobScore(BaseModel):
    model_config = ConfigDict(extra="forbid")

    match_score: int = Field(ge=0, le=100)
    score_confidence: Confidence
    provisional: bool
    recommendation: Recommendation
    matching_strengths: list[str]
    missing_requirements: list[str]
    risk_flags: list[str]
    role_summary: str


class ApplicationDraftContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cover_letter_language: Literal["en", "de", "unknown"]
    cover_letter: str
    recruiter_message: str


class ApplicationDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    score_cache_key: str
    cover_letter_language: Literal["en", "de", "unknown"]
    cover_letter: str
    recruiter_message: str
    draft_status: Literal["ready", "failed", "not_applicable"]
    draft_error: str


class SuggestedSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keywords: str
    reason: str


class CoachAdvice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    suggested_searches: list[SuggestedSearch]
    skill_gaps: list[str]
    next_actions: list[str]


GermanRequirement = Literal["none", "nice", "required"]
HoursKind = Literal["full_time", "part_time", "student", "unknown"]
TriageVerdict = Literal["eligible", "rejected", "review"]
TRIAGE_REASON_MAX_CHARS = 200


class TriageResult(BaseModel):
    """Structured triage of one review-status vacancy (M3)."""

    model_config = ConfigDict(extra="forbid")

    junior_friendly: bool
    required_years: int | None
    german_required: GermanRequirement
    hours: HoursKind
    location_ok: bool | None
    verdict: TriageVerdict
    reason: str
    confidence: Confidence

    # Validators keep the strict JSON schema free of length/range keywords.
    @field_validator("required_years")
    @classmethod
    def _years_in_range(cls, value: int | None) -> int | None:
        if value is not None and not 0 <= value <= 40:
            raise ValueError("required_years outside 0-40")
        return value

    @field_validator("reason")
    @classmethod
    def _bounded_reason(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("reason must not be empty")
        return value[:TRIAGE_REASON_MAX_CHARS]


ATSName = Literal["greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "personio"]


class CompanyCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    ats: ATSName
    slugs: list[str]
    reason: str


class ScoutProposals(BaseModel):
    model_config = ConfigDict(extra="forbid")

    companies: list[CompanyCandidate]
