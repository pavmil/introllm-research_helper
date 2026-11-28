"""Scripted ``LLMClient`` for tests and offline runs: no model, deterministic answers."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ValidationError

from research_helper.errors import LLMOutputError
from research_helper.llm.client import ChatMessage, LLMResult

Responder = Callable[[Sequence[ChatMessage]], Mapping[str, Any]]


class ScriptedLLM:
    """Answers by prompt name (``mvp/expert.v1`` matches key ``expert``).

    A value is a list of replies used in order (the last one repeats) or a function of the
    messages. A reply that fails the schema raises ``LLMOutputError``, like a real model would
    after its repair attempt.
    """

    def __init__(
        self,
        script: Mapping[str, Sequence[Mapping[str, Any]] | Responder],
        *,
        model: str = "scripted",
        tokens_per_call: int = 100,
    ) -> None:
        self._script = dict(script)
        self._model = model
        self._tokens = tokens_per_call
        self._calls: defaultdict[str, int] = defaultdict(int)
        self.calls: list[tuple[str, list[ChatMessage]]] = []

    @property
    def model(self) -> str:
        return self._model

    def complete_json[T: BaseModel](
        self,
        messages: Sequence[ChatMessage],
        schema: type[T],
        *,
        prompt: str,
        json_schema: Mapping[str, Any] | None = None,
    ) -> LLMResult[T]:
        key = prompt.rsplit("/", 1)[-1].split(".", 1)[0]
        if key not in self._script:
            raise LLMOutputError(f"no scripted reply for prompt {prompt!r}")
        self.calls.append((prompt, list(messages)))
        entry = self._script[key]
        if callable(entry):
            raw = entry(messages)
        else:
            index = min(self._calls[key], len(entry) - 1)
            raw = entry[index]
        self._calls[key] += 1
        try:
            value = schema.model_validate(dict(raw))
        except ValidationError as exc:
            raise LLMOutputError(f"{prompt}: scripted reply does not match schema") from exc
        return LLMResult(
            value=value,
            model=self._model,
            prompt=prompt,
            prompt_tokens=self._tokens,
            completion_tokens=0,
            seconds=0.0,
        )
