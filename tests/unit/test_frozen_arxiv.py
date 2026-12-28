"""Synthetic questions only. No local model, public service or evaluation labels."""

from pathlib import Path

import pytest
from experiments.archive.arxiv import FrozenArxiv, corpus

from research_helper.agents.fast.review import review
from research_helper.controller import LoopGuard
from research_helper.errors import SourceError
from research_helper.llm.fake import ScriptedLLM
from research_helper.schemas.ledger import Paper
from research_helper.sources import FoundPaper


def article() -> FoundPaper:
    return FoundPaper(
        paper=Paper(paper_id="P", title="Sunset: A scene classifier", arxiv_id="1111.22222"),
        abstract="Sunset predicts the time of day from a picture.",
        source="arxiv",
    )


class Offline:
    name = "arxiv"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def search(self, query: str, limit: int) -> list[FoundPaper]:
        self.calls.append(query)
        raise SourceError("unavailable")


@pytest.mark.parametrize(
    ("action", "reply"),
    [
        ("clarify", "Which edition should I use?"),
        ("insufficient", "The total cost does not determine each individual price."),
    ],
)
def test_decision_skips_even_if_planner_emits_aspects(action: str, reply: str) -> None:
    offline = Offline()
    decision = {
        "action": action,
        "reply": reply,
        "names": [],
        "extra": "",
        "aspects": [{"heading": "Topic", "query": "literature"}],
    }
    writer = ScriptedLLM({"plan": [decision]}, model="writer")
    judge = ScriptedLLM({}, model="judge")
    _, result, reached = review("A request", writer, judge, FrozenArxiv(offline, []), LoopGuard())
    assert not reached
    assert reply in result.report_markdown
    assert not result.cited_claim_ids
    assert not offline.calls
    assert not judge.calls
    assert len(writer.calls) == 1


def test_frozen_corpus_discards_old_queries_and_excludes_other_providers(tmp_path: Path) -> None:
    import json

    (tmp_path / "raw").mkdir()
    paper = article().model_dump(mode="json")
    paper["queries"] = ["old question"]
    data = {"after": {"papers": [paper, {**paper, "source": "openalex"}], "claims": ["ignore"]}}
    (tmp_path / "raw/x.json").write_text(json.dumps(data))
    assert corpus([tmp_path]) == [article()]


def test_catalogue_survives_outage_and_preserves_warning() -> None:
    source = Offline()
    search = FrozenArxiv(source, [article()])
    rows, errors = search.fetch(source, ["Sunset"], 5)
    assert rows[0].queries == ("Sunset",)
    assert not errors
    assert not source.calls
    rows, errors = search.fetch(source, ["time picture", "unrelated item"], 5)
    assert rows[0].paper.paper_id == "P"
    assert errors == ["arxiv: SourceError", "arxiv: cooldown"]
    assert len(source.calls) == 1


def test_compact_references_resolve_and_reused_evidence_does_not_trigger_critic() -> None:
    decision = {
        "action": "research",
        "reply": "",
        "names": ["Sunset"],
        "extra": "",
        "aspects": [{"heading": "Sunset", "query": "Sunset"}],
    }
    finding = {"text": article().abstract, "target": 1, "span_ids": ["S1"]}
    llm = ScriptedLLM(
        {"plan": [decision], "extract": [{"claims": [finding], "partial": [1]}]}, model="w"
    )
    verdict = {"id": "C1", "label": "SUPPORTS", "reason": "explicit", "confidence": "high"}
    judge = ScriptedLLM(
        {"verify": [{"verdicts": [verdict]}], "scope": [{"audits": [{"id": "C1", "missing": ""}]}]},
        model="j",
    )
    before, after, _ = review(
        "What is Sunset?", llm, judge, FrozenArxiv(Offline(), [article()]), LoopGuard()
    )
    assert before.cited_claim_ids == after.cited_claim_ids == ["C1"]
    assert after.claims[0].span_ids == (after.evidence[0].span_id,)
    assert len(llm.calls) == 2
    assert article().abstract not in llm.calls[1][1][0].content
    assert article().abstract in llm.calls[1][1][-1].content


def test_deadline_and_max_two_attempts_persist(tmp_path: Path) -> None:
    from experiments.archive.arxiv import _reserve

    with pytest.raises(SystemExit, match="Time limit"):
        _reserve(tmp_path, 930, 1000)
    assert _reserve(tmp_path, 1, 1000) == 1
    assert _reserve(tmp_path, 2, 1000) == 2
    with pytest.raises(SystemExit, match="Both attempts"):
        _reserve(tmp_path, 3, 1000)
