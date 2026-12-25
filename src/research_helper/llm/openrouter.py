"""OpenRouter structured chat transport for the explicitly configured fallback models."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from math import isfinite
from time import monotonic
from typing import Any

import httpx
from opentelemetry.trace import Span

from research_helper.config import OllamaSettings
from research_helper.controller import LoopGuard
from research_helper.errors import SourceError
from research_helper.llm.client import ChatMessage, StructuredLLM, _RawReply
from research_helper.telemetry.tracing import observe

_API_URL = "https://openrouter.ai/api/v1/chat/completions"


class OpenRouterClient(StructuredLLM):
    """Send the same schema using authenticated OpenRouter Chat Completions."""

    _records_usage = True

    def __init__(
        self,
        model: str,
        settings: OllamaSettings,
        api_key: str,
        guard: LoopGuard,
        *,
        http: httpx.Client,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        super().__init__(clock)
        self._model = model
        self._settings = settings
        self._authorization = f"Bearer {api_key}"
        self._guard = guard
        self._http = http

    @property
    def model(self) -> str:
        return self._model

    def _chat(
        self,
        messages: Sequence[ChatMessage],
        schema: Mapping[str, Any],
        prompt: str,
        *,
        repair: bool = False,
    ) -> _RawReply:
        serialized = [message.model_dump() for message in messages]
        if repair:
            self._guard.check_step(
                "llm_fallback_repair", {"prompt": prompt, "messages": serialized}
            )
        body = {
            "model": self.model,
            "messages": serialized,
            "stream": True,
            "temperature": self._settings.temperature,
            "response_format": {
                "type": "json_schema",
                # Preserve Pydantic's optional properties and validate locally as well.
                "json_schema": {"name": "scistorm_response", "strict": False, "schema": schema},
            },
            "provider": {"require_parameters": True},
            "reasoning": {"effort": self._settings.think}
            if isinstance(self._settings.think, str)
            else {"enabled": self._settings.think},
        }
        with observe(
            "chat",
            self.model,
            attributes={
                "gen_ai.provider.name": "openrouter",
                "gen_ai.request.model": self.model,
                "gen_ai.prompt.name": prompt,
                "scistorm.prompt_version": prompt,
                "scistorm.repair": repair,
            },
        ) as span:
            try:
                started = self._clock()
                with self._http.stream(
                    "POST",
                    _API_URL,
                    json=body,
                    headers={"Authorization": self._authorization},
                    timeout=httpx.Timeout(self._settings.timeout_seconds, connect=5),
                    follow_redirects=False,
                ) as response:
                    span.set_attribute("http.response.status_code", response.status_code)
                    if response.status_code == 400:
                        raise SourceError(
                            f"OpenRouter returned HTTP 400{_bad_request_hint(response)}"
                        )
                    response.raise_for_status()
                    return self._read_stream(response, span, started)
            except httpx.HTTPStatusError as exc:
                raise SourceError(f"OpenRouter returned HTTP {exc.response.status_code}") from exc
            except (httpx.HTTPError, ValueError, TypeError, AttributeError, IndexError) as exc:
                raise SourceError("OpenRouter request or response stream failed") from exc

    def _read_stream(self, response: httpx.Response, span: Span, started: float) -> _RawReply:
        pieces: list[str] = []
        usage: dict[str, Any] = {}
        first_chunk = True
        try:
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line.removeprefix("data:").strip()
                if data == "[DONE]":
                    return _RawReply(
                        "".join(pieces),
                        _tokens(usage, "prompt_tokens"),
                        _tokens(usage, "completion_tokens"),
                    )
                chunk: dict[str, Any] = json.loads(data)
                elapsed = self._clock() - started
                if first_chunk:
                    span.set_attribute("gen_ai.response.time_to_first_chunk", elapsed)
                    first_chunk = False
                if isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                if chunk.get("error"):
                    raise SourceError("OpenRouter reported an error during generation")
                if isinstance(chunk.get("model"), str):
                    span.set_attribute("gen_ai.response.model", chunk["model"])
                choices = chunk.get("choices") or []
                if choices:
                    choice = choices[0]
                    if choice.get("finish_reason") == "error":
                        raise SourceError("OpenRouter reported an error during generation")
                    text = (choice.get("delta") or {}).get("content")
                    if isinstance(text, str) and text:
                        if not pieces:
                            span.set_attribute("scistorm.ttft_seconds", elapsed)
                        pieces.append(text)
            raise SourceError("OpenRouter stream ended before completion")
        finally:
            self._record_usage(span, usage)

    def _record_usage(self, span: Span, usage: Mapping[str, Any]) -> None:
        for field, attr in (
            ("prompt_tokens", "input_tokens"),
            ("completion_tokens", "output_tokens"),
        ):
            if field in usage:
                span.set_attribute(f"gen_ai.usage.{attr}", _tokens(usage, field))
        raw_cost = usage.get("cost")
        cost = (
            float(raw_cost)
            if isinstance(raw_cost, (float, int)) and not isinstance(raw_cost, bool)
            else None
        )
        if cost is not None and isfinite(cost) and cost >= 0:
            span.set_attribute("scistorm.cost_usd", cost)
        else:
            cost = None
        self._guard.record_llm_call(
            tokens=_tokens(usage, "prompt_tokens") + _tokens(usage, "completion_tokens"),
            cost_usd=cost or 0.0,
        )


def _bad_request_hint(response: httpx.Response) -> str:
    """Only return fixed hints. Provider errors can echo the request or credentials."""
    try:
        response.read()
        error = response.json()["error"]
        details = f"{error.get('message', '')} {error.get('metadata', {}).get('raw', '')}"
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        return ""
    details = details.casefold()
    if any(key in details for key in ("schema", "response_format", "minlength")):
        return " (check response schema)"
    if any(key in details for key in ("thinking", "reasoning")):
        return " (check reasoning settings)"
    if "region" in details or "location" in details:
        return " (check provider region)"
    return ""


def _tokens(usage: Mapping[str, Any], field: str) -> int:
    value = usage.get(field)
    return value if type(value) is int and value >= 0 else 0
