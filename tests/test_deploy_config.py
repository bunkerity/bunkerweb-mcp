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
PASSED_THROUGH = [
    "MCP_READ_TOKEN",
    "MCP_OIDC_ISSUER",
    "MCP_OIDC_AUDIENCE",
    "MCP_PUBLIC_URL",
    "MCP_OIDC_CLAIM",
    "MCP_OIDC_READ_VALUES",
    "MCP_OIDC_WRITE_VALUES",
    "MCP_OIDC_SCOPES",
    "MCP_CONFIRM_DESTRUCTIVE",
    "MCP_STATE_KEY",
]


def _service(name: str) -> dict[str, Any]:
    data = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    service: dict[str, Any] = data["services"]["bw-mcp"]
    return service


def _environment(service: dict[str, Any]) -> dict[str, str | None]:
    """Return the service environment as a dict, whether written as a map or a list.

    A name without a value (``- NAME`` or ``NAME:``) maps to None: passed through only if set.
    """
    env = service.get("environment", {})
    if isinstance(env, list):
        split = (item.partition("=") for item in env)
        return {key: value if sep else None for key, sep, value in split}
    return {key: None if value is None else str(value) for key, value in env.items()}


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


def test_the_demo_stack_requires_the_full_token() -> None:
    env = _environment(_service("docker-compose.yml"))
    assert env["BUNKERWEB_WEBSOCKET_TOKEN"] == TOKEN_REQUIRED


def test_the_standalone_file_leaves_the_refusal_to_the_server() -> None:
    env = _environment(_service("docker-compose-mcp-only.yml"))
    assert env["BUNKERWEB_WEBSOCKET_TOKEN"] == "${BUNKERWEB_WEBSOCKET_TOKEN:-}"


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_credential_settings_pass_through_unset_when_unset(compose_file: str) -> None:
    """An empty MCP_OIDC_CLAIM or value list would override the default and stop the start."""
    env = _environment(_service(compose_file))
    for name in PASSED_THROUGH:
        assert name in env and env[name] is None, name
