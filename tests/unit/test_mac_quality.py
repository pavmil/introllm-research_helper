"""Model-free Quality checks using synthetic studies and measurements."""

import json
from multiprocessing import Pipe
from multiprocessing.connection import Connection
from pathlib import Path
from zipfile import ZipFile

import pytest
from experiments.fast import runner
from experiments.fast.mac_report import package

from research_helper.agents.fast.grounding import preserves_quantities
from research_helper.agents.fast.review import review
from research_helper.agents.fast.search import FocusedArxiv, QualitySearch, Search
from research_helper.agents.pipeline import ResearchResult, ResearchSettings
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


def test_package_validates_both_stages_and_omits_unrelated_files(tmp_path: Path) -> None:
    root = tmp_path / "mac_quality"
    raw = root / "raw"
    raw.mkdir(parents=True)
    writer, judge = runner._settings("quality")
    runner.manifest(root, 1, writer, judge, {})
    key = "03_pilot_50-001"
    missing = "03_pilot_50-002"
    row = runner.Question(id="one", question="Synthetic question")
    rows = {key: row, missing: runner.Question(id="two", question="Another question")}
    report = ResearchResult(
        question=row.question,
        model=writer.model,
        verifier_model=judge.model,
        settings=ResearchSettings(),
        report_markdown="No evidence.",
    )
    stage = report.model_dump(mode="json")
    data = {
        **row.model_dump(),
        "journal": ["Decision: insufficient"],
        "before": stage,
        "after": stage,
    }
    runner.write_once(raw / f"{key}.json", data)
    runner.write_once(raw / f"{missing}.failed-1.json", {"halted": "timeout"})
    (root / "run.log").write_text("private")
    (raw / "other.json").write_text("unrelated")
    with ZipFile(package(root, rows)) as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == {
            "mac_quality/config.yaml",
            "mac_quality/summary.md",
            f"mac_quality/raw/{key}.json",
            f"mac_quality/raw/{missing}.failed-1.json",
        }
        summary = archive.read("mac_quality/summary.md").decode()
        assert "1/2" in summary
        assert missing in summary
        assert "Все до | 1" in summary
        assert "Все после | 1" in summary
        assert "insufficient — 1" in summary
    data["before"] = {**stage, "model": "other"}
    (raw / f"{key}.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Unexpected models"):
        package(root, rows)


def test_second_subject_needs_search_despite_first_subject_surplus() -> None:
    calls = []

    class Many(Source):
        def search(self, query: str, limit: int) -> list[FoundPaper]:
            calls.append(query)
            if query == "alternate illumination":
                return [
                    FoundPaper(
                        paper=Paper(paper_id="Z", title="Beacon"),
                        abstract="Beacon focuses light.",
                        source=self.name,
                    )
                ]
            return [
                FoundPaper(
                    paper=Paper(paper_id=str(i), title=f"Lumen: lens {i}"),
                    abstract=f"Lumen focuses light using lens {i}.",
                    source=self.name,
                )
                for i in range(8)
            ]

    plan = {
        "action": "research",
        "reply": "",
        "names": ["Lumen", "Beacon"],
        "extra": "alternate illumination",
        "aspects": [{"heading": name, "query": name} for name in ["Lumen", "Beacon"]],
    }
    writer = ScriptedLLM({"plan": [plan], "extract": [{"claims": [], "partial": [1, 2]}]})
    before, after, _ = review(
        "Compare Lumen and Beacon", writer, ScriptedLLM({}), QualitySearch([Many()]), LoopGuard()
    )
    assert calls == ["Lumen", "Beacon", "alternate illumination"]
    assert not before.halted
    assert not after.halted
    assert "Z" not in {p.paper.paper_id for p in before.papers}
    assert "Z" in {p.paper.paper_id for p in after.papers}
