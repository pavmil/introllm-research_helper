"""Model routing and checkpoint isolation without model inference."""

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from experiments.fast import runner

from research_helper.config import ModelsConfig, OllamaSettings

TAGS = "http://localhost:11434/api/tags"
SMALL = "qwen3:8b"
LARGE = "qwen3.8:27b-q4_K_M"
JUDGE = "gpt-oss:20b"


@pytest.mark.parametrize(
    ("profile", "writer", "judge"),
    [("lite", SMALL, SMALL), ("balanced", SMALL, JUDGE), ("quality", LARGE, JUDGE)],
)
def test_selected_models_only(profile: str, writer: str, judge: str) -> None:
    models = [{"name": tag, "digest": f"hash-{tag}"} for tag in {writer, judge}]
    with respx.mock() as routes:
        tags = routes.get(TAGS).respond(200, json={"models": models})
        first, second, digests = runner.models(profile)
        assert tags.call_count == 1
    assert (first.model, second.model) == (writer, judge)
    assert digests == {tag: f"hash-{tag}" for tag in {writer, judge}}
    assert first.think is False
    if profile == "lite":
        assert first is second
    else:
        assert second.think == "low"


def test_no_fallback_to_downloaded_27b_if_8b_is_missing() -> None:
    with respx.mock() as routes:
        routes.get(TAGS).respond(
            200,
            json={
                "models": [{"name": LARGE, "digest": "large"}, {"name": JUDGE, "digest": "judge"}]
            },
        )
        with pytest.raises(SystemExit, match="qwen3:8b"):
            runner.models()


def test_local_only_and_lite_needs_no_verifier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "load_models_config", lambda: ModelsConfig())
    assert runner._settings("lite")[0] == runner._settings("lite")[1]
    with pytest.raises(SystemExit, match="ollama_verifier"):
        runner._settings("balanced")
    remote = ModelsConfig(ollama=OllamaSettings(base_url="https://invalid.example"))
    monkeypatch.setattr(runner, "load_models_config", lambda: remote)
    with pytest.raises(SystemExit, match="Local Ollama only"):
        runner.models("lite")


def test_offline_error_is_actionable() -> None:
    with respx.mock() as routes:
        routes.get(TAGS).mock(side_effect=httpx.ConnectError("offline"))
        with pytest.raises(SystemExit, match="Start Ollama"):
            runner.models("quality")


def test_custom_output_protects_existing_runs(tmp_path: Path) -> None:
    first, second = runner._settings("quality")
    runner.manifest(tmp_path, 10, first, second, {})
    runner._check_profile(tmp_path, "quality")
    with pytest.raises(SystemExit, match="Model mismatch"):
        runner._check_profile(tmp_path, "balanced")


def test_status_isolated_and_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    paths = []
    monkeypatch.setattr(runner, "inputs", lambda *_: {})
    monkeypatch.setattr(runner, "models", lambda *_: pytest.fail("Unexpected Ollama access"))

    def done(path: Path, rows: dict[str, Any]) -> set[str]:
        paths.append(path.parent.name)
        return set()

    monkeypatch.setattr(runner, "completed", done)
    for args in ([], ["--profile", "lite"], ["--profile", "quality"]):
        monkeypatch.setattr(sys, "argv", ["fast", "--status", *args])
        runner.main()
    assert paths == [f"{runner.ROOT.name}_balanced", f"{runner.ROOT.name}_lite", "mac_quality"]


def test_question_defaults_to_balanced(monkeypatch: pytest.MonkeyPatch) -> None:
    settings: list[str] = []

    def stub(session: runner.Session, row: runner.Question, seconds: float) -> runner.Record:
        settings.extend(model.model for model in session.settings)
        return {"after": {"report_markdown": "review", "seconds": 1.0, "halted": None}}

    monkeypatch.setattr(runner.Session, "ask", stub)
    monkeypatch.setattr(sys, "argv", ["fast", "--question", "A single question"])
    with respx.mock() as routes:
        routes.get(TAGS).respond(
            200, json={"models": [{"name": tag, "digest": tag} for tag in [SMALL, JUDGE]]}
        )
        runner.main()
    assert settings == [SMALL, JUDGE]
