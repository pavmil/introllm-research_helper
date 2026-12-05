from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from research_helper.agents.pipeline import (
    Prompts,
    ResearchSettings,
    run_research,
    select_evidence,
)
from research_helper.controller import Budget, LoopGuard
from research_helper.errors import SourceError
from research_helper.llm import ChatMessage, load_prompt
from research_helper.llm.fake import ScriptedLLM
from research_helper.providers import EvidenceSpan, ProviderPassage, ProviderReply
from research_helper.schemas.ledger import Paper, Span, VerificationLabel
from research_helper.sources import FoundPaper
from research_helper.telemetry.history import summarize
from research_helper.telemetry.tracing import TraceCapture, TraceRecord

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

    def __init__(self, fail: bool = False, passages: int = 1) -> None:
        self.fail = fail
        self.passages = passages

    def collect(self, question: str, papers: Sequence[FoundPaper]) -> ProviderReply:
        if self.fail:
            raise SourceError("storm is not running")
        return ProviderReply(
            provider="storm",
            answer="STORM native article",
            passages=[ProviderPassage(paper_id="W1", text="Snippet from STORM about Method X.")]
            + [
                ProviderPassage(paper_id="W1", text=f"Long STORM snippet {i}. " + "x" * 300)
                for i in range(1, self.passages)
            ],
            seconds=3.0,
            notes=["reranked 2 candidate passages"],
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
    assert result.verifier_model == result.model
    assert {v.verifier.model for v in result.verifications} == {result.model}
    assert progress[-1].startswith("Готово")


def test_pipeline_traces_search_failure_and_claim_verdicts(prompts: Prompts) -> None:
    traces: list[TraceRecord] = []
    with TraceCapture("session", traces.append).turn("generator"):
        run_research(
            "Does Method X work?",
            ResearchSettings(),
            llm=_llm(),
            sources=[FakeSource(fail_on="method x code")],
            guard=LoopGuard(Budget()),
            prompts=prompts,
        )

    trace = traces[-1]
    metrics = summarize([trace])
    assert metrics.failed_runs == 0
    assert metrics.tool_errors == 1
    assert metrics.tools == 2
    assert metrics.usage.evaluations == {"SUPPORTS": 1, "NEI": 1}
    assert "mvp/verifier.v1" in metrics.usage.prompts
    assert "Does Method X work?" not in trace.model_dump_json()


def test_dedicated_verifier_routes_claims_and_fails_closed_on_invalid_output(
    prompts: Prompts,
) -> None:
    generator = _llm()
    judge = ScriptedLLM(
        {"verifier": [{"label": "SUPPORTS", "confidence": "high", "reason": "stated"}, {}]},
        model="gpt-oss:20b",
    )
    result = run_research(
        "Does Method X work?",
        ResearchSettings(),
        llm=generator,
        verifier_llm=judge,
        sources=[FakeSource()],
        guard=LoopGuard(Budget()),
        prompts=prompts,
    )

    assert [prompt for prompt, _ in generator.calls] == [
        "mvp/planner.v1",
        "mvp/expert.v1",
        "mvp/writer.v1",
    ]
    assert [prompt for prompt, _ in judge.calls] == ["mvp/verifier.v1"] * 2
    assert result.verifier_model == judge.model
    assert {v.verifier.model for v in result.verifications} == {judge.model}
    assert result.verdicts[1].label is VerificationLabel.NEI
    assert result.cited_claim_ids == ["C1"]


@pytest.mark.parametrize("missing_conditions", [[], ["7B models"]])
def test_current_verifier_receives_own_abstract_separately_from_citations(
    repo_root: Path, monkeypatch: pytest.MonkeyPatch, missing_conditions: list[str]
) -> None:
    monkeypatch.chdir(repo_root)
    judge = ScriptedLLM(
        {
            "verifier": _verifier,
            "verifier_scope": [
                {
                    "required_conditions": ["7B models"],
                    "missing_conditions": missing_conditions,
                },
            ],
        },
        model="gpt-oss:20b",
    )
    result = run_research(
        "Does Method X work?",
        ResearchSettings(),
        llm=_llm(),
        verifier_llm=judge,
        sources=[FakeSource()],
        guard=LoopGuard(Budget()),
    )

    assert [prompt for prompt, _ in judge.calls] == [
        "mvp/verifier.v1",
        "mvp/verifier_scope.v1",
        "mvp/verifier.v1",
    ]
    assert "The gain holds for 7B models." not in judge.calls[0][1][-1].content
    prompt, messages = judge.calls[1]
    cited, abstract = messages[-1].content.split("<<<SAME_PAPER_ABSTRACT\n")
    assert "[W1:0:0-0] Method X improves accuracy by 5 points on GSM8K." in cited
    assert "The gain holds for 7B models." not in cited
    assert ABSTRACT_1 in abstract
    assert ABSTRACT_2 not in abstract
    assert result.claims[0].span_ids == ("W1:0:0-0",)
    assert result.verifications[0].verifier.prompt_version == prompt
    assert result.verdicts[1].label is VerificationLabel.NEI
    if missing_conditions:
        assert result.verdicts[0].label is VerificationLabel.NEI
        assert "7B models" in result.verdicts[0].reason
        assert result.cited_claim_ids == []
    else:
        assert result.verdicts[0].label is VerificationLabel.SUPPORTS
        assert result.cited_claim_ids == ["C1"]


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
    assert result.provider_notes == ["storm: reranked 2 candidate passages"]
    assert "reranked" not in result.report_markdown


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


def _span(provider: str, paper_id: str, index: int, text: str) -> EvidenceSpan:
    span = Span(paper_id=paper_id, section_idx=0, sent_start=index, sent_end=index, text=text)
    return EvidenceSpan(span=span, provider=provider)


def test_select_evidence_takes_turns_between_sources_and_keeps_order() -> None:
    evidence = [
        _span("builtin", "W1", 0, "a" * 10),
        _span("builtin", "W1", 1, "b" * 10),
        _span("builtin", "W1", 2, "c" * 10),
        _span("storm", "W2", 0, "d" * 50),
        _span("storm", "W2", 1, "e" * 10),
        _span("paperqa", "W3", 0, "f" * 10),
    ]

    chosen = select_evidence(evidence, 40, cost=lambda e: len(e.span.text))

    # round 1: builtin a (10), storm d (50 does not fit, skipped), paperqa f (10);
    # round 2: builtin b (10), storm e (10); round 3: builtin c would exceed 40.
    assert [e.span.text[0] for e in chosen] == ["a", "b", "e", "f"]
    assert select_evidence(evidence, 5, cost=lambda e: len(e.span.text)) == []
    assert select_evidence([], 100, cost=lambda e: 1) == []


def test_run_research_caps_evidence_for_the_expert_prompt(prompts: Prompts) -> None:
    llm = _llm()
    result = run_research(
        "Помогает ли метод X?",
        ResearchSettings(providers=("storm",), max_evidence_chars=2_000),
        llm=llm,
        sources=[FakeSource()],
        providers={"storm": FakeProvider(passages=40)},
        guard=LoopGuard(Budget()),
        prompts=prompts,
    )

    assert any("в контекст эксперта вошло" in w for w in result.warnings)
    expert_prompt = next(m for m in _sent(llm, "expert") if m.role == "user").content
    assert len(expert_prompt) < 2_000 + 3_000  # the evidence budget plus the template itself
    assert {e.provider for e in result.evidence} == {"builtin", "storm"}


def _sent(llm: ScriptedLLM, role: str) -> list[ChatMessage]:
    """Messages of the first call made with the prompt of this role."""
    return next(msgs for name, msgs in llm.calls if name.rsplit("/", 1)[-1].startswith(f"{role}."))
