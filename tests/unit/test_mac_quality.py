"""Model-free Quality checks using synthetic studies and measurements."""

from multiprocessing import Pipe
from multiprocessing.connection import Connection

import pytest
from experiments.fast import runner
from experiments.fast.grounding import preserves_quantities
from experiments.fast.lean_search import FocusedArxiv
from experiments.fast.review import QualitySearch, Search, review

from research_helper.config import OllamaSettings
from research_helper.controller import LoopGuard
from research_helper.errors import SourceError
from research_helper.llm.fake import ScriptedLLM
from research_helper.schemas.ledger import Paper
from research_helper.sources import FoundPaper


@pytest.mark.parametrize(
    ("claim", "source", "ok"),
    [
        ("up to 3x", "up to 3×", True),
        ("3x", "up to 3×", False),
        ("до 3 раз", r"up to 3$\times$", True),
        ("at most 3%", "at least 3%", False),
        ("1.5%", r"1.5\%", True),
        ("1,5 percent", "1.5%", True),
        ("1.5x", "1.5%", False),
        ("11%", "111%", False),
        ("2–4x", "2--4×", True),
        ("4x", "2--4×", False),
        ("3-4x", "2--4×", False),
        ("No number", "Up to 5%", True),
    ],
)
def test_preserve_units_and_bounds(claim: str, source: str, ok: bool) -> None:
    assert preserves_quantities(claim, [source]) is ok


def test_quality_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    def inspect(
        inbox: Connection,
        outbox: Connection,
        writer: OllamaSettings,
        judge: OllamaSettings,
        search: Search,
    ) -> None:
        assert isinstance(search, QualitySearch)
        assert [s.name for s in search.sources] == ["openalex", "arxiv"]
        assert isinstance(search.sources[1], FocusedArxiv)

    monkeypatch.setattr(runner, "_serve", inspect)
    a, b = Pipe()
    with a, b:
        runner.worker(a, b, *runner._settings("quality"))


class Source:
    name = "synthetic"

    def search(self, query: str, limit: int) -> list[FoundPaper]:
        return [
            FoundPaper(
                paper=Paper(paper_id="P", title="Lumen: optics"),
                abstract="Lumen reduces noise by up to 13%.",
                source=self.name,
            )
        ]


class Unavailable(Source):
    name = "offline"

    def search(self, query: str, limit: int) -> list[FoundPaper]:
        raise SourceError("offline")


def test_quality_filters_unbounded_number_and_verifies_valid_claim() -> None:
    plan = {
        "action": "research",
        "reply": "",
        "names": ["Lumen"],
        "extra": "",
        "aspects": [{"heading": "Lumen", "query": "Lumen"}],
    }
    writer = ScriptedLLM(
        {
            "plan": [plan],
            "extract": [
                {
                    "claims": [
                        {"text": "Lumen reduces noise by 13%.", "target": 1, "span_ids": ["S1"]},
                        {
                            "text": "Lumen reduces noise by up to 13%.",
                            "target": 1,
                            "span_ids": ["S1"],
                        },
                    ],
                    "partial": [],
                }
            ],
        },
        model="writer",
    )
    judge = ScriptedLLM(
        {
            "verify": [
                {
                    "verdicts": [
                        {
                            "id": "C1",
                            "label": "SUPPORTS",
                            "confidence": "high",
                            "reason": "explicit",
                        }
                    ]
                }
            ],
            "scope": [{"audits": [{"id": "C1", "missing": ""}]}],
        },
        model="judge",
    )
    before, after, _ = review(
        "How effective is Lumen?",
        writer,
        judge,
        QualitySearch([Unavailable(), Source()]),
        LoopGuard(),
    )
    assert before.cited_claim_ids == after.cited_claim_ids == ["C1"]
    assert after.warnings == ["offline: SourceError"]
    assert [a.text for a in after.claims] == ["Lumen reduces noise by up to 13%."]
    assert [p for p, _ in writer.calls] == ["fast/plan.v4", "fast/extract.v4"]
    assert [p for p, _ in judge.calls] == ["fast/verify.v3", "fast/scope.v3"]
