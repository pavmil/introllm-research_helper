"""Model routing and checkpoint isolation without model inference."""

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from experiments.fast import runner

from research_helper.config import ModelsConfig, OllamaSettings, load_models_config

TAGS = "http://localhost:11434/api/tags"
SMALL = "qwen3:8b"
LARGE = "qwen3.8:27b-q4_K_M"
JUDGE = "gpt-oss:20b"


@pytest.mark.parametrize(
    ("profile", "writer", "judge"),
    [("balanced", SMALL, JUDGE), ("quality", LARGE, JUDGE)],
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
    assert first is not second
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


@pytest.mark.parametrize("profile", ["quality", "balanced"])
def test_local_only_and_verifier_required(monkeypatch: pytest.MonkeyPatch, profile: str) -> None:
    monkeypatch.setattr(runner, "load_models_config", lambda: ModelsConfig())
    with pytest.raises(SystemExit, match="ollama_verifier"):
        runner._settings(profile)
    remote = ModelsConfig(
        ollama=OllamaSettings(base_url="https://invalid.example"), ollama_verifier=OllamaSettings()
    )
    monkeypatch.setattr(runner, "load_models_config", lambda: remote)
    with pytest.raises(SystemExit, match="Local Ollama only"):
        runner.models(profile)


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
    for args in ([], ["--profile", "balanced"], ["--profile", "quality"]):
        monkeypatch.setattr(sys, "argv", ["fast", "--status", *args])
        runner.main()
    assert paths == ["fast_balanced", "fast_balanced", "mac_quality"]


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


@pytest.mark.parametrize("profile", ["lite", "lean", "unknown"])
def test_retired_profiles_rejected_before_io(monkeypatch: pytest.MonkeyPatch, profile: str) -> None:
    assert set(runner.PROFILES) == set(runner.OUTPUTS) == {"balanced", "quality"}
    monkeypatch.setattr(sys, "argv", ["fast", "--status", "--profile", profile])
    monkeypatch.setattr(runner, "inputs", lambda *_: pytest.fail("Unexpected file access"))
    with pytest.raises(SystemExit) as error:
        runner.main()
    assert error.value.code == 2


def test_archived_directory_is_read_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    marker = tmp_path / "lean.json"
    marker.write_text("unchanged")
    monkeypatch.setattr(sys, "argv", ["fast", "--batch", "--output", str(tmp_path)])
    monkeypatch.setattr(runner, "models", lambda *_: pytest.fail("Unexpected Ollama access"))
    with pytest.raises(SystemExit, match="Archived Lean"):
        runner.main()
    assert marker.read_text() == "unchanged"
    assert list(tmp_path.iterdir()) == [marker]


def test_quality_matches_web_defaults() -> None:
    config = load_models_config()
    assert config.ollama_verifier is not None
    assert runner.PROFILES["quality"] == (config.ollama.model, config.ollama_verifier.model)


def test_manifest_records_real_revision_and_prevents_mixing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml

    writer, judge = runner._settings("quality")
    monkeypatch.setattr(runner, "_revision", lambda: "revision-a")
    runner.manifest(tmp_path, 10, writer, judge, {})
    manifest = yaml.safe_load((tmp_path / "config.yaml").read_text())
    assert manifest["base_commit"] == "revision-a"
    assert "configs/models.yaml" in manifest["code"]
    monkeypatch.setattr(runner, "_revision", lambda: "revision-b")
    with pytest.raises(SystemExit, match="Run inputs changed"):
        runner.manifest(tmp_path, 15, writer, judge, {})
