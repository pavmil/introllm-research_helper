"""Offline behavior of the fast two-model path."""

from typing import Any

import pytest

from research_helper.agents.fast.review import review
from research_helper.agents.fast.search import Search
from research_helper.controller import Budget, LoopGuard
from research_helper.errors import SourceError
from research_helper.llm.fake import ScriptedLLM
from research_helper.schemas.ledger import Paper
from research_helper.sources import FoundPaper

QUESTION = "Which model was better, and on which task?"
A = "Alpha matched or exceeded Beta on every task."
B = "Alpha outperformed Beta on the translation task."
FIRST = {"text": A, "target": 1, "span_ids": ["P:0:0-0"]}
SECOND = {"text": B, "target": 2, "span_ids": ["P:0:1-1"]}
YES = {"label": "SUPPORTS", "confidence": "high", "reason": "explicit comparison"}
CHECKS = [{"id": "C2", **YES}, {"id": "C1", **YES}]
AUDITS = [{"id": "C1", "missing": ""}, {"id": "C2", "missing": ""}]


class Source:
    name = "fake"

    def __init__(self, *, failure: bool = False) -> None:
        self.queries: list[str] = []
        self.failure = failure

    def search(self, query: str, limit: int) -> list[FoundPaper]:
        self.queries.append(query)
        if self.failure:
            raise SourceError("offline")
        return [
            FoundPaper(
                paper=Paper(paper_id="P", title="Alpha and Beta"),
                source="fake",
                abstract=f"{A} {B}",
                queries=(query,),
            )
        ]


def writer(**options: Any) -> ScriptedLLM:
    return ScriptedLLM(
        {
            "plan": [
                {
                    "aspects": [
                        {"heading": "Model", "query": "model comparison"},
                        {"heading": "Task", "query": "translation"},
                    ],
                    "extra": "task benchmarks",
                }
            ],
            "extract": [{"claims": [FIRST, SECOND], "partial": []}],
            **options,
        },
        model="writer",
    )


def judge(**options: Any) -> ScriptedLLM:
    return ScriptedLLM(
        {"verify": [{"verdicts": CHECKS}], "scope": [{"audits": AUDITS}], **options}, model="judge"
    )


def test_two_aspects_four_calls_and_cached_retrieval() -> None:
    source = Source()
    search = Search([source])
    for _ in range(2):
        llm = writer()
        verifier = judge()
        before, result, reached = review(QUESTION, llm, verifier, search, LoopGuard())
        assert reached
        assert before.cited_claim_ids == result.cited_claim_ids == ["C1", "C2"]
        assert result.usage
        assert result.usage.llm_calls == 4
        assert len(llm.calls) == len(verifier.calls) == 2
        assert '"abstract"' not in verifier.calls[0][1][-1].content
        assert '"abstract"' in verifier.calls[1][1][-1].content
        assert {v.verifier.model for v in result.verifications} == {"judge"}
    assert source.queries == ["model comparison", "translation"]


@pytest.mark.parametrize(
    "changes",
    [
        {"verify": [{"verdicts": [CHECKS[0], CHECKS[0], CHECKS[1]]}]},
        {"verify": [{"verdicts": [{"id": "unknown", **YES}, CHECKS[1]]}]},
        {"verify": [{"verdicts": [{**CHECKS[0], "label": "REFUTES"}, CHECKS[1]]}]},
        {"scope": [{"audits": [AUDITS[0], {"id": "C2", "missing": "fine tuning"}]}]},
        {"scope": [{"audits": [AUDITS[0]]}]},
        {"scope": [{"audits": [*AUDITS, AUDITS[1]]}]},
    ],
)
def test_bad_ids_and_omissions_fail_closed(changes: dict[str, Any]) -> None:
    _, result, _ = review(QUESTION, writer(), judge(**changes), Search([Source()]), LoopGuard())
    assert result.cited_claim_ids == ["C1"]
    assert B[:-1] not in result.report_markdown


def test_partial_finding_gets_only_one_extra_pass() -> None:
    source = Source()
    llm = writer(
        extract=[{"claims": [FIRST], "partial": [1]}, {"claims": [SECOND], "partial": [1]}]
    )
    before, after, _ = review(QUESTION, llm, judge(), Search([source]), LoopGuard())
    assert before.cited_claim_ids == ["C1"]
    assert after.cited_claim_ids == ["C1", "C2"]
    assert source.queries[-1] == "task benchmarks"
    assert len(llm.calls) == 3


def test_no_fabricated_fragments_and_no_unchecked_final_claims() -> None:
    llm = writer(extract=[{"claims": [{**FIRST, "span_ids": ["P:0:9-9"]}], "partial": []}])
    verifier = judge()
    _, after, _ = review(QUESTION, llm, verifier, Search([Source()]), LoopGuard())
    assert not after.claims
    assert not verifier.calls
    assert not after.cited_claim_ids


def test_budget_during_scope_check_does_not_publish() -> None:
    _, after, reached = review(
        QUESTION, writer(), judge(), Search([Source()]), LoopGuard(Budget(max_llm_calls=3))
    )
    assert not reached
    assert after.halted == "BudgetExceededError"
    assert not after.cited_claim_ids


def test_source_failure_is_visible_and_not_cached() -> None:
    source = Source(failure=True)
    search = Search([source])
    _, after, _ = review(QUESTION, writer(), judge(), search, LoopGuard())
    assert not after.cited_claim_ids
    assert not search.cache
    assert after.warnings


def test_recovery_respects_remaining_budget() -> None:
    source = Source()
    llm = writer(extract=[{"claims": [FIRST], "partial": [1]}])
    _, result, reached = review(
        QUESTION,
        llm,
        judge(),
        Search([source]),
        LoopGuard(Budget(max_wall_seconds=60)),
        recovery_seconds=65,
    )
    assert reached
    assert result.cited_claim_ids == ["C1"]
    assert result.warnings
    assert "task benchmarks" not in source.queries


def test_separate_sources_concurrent_and_queries_serial() -> None:
    import threading

    sync = threading.Barrier(2, timeout=3)

    class Synced(Source):
        def search(self, query: str, limit: int) -> list[FoundPaper]:
            sync.wait()
            return super().search(query, limit)

    one, two = Synced(), Synced()
    two.name = "another"
    _, result, _ = review(QUESTION, writer(), judge(), Search([one, two]), LoopGuard())
    assert result.cited_claim_ids == ["C1", "C2"]
    assert one.queries == two.queries == ["model comparison", "translation"]


def test_arxiv_only_report_does_not_claim_openalex() -> None:
    from experiments.fast.continuation import _ArxivSearch

    source = Source()
    source.name = "arxiv"
    before, after, _ = review(QUESTION, writer(), judge(), _ArxivSearch([source]), LoopGuard())
    for report in (before, after):
        assert "Поиск: arXiv." in report.report_markdown
        assert "OpenAlex" not in report.report_markdown


def test_arxiv_cooldown_waits_before_next_query(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from experiments.fast import continuation

    source = Source()
    source.name = "arxiv"
    search = continuation._ArxivSearch([source])
    now = [1.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    search.resume_at["arxiv"] = 61.0
    hits, errors = search.fetch(source, ["next"], 3)
    assert hits
    assert not errors
    assert now[0] == 61.0
    assert source.queries == ["next"]
