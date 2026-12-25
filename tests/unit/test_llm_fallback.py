from __future__ import annotations

import json
from collections.abc import Iterator

import httpx
import pytest
import respx
from pydantic import BaseModel

from research_helper.config import ModelsConfig, OllamaSettings
from research_helper.controller import Budget, LoopGuard
from research_helper.errors import BudgetExceededError, LLMOutputError, SourceError
from research_helper.llm.client import ChatMessage, OllamaClient
from research_helper.telemetry.history import totals
from research_helper.telemetry.tracing import TraceCapture, TraceRecord
from research_helper.ui.backend import _llm_client

_LOCAL = "http://local.test/api/chat"
_REMOTE = "https://openrouter.ai/api/v1/chat/completions"
_MESSAGES = [ChatMessage(role="user", content="question")]
_SETTINGS = OllamaSettings(base_url="http://local.test", model="qwen3.8:27b-q4_K_M")
_CONFIG = ModelsConfig(
    openrouter_models={
        _SETTINGS.model: "qwen/qwen3.8-27b",
        "gpt-oss:20b": "openai/gpt-oss-20b",
    }
)


class Answer(BaseModel):
    answer: int


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(OllamaClient._post_chat.retry, "sleep", lambda _delay: None)


@pytest.fixture
def http() -> Iterator[httpx.Client]:
    with httpx.Client() as client:
        yield client


def _stream(text: str = '{"answer":4}', *, cost: float | None = 0.02) -> httpx.Response:
    frames = [
        {"model": "model-on-provider", "choices": [{"delta": {"content": text}}]},
        {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 3, "cost": cost}},
    ]
    body = ": keepalive\n\n" + "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    return httpx.Response(200, text=body + "data: [DONE]\n\n")


@respx.mock
def test_local_success_does_not_read_key_or_send_remote(
    http: httpx.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_env(key: str, default: str) -> str:
        pytest.fail(f"unexpected lookup of {key}")

    monkeypatch.setattr("research_helper.ui.backend.getenv", unexpected_env)
    local = respx.post(_LOCAL).respond(json={"message": {"content": '{"answer":4}'}})
    remote = respx.post(_REMOTE).mock(return_value=_stream())
    client = _llm_client(_CONFIG, _SETTINGS, LoopGuard(Budget()), http)
    result = client.complete_json(_MESSAGES, Answer, prompt="test.v1")
    assert result.value.answer == 4
    assert local.call_count == 1
    assert not remote.called
    assert "Authorization" not in local.calls.last.request.headers


@pytest.mark.parametrize(
    ("settings", "model"),
    [
        (_SETTINGS, "qwen/qwen3.8-27b"),
        (
            _SETTINGS.model_copy(update={"model": "gpt-oss:20b", "think": "low"}),
            "openai/gpt-oss-20b",
        ),
    ],
)
@respx.mock
def test_fallback_preserves_schema_and_records_provider_usage(
    http: httpx.Client, settings: OllamaSettings, model: str
) -> None:
    local = respx.post(_LOCAL).respond(404)
    remote = respx.post(_REMOTE).mock(return_value=_stream())
    guard = LoopGuard(Budget())
    traces: list[TraceRecord] = []
    schema = {"type": "object", "properties": {"answer": {"enum": [4]}}}
    with TraceCapture("session", traces.append).turn(settings.model):
        client = _llm_client(_CONFIG, settings, guard, http)
        result = client.complete_json(_MESSAGES, Answer, prompt="test.v1", json_schema=schema)
    assert result.value.answer == 4
    assert result.model == model
    assert result.usage_recorded
    assert local.call_count == remote.call_count == 1
    assert "Authorization" not in local.calls.last.request.headers
    assert remote.calls.last.request.headers["Authorization"] == "Bearer test-key"
    body = json.loads(remote.calls.last.request.content)
    assert body["model"] == model
    assert body["messages"] == [m.model_dump() for m in _MESSAGES]
    assert body["response_format"]["json_schema"]["schema"] == schema
    assert body["provider"]["require_parameters"] is True
    assert guard.usage().tokens == 12
    assert guard.usage().cost_usd == pytest.approx(0.02)
    assert totals([traces[-1]]).cost_usd == pytest.approx(0.02)
    assert any(s.attributes.get("scistorm.ttft_seconds") is not None for s in traces[-1].spans)
    assert "test-key" not in traces[-1].model_dump_json()


@pytest.mark.parametrize("has_key", [False, True])
@respx.mock
def test_missing_key_or_unmapped_user_model_keeps_local_error(
    http: httpx.Client, monkeypatch: pytest.MonkeyPatch, has_key: bool
) -> None:
    settings = _SETTINGS.model_copy(update={"model": "unmapped"}) if has_key else _SETTINGS
    if not has_key:
        monkeypatch.delenv("OPENROUTER_API_KEY")
    respx.post(_LOCAL).respond(404)
    remote = respx.post(_REMOTE).mock(return_value=_stream())
    client = _llm_client(_CONFIG, settings, LoopGuard(Budget()), http)
    with pytest.raises(SourceError, match="ollama chat failed"):
        client.complete_json(_MESSAGES, Answer, prompt="test.v1")
    assert not remote.called


@respx.mock
def test_two_failures_stop_without_leaking_remote_body(http: httpx.Client) -> None:
    respx.post(_LOCAL).respond(404)
    remote = respx.post(_REMOTE).respond(401, text="test-key")
    client = _llm_client(_CONFIG, _SETTINGS, LoopGuard(Budget()), http)
    with pytest.raises(SourceError, match=r"^OpenRouter returned HTTP 401$"):
        client.complete_json(_MESSAGES, Answer, prompt="test.v1")
    assert remote.call_count == 1


@respx.mock
@pytest.mark.parametrize(
    ("body", "hint"),
    [
        ({"message": "Unsupported response_format test-key"}, " (check response schema)"),
        ({"metadata": {"raw": "Invalid thinking budget test-key"}}, " (check reasoning settings)"),
        ({"message": "Unsupported location test-key"}, " (check provider region)"),
        ({"message": "test-key"}, ""),
        (None, ""),
    ],
)
def test_bad_request_only_exposes_safe_hints(
    http: httpx.Client, body: dict[str, object] | None, hint: str
) -> None:
    respx.post(_LOCAL).respond(404)
    remote = respx.post(_REMOTE).respond(400, json={"error": body})
    client = _llm_client(_CONFIG, _SETTINGS, LoopGuard(Budget()), http)
    with pytest.raises(SourceError) as error:
        client.complete_json(_MESSAGES, Answer, prompt="test.v1")
    assert str(error.value) == f"OpenRouter returned HTTP 400{hint}"
    assert remote.call_count == 1


@respx.mock
def test_ollama_connection_failure_retries_then_switches_once(http: httpx.Client) -> None:
    local = respx.post(_LOCAL).mock(side_effect=httpx.ConnectError("connection refused"))
    remote = respx.post(_REMOTE).mock(return_value=_stream())
    client = _llm_client(_CONFIG, _SETTINGS, LoopGuard(Budget()), http)
    assert client.complete_json(_MESSAGES, Answer, prompt="test.v1").value.answer == 4
    assert local.call_count == 3
    assert remote.call_count == 1


@respx.mock
def test_invalid_local_result_is_repaired_locally_then_falls_back(http: httpx.Client) -> None:
    local = respx.post(_LOCAL).respond(json={"message": {"content": "not JSON"}})
    remote = respx.post(_REMOTE).mock(side_effect=[_stream("bad JSON"), _stream()])
    guard = LoopGuard(Budget())
    client = _llm_client(_CONFIG, _SETTINGS, guard, http)
    result = client.complete_json(_MESSAGES, Answer, prompt="test.v1")
    assert result.repaired
    assert local.call_count == remote.call_count == 2
    assert json.loads(remote.calls[0].request.content)["messages"] == [
        message.model_dump() for message in _MESSAGES
    ]
    assert guard.usage().llm_calls == 2
    assert guard.usage().cost_usd == pytest.approx(0.04)


@respx.mock
def test_failed_remote_validation_still_counts_cost_and_halts_on_budget(http: httpx.Client) -> None:
    respx.post(_LOCAL).respond(404)
    remote = respx.post(_REMOTE).mock(return_value=_stream("invalid JSON"))
    guard = LoopGuard(Budget(max_cost_usd=0.01))
    client = _llm_client(_CONFIG, _SETTINGS, guard, http)
    with pytest.raises(BudgetExceededError, match="cost_usd"):
        client.complete_json(_MESSAGES, Answer, prompt="test.v1")
    assert remote.call_count == 1


@respx.mock
def test_invalid_remote_schema_response_stops_after_one_repair(http: httpx.Client) -> None:
    respx.post(_LOCAL).respond(404)
    remote = respx.post(_REMOTE).mock(return_value=_stream("invalid JSON", cost=None))
    guard = LoopGuard(Budget())
    client = _llm_client(_CONFIG, _SETTINGS, guard, http)
    with pytest.raises(LLMOutputError, match="invalid after repair"):
        client.complete_json(_MESSAGES, Answer, prompt="test.v1")
    assert remote.call_count == 2
    assert guard.usage().llm_calls == 2
