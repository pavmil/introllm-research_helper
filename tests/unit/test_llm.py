from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import BaseModel

from research_helper.agents.schemas import ExpertAnswer, ResearchPlan, expert_schema
from research_helper.config import OllamaSettings
from research_helper.errors import ConfigError, LLMOutputError, SourceError
from research_helper.llm import ChatMessage, OllamaClient, load_prompt
from research_helper.llm.client import OllamaClient as _Client
from research_helper.llm.fake import ScriptedLLM
from research_helper.llm.schema import wire_schema

BASE = "http://ollama.test"


class Answer(BaseModel):
    answer: int


class WithTitleField(BaseModel):
    title: str
    nested: Answer


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_Client._post_chat.retry, "sleep", lambda _s: None)


def _client() -> OllamaClient:
    return OllamaClient(OllamaSettings(base_url=BASE, model="qwen3:8b"))


def _reply(content: str, prompt_tokens: int = 10, eval_tokens: int = 5) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "message": {"role": "assistant", "content": content},
            "prompt_eval_count": prompt_tokens,
            "eval_count": eval_tokens,
        },
    )


MESSAGES = [ChatMessage(role="user", content="2+2?")]


@respx.mock
def test_complete_json_sends_schema_without_thinking_and_counts_tokens() -> None:
    route = respx.post(f"{BASE}/api/chat").mock(return_value=_reply('{"answer": 4}'))

    result = _client().complete_json(MESSAGES, Answer, prompt="test.v1")

    assert result.value.answer == 4
    assert result.tokens == 15
    assert not result.repaired
    body = json.loads(route.calls.last.request.content)
    assert body["think"] is False
    assert body["stream"] is False
    assert body["format"]["properties"]["answer"]["type"] == "integer"
    assert body["options"]["num_ctx"] == OllamaSettings().num_ctx


@respx.mock
def test_complete_json_repairs_once() -> None:
    route = respx.post(f"{BASE}/api/chat").mock(
        side_effect=[_reply("not json"), _reply('{"answer": 4}')]
    )
    result = _client().complete_json(MESSAGES, Answer, prompt="test.v1")
    assert result.repaired
    assert result.tokens == 30
    second = json.loads(route.calls.last.request.content)
    assert "did not match the JSON schema" in second["messages"][-1]["content"]


@respx.mock
def test_complete_json_uses_gpt_oss_effort_and_final_content() -> None:
    route = respx.post(f"{BASE}/api/chat").respond(
        json={"message": {"thinking": "2 + 2", "content": '{"answer": 4}'}}
    )
    client = OllamaClient(OllamaSettings(base_url=BASE, model="gpt-oss:20b", think="low"))

    result = client.complete_json(MESSAGES, Answer, prompt="test.v1")

    assert json.loads(route.calls.last.request.content)["think"] == "low"
    assert result.value.answer == 4
    assert result.model == "gpt-oss:20b"


@respx.mock
def test_complete_json_raises_after_failed_repair() -> None:
    respx.post(f"{BASE}/api/chat").mock(return_value=_reply('{"answer": "four"}'))
    with pytest.raises(LLMOutputError, match="invalid after repair"):
        _client().complete_json(MESSAGES, Answer, prompt="test.v1")


@respx.mock
def test_unreachable_ollama_raises_source_error_with_hint() -> None:
    respx.post(f"{BASE}/api/chat").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(SourceError, match="ollama pull qwen3:8b"):
        _client().complete_json(MESSAGES, Answer, prompt="test.v1")


@respx.mock
def test_list_models_returns_names_or_empty_when_down() -> None:
    respx.get(f"{BASE}/api/tags").mock(
        side_effect=[
            httpx.Response(200, json={"models": [{"name": "qwen3:8b"}, {"name": "a:1"}]}),
            httpx.ConnectError("down"),
        ]
    )
    client = _client()
    assert client.list_models() == ["a:1", "qwen3:8b"]
    assert client.list_models() == []


def test_wire_schema_inlines_refs_and_keeps_field_named_title() -> None:
    schema = wire_schema(WithTitleField)
    assert "$defs" not in schema
    assert "title" in schema["properties"]
    assert "title" not in schema
    assert schema["properties"]["nested"]["properties"]["answer"]["type"] == "integer"


def test_expert_schema_restricts_span_ids_to_enum() -> None:
    schema = expert_schema(["W1:0:0-0", "W1:0:1-1"])
    items = schema["properties"]["claims"]["items"]["properties"]["span_ids"]["items"]
    assert items == {"type": "string", "enum": ["W1:0:0-0", "W1:0:1-1"]}


def test_repo_prompts_load_and_render(repo_root: Path) -> None:
    prompts = repo_root / "prompts"
    planner = load_prompt("mvp/planner.v1", prompts)
    messages = planner.render(question="Q?", perspectives="2", questions="3")
    assert planner.name == "mvp/planner.v1"
    assert [m.role for m in messages] == ["system", "user"]
    assert "Exactly 2 perspectives, each with 3 questions" in messages[0].content
    expert = load_prompt("mvp/expert.v1", prompts)
    rendered = expert.render(
        evidence="[W1:0:0-0] text with {braces}",
        question="Q",
        perspective="P",
        sub_question="S",
        max_claims="4",
    )
    assert "{braces}" in rendered[0].content


def test_load_prompt_errors(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_prompt("missing.v1", tmp_path)
    (tmp_path / "bad.v1.md").write_text("no cut line", encoding="utf-8")
    with pytest.raises(ConfigError, match="no '---8<---'"):
        load_prompt("bad.v1", tmp_path)
    (tmp_path / "half.v1.md").write_text("h\n---8<---\n## system\nx\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="needs"):
        load_prompt("half.v1", tmp_path)


def test_scripted_llm_cycles_replies_and_validates() -> None:
    llm = ScriptedLLM(
        {
            "planner": [
                {"perspectives": [{"name": "A", "questions": ["q"]}], "search_queries": ["s"]}
            ],
            "expert": [{"claims": "not a list"}],
        }
    )
    first = llm.complete_json(MESSAGES, ResearchPlan, prompt="mvp/planner.v1")
    again = llm.complete_json(MESSAGES, ResearchPlan, prompt="mvp/planner.v1")
    assert first.value == again.value
    with pytest.raises(LLMOutputError):
        llm.complete_json(MESSAGES, ExpertAnswer, prompt="mvp/expert.v1")
    with pytest.raises(LLMOutputError, match="no scripted reply"):
        llm.complete_json(MESSAGES, ExpertAnswer, prompt="mvp/writer.v1")
