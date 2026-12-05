from __future__ import annotations

import json
from pathlib import Path
from typing import Self

import httpx
import pytest
from pydantic import BaseModel

from research_helper.config import OllamaSettings
from research_helper.llm.client import ChatMessage, OllamaClient
from research_helper.telemetry.history import PAGE_SIZE, TraceHistory, distribution, summarize
from research_helper.telemetry.tracing import TraceCapture, TraceRecord, observe
from research_helper.ui.trace_view import history_metrics, timeline


def test_trace_preserves_hierarchy_error_and_history(tmp_path: Path) -> None:
    records: list[TraceRecord] = []
    with TraceCapture("conversation", records.append).turn("generator") as root:
        root.set_attribute("scistorm.steps", 2)
        with (
            observe("phase", "Поиск статей"),
            pytest.raises(RuntimeError, match="private exception text"),
            observe("execute_tool", "search.arxiv"),
        ):
            raise RuntimeError("private exception text")
        with observe("phase", "Остановка LoopGuard") as halt:
            halt.set_attribute("scistorm.halt_type", "LoopDetectedError")
    trace = records[-1]
    assert len({record.id for record in records}) == 1
    assert records[0].root.status == "running"
    assert trace.root.name == "invoke_agent SciStorm"
    assert trace.root.status == "complete"
    tool = trace.spans[2]
    assert tool.parent_id == trace.spans[1].id
    assert tool.status == "error"
    assert tool.attributes["error.type"] == "RuntimeError"
    assert "private exception text" not in trace.model_dump_json()
    assert tool.attributes["gen_ai.conversation.id"] == "conversation"

    path = tmp_path / "traces.sqlite3"
    TraceHistory(path).save("owner", trace)
    reopened = TraceHistory(path)
    reopened.save("owner", trace)
    assert reopened.recent("owner") == [trace]
    assert reopened.get("owner", trace.id) == trace
    assert reopened.get("other", trace.id) is None
    assert reopened.recent("other") == []

    metrics = summarize([trace])
    assert metrics.latency.count == 1
    assert metrics.steps.p95 == 2
    assert metrics.tool_errors == metrics.tools == metrics.step_errors == 1
    assert metrics.loop_stops == 1
    assert metrics.known_cost_per_request.p50 is None
    assert metrics.ttft.count == 0
    assert metrics.paths == {("execute_tool search.arxiv",): 1}
    assert 'aria-label="Дерево спанов"' in timeline(trace, session=[trace])
    assert "Ошибка" in timeline(trace)
    assert "этого браузера" in history_metrics([trace], authenticated=False)


def test_continuous_percentile_inputs_use_observed_nearest_ranks() -> None:
    assert distribution([]).p50 is None
    assert distribution([20, 1, 2, 4]).p50 == 2
    assert distribution([20, 1, 2, 4]).p95 == 20


def test_saved_traces_can_be_paged_and_session_reads_stay_scoped(tmp_path: Path) -> None:
    history = TraceHistory(tmp_path / "traces.sqlite3")
    records: list[TraceRecord] = []
    for _ in range(PAGE_SIZE + 1):
        with TraceCapture("conversation", records.append).turn("generator"):
            pass
        history.save("owner", records[-1])
    history.save("other-owner", records[1].model_copy(update={"id": "other"}))

    latest, first_page, page_count = history.page("owner", 1)
    earliest, last_page, _ = history.page("owner", 5)
    assert first_page == 1
    assert page_count == last_page == 2
    assert len(latest) == PAGE_SIZE
    assert earliest == [records[1]]
    assert history.session("owner", "conversation") == records[1::2]


class Answer(BaseModel):
    text: str


class _Stream(httpx.SyncByteStream):
    def __init__(self) -> None:
        self.clock = 0.0

    def __iter__(self) -> Self:
        self._chunks = iter(
            [
                (0.1, {"message": {"thinking": "thinking"}}),
                (0.3, {"message": {"content": '{"text":'}}),
                (0.4, {"message": {"content": '"done"}'}}),
                (0.5, {"done": True, "model": "model", "prompt_eval_count": 11, "eval_count": 5}),
            ]
        )
        return self

    def __next__(self) -> bytes:
        self.clock, data = next(self._chunks)
        return (json.dumps(data) + "\n").encode()


def test_ollama_stream_records_first_text_chunk_and_token_usage_once() -> None:
    stream = _Stream()

    def transport(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, stream=stream)

    records: list[TraceRecord] = []
    with httpx.Client(
        base_url="http://localhost:11434", transport=httpx.MockTransport(transport)
    ) as http:
        client = OllamaClient(OllamaSettings(model="model"), http=http, clock=lambda: stream.clock)
        with (
            TraceCapture("session", records.append).turn("model"),
            observe("invoke_agent", "plan") as agent,
        ):
            result = client.complete_json(
                [ChatMessage(role="user", content="private prompt")],
                Answer,
                prompt="mvp/planner.v1",
            )
            agent.set_attribute("gen_ai.usage.input_tokens", result.prompt_tokens)
    assert result.value.text == "done"
    trace = records[-1]
    assert "private prompt" not in trace.model_dump_json()
    chat = trace.spans[-1]
    assert chat.name == "chat model"
    assert chat.attributes["gen_ai.response.time_to_first_chunk"] == 0.1
    assert chat.attributes["scistorm.ttft_seconds"] == 0.3
    assert chat.attributes["gen_ai.usage.input_tokens"] == 11
    metrics = summarize([trace])
    assert metrics.usage.input_tokens == 11
    assert metrics.usage.output_tokens == 5
    assert metrics.ttft.p50 == 0.3
    assert metrics.known_cost_per_request.p50 == 0
