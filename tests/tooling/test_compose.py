"""Static deployment checks that do not require Docker in CI."""

from pathlib import Path
from urllib.parse import urlsplit

import yaml

from research_helper.config import load_models_config


def test_compose_keeps_providers_private_and_connected(repo_root: Path) -> None:
    compose = yaml.safe_load((repo_root / "compose.yaml").read_text())
    services = compose["services"]
    web = services["web"]
    providers = load_models_config(repo_root / "configs/models.yaml").providers
    assert set(services) == {"web", *providers}
    assert web["ports"] == ["127.0.0.1:${SCISTORM_PORT:-8080}:8080"]
    assert "traces:/app/data" in web["volumes"]
    assert "traces" in compose["volumes"]
    for name, endpoint in providers.items():
        service = services[name]
        assert "ports" not in service
        assert service["build"]["args"]["PROVIDER"] == name
        assert web["depends_on"][name]["condition"] == "service_healthy"
        assert service["healthcheck"]["test"][0] == "CMD"
        assert service["environment"]["PROVIDER_PORT"] == str(urlsplit(endpoint).port)
        assert (
            f"http://{name}:{urlsplit(endpoint).port}"
            in web["environment"][f"SCISTORM_{name.upper()}_URL"]
        )
        for key in ("SCISTORM_LLM_MODE", "OPENROUTER_API_KEY"):
            assert service["environment"][key] == web["environment"][key]
        cache, mount = service["volumes"][0].split(":")
        assert cache in compose["volumes"]
        assert mount == "/cache"
