"""Real backend for the UI: ollama, OpenAlex, arXiv and the external provider services."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from os import getenv
from pathlib import Path

import httpx

from research_helper.agents.pipeline import (
    ProgressFn,
    ResearchResult,
    ResearchSettings,
    run_research,
)
from research_helper.config import (
    DEFAULT_BUDGETS_PATH,
    DEFAULT_MODELS_PATH,
    ModelsConfig,
    OllamaSettings,
    load_budget,
    load_models_config,
)
from research_helper.controller.loop_guard import Budget, LoopGuard
from research_helper.llm.client import LLMClient, OllamaClient
from research_helper.llm.gateway import FallbackLLM
from research_helper.llm.openrouter import OpenRouterClient
from research_helper.providers.base import HttpEvidenceProvider
from research_helper.sources.arxiv import ArxivSource
from research_helper.sources.openalex import OpenAlexSource
from research_helper.telemetry.history import TraceHistory

UI_BUDGET_PROFILE = "ui"


@dataclass(frozen=True)
class UIBackend:
    """The pipeline and status probes shared by both interfaces."""

    run: Callable[[str, ResearchSettings, str, ProgressFn], ResearchResult]
    list_models: Callable[[], list[str]]
    provider_status: Callable[[], dict[str, bool]]
    default_model: str
    verifier_model: str | None = None
    history: TraceHistory | None = None


def default_backend(
    models_path: Path = DEFAULT_MODELS_PATH, budgets_path: Path = DEFAULT_BUDGETS_PATH
) -> UIBackend:
    """Backend wired from ``configs/``; nothing is contacted until a run starts."""
    return backend_from_config(
        load_models_config(models_path),
        load_budget(UI_BUDGET_PROFILE, budgets_path),
        TraceHistory(),
    )


def backend_from_config(config: ModelsConfig, budget: Budget, history: TraceHistory) -> UIBackend:
    """Build the pipeline gateway with the supplied endpoint configuration and trace store."""
    probe = OllamaClient(config.ollama)

    def run(
        question: str, settings: ResearchSettings, model: str, on_progress: ProgressFn
    ) -> ResearchResult:
        llm_settings = config.ollama.model_copy(update={"model": model or config.ollama.model})
        guard = LoopGuard(budget)
        with httpx.Client() as remote_http:
            return run_research(
                question,
                settings,
                llm=_llm_client(config, llm_settings, guard, remote_http),
                verifier_llm=_llm_client(config, config.ollama_verifier, guard, remote_http)
                if config.ollama_verifier
                else None,
                sources=[OpenAlexSource(), ArxivSource()],
                providers=_providers(config, llm_settings),
                guard=guard,
                on_progress=on_progress,
            )

    def status() -> dict[str, bool]:
        return {
            name: HttpEvidenceProvider(name, url, config.ollama).is_up()
            for name, url in config.providers.items()
        }

    return UIBackend(
        run=run,
        list_models=probe.list_models,
        provider_status=status,
        default_model=config.ollama.model,
        verifier_model=config.ollama_verifier.model if config.ollama_verifier else None,
        history=history,
    )


def _providers(config: ModelsConfig, llm: OllamaSettings) -> dict[str, HttpEvidenceProvider]:
    return {name: HttpEvidenceProvider(name, url, llm) for name, url in config.providers.items()}


def _llm_client(
    config: ModelsConfig, settings: OllamaSettings, guard: LoopGuard, http: httpx.Client
) -> LLMClient:
    local = OllamaClient(settings)
    model = config.openrouter_models.get(settings.model)
    if not model:
        return local

    def backup() -> LLMClient | None:
        key = getenv("OPENROUTER_API_KEY", "").strip()
        return OpenRouterClient(model, settings, key, guard, http=http) if key else None

    return FallbackLLM(local, backup, guard)
