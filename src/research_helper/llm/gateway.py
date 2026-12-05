"""Local-first routing for a structured model call."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel

from research_helper.controller import LoopGuard
from research_helper.errors import LLMOutputError, SourceError
from research_helper.llm.client import ChatMessage, LLMClient, LLMResult
from research_helper.telemetry.tracing import observe


class FallbackLLM:
    """Use a configured backup only after the primary reports a model or transport failure."""

    def __init__(
        self, primary: LLMClient, backup: Callable[[], LLMClient | None], guard: LoopGuard
    ) -> None:
        self._primary = primary
        self._backup = backup
        self._guard = guard

    @property
    def model(self) -> str:
        return self._primary.model

    def complete_json[T: BaseModel](
        self,
        messages: Sequence[ChatMessage],
        schema: type[T],
        *,
        prompt: str,
        json_schema: Mapping[str, Any] | None = None,
    ) -> LLMResult[T]:
        """Preserve the original messages and schema when switching clients."""
        try:
            return self._primary.complete_json(
                messages, schema, prompt=prompt, json_schema=json_schema
            )
        except (SourceError, LLMOutputError) as local_error:
            backup = self._backup()
            if backup is None:
                raise
            self._guard.check_step(
                "llm_fallback", {"prompt": prompt, "messages": [m.model_dump() for m in messages]}
            )
            with observe(
                "phase",
                "Резервный API",
                attributes={
                    "gen_ai.request.model": backup.model,
                    "scistorm.prompt_version": prompt,
                    "scistorm.decision_reason": type(local_error).__name__,
                },
            ):
                return backup.complete_json(
                    messages, schema, prompt=prompt, json_schema=json_schema
                )
