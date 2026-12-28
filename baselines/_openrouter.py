"""Remote model calls shared by the standalone evidence services."""

from __future__ import annotations

import os
from typing import Any

import httpx

API_BASE = "https://openrouter.ai/api/v1"


def enabled(base_url: str) -> bool:
    """Only an explicitly configured service may spend its own key."""
    remote = os.getenv("SCISTORM_LLM_MODE", "local") == "openrouter"
    if remote != (base_url.rstrip("/") == API_BASE):
        raise ValueError("The service and research backend must use the same model mode")
    if remote and not os.getenv("OPENROUTER_API_KEY", "").strip():
        raise ValueError("OpenRouter requires OPENROUTER_API_KEY")
    return remote


def usage_record(usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "input_tokens": usage.get("prompt_tokens") or 0,
        "output_tokens": usage.get("completion_tokens") or 0,
        "cost_usd": usage.get("cost"),
    }


def chat(
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    calls: list[dict[str, Any]],
    *,
    timeout: float,
) -> dict[str, Any]:
    """Return the message and token fields expected by the local service adapters."""
    response = httpx.post(
        f"{API_BASE}/chat/completions",
        headers={"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"].strip()},
        json={
            "model": model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "reasoning": {"enabled": False},
            "stream": False,
        },
        timeout=timeout,
        follow_redirects=False,
    )
    response.raise_for_status()
    payload = response.json()
    usage = usage_record(payload.get("usage") or {})
    calls.append(usage)
    choices = payload.get("choices") or []
    message = choices[0].get("message") if choices else None
    if not message or not message.get("content"):
        raise ValueError("OpenRouter returned no text")
    return {
        "message": message,
        "prompt_eval_count": usage["input_tokens"],
        "eval_count": usage["output_tokens"],
    }
