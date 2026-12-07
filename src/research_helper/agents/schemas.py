"""Records the LLM agents return (validated against these schemas, CONTRIBUTING §4.4)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from research_helper.llm.schema import wire_schema


class _Out(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class Perspective(_Out):
    name: str = Field(min_length=1)
    focus: str = ""
    questions: list[str] = Field(min_length=1, max_length=4)


class ResearchPlan(_Out):
    perspectives: list[Perspective] = Field(min_length=1, max_length=5)
    search_queries: list[str] = Field(min_length=1, max_length=6)


MAX_METHOD_QUERIES = 4


class MethodQueries(_Out):
    """Independent, title-oriented queries for named methods."""

    queries: list[str] = Field(max_length=MAX_METHOD_QUERIES)


class CoverageTarget(_Out):
    heading: str = Field(min_length=1, max_length=120)
    question: str = Field(min_length=10, max_length=500)
    query: str = Field(min_length=2, max_length=100)
    reference: str = Field(max_length=220)


class CoveragePlan(_Out):
    targets: list[CoverageTarget] = Field(min_length=1, max_length=5)


class DraftClaim(_Out):
    text: str = Field(min_length=10)
    span_ids: list[str] = Field(min_length=1, max_length=3)


class ExpertAnswer(_Out):
    claims: list[DraftClaim] = Field(default_factory=list, max_length=8)


class CoverageDraftClaim(DraftClaim):
    direct: bool


class CoverageAnswer(_Out):
    claims: list[CoverageDraftClaim] = Field(default_factory=list, max_length=8)


class CoverageFinding(CoverageDraftClaim):
    target: int = Field(ge=1, le=5)


class CoverageFindings(_Out):
    claims: list[CoverageFinding] = Field(max_length=6)


Confidence = Literal["high", "medium", "low"]


class VerifierVerdict(_Out):
    label: Literal["SUPPORTS", "REFUTES", "NEI"]
    confidence: Confidence = "medium"
    reason: str = ""


class VerifierScope(_Out):
    """Audit whether the claim preserves the intervention and study conditions."""

    required_conditions: list[str]
    missing_conditions: list[str]


class ConfirmedOmission(_Out):
    """A proposed condition whose omission changes the scope of the claim."""

    index: int = Field(ge=0)
    source_quote: str = Field(min_length=12)
    effect: str = Field(min_length=8)


class ScopeReview(_Out):
    confirmed: list[ConfirmedOmission]


class ScopeRepair(DraftClaim):
    claim_id: str = Field(pattern=r"^C\d+$")
    target: int = Field(ge=1, le=5)
    direct: bool


class ScopeRepairs(_Out):
    revisions: list[ScopeRepair] = Field(max_length=2)


class ReportSection(_Out):
    heading: str = Field(min_length=1)
    text: str = Field(min_length=1)


class WriterDraft(_Out):
    tldr: str = Field(min_length=1)
    sections: list[ReportSection] = Field(min_length=1, max_length=6)
    open_questions: list[str] = Field(default_factory=list, max_length=5)


def expert_schema(
    allowed_span_ids: list[str],
    answer: type[ExpertAnswer] | type[CoverageAnswer] | type[CoverageFindings] = ExpertAnswer,
) -> dict[str, Any]:
    """Expert schema where span IDs can only be the ones shown to the model."""
    schema = wire_schema(answer)
    item = schema["properties"]["claims"]["items"]
    item["properties"]["span_ids"]["items"] = {"type": "string", "enum": allowed_span_ids}
    return schema
