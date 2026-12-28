from __future__ import annotations

from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any

from fastapi.testclient import TestClient

from research_helper.agents.pipeline import ProgressFn, ResearchResult, ResearchSettings
from research_helper.telemetry.history import TraceHistory
from research_helper.telemetry.tracing import observe
from research_helper.ui.backend import UIBackend
from research_helper.web.app import create_app


def _backend(path: Path, entered: Event, release: Event) -> UIBackend:
    def run(
        question: str, settings: ResearchSettings, model: str, progress: ProgressFn
    ) -> ResearchResult:
        progress("Поиск статей")
        with observe("execute_tool", "search.arxiv"):
            entered.set()
            assert release.wait(5)
        if question == "Ошибка":
            raise RuntimeError("Private failure")
        return ResearchResult(
            question=question,
            settings=settings,
            model=model or "demo",
            report_markdown="# Отчёт\n\n<script>alert(1)</script> [bad](javascript:alert(1))",
            native_answers={"storm": "**Пример ответа**"},
        )

    return UIBackend(
        run, lambda: ["demo"], lambda: {"storm": True}, "demo", "judge", TraceHistory(path)
    )


def _terminal(client: TestClient, run_id: str) -> dict[str, Any]:
    until = monotonic() + 5
    while monotonic() < until:
        result: dict[str, Any] = client.get(f"/api/runs/{run_id}?journal=true").json()
        if result["state"] not in {"queued", "running"}:
            return result
    raise AssertionError("research run did not finish")


def test_web_runs_expose_optional_journal_and_restore_private_history(tmp_path: Path) -> None:
    entered, release = Event(), Event()
    backend = _backend(tmp_path / "traces.sqlite3", entered, release)
    with TestClient(create_app(backend)) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "HttpOnly" in index.headers["set-cookie"]
        assert "Показывать журнал" in index.text
        assert 'id="papers"' in index.text
        assert 'id="provider-options"' in index.text
        assert 'value="storm" checked' not in index.text
        assert 'value="paperqa" checked' not in index.text
        assert 'value="openscholar" checked' not in index.text
        assert 'id="perspectives"' not in index.text
        assert 'id="questions"' not in index.text
        assert 'name="model"' not in index.text
        assert 'name="providers"' not in index.text
        assert 'data-panel="providers"' not in index.text
        assert 'id="panel-providers"' not in index.text
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/api/config").json()["verifier"] == "judge"
        assert client.get("/api/providers").json() == {"storm": True}
        assert client.post("/api/runs", json={"question": "  "}).status_code == 422
        assert (
            client.post("/api/runs", json={"question": "Q?", "providers": ["unknown"]}).status_code
            == 422
        )
        response = client.post("/api/runs", json={"question": "Q?"})
        assert response.status_code == 202
        run_id = response.json()["id"]
        try:
            assert entered.wait(5)
            no_log = client.get(f"/api/runs/{run_id}").json()
            assert no_log["state"] == "running"
            assert "journal" not in no_log
            assert no_log["trace"]["spans"][1]["name"] == "execute_tool search.arxiv"
            with_log = client.get(f"/api/runs/{run_id}?journal=true").json()
            assert with_log["journal"] == ["Поиск статей"]
            assert client.post("/api/runs", json={"question": "Another"}).status_code == 409
        finally:
            release.set()
        completed = _terminal(client, run_id)
        assert completed["state"] == "complete"
        assert completed["result"]["model"] == backend.default_model
        assert completed["result"]["settings"]["providers"] == []
        assert completed["result"]["settings"]["perspectives"] == 2
        assert completed["result"]["settings"]["questions_per_perspective"] == 2
        assert completed["trace_saved"] is True
        assert "<script>" not in completed["result"]["report_html"]
        assert 'href="javascript:' not in completed["result"]["report_html"]
        assert "<strong>Пример ответа</strong>" in completed["result"]["provider_html"]["storm"]
        trace_id = completed["trace"]["id"]
        cookies = client.cookies

    with TestClient(create_app(backend)) as restarted:
        assert restarted.get(f"/api/traces/{trace_id}").status_code == 404
        assert restarted.get("/api/traces").json()["traces"] == []
        restarted.cookies.update(cookies)
        index = restarted.get("/api/traces").json()
        assert index["traces"][0]["id"] == trace_id
        assert index["metrics"]["tools"] == 1
        assert restarted.get(f"/api/traces/{trace_id}").json()["session_count"] == 1
        assert restarted.get(f"/api/runs/{run_id}").status_code == 404


def test_failed_run_keeps_trace_without_exposing_exception_text(tmp_path: Path) -> None:
    release = Event()
    release.set()
    with TestClient(create_app(_backend(tmp_path / "traces.sqlite3", Event(), release))) as client:
        client.get("/")
        response = client.post("/api/runs", json={"question": "Ошибка"})
        failed = _terminal(client, response.json()["id"])
        assert failed["state"] == "failed"
        assert failed["trace"]["spans"][0]["status"] == "error"
        assert "Private failure" not in str(failed)
        assert client.get("/api/traces").json()["metrics"]["failed_runs"] == 1
