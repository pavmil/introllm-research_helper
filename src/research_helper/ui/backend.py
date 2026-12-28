"""Real backend for the UI: ollama, OpenAlex, arXiv and the external provider services."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from os import getenv
from pathlib import Path

import httpx
from pydantic import Field

from research_helper.agents.fast.profiles import BALANCED_MODEL
from research_helper.agents.fast.review import RECOVERY, review
from research_helper.agents.fast.search import build_search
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
from research_helper.errors import ConfigError
from research_helper.llm.client import LLMClient, OllamaClient
from research_helper.llm.gateway import FallbackLLM
from research_helper.llm.openrouter import OPENROUTER_BASE_URL, OpenRouterClient
from research_helper.providers.base import HttpEvidenceProvider
from research_helper.sources.arxiv import ArxivSource
from research_helper.sources.openalex import OpenAlexSource
from research_helper.telemetry.history import TraceHistory

UI_BUDGET_PROFILE = "ui"


class QualityResult(ResearchResult):
    """Keep the first report for the browser without changing the serialized result."""

    before: ResearchResult = Field(exclude=True)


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
    """Build the original pipeline for Gradio."""
    return _build_backend(config, budget, history, web=False)


def web_backend_from_config(
    config: ModelsConfig, budget: Budget, history: TraceHistory
) -> UIBackend:
    """Use the shared review engine, defaulting to Quality on the web."""
    return _build_backend(config, budget, history, web=True)


def _build_backend(
    config: ModelsConfig, budget: Budget, history: TraceHistory, *, web: bool
) -> UIBackend:
    mode = getenv("SCISTORM_LLM_MODE", "local")
    if mode not in {"local", "openrouter"}:
        raise ConfigError("SCISTORM_LLM_MODE must be local or openrouter")
    if mode == "openrouter":
        if not getenv("OPENROUTER_API_KEY", "").strip():
            raise ConfigError("OpenRouter requires OPENROUTER_API_KEY")
        config = _remote_config(config)

    def list_models() -> list[str]:
        if mode == "openrouter":
            return [config.ollama.model]
        return OllamaClient(config.ollama).list_models()

    def run(
        question: str, settings: ResearchSettings, model: str, on_progress: ProgressFn
    ) -> ResearchResult:
        if mode == "openrouter":
            model = config.openrouter_models.get(model, model)
        llm_settings = config.ollama.model_copy(update={"model": model or config.ollama.model})
        guard = LoopGuard(budget)
        with httpx.Client() as remote_http:
            writer = _llm_client(config, llm_settings, guard, remote_http)
            judge = (
                _llm_client(config, config.ollama_verifier, guard, remote_http)
                if config.ollama_verifier
                else writer
            )
            if web:
                search = build_search(quality=llm_settings.model != BALANCED_MODEL)
                search.settings = search.settings.model_copy(
                    update={"max_papers": settings.max_papers, "providers": settings.providers}
                )
                if settings.providers:
                    search.providers = _providers(config, llm_settings)
                before, after, _ = review(
                    question,
                    writer,
                    judge,
                    search,
                    guard,
                    recovery_seconds=RECOVERY,
                    on_progress=on_progress,
                )
                if before.report_markdown != after.report_markdown:
                    return QualityResult(**dict(after), before=before)
                return after
            return run_research(
                question,
                settings,
                llm=writer,
                verifier_llm=judge,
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
        list_models=list_models,
        provider_status=status,
        default_model=config.ollama.model,
        verifier_model=config.ollama_verifier.model if config.ollama_verifier else None,
        history=history,
    )


def _remote_config(config: ModelsConfig) -> ModelsConfig:
    def remote(settings: OllamaSettings) -> OllamaSettings:
        model = config.openrouter_models.get(settings.model)
        if not model:
            raise ConfigError("Missing OpenRouter mapping for the configured model")
        return settings.model_copy(
            update={
                "base_url": OPENROUTER_BASE_URL,
                "model": model,
                "embedding_model": "google/gemini-embedding-2",
            }
        )

    return config.model_copy(
        update={
            "ollama": remote(config.ollama),
            "ollama_verifier": remote(config.ollama_verifier) if config.ollama_verifier else None,
        }
    )


def _providers(config: ModelsConfig, llm: OllamaSettings) -> dict[str, HttpEvidenceProvider]:
    return {name: HttpEvidenceProvider(name, url, llm) for name, url in config.providers.items()}


def _llm_client(
    config: ModelsConfig, settings: OllamaSettings, guard: LoopGuard, http: httpx.Client
) -> LLMClient:
    if settings.base_url == OPENROUTER_BASE_URL:
        if settings.model not in config.openrouter_models.values():
            raise ConfigError("Model is not configured for OpenRouter")
        key = getenv("OPENROUTER_API_KEY", "").strip()
        if not key:
            raise ConfigError("OpenRouter requires OPENROUTER_API_KEY")
        return OpenRouterClient(settings.model, settings, key, guard, http=http)
    local = OllamaClient(settings)
    model = config.openrouter_models.get(settings.model)
    if not model:
        return local

    def backup() -> LLMClient | None:
        key = getenv("OPENROUTER_API_KEY", "").strip()
        return OpenRouterClient(model, settings, key, guard, http=http) if key else None

    return FallbackLLM(local, backup, guard)
