"""Simulate the Mac deadline offline without starting Ollama or contacting a source."""

from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pytest
from experiments.fast import runner
from experiments.fast.runner import LIMIT, RESERVE, Question, Session, batch, completed

from research_helper.agents.pipeline import ResearchResult, ResearchSettings
from research_helper.config import OllamaSettings


def record(row: Question) -> dict[str, Any]:
    r = ResearchResult(
        question=row.question,
        model="stub",
        settings=ResearchSettings(),
        report_markdown="No evidence.",
    ).model_dump(mode="json")
    return {**row.model_dump(), "critic_reached": True, "before": r, "after": r, "journal": []}


def test_174_questions_shared_deadline_and_resume(tmp_path: Path) -> None:
    rows = {str(i): Question(id=str(i), question=f"Test {i}") for i in range(174)}
    now = 0.0
    slots = []

    def ask(row: Question, seconds: float) -> dict[str, Any]:
        nonlocal now
        slots.append(seconds)
        now += min(seconds, 200)
        return record(row)

    assert batch(tmp_path, rows, ask, LIMIT, lambda: now) == 174
    assert now == 34800
    assert slots[0] == pytest.approx((LIMIT - RESERVE) / 174)
    assert slots[-1] > slots[0]
    assert batch(tmp_path, rows, ask, LIMIT, lambda: now) == 174
    assert len(slots) == 174


def test_timeout_not_counted_and_deadline_exhausted(tmp_path: Path) -> None:
    rows = {str(i): Question(id=str(i), question=f"Test {i}") for i in range(5)}
    assert batch(tmp_path, rows, lambda *_: pytest.fail("Too late"), RESERVE, lambda: 0) == 0
    assert batch(tmp_path, rows, lambda *_: None, LIMIT, lambda: 0) == 0
    assert len(list(tmp_path.glob("*.failed-*.json"))) == 3
    assert not completed(tmp_path, rows)
    assert batch(tmp_path, rows, lambda row, _: record(row), LIMIT, lambda: 0) == 5
    with pytest.raises(ValueError, match="mismatch"):
        completed(tmp_path, {"1": rows["0"]})


def test_manifest_deadline_survives_restart(tmp_path: Path) -> None:
    model = OllamaSettings()
    assert runner.manifest(tmp_path, 10, model, model, {}) == 10 + LIMIT
    assert runner.manifest(tmp_path, 200, model, model, {}) == 10 + LIMIT
    with pytest.raises(SystemExit, match="changed"):
        runner.manifest(tmp_path, 201, model, model, {"model": "different"})


def fake_worker(inbox: Connection, outbox: Connection, *settings: OllamaSettings) -> None:
    row, _ = inbox.recv()
    outbox.send(record(row))
    inbox.recv()
    inbox.poll(5)


def test_parent_stops_only_its_worker_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "worker", fake_worker)
    session = Session(OllamaSettings(), OllamaSettings())
    row = Question(id="q1", question="test")
    try:
        assert session.ask(row, 10) == record(row)
        assert session.ask(row, 0.1) is None
        assert session.process is None
    finally:
        session.close()


def test_arxiv_continuation_excludes_completed_and_keeps_failures(tmp_path: Path) -> None:
    from experiments.fast.continuation import _pending

    parent, output = tmp_path / "previous", tmp_path / "next"
    for folder in (parent, output):
        (folder / "raw").mkdir(parents=True)
    (parent / "config.yaml").write_text("frozen")
    rows = {str(i): Question(id=str(i), question=f"Test {i}") for i in range(3)}
    runner.write_once(parent / "raw/0.json", record(rows["0"]))
    runner.write_once(parent / "raw/1.failed-1.json", {"halted": "timeout"})
    assert list(_pending(parent, output, rows)) == ["1", "2"]
    runner.write_once(output / "raw/1.json", record(rows["1"]))
    assert completed(output / "raw", _pending(parent, output, rows)) == {"1"}
    runner.write_once(parent / "raw/2.json", record(rows["2"]))
    with pytest.raises(SystemExit, match="Changed parent"):
        _pending(parent, output, rows)


def test_continuation_worker_only_uses_arxiv(monkeypatch: pytest.MonkeyPatch) -> None:
    from multiprocessing import Pipe

    from experiments.fast import continuation

    from research_helper.agents.fast.search import Search

    names: list[str] = []

    def inspect(
        inbox: Connection,
        outbox: Connection,
        writer: OllamaSettings,
        judge: OllamaSettings,
        search: Search,
    ) -> None:
        names.extend(s.name for s in search.sources)

    monkeypatch.setattr(runner, "_serve", inspect)
    monkeypatch.setattr(continuation, "ArxivSource", lambda: type("Stub", (), {"name": "arxiv"})())
    inbox, outbox = Pipe()
    with inbox, outbox:
        continuation._worker(inbox, outbox, OllamaSettings(), OllamaSettings())
    assert names == ["arxiv"]


def test_arxiv_continuation_keeps_original_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from experiments.fast.continuation import _continue

    parent, output = tmp_path / "previous", tmp_path / "next"
    for folder in (parent, output):
        (folder / "raw").mkdir(parents=True)
    model = OllamaSettings()
    start = time.time() - 15000
    runner.manifest(parent, start, model, model, {})
    rows = {str(i): Question(id=str(i), question=f"Test {i}") for i in range(3)}
    runner.write_once(parent / "raw/0.json", record(rows["0"]))
    monkeypatch.setattr(runner, "inputs", lambda _: rows)
    monkeypatch.setattr(runner, "models", lambda _: (model, model, {}))
    calls = []

    def ask(self: Session, row: Question, seconds: float) -> dict[str, Any]:
        calls.append(row.id)
        return record(row)

    monkeypatch.setattr(Session, "ask", ask)
    _continue(parent, output, "balanced")
    _continue(parent, output, "balanced")
    assert calls == ["1", "2"]
    assert runner.manifest(output, time.time(), model, model, {}) == start + LIMIT
