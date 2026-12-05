"""Loading of YAML configs from ``configs/`` into typed models."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from research_helper.controller.loop_guard import Budget
from research_helper.errors import ConfigError

DEFAULT_BUDGETS_PATH = Path("configs/budgets.yaml")
DEFAULT_MODELS_PATH = Path("configs/models.yaml")


class OllamaSettings(BaseModel):
    """Local model served by ollama (ADR-0006)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_url: str = "http://localhost:11434"
    model: str = Field(default="qwen3:8b", min_length=1)
    num_ctx: int = Field(default=16384, gt=0)
    temperature: float = Field(default=0.0, ge=0.0)
    seed: int = 42
    think: bool | Literal["low", "medium", "high"] = False
    timeout_seconds: float = Field(default=600.0, gt=0)
    embedding_model: str = "nomic-embed-text"


class ModelsConfig(BaseModel):
    """The parts of ``configs/models.yaml`` that code reads; ``roles`` is not used yet."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    ollama: OllamaSettings = OllamaSettings()
    ollama_verifier: OllamaSettings | None = None
    openrouter_models: dict[str, str] = Field(default_factory=dict)
    """Explicit local Ollama tag -> OpenRouter model ID."""
    providers: dict[str, str] = Field(default_factory=dict)
    """External evidence provider name -> base URL of its local HTTP service."""


def load_models_config(path: Path = DEFAULT_MODELS_PATH) -> ModelsConfig:
    """Load the Ollama and provider settings from the models config.

    Raises ``ConfigError`` if the file is missing or invalid.
    """
    raw = _read_yaml_mapping(path, what="models")
    try:
        return ModelsConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid models config {path}: {exc}") from exc


def _read_yaml_mapping(path: Path, *, what: str) -> dict[str, Any]:
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"{what} file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{what} file is not valid YAML: {path}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{what} file must be a mapping: {path}")
    return raw


def load_budget(profile: str = "default", path: Path = DEFAULT_BUDGETS_PATH) -> Budget:
    """Load one budget profile from a YAML file that maps profile names to budgets.

    Raises ``ConfigError`` if the file is missing or invalid, or the profile is unknown.
    """
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"budgets file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"budgets file is not valid YAML: {path}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"budgets file must map profile names to budgets: {path}")
    if profile not in raw:
        available = ", ".join(sorted(str(name) for name in raw)) or "none"
        raise ConfigError(f"unknown budget profile {profile!r} in {path}; available: {available}")
    try:
        return Budget.model_validate(raw[profile])
    except ValidationError as exc:
        raise ConfigError(f"invalid budget profile {profile!r} in {path}: {exc}") from exc
