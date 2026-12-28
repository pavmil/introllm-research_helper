"""Offline OpenRouter transport and Fast Quality integration."""

import json
from pathlib import Path
from time import monotonic
from typing import Any

import _openrouter
import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from research_helper.agents.fast.search import FocusedArxiv
from research_helper.errors import ConfigError
from research_helper.schemas.ledger import Paper
from research_helper.sources import FoundPaper, OpenAlexSource
from research_helper.telemetry.history import TraceHistory
from research_helper.web import app

URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = "qwen/qwen3.8-27b"
VERIFIER = "openai/gpt-oss-20b"
PROVIDERS = {"storm": 8701, "paperqa": 8702, "openscholar": 8703}


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SCISTORM_LLM_MODE", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")
    monkeypatch.setattr(app, "TraceHistory", lambda: TraceHistory(tmp_path / "traces.sqlite3"))
    for name, port in PROVIDERS.items():
        monkeypatch.setenv(f"SCISTORM_{name.upper()}_URL", f"http://local.test:{port}")


@respx.mock
def test_remote_chat_uses_service_key_and_openrouter_usage(remote: None) -> None:
    route = respx.post(URL).respond(
        json={
            "choices": [{"message": {"content": "Answer"}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "cost": 0.01},
        }
    )
    calls: list[dict[str, Any]] = []
    assert _openrouter.enabled(_openrouter.API_BASE)
    result = _openrouter.chat(MODEL, [{"role": "user", "content": "Q"}], 42, calls, timeout=1)
    assert result["message"]["content"] == "Answer"
    assert calls == [{"input_tokens": 2, "output_tokens": 3, "cost_usd": 0.01}]
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer synthetic-key"
    assert json.loads(request.content)["max_tokens"] == 42
    assert b"synthetic-key" not in request.content


def test_remote_mode_requires_opt_in_and_matching_endpoint(
    remote: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="same model mode"):
        _openrouter.enabled("http://localhost:11434")
    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(ConfigError, match="OPENROUTER_API_KEY"):
        app.create_app()
    monkeypatch.setenv("SCISTORM_LLM_MODE", "local")
    with pytest.raises(ValueError, match="same model mode"):
        _openrouter.enabled(_openrouter.API_BASE)
    assert not _openrouter.enabled("http://localhost:11434")


def _stream(value: dict[str, Any]) -> httpx.Response:
    frames = [
        {"choices": [{"delta": {"content": json.dumps(value)}}]},
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 4, "cost": 0.001}},
    ]
    text = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    return httpx.Response(200, text=text + "data: [DONE]\n\n")


def _search(source: OpenAlexSource | FocusedArxiv, query: str, limit: int) -> list[FoundPaper]:
    return [
        FoundPaper(
            paper=Paper(paper_id="P", title="Lumen"),
            abstract="Lumen uses filters.",
            source=source.name,
            queries=(query,),
        )
    ]


def _result(client: TestClient, inputs: dict[str, Any]) -> dict[str, Any]:
    run = client.post("/api/runs", json={"question": "How does Lumen work?", **inputs})
    assert run.status_code == 202
    end = monotonic() + 5
    while monotonic() < end:
        data: dict[str, Any] = client.get("/api/runs/" + run.json()["id"]).json()
        if data["state"] not in {"queued", "running"}:
            return data
    raise AssertionError("web run timed out")


@pytest.mark.parametrize("failure", [False, True])
@respx.mock
def test_web_remote_providers_use_fast_quality_and_limit_papers(
    remote: None, monkeypatch: pytest.MonkeyPatch, failure: bool
) -> None:
    monkeypatch.setattr(OpenAlexSource, "search", _search)
    monkeypatch.setattr(FocusedArxiv, "search", _search)
    answers: list[dict[str, Any]] = [
        {
            "action": "research",
            "names": ["Lumen"],
            "aspects": [{"heading": "Lumen", "query": "Lumen"}],
            "reply": "",
            "extra": "",
        },
        {
            "claims": [{"target": 1, "text": "Lumen uses optical filters.", "span_ids": ["S3"]}],
            "partial": [],
        },
        {"verdicts": [{"id": "C1", "label": "SUPPORTS", "confidence": "high", "reason": "yes"}]},
        {"audits": [{"id": "C1", "missing": ""}]},
    ]
    chat = respx.post(URL).mock(side_effect=[_stream(a) for a in answers])
    routes = {}
    for name, port in PROVIDERS.items():
        route = respx.post(f"http://local.test:{port}/run")
        routes[name] = route
        if failure and name == "openscholar":
            route.respond(503)
            continue
        route.respond(
            json={
                "provider": name,
                "answer": "Unverified native answer",
                "passages": [
                    {"paper_id": "P", "text": "Lumen uses optical filters."},
                    {"title": "Unselected paper", "text": "Unrelated finding."},
                ],
                "calls": [{"input_tokens": 3, "output_tokens": 1, "cost_usd": 0.02}],
            }
        )

    with TestClient(app.create_app()) as client:
        config = client.get("/api/config").json()
        page = client.get("/").text
        assert 'id="profile" disabled' in page
        assert "qwen3:8b" not in page
        for name in PROVIDERS:
            assert f'value="{name}" checked' in page
        assert config["model"] == MODEL
        assert config["verifier"] == VERIFIER
        data = _result(client, {"max_papers": 1})
        assert data["state"] == "complete"
        result = data["result"]
        assert result["settings"]["providers"] == list(PROVIDERS)
        assert len(result["papers"]) == 1
        assert result["cited_claim_ids"] == ["C1"]
        assert result["claims"][0]["span_ids"] == ["P:2:0-0"]
        assert "Unverified native answer" not in result["report_html"]
        assert "Unselected paper" not in result["report_html"]
        assert "synthetic-key" not in str(data)
        assert bool(result["warnings"]) == failure
        assert result["usage"]["llm_calls"] == (6 if failure else 7)
        assert result["usage"]["cost_usd"] == pytest.approx(0.044 if failure else 0.064)
        trace = client.get("/api/traces/" + data["trace"]["id"]).json()
        assert trace["usage"]["input_tokens"] == (46 if failure else 49)
        assert trace["usage"]["cost_usd"] == pytest.approx(result["usage"]["cost_usd"])
        assert [json.loads(c.request.content)["model"] for c in chat.calls] == [
            MODEL,
            MODEL,
            VERIFIER,
            VERIFIER,
        ]
        for route in routes.values():
            assert route.call_count == 1
            request = route.calls.last.request
            assert b"synthetic-key" not in request.content
            assert "authorization" not in request.headers
            llm = json.loads(request.content)["llm"]
            assert llm["model"] == MODEL
            assert llm["embedding_model"] == "google/gemini-embedding-2"
            assert llm["base_url"] == _openrouter.API_BASE


@pytest.mark.parametrize("selected", [[], ["storm", "openscholar"]])
@respx.mock
def test_web_respects_explicit_provider_selection(
    remote: None, monkeypatch: pytest.MonkeyPatch, selected: list[str]
) -> None:
    monkeypatch.setattr(OpenAlexSource, "search", _search)
    monkeypatch.setattr(FocusedArxiv, "search", _search)
    plan = {
        "action": "research",
        "names": ["Lumen"],
        "aspects": [{"heading": "Lumen", "query": "Lumen"}],
        "reply": "",
        "extra": "",
    }
    respx.post(URL).mock(side_effect=[_stream(plan), _stream({"claims": [], "partial": []})])
    routes = {
        name: respx.post(f"http://local.test:{port}/run").respond(json={"provider": name})
        for name, port in PROVIDERS.items()
    }
    with TestClient(app.create_app()) as client:
        data = _result(client, {"providers": selected})
    assert data["state"] == "complete"
    assert data["result"]["settings"]["providers"] == selected
    assert [name for name, route in routes.items() if route.called] == selected
    assert any(s["name"] == "invoke_agent fast_extract" for s in data["trace"]["spans"])


@respx.mock
def test_external_cost_stops_run_before_next_provider(
    remote: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(OpenAlexSource, "search", _search)
    monkeypatch.setattr(FocusedArxiv, "search", _search)
    chat = respx.post(URL).mock(
        return_value=_stream(
            {
                "action": "research",
                "names": ["Lumen"],
                "aspects": [{"heading": "Lumen", "query": "Lumen"}],
                "reply": "",
                "extra": "",
            }
        )
    )
    respx.post("http://local.test:8701/run").respond(
        json={"provider": "storm", "calls": [{"input_tokens": 1, "cost_usd": 1.01}]}
    )
    with TestClient(app.create_app()) as client:
        data = _result(client, {})
    assert data["state"] == "partial"
    assert data["result"]["halted"] == "BudgetExceededError"
    assert data["result"]["usage"]["cost_usd"] == pytest.approx(1.011)
    assert chat.call_count == 1


@respx.mock
def test_local_web_can_request_provider_without_openrouter(
    remote: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCISTORM_LLM_MODE", "local")
    monkeypatch.delenv("OPENROUTER_API_KEY")
    monkeypatch.setenv("SCISTORM_OLLAMA_URL", "http://local.test:11434")
    monkeypatch.setattr(OpenAlexSource, "search", _search)
    monkeypatch.setattr(FocusedArxiv, "search", _search)
    plan = {
        "action": "research",
        "names": ["Lumen"],
        "aspects": [{"heading": "Lumen", "query": "Lumen"}],
        "reply": "",
        "extra": "",
    }
    chat = respx.post("http://local.test:11434/api/chat").mock(
        side_effect=[
            httpx.Response(200, json={"message": {"content": json.dumps(value)}, "done": True})
            for value in [plan, {"claims": [], "partial": []}]
        ]
    )
    paperqa = respx.post("http://local.test:8702/run").respond(
        json={"provider": "paperqa", "passages": [{"paper_id": "P", "text": "Source passage."}]}
    )
    with TestClient(app.create_app()) as client:
        data = _result(client, {"providers": ["paperqa"], "max_papers": 1})
    assert data["state"] == "complete"
    assert chat.call_count == 2
    assert data["result"]["model"] == "qwen3.8:27b-q4_K_M"
    assert data["result"]["evidence"][-1]["provider"] == "paperqa"
    llm = json.loads(paperqa.calls.last.request.content)["llm"]
    assert llm["embedding_model"] == "nomic-embed-text"
    assert llm["base_url"] == "http://local.test:11434"
