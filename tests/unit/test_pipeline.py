from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from research_helper.agents.pipeline import (
    Prompts,
    ResearchSettings,
    _has_stated_condition,
    run_research,
    select_evidence,
)
from research_helper.agents.reread import supporting_paragraph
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


@pytest.mark.parametrize(
    "case", ["no-omission", "confirmed", "already-stated", "bad-quote", "bad-index"]
)
def test_current_verifier_receives_own_abstract_separately_from_citations(
    repo_root: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.chdir(repo_root)
    missing_conditions = [] if case == "no-omission" else ["7B models"]
    confirmed = (
        []
        if case in {"no-omission", "already-stated"}
        else [
            {
                "index": 1 if case == "bad-index" else 0,
                "source_quote": (
                    "The gain holds for 13B models."
                    if case == "bad-quote"
                    else "The gain holds for 7B models."
                ),
                "effect": "The claim would apply the result to models of any size.",
            },
        ]
    )
    judge = ScriptedLLM(
        {
            "verifier": _verifier,
            "verifier_scope": [
                {
                    "required_conditions": ["7B models"],
                    "missing_conditions": missing_conditions,
                },
            ],
            "verifier_scope_review": [{"confirmed": confirmed}],
        },
        model="gpt-oss:20b",
    )
    result = run_research(
        "Does Method X work?",
        ResearchSettings(),
        llm=_llm(search_methods=[{"queries": []}]),
        verifier_llm=judge,
        sources=[FakeSource()],
        guard=LoopGuard(Budget()),
    )

    expected_prompts = [
        "mvp/verifier.v4",
        "mvp/verifier_scope.v2",
        "mvp/verifier.v4",
    ]
    if missing_conditions:
        expected_prompts.insert(2, "mvp/verifier_scope_review.v3")
        assert '"0": "7B models"' in judge.calls[2][1][-1].content
    assert [prompt for prompt, _ in judge.calls] == expected_prompts
    metadata = judge.calls[0][1][-1].content.split("<<<PAPER_METADATA_JSON\n")[1].splitlines()[0]
    assert json.loads(metadata)["title"] == "Method X for math"
    assert "The gain holds for 7B models." not in judge.calls[0][1][-1].content
    _, messages = judge.calls[1]
    cited, abstract = messages[-1].content.split("<<<SAME_PAPER_ABSTRACT_JSON\n")
    records = json.loads(cited.split("<<<CITED_FRAGMENTS_JSON\n")[1].splitlines()[0])
    assert records == [
        {"span_id": "W1:0:0-0", "text": "Method X improves accuracy by 5 points on GSM8K."}
    ]
    assert "The gain holds for 7B models." not in cited
    assert json.loads(abstract.splitlines()[0]) == ABSTRACT_1
    assert ABSTRACT_2 not in abstract
    assert result.claims[0].span_ids == ("W1:0:0-0",)
    assert result.verifications[0].verifier.prompt_version == expected_prompts[-2]
    assert result.verdicts[1].label is VerificationLabel.NEI
    assert "выполнена моделью gpt-oss:20b" in result.report_markdown
    if case == "confirmed":
        assert result.verdicts[0].label is VerificationLabel.NEI
        assert "7B models" in result.verdicts[0].reason
        assert result.cited_claim_ids == []
    else:
        assert result.verdicts[0].label is VerificationLabel.SUPPORTS
        assert result.cited_claim_ids == ["C1"]


def test_method_queries_retain_an_article_for_each_named_method(
    repo_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo_root)

    class MethodSource:
        name = "fake"

        def __init__(self) -> None:
            self.calls: list[tuple[str, int]] = []

        def search(self, query: str, limit: int) -> list[FoundPaper]:
            self.calls.append((query, limit))
            matches = {
                "benchmarks": [("W1", "Broad Survey"), ("W2", "General Overview")],
                "Method X": [("W3", "Comparing Method X"), ("W4", "Method X: First Report")],
                "Method Y": [("W5", "Method Y: First Report")],
            }
            return [
                FoundPaper(
                    paper=Paper(paper_id=pid, title=title),
                    abstract="A study report.",
                    source=self.name,
                    queries=(query,),
                )
                for pid, title in matches[query]
            ]

    source = MethodSource()
    result = run_research(
        "How do Method X and Method Y compare?",
        ResearchSettings(max_papers=4),
        llm=_llm(
            planner=[{**PLAN, "search_queries": ["benchmarks", "Method X"]}],
            search_methods=[{"queries": ["method x", "Method Y", "METHOD Y"]}],
            expert=[{"claims": []}],
        ),
        sources=[source],
        guard=LoopGuard(Budget()),
    )

    assert source.calls == [("benchmarks", 6), ("Method X", 12), ("Method Y", 12)]
    assert [p.paper.paper_id for p in result.papers[:2]] == ["W4", "W5"]
    assert len(result.papers) == 4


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
    assert len(expert_prompt.split("<<<EVIDENCE_JSON\n")[1].splitlines()[0]) <= 2_000
    assert len(expert_prompt) < 2_000 + 3_000  # the evidence budget plus the template itself
    assert {e.provider for e in result.evidence} == {"builtin", "storm"}


def _sent(llm: ScriptedLLM, role: str) -> list[ChatMessage]:
    """Messages of the first call made with the prompt of this role."""
    return next(msgs for name, msgs in llm.calls if name.rsplit("/", 1)[-1].startswith(f"{role}."))


def test_coverage_resolves_title_and_sends_only_supported_claims_to_writer(
    prompts: Prompts, repo_root: Path
) -> None:
    prompts.coverage_plan = load_prompt("mvp/coverage_plan.v1", repo_root / "prompts")
    prompts.coverage_expert = load_prompt("mvp/expert_coverage.v3", repo_root / "prompts")

    class WithTitles(FakeSource):
        searched: list[str]

        def __init__(self) -> None:
            super().__init__()
            self.searched = []

        def search_title(self, title: str, limit: int) -> list[FoundPaper]:
            self.searched.append(title)
            return [
                FoundPaper(
                    paper=Paper(paper_id="W3", title="A Primary Study of Method X", year=2025),
                    abstract="Method X improves accuracy by 5 points on GSM8K.",
                    source="fake",
                ),
                FoundPaper(
                    paper=Paper(paper_id="W4", title="An Unrelated Database", year=2025),
                    abstract="A database stored the collection.",
                    source="fake",
                ),
            ][:limit]

    targets = [
        {
            "heading": "Math",
            "question": "Does it improve accuracy on math?",
            "query": "method x math",
            "reference": "A Primary Study of Method X",
        },
        {
            "heading": "Code",
            "question": "How does it help on code tasks?",
            "query": "method x code",
            "reference": "",
        },
    ]

    source = WithTitles()
    traces: list[TraceRecord] = []
    with TraceCapture("coverage", traces.append).turn("generator"):
        result = run_research(
            "Where does method X help?",
            ResearchSettings(max_papers=3),
            llm=_llm(
                coverage_plan=[{"targets": targets}],
                expert_coverage=[
                    {
                        "claims": [
                            {
                                "text": "Method X improves GSM8K accuracy by 5 points.",
                                "span_ids": ["W3:0:0-0"],
                                "direct": True,
                            }
                        ]
                    },
                    {
                        "claims": [
                            {
                                "text": "Method X helps on code tasks.",
                                "span_ids": ["W2:0:0-0"],
                                "direct": True,
                            }
                        ]
                    },
                ],
            ),
            sources=[source],
            guard=LoopGuard(Budget()),
            prompts=prompts,
        )
    trace = traces[-1]
    title_lookup = next(
        span for span in trace.spans if span.name == "execute_tool search_title.fake"
    )
    assert title_lookup.attributes["scistorm.output_ids"] == ("W3",)
    assert summarize([trace]).usage.evaluations == {"SUPPORTS": 1, "NEI": 1}
    assert source.searched == ["A Primary Study of Method X"]
    assert {p.paper.paper_id for p in result.papers} == {"W1", "W2", "W3"}
    assert result.claims[0].produced_by.prompt_version == "mvp/expert_coverage.v3"
    assert "## Code\n\nThe verified sources did not answer this part" in result.report_markdown
    assert result.cited_claim_ids == ["C1"]


@pytest.mark.parametrize("final_label", ["SUPPORTS", "NEI"])
def test_scope_repair_is_cited_only_after_full_verification(
    prompts: Prompts, repo_root: Path, final_label: str
) -> None:
    prompts.coverage_plan = load_prompt("mvp/coverage_plan.v1", repo_root / "prompts")
    prompts.coverage_expert = load_prompt("mvp/expert_coverage.v3", repo_root / "prompts")
    prompts.verifier_scope = load_prompt("mvp/verifier_scope.v2", repo_root / "prompts")
    prompts.repair_scope = load_prompt("mvp/repair_scope.v3", repo_root / "prompts")
    first = "Method X improves GSM8K accuracy by 5 points."
    repaired = "Method X improves GSM8K accuracy by 5 points for 7B models."

    def scope(messages: Sequence[ChatMessage]) -> dict[str, Any]:
        claim_text = messages[-1].content.splitlines()[0]
        return {
            "required_conditions": ["7B models"],
            "missing_conditions": [] if "7B" in claim_text else ["7B models"],
        }

    plan = [
        {
            "heading": "Math",
            "question": "Does it improve accuracy on math?",
            "query": "method x math",
            "reference": "",
        }
    ]
    script = _llm(
        coverage_plan=[{"targets": plan}],
        expert_coverage=[
            {
                "claims": [
                    {
                        "text": first,
                        "span_ids": ["W1:0:0-0"],
                        "direct": True,
                    }
                ]
            }
        ],
        verifier=[{"label": "SUPPORTS"}, {"label": final_label}],
        verifier_scope=scope,
        repair_scope=[
            {
                "revisions": [
                    {
                        "claim_id": "C1",
                        "target": 1,
                        "direct": True,
                        "text": repaired,
                        "span_ids": ["W1:0:0-0", "W1:0:1-1"],
                    }
                ]
            }
        ],
    )
    result = run_research(
        "Where does method X help?",
        ResearchSettings(max_papers=3),
        llm=script,
        sources=[FakeSource()],
        guard=LoopGuard(Budget()),
        prompts=prompts,
    )
    assert [v.label.value for v in result.verdicts] == ["NEI", final_label]
    assert result.cited_claim_ids == (["C2"] if final_label == "SUPPORTS" else [])
    assert ("for 7B models" in result.report_markdown) == (final_label == "SUPPORTS")


@pytest.mark.parametrize(
    "scenario", ["gap", "covered", "late-condition", "late-fragment", "unsupported-repair"]
)
def test_followup_preserves_cited_papers_and_reuses_an_unrepresented_slot(
    prompts: Prompts, repo_root: Path, scenario: str
) -> None:
    prompts.coverage_plan = load_prompt("mvp/coverage_plan.v2", repo_root / "prompts")
    prompts.coverage_expert = load_prompt("mvp/expert_coverage.v3", repo_root / "prompts")
    prompts.coverage_followup = load_prompt("mvp/coverage_followup.v2", repo_root / "prompts")
    scoped = scenario in {"late-condition", "late-fragment", "unsupported-repair"}
    if scoped:
        prompts.verifier_scope = load_prompt("mvp/verifier_scope.v2", repo_root / "prompts")
        prompts.repair_reread = load_prompt("mvp/repair_scope.v4", repo_root / "prompts")

    class WithCandidate(FakeSource):
        def search(self, query: str, limit: int) -> list[FoundPaper]:
            old = super().search(query, limit)
            if query != "broad training accuracy":
                return old
            return [
                *old,
                FoundPaper(
                    paper=Paper(paper_id="W3", title="Comparative training accuracy"),
                    abstract=(
                        "In the study, training accuracy was comparable with method Y. "
                        "The comparison used a synthetic-only dataset."
                    ),
                    source="fake",
                    cited_by=100,
                    queries=(query,),
                ),
            ]

    plan = [{"name": "Methodologist", "questions": ["Where do the results hold?"]}]
    targets = [
        {
            "heading": "Math",
            "question": "Does it improve math accuracy?",
            "query": "method x math",
            "reference": "Method X for math",
        },
        {
            "heading": "Comparator",
            "question": "How does training accuracy compare?",
            "query": "method x code",
            "reference": "Method X for code",
        },
    ]
    baseline = {
        "text": "Method X improves GSM8K accuracy by 5 points.",
        "span_ids": ["W1:0:0-0"],
        "direct": True,
    }
    added = {
        "text": "Training accuracy was comparable with method Y in the study.",
        "span_ids": ["W3:0:0-0"],
        "direct": True,
        "target": 2,
    }
    covered = {**baseline, "text": "Method X improved math accuracy in the reported experiments."}
    revised_text = "On a synthetic-only dataset, training accuracy was comparable with method Y."

    def scope(messages: Sequence[ChatMessage]) -> dict[str, Any]:
        claim = messages[-1].content.splitlines()[0]
        conditions = ["synthetic-only dataset"] if "method Y" in claim else []
        return {
            "required_conditions": conditions,
            "missing_conditions": [] if "synthetic-only dataset" in claim else conditions,
        }

    verdicts = [{"label": "SUPPORTS"}] * 3
    if scenario == "late-fragment":
        verdicts[1] = {"label": "NEI", "reason": "The first citation misses the study setup."}
    elif scenario == "unsupported-repair":
        verdicts[2] = {"label": "NEI"}
    script = _llm(
        planner=[{"perspectives": plan, "search_queries": ["broad training accuracy"]}],
        coverage_plan=[{"targets": targets}],
        expert_coverage=[
            {"claims": [baseline]},
            {"claims": [covered] if scenario == "covered" else []},
        ],
        coverage_followup=[{"claims": [added]}],
        verifier=verdicts,
        verifier_scope=scope,
        repair_scope=[
            {
                "revisions": [
                    {
                        **added,
                        "claim_id": "C2",
                        "text": revised_text,
                        "span_ids": ["W3:0:0-0", "W3:0:1-1"],
                    }
                ]
            }
        ],
    )
    result = run_research(
        "How do training results compare for accuracy?",
        ResearchSettings(max_papers=2),
        llm=script,
        sources=[WithCandidate()],
        guard=LoopGuard(Budget()),
        prompts=prompts,
    )
    assert [p.paper.paper_id for p in result.papers] == ["W1", "W3"]
    assert {e.span.paper_id for e in result.evidence} == {"W1", "W3"}
    assert sum(prompt == "mvp/coverage_followup.v2" for prompt, _ in script.calls) == 1
    if scoped:
        assert result.verdicts[1].label is VerificationLabel.NEI
        assert result.claims[2].span_ids == ("W3:0:0-0", "W3:0:1-1")
        assert "C2" not in result.cited_claim_ids
        assert (revised_text.rstrip(".") in result.report_markdown) == (
            scenario != "unsupported-repair"
        )
    else:
        assert result.cited_claim_ids == (
            ["C1", "C2", "C3"] if scenario == "covered" else ["C1", "C2"]
        )
        assert "Training accuracy was comparable with method Y" in result.report_markdown


@pytest.mark.parametrize(
    ("claim", "present"),
    [
        ("The mechanism is proposed for large transformer models.", True),
        ("The analysis was conducted without large transformer models.", False),
        ("The results were not obtained with large transformer models.", False),
        ("The analysis used 7B language models.", False),
        ("The method is not limited to large transformer models.", False),
    ],
)
def test_literal_scope_condition_keeps_negations(claim: str, present: bool) -> None:
    assert _has_stated_condition(claim, "large transformer models") is present


def test_supporting_paragraph_adds_an_uncited_concept() -> None:
    quote = "The model infers a shared latent concept between prompt examples."
    complete = "We cast this mechanism as implicit Bayesian inference about the latent concept."
    assert supporting_paragraph(
        "The model performs implicit Bayesian inference over latent concepts.",
        [quote],
        [quote, complete],
    ) == (1, complete)


def test_explicit_peer_review_and_scale_keep_related_results_contextual(
    prompts: Prompts, repo_root: Path
) -> None:
    prompts.coverage_plan = load_prompt("mvp/coverage_plan.v2", repo_root / "prompts")
    prompts.coverage_expert = load_prompt("mvp/expert_coverage.v3", repo_root / "prompts")
    target = {
        "heading": "Carbon measurements",
        "question": "What emissions were measured for 70B+ models?",
        "query": "method x math",
        "reference": "",
    }
    result = run_research(
        "What peer-reviewed studies measure emissions for 70B+ parameter models?",
        ResearchSettings(),
        llm=_llm(
            coverage_plan=[{"targets": [target]}],
            expert_coverage=[
                {
                    "claims": [
                        {
                            "text": "Method X improves GSM8K accuracy by 5 points.",
                            "span_ids": ["W1:0:0-0"],
                            "direct": True,
                        }
                    ]
                }
            ],
        ),
        sources=[FakeSource()],
        guard=LoopGuard(Budget()),
        prompts=prompts,
    )
    assert [v.label.value for v in result.verdicts] == ["SUPPORTS"]
    assert result.cited_claim_ids == []
    assert "## Кратко\n\nThe verified sources did not answer this part" in result.report_markdown
    assert "Method X improves" not in result.report_markdown
