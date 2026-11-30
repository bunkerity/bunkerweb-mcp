"""Tests for the MCP Registry manifest and the metadata it depends on."""

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft7Validator

import bunkerweb_mcp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_registry  # noqa: E402  (a script, not a package: found through the path above)

SERVER_NAME = "io.github.bunkerity/bunkerweb-mcp"
ALLOWED_HOSTS = "localhost,localhost:8080,127.0.0.1,127.0.0.1:8080"
# Vendored copy of the schema named by server.json's "$schema" (tests must not hit the network).
SCHEMA_PATH = Path(__file__).parent / "data" / "server.schema.2025-12-11.json"


@pytest.fixture(scope="module")
def server() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    return data


def _package(server: dict[str, Any], registry_type: str) -> dict[str, Any]:
    matches = [p for p in server["packages"] if p["registryType"] == registry_type]
    assert len(matches) == 1
    package: dict[str, Any] = matches[0]
    return package


def _env(package: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["name"]: e for e in package["environmentVariables"]}


def test_identity_and_version(server: dict[str, Any]) -> None:
    assert server["name"] == SERVER_NAME
    assert server["version"] == bunkerweb_mcp.__version__
    assert "remotes" not in server


def test_validates_against_declared_schema(server: dict[str, Any]) -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert server["$schema"] == schema["$id"]
    Draft7Validator.check_schema(schema)
    errors = [e.message for e in Draft7Validator(schema).iter_errors(server)]
    assert errors == []


def test_pypi_package(server: dict[str, Any]) -> None:
    package = _package(server, "pypi")
    assert package["identifier"] == "bunkerweb-mcp"
    assert package["version"] == bunkerweb_mcp.__version__
    assert package["transport"] == {"type": "stdio"}
    env = _env(package)
    assert env["BUNKERWEB_BASE_URL"]["isRequired"] is True
    assert env["BUNKERWEB_API_TOKEN"]["isRequired"] is True
    assert env["BUNKERWEB_API_TOKEN"]["isSecret"] is True
    assert env["BUNKERWEB_BASE_URL"].get("isSecret", False) is False


def test_oci_package(server: dict[str, Any]) -> None:
    package = _package(server, "oci")
    assert package["identifier"] == f"docker.io/bunkerity/bunkerweb-mcp:{server['version']}"
    transport = package["transport"]
    assert transport["type"] == "streamable-http"
    assert transport["url"] == "http://localhost:8080/mcp/"
    assert package["runtimeHint"] == "docker"
    published = [a.get("value") for a in package["runtimeArguments"]]
    assert "127.0.0.1:8080:8080" in published
    env = _env(package)
    assert set(env) == {
        "BUNKERWEB_BASE_URL",
        "BUNKERWEB_API_TOKEN",
        "BUNKERWEB_WEBSOCKET_TOKEN",
        "MCP_ALLOWED_HOSTS",
        "SEARCH_MODE",
    }
    for name in ("BUNKERWEB_BASE_URL", "BUNKERWEB_API_TOKEN", "BUNKERWEB_WEBSOCKET_TOKEN"):
        assert env[name]["isRequired"] is True
    for name in ("BUNKERWEB_API_TOKEN", "BUNKERWEB_WEBSOCKET_TOKEN"):
        assert env[name]["isSecret"] is True
    assert env["MCP_ALLOWED_HOSTS"]["default"] == ALLOWED_HOSTS
    assert env["SEARCH_MODE"]["default"] == "disabled"


def test_oci_package_has_no_registry_fields(server: dict[str, Any]) -> None:
    """The registry refuses an OCI package with registryBaseUrl, version or fileSha256."""
    package = _package(server, "oci")
    assert {"registryBaseUrl", "version", "fileSha256"}.isdisjoint(package)


def test_registry_package_rules_pass(server: dict[str, Any]) -> None:
    """The release runs these rules (scripts/check_registry.py) before anything is published."""
    assert check_registry.check_server_json(server) == []


def test_oci_transport_sends_the_shared_token(server: dict[str, Any]) -> None:
    """The container checks the bearer token on /mcp/, so registry clients must send it."""
    headers = {h["name"]: h for h in _package(server, "oci")["transport"]["headers"]}
    auth = headers["Authorization"]
    assert auth["isRequired"] is True
    assert auth["isSecret"] is True
    assert "BUNKERWEB_WEBSOCKET_TOKEN" in _env(_package(server, "oci"))
    # A {name} in a header value resolves only from that header's own variables map.
    names = re.findall(r"\{([^{}]+)\}", auth["value"])
    variables = auth.get("variables", {})
    assert names
    assert set(names) <= set(variables)
    for var in variables.values():
        assert var["isRequired"] is True
        assert var["isSecret"] is True
    resolved = auth["value"]
    for name in names:
        resolved = resolved.replace("{" + name + "}", "dummy")
    assert resolved == "Bearer dummy"


def test_no_secret_has_a_default_or_value(server: dict[str, Any]) -> None:
    for package in server["packages"]:
        for var in package["environmentVariables"]:
            if var.get("isSecret"):
                assert "default" not in var
                assert "value" not in var


def test_dockerfile_carries_registry_label() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert f'LABEL io.modelcontextprotocol.server.name="{SERVER_NAME}"' in dockerfile.splitlines()


def test_readme_carries_mcp_name_comment() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"<!-- mcp-name: {SERVER_NAME} -->" in readme


def test_readme_images_are_absolute() -> None:
    """PyPI renders the README outside the repository, so relative asset links break."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    refs = re.findall(r'(?:src|srcset)="([^"]+)"', readme)
    assert refs
    relative = [r for r in refs if not r.startswith("https://")]
    assert relative == []
