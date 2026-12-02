"""Real backend for the UI: ollama, OpenAlex, arXiv and the external provider services."""

from __future__ import annotations

from pathlib import Path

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
from research_helper.controller.loop_guard import LoopGuard
from research_helper.llm.client import OllamaClient
from research_helper.providers.base import HttpEvidenceProvider
from research_helper.sources.arxiv import ArxivSource
from research_helper.sources.openalex import OpenAlexSource
from research_helper.ui.app import UIBackend

UI_BUDGET_PROFILE = "ui"


def default_backend(
    models_path: Path = DEFAULT_MODELS_PATH, budgets_path: Path = DEFAULT_BUDGETS_PATH
) -> UIBackend:
    """Backend wired from ``configs/``; nothing is contacted until a run starts."""
    config = load_models_config(models_path)
    budget = load_budget(UI_BUDGET_PROFILE, budgets_path)
    probe = OllamaClient(config.ollama)

    def run(
        question: str, settings: ResearchSettings, model: str, on_progress: ProgressFn
    ) -> ResearchResult:
        llm_settings = config.ollama.model_copy(update={"model": model or config.ollama.model})
        return run_research(
            question,
            settings,
            llm=OllamaClient(llm_settings),
            verifier_llm=OllamaClient(config.ollama_verifier) if config.ollama_verifier else None,
            sources=[OpenAlexSource(), ArxivSource()],
            providers=_providers(config, llm_settings),
            guard=LoopGuard(budget),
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
    )


def _providers(config: ModelsConfig, llm: OllamaSettings) -> dict[str, HttpEvidenceProvider]:
    return {name: HttpEvidenceProvider(name, url, llm) for name, url in config.providers.items()}
