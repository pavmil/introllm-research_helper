"""Exercise the real web adapter with offline sources and structured model replies."""

from pathlib import Path
from time import monotonic
from typing import Any

import pytest
from fastapi.testclient import TestClient

from research_helper.agents.fast.search import FocusedArxiv
from research_helper.llm.fake import ScriptedLLM
from research_helper.schemas.ledger import Paper
from research_helper.sources import FoundPaper, OpenAlexSource
from research_helper.telemetry.history import TraceHistory
from research_helper.ui import backend
from research_helper.web import app


def _run(client: TestClient, max_papers: int, model: str = "") -> dict[str, Any]:
    response = client.post(
        "/api/runs",
        json={"question": "Как работает Lumen?", "max_papers": max_papers, "model": model},
    )
    assert response.status_code == 202
    run_id = response.json()["id"]
    deadline = monotonic() + 5
    while monotonic() < deadline:
        data: dict[str, Any] = client.get(f"/api/runs/{run_id}?journal=true").json()
        if data["state"] not in {"queued", "running"}:
            assert data["state"] == "complete", data
            return data
    raise AssertionError("web run did not finish")


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(app, "TraceHistory", lambda: TraceHistory(tmp_path / "traces.sqlite3"))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


@pytest.mark.parametrize("max_papers", [1, 3, 10])
def test_web_quality_checks_numbers_and_preserves_citations(
    offline: None, monkeypatch: pytest.MonkeyPatch, max_papers: int
) -> None:
    def search(source: OpenAlexSource | FocusedArxiv, query: str, limit: int) -> list[FoundPaper]:
        if source.name == "arxiv":
            return []
        rows = [("A", "Lumen reduces noise by up to 13%.")]
        if query == "optical filters":
            rows += [("B", "Lumen uses optical filters.")]
        return [
            FoundPaper(
                paper=Paper(paper_id=pid, title=f"Lumen: study {pid}"),
                source=source.name,
                abstract=abstract,
                queries=(query,),
            )
            for pid, abstract in rows
        ]

    monkeypatch.setattr(OpenAlexSource, "search", search)
    monkeypatch.setattr(FocusedArxiv, "search", search)
    writer = ScriptedLLM(
        {
            "plan": [
                {
                    "action": "research",
                    "reply": "",
                    "names": ["Lumen"],
                    "extra": "optical filters",
                    "aspects": [{"heading": "Метод Lumen", "query": "Lumen"}],
                }
            ],
            "extract": [
                {
                    "claims": [
                        {"text": "Lumen снижает шум на 13%.", "target": 1, "span_ids": ["S1"]},
                        {"text": "Lumen снижает шум до 13%.", "target": 1, "span_ids": ["S1"]},
                    ],
                    "partial": [1],
                },
                {
                    "claims": [
                        {
                            "text": "Lumen использует оптические фильтры.",
                            "target": 1,
                            "span_ids": ["S2"],
                        },
                    ],
                    "partial": [],
                },
            ],
        }
    )
    judge = ScriptedLLM(
        {
            "verify": [
                {
                    "verdicts": [
                        {"id": cid, "label": "SUPPORTS", "confidence": "high", "reason": "yes"}
                    ]
                }
                for cid in ("C1", "C2")
            ],
            "scope": [{"audits": [{"id": cid, "missing": ""}]} for cid in ("C1", "C2")],
        }
    )
    monkeypatch.setattr(
        backend,
        "_llm_client",
        lambda config, settings, *_: writer if settings == config.ollama else judge,
    )
    with TestClient(app.create_app()) as client:
        data = _run(client, max_papers)
        assert data["trace_saved"]
        spans = data["trace"]["spans"]
        assert {"execute_tool search.openalex", "execute_tool search.arxiv"} <= {
            s["name"] for s in spans
        }
        assert all(s["status"] == "complete" for s in spans)
        assert client.get("/api/traces").json()["metrics"]["tools"] >= 2
    result = data["result"]
    assert result["settings"]["max_papers"] == max_papers
    assert len(result["papers"]) <= max_papers
    assert result["claims"][0]["span_ids"] == ["A:0:0-0"]
    assert "Lumen снижает шум на 13%" not in result["report_html"]
    assert "Lumen снижает шум до 13%" in result["report_html"]
    assert [prompt for prompt, _ in writer.calls[:2]] == ["fast/plan.v4", "fast/extract.v4"]
    assert [prompt for prompt, _ in judge.calls[:2]] == ["fast/verify.v3", "fast/scope.v3"]
    assert "before" not in result
    if max_papers == 1:
        assert len(writer.calls) == 2
        assert "first-report" not in result["report_html"]
        assert result["cited_claim_ids"] == ["C1"]
    else:
        assert len(writer.calls) == 3
        assert result["cited_claim_ids"] == ["C1", "C2"]
        assert result["claims"][1]["span_ids"] == ["B:0:0-0"]
        final, first = result["report_html"].split('data-first-claims="C1"')
        assert "оптические фильтры" in final
        assert "оптические фильтры" not in first
        assert "до 13%" in first


@pytest.mark.parametrize(
    ("action", "heading"),
    [("clarify", "Уточнение"), ("insufficient", "Недостаточно данных")],
)
def test_web_quality_can_respond_without_search(
    offline: None, monkeypatch: pytest.MonkeyPatch, action: str, heading: str
) -> None:
    writer = ScriptedLLM(
        {
            "plan": [
                {
                    "action": action,
                    "reply": "Какая задача?",
                    "names": [],
                    "aspects": [],
                    "extra": "",
                }
            ]
        }
    )
    monkeypatch.setattr(backend, "_llm_client", lambda *_: writer)
    with TestClient(app.create_app()) as client:
        result = _run(client, 8)["result"]
    assert heading in result["report_html"]
    assert result["papers"] == []
    assert len(writer.calls) == 1


def test_local_balanced_uses_small_writer_and_separate_verifier(
    offline: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCISTORM_LLM_MODE", "local")
    writer = ScriptedLLM(
        {"plan": [{"names": [], "aspects": [], "extra": "", "clarify": "Which edition?"}]},
        model="qwen3:8b",
    )
    judge = ScriptedLLM({}, model="gpt-oss:20b")
    clients = {writer.model: writer, judge.model: judge}
    monkeypatch.setattr(backend, "_llm_client", lambda cfg, settings, *_: clients[settings.model])
    with TestClient(app.create_app()) as client:
        page = client.get("/").text
        assert '<option value="">Quality</option>' in page
        assert '<option value="qwen3:8b">Balanced' in page
        result = _run(client, 4, model="qwen3:8b")["result"]
    assert result["model"] == writer.model
    assert result["verifier_model"] == judge.model
    assert "Which edition?" in result["report_html"]
    assert len(writer.calls) == 1
    assert not judge.calls
