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


class DraftClaim(_Out):
    text: str = Field(min_length=10)
    span_ids: list[str] = Field(min_length=1, max_length=3)


class ExpertAnswer(_Out):
    claims: list[DraftClaim] = Field(default_factory=list, max_length=8)


Confidence = Literal["high", "medium", "low"]


class VerifierVerdict(_Out):
    label: Literal["SUPPORTS", "REFUTES", "NEI"]
    confidence: Confidence = "medium"
    reason: str = ""


class VerifierScope(_Out):
    """Audit whether the claim preserves the intervention and study conditions."""

    required_conditions: list[str]
    missing_conditions: list[str]


class ReportSection(_Out):
    heading: str = Field(min_length=1)
    text: str = Field(min_length=1)


class WriterDraft(_Out):
    tldr: str = Field(min_length=1)
    sections: list[ReportSection] = Field(min_length=1, max_length=6)
    open_questions: list[str] = Field(default_factory=list, max_length=5)


def expert_schema(allowed_span_ids: list[str]) -> dict[str, Any]:
    """Expert schema where span IDs can only be the ones shown to the model."""
    schema = wire_schema(ExpertAnswer)
    item = schema["properties"]["claims"]["items"]
    item["properties"]["span_ids"]["items"] = {"type": "string", "enum": allowed_span_ids}
    return schema
