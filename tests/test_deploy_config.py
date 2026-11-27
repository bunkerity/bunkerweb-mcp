"""Static checks on the shipped Compose files (the ``bw-mcp`` service)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILES = ["docker-compose.yml", "docker-compose-mcp-only.yml"]
ALLOWED_HOSTS = "localhost,localhost:8080,127.0.0.1,127.0.0.1:8080,bw-mcp,bw-mcp:8080"
TOKEN_REQUIRED = "${BUNKERWEB_WEBSOCKET_TOKEN:?set BUNKERWEB_WEBSOCKET_TOKEN}"


def _service(name: str) -> dict[str, Any]:
    data = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    service: dict[str, Any] = data["services"]["bw-mcp"]
    return service


def _environment(service: dict[str, Any]) -> dict[str, str]:
    """Return the service environment as a dict, whether written as a map or a list."""
    env = service.get("environment", {})
    if isinstance(env, list):
        return dict(item.split("=", 1) for item in env)
    return {key: str(value) for key, value in env.items()}


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_mcp_port_published_on_loopback(compose_file: str) -> None:
    assert _service(compose_file)["ports"] == ["127.0.0.1:8080:8080"]


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_no_curl_healthcheck(compose_file: str) -> None:
    healthcheck = _service(compose_file).get("healthcheck")
    assert healthcheck is None or "curl" not in str(healthcheck.get("test"))


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_rebinding_protection_on(compose_file: str) -> None:
    env = _environment(_service(compose_file))
    assert env.get("MCP_ENABLE_DNS_REBINDING_PROTECTION", "True") != "False"
    assert env["MCP_ALLOWED_HOSTS"] == ALLOWED_HOSTS


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_client_token_required(compose_file: str) -> None:
    assert _environment(_service(compose_file))["BUNKERWEB_WEBSOCKET_TOKEN"] == TOKEN_REQUIRED
