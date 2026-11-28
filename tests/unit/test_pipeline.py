from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from research_helper.agents.pipeline import Prompts, ResearchSettings, run_research
from research_helper.controller import Budget, LoopGuard
from research_helper.errors import SourceError
from research_helper.llm import ChatMessage, load_prompt
from research_helper.llm.fake import ScriptedLLM
from research_helper.providers import ProviderPassage, ProviderReply
from research_helper.schemas.ledger import Paper, VerificationLabel
from research_helper.sources import FoundPaper

ABSTRACT_1 = "Method X improves accuracy by 5 points on GSM8K. The gain holds for 7B models."
ABSTRACT_2 = "Method X does not help on code tasks in our experiments."


@pytest.fixture
def prompts(repo_root: Path) -> Prompts:
    d = repo_root / "prompts"
    return Prompts(
        planner=load_prompt("mvp/planner.v1", d),
        expert=load_prompt("mvp/expert.v1", d),
        verifier=load_prompt("mvp/verifier.v1", d),
        writer=load_prompt("mvp/writer.v1", d),
    )


class FakeSource:
    name = "fake"

    def __init__(self, fail_on: str | None = None) -> None:
        self.fail_on = fail_on
        self.queries: list[str] = []

    def search(self, query: str, limit: int) -> list[FoundPaper]:
        self.queries.append(query)
        if query == self.fail_on:
            raise SourceError("down")
        return [
            FoundPaper(
                paper=Paper(paper_id="W1", title="Method X for math", year=2025),
                abstract=ABSTRACT_1,
                source="fake",
                queries=(query,),
            ),
            FoundPaper(
                paper=Paper(paper_id="W2", title="Method X for code", year=2024),
                abstract=ABSTRACT_2,
                source="fake",
                queries=(query,),
            ),
        ][:limit]


class FakeProvider:
    name = "storm"

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    def collect(self, question: str, papers: Sequence[FoundPaper]) -> ProviderReply:
        if self.fail:
            raise SourceError("storm is not running")
        return ProviderReply(
            provider="storm",
            answer="STORM native article",
            passages=[ProviderPassage(paper_id="W1", text="Snippet from STORM about Method X.")],
            seconds=3.0,
        )


PLAN = {
    "perspectives": [{"name": "Практик", "focus": "результаты", "questions": ["Где X помогает?"]}],
    "search_queries": ["method x math", "method x code"],
}


def _verifier(messages: Sequence[ChatMessage]) -> dict[str, Any]:
    text = messages[-1].content
    if "code" in text:
        return {"label": "NEI", "confidence": "low", "reason": "not stated"}
    return {"label": "SUPPORTS", "confidence": "high", "reason": "stated"}


def _llm(**overrides: Any) -> ScriptedLLM:
    script: dict[str, Any] = {
        "planner": [PLAN],
        "expert": [
            {
                "claims": [
                    {
                        "text": "Method X improves GSM8K accuracy by 5 points.",
                        "span_ids": ["W1:0:0-0"],
                    },
                    {"text": "Method X helps on code tasks too.", "span_ids": ["W2:0:0-0"]},
                    {"text": "A claim citing nothing we know.", "span_ids": ["W9:0:0-0"]},
                ]
            }
        ],
        "verifier": _verifier,
        "writer": [
            {
                "tldr": "X помогает в математике [C1], а про код данных нет [C2].",
                "sections": [{"heading": "Результаты", "text": "Плюс 5 пунктов [C1]."}],
                "open_questions": [],
            }
        ],
    }
    script.update(overrides)
    return ScriptedLLM(script)


def test_run_research_cites_only_verified_claims(prompts: Prompts) -> None:
    progress: list[str] = []
    result = run_research(
        "Помогает ли метод X?",
        ResearchSettings(max_papers=5),
        llm=_llm(),
        sources=[FakeSource()],
        guard=LoopGuard(Budget()),
        prompts=prompts,
        on_progress=progress.append,
    )

    assert result.halted is None
    assert [p.paper.paper_id for p in result.papers] == ["W1", "W2"]
    assert [c.claim_id for c in result.claims] == ["C1", "C2"]
    labels = {v.claim_id: v.label for v in result.verdicts}
    assert labels == {"C1": VerificationLabel.SUPPORTS, "C2": VerificationLabel.NEI}
    assert result.cited_claim_ids == ["C1"]
    assert "X помогает в математике [1]" in result.report_markdown
    assert "Method X for math" in result.report_markdown
    assert "Method X for code" not in result.report_markdown.split("## Источники")[1]
    assert any("C2" in w for w in result.warnings)
    assert result.usage is not None
    assert result.usage.llm_calls == 5
    assert progress[-1].startswith("Готово")


def test_run_research_uses_provider_evidence_and_keeps_native_answer(prompts: Prompts) -> None:
    result = run_research(
        "Помогает ли метод X?",
        ResearchSettings(providers=("storm", "paperqa")),
        llm=_llm(),
        sources=[FakeSource()],
        providers={"storm": FakeProvider()},
        guard=LoopGuard(Budget()),
        prompts=prompts,
    )
    assert "W1:1:0-0" in {e.span_id for e in result.evidence}
    assert result.native_answers == {"storm": "STORM native article"}
    assert any("paperqa не настроен" in w for w in result.warnings)


def test_run_research_survives_failing_source_provider_and_planner(prompts: Prompts) -> None:
    result = run_research(
        "method x code",
        ResearchSettings(providers=("storm",)),
        llm=_llm(planner=[{"bad": "plan"}]),
        sources=[FakeSource(fail_on="method x code")],
        providers={"storm": FakeProvider(fail=True)},
        guard=LoopGuard(Budget()),
        prompts=prompts,
    )
    assert result.plan is not None
    assert result.plan.search_queries == ["method x code"]
    assert result.papers == []
    warnings = " ".join(result.warnings)
    assert "план не получился" in warnings
    assert "не ответил" in warnings
    assert "storm is not running" in warnings
    assert "Недостаточно данных" in result.report_markdown


def test_run_research_falls_back_to_claim_list_when_writer_fails(prompts: Prompts) -> None:
    result = run_research(
        "Помогает ли метод X?",
        ResearchSettings(),
        llm=_llm(writer=[{"tldr": ""}]),
        sources=[FakeSource()],
        guard=LoopGuard(Budget()),
        prompts=prompts,
    )
    assert "## Проверенные утверждения" in result.report_markdown
    assert "Method X improves GSM8K accuracy by 5 points. [1]" in result.report_markdown


def test_run_research_halts_on_budget_and_still_reports(prompts: Prompts) -> None:
    result = run_research(
        "Помогает ли метод X?",
        ResearchSettings(),
        llm=_llm(),
        sources=[FakeSource()],
        guard=LoopGuard(Budget(max_llm_calls=2)),
        prompts=prompts,
    )
    assert result.halted is not None
    assert "llm_calls" in result.halted
    assert "Прогон остановлен досрочно" in result.report_markdown
    assert result.report_markdown.startswith("# Помогает ли метод X?")
