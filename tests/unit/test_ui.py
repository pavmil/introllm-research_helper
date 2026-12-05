from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import gradio as gr
import pytest

from research_helper.agents.pipeline import ProgressFn, ResearchResult, ResearchSettings
from research_helper.schemas.ledger import Claim, ModelRef, Paper, Span, VerificationLabel
from research_helper.sources import FoundPaper
from research_helper.telemetry.history import TraceHistory
from research_helper.ui.app import (
    UIBackend,
    _trace_owner,
    build_app,
    claim_rows,
    make_handler,
    native_markdown,
    paper_rows,
    stats_markdown,
)
from research_helper.ui.backend import default_backend


def _result(settings: ResearchSettings) -> ResearchResult:
    from research_helper.agents.pipeline import ClaimVerdict
    from research_helper.providers import EvidenceSpan

    paper = Paper(paper_id="W1", title="Paper One", year=2025, url="https://x/1", venue="ACL")
    span = Span(paper_id="W1", section_idx=0, sent_start=0, sent_end=0, text="Fragment text.")
    claim = Claim(
        claim_id="C1",
        text="Claim one.",
        paper_id="W1",
        span_ids=(span.span_id,),
        produced_by=ModelRef(model="m"),
    )
    return ResearchResult(
        question="Q?",
        model="m",
        settings=settings,
        papers=[FoundPaper(paper=paper, abstract="a", source="openalex")],
        evidence=[EvidenceSpan(span=span, provider="builtin")],
        claims=[claim],
        verdicts=[ClaimVerdict(claim_id="C1", label=VerificationLabel.SUPPORTS, confidence="high")],
        report_markdown="# Q?\n\nreport [1]",
        cited_claim_ids=["C1"],
        native_answers={"storm": "native"},
        warnings=["w1"],
        provider_notes=["storm: n1"],
    )


def _backend(fail: bool = False) -> tuple[UIBackend, list[ResearchSettings]]:
    seen: list[ResearchSettings] = []

    def run(
        question: str, settings: ResearchSettings, model: str, progress: ProgressFn
    ) -> ResearchResult:
        seen.append(settings)
        progress("step one")
        if fail:
            raise RuntimeError("ollama is down")
        return _result(settings)

    backend = UIBackend(
        run=run,
        list_models=lambda: ["qwen3:8b"],
        provider_status=lambda: {"storm": True, "paperqa": False},
        default_model="qwen3:8b",
    )
    return backend, seen


def test_build_app_returns_blocks() -> None:
    backend, _ = _backend()
    assert isinstance(build_app(backend), gr.Blocks)


def test_generation_default_is_kept_even_if_only_judge_is_installed() -> None:
    backend, _ = _backend()
    app = build_app(
        replace(backend, list_models=lambda: ["gpt-oss:20b"], verifier_model="gpt-oss:20b")
    )
    dropdown = next(c for c in app.blocks.values() if isinstance(c, gr.Dropdown))
    assert dropdown.value == backend.default_model


def test_handler_streams_progress_then_fills_outputs() -> None:
    backend, seen = _backend()
    outputs = list(make_handler(backend)("Q?", "qwen3:8b", 5, 2, 1, ["storm"]))

    assert "step one" in outputs[0][0]
    final = outputs[-1]
    assert final[1].startswith("# Q?")
    assert final[2][0][0] == "C1 📌"
    assert final[2][0][2] == "✅ подтверждено"
    assert seen[0].providers == ("storm",)
    assert seen[0].max_papers == 5


def test_handler_rejects_empty_question_and_reports_errors() -> None:
    backend, seen = _backend(fail=True)
    empty = list(make_handler(backend)("  ", "m", 5, 2, 1, []))
    assert empty[0][0] == "Введите вопрос."
    assert not seen
    failed = list(make_handler(backend)("Q?", "m", 5, 2, 1, []))
    assert "ollama is down" in failed[-1][0]


def test_handler_saves_failed_trace_without_exception_body(tmp_path: Path) -> None:
    backend, _ = _backend(fail=True)
    history = TraceHistory(tmp_path / "trace.db")
    app_backend = replace(backend, history=history)
    browser_id = "a" * 64
    request = gr.Request(username="researcher")
    outputs = list(make_handler(app_backend)("Q?", "m", 5, 2, 1, [], "s1", browser_id, request))

    assert "Выполняется" in outputs[0][-1]
    assert "Ошибка" in outputs[-1][-1]
    assert "ollama is down" not in outputs[-1][-1]
    owner = _trace_owner(browser_id, request)
    assert owner is not None
    (trace,) = history.recent(owner)
    assert trace.root.attributes["error.type"] == "RuntimeError"
    assert trace.session_id == "s1"
    anonymous = _trace_owner(browser_id, None)
    assert anonymous is not None
    assert history.get(anonymous, trace.id) is None


def test_tables_and_texts() -> None:
    result = _result(ResearchSettings())
    assert claim_rows(result)[0][4] == "Paper One"
    assert paper_rows(result)[0][1] == "[Paper One](https://x/1)"
    assert "## storm" in native_markdown(result)
    assert "w1" in stats_markdown(result)
    assert "Заметки внешних систем" in stats_markdown(result)
    assert "storm: n1" in stats_markdown(result)
    empty = result.model_copy(update={"native_answers": {}})
    assert "не запускались" in native_markdown(empty)


def test_default_backend_reads_repo_configs(
    repo_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo_root)
    backend = default_backend()
    assert backend.default_model == "qwen3.8:27b-q4_K_M"
    assert backend.verifier_model == "gpt-oss:20b"
