"""LLM gateway: typed JSON completions with one repair attempt (CONTRIBUTING §4.4, ADR-0006).

Agents talk to ``LLMClient`` only. ``OllamaClient`` is the first backend: it asks ollama for
output constrained by the JSON schema of a Pydantic model and turns off "thinking", so that a
small local model reliably returns parseable records.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_random_exponential

from research_helper.config import OllamaSettings
from research_helper.errors import LLMOutputError, SourceError

logger = logging.getLogger(__name__)

Role = Literal["system", "user", "assistant"]


class ChatMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Role
    content: str


@dataclass(frozen=True)
class LLMResult[T: BaseModel]:
    """A validated response plus what it cost."""

    value: T
    model: str
    prompt: str
    prompt_tokens: int
    completion_tokens: int
    seconds: float
    repaired: bool = False

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class LLMClient(Protocol):
    """What agents need from a model: one JSON record of a given schema per call."""

    @property
    def model(self) -> str: ...

    def complete_json[T: BaseModel](
        self,
        messages: Sequence[ChatMessage],
        schema: type[T],
        *,
        prompt: str,
        json_schema: Mapping[str, Any] | None = None,
    ) -> LLMResult[T]:
        """Return ``schema`` parsed from the model output.

        ``prompt`` names the prompt file and version for traces. ``json_schema`` overrides the
        schema sent to the model (e.g. to restrict IDs to an enum); the output is still
        validated against ``schema``. Raises ``LLMOutputError`` if the output stays invalid
        after one repair attempt.
        """
        ...


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, httpx.HTTPStatusError) and (
        exc.response.status_code == 429 or exc.response.status_code >= 500
    )


@dataclass(frozen=True)
class _RawReply:
    content: str
    prompt_tokens: int
    completion_tokens: int


class OllamaClient:
    """``LLMClient`` over the native ollama chat API."""

    def __init__(
        self,
        settings: OllamaSettings,
        *,
        http: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self._http = http or httpx.Client(base_url=settings.base_url)
        self._clock = clock

    @property
    def model(self) -> str:
        return self.settings.model

    def list_models(self) -> list[str]:
        """Names of the models pulled into the local ollama; empty if ollama is not running."""
        try:
            response = self._http.get("/api/tags", timeout=5.0)
            response.raise_for_status()
            models = response.json().get("models", [])
        except (httpx.HTTPError, ValueError):
            return []
        return sorted(str(m["name"]) for m in models if isinstance(m, dict) and "name" in m)

    def complete_json[T: BaseModel](
        self,
        messages: Sequence[ChatMessage],
        schema: type[T],
        *,
        prompt: str,
        json_schema: Mapping[str, Any] | None = None,
    ) -> LLMResult[T]:
        started = self._clock()
        wire_schema = dict(json_schema) if json_schema is not None else schema.model_json_schema()
        history = list(messages)
        reply = self._chat(history, wire_schema)
        prompt_tokens, completion_tokens = reply.prompt_tokens, reply.completion_tokens
        try:
            value = _parse(reply.content, schema)
            repaired = False
        except LLMOutputError as first_error:
            logger.info("repairing %s output: %s", prompt, first_error)
            history += [
                ChatMessage(role="assistant", content=reply.content),
                ChatMessage(
                    role="user",
                    content=(
                        f"Your answer did not match the JSON schema: {first_error}. "
                        "Return only JSON that matches the schema."
                    ),
                ),
            ]
            reply = self._chat(history, wire_schema)
            prompt_tokens += reply.prompt_tokens
            completion_tokens += reply.completion_tokens
            try:
                value = _parse(reply.content, schema)
            except LLMOutputError as exc:
                raise LLMOutputError(f"{prompt}: output invalid after repair: {exc}") from exc
            repaired = True
        return LLMResult(
            value=value,
            model=self.model,
            prompt=prompt,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            seconds=self._clock() - started,
            repaired=repaired,
        )

    def _chat(self, messages: Sequence[ChatMessage], schema: Mapping[str, Any]) -> _RawReply:
        body = {
            "model": self.settings.model,
            "messages": [m.model_dump() for m in messages],
            "stream": False,
            "format": dict(schema),
            "think": False,
            "keep_alive": "30m",
            "options": {
                "num_ctx": self.settings.num_ctx,
                "temperature": self.settings.temperature,
                "seed": self.settings.seed,
            },
        }
        try:
            data = self._post_chat(body)
        except httpx.HTTPError as exc:
            raise SourceError(
                f"ollama chat failed (model={self.settings.model!r}, "
                f"url={self.settings.base_url}): {exc}. Is `ollama serve` running and the "
                f"model pulled (`ollama pull {self.settings.model}`)?"
            ) from exc
        message = data.get("message") or {}
        return _RawReply(
            content=str(message.get("content", "")),
            prompt_tokens=int(data.get("prompt_eval_count") or 0),
            completion_tokens=int(data.get("eval_count") or 0),
        )

    @retry(
        retry=retry_if_exception(_is_transient),
        stop=stop_after_attempt(3),
        wait=wait_random_exponential(multiplier=1, max=20),
        reraise=True,
    )
    def _post_chat(self, body: Mapping[str, Any]) -> dict[str, Any]:
        response = self._http.post("/api/chat", json=body, timeout=self.settings.timeout_seconds)
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        return data


def _parse[T: BaseModel](content: str, schema: type[T]) -> T:
    try:
        return schema.model_validate(json.loads(content))
    except json.JSONDecodeError as exc:
        raise LLMOutputError(f"not JSON ({exc.msg} at char {exc.pos})") from exc
    except ValidationError as exc:
        raise LLMOutputError(_short_errors(exc)) from exc


def _short_errors(exc: ValidationError) -> str:
    parts = [f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()]
    return "; ".join(parts[:5])
