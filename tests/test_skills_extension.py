"""Skills extension (SEP-2640) on a bare MCPServer, driven in-process over streamable HTTP."""

import dataclasses
import hashlib
import importlib.util
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver import MCPServer

from bunkerweb_mcp.skill_catalog import SKILL_URI_PREFIX, SKILLS_DIR, load_skills
from bunkerweb_mcp.skills_extension import EXTENSION_ID, BunkerWebSkills

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
BUNDLE = "skill://bunkerweb/bunkerweb/SKILL.md"
ACCEPT = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "skills-test", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
SKILLS = load_skills()


@asynccontextmanager
async def served() -> AsyncIterator[AsyncClient]:
    """A bare server with the extension; the session manager must start and stop in one task."""
    server = MCPServer("skills-test", extensions=[BunkerWebSkills(SKILLS)])
    app = server.streamable_http_app(
        streamable_http_path="/", json_response=True, stateless_http=True
    )
    async with (
        server.session_manager.run(),
        AsyncClient(transport=ASGITransport(app), base_url="http://localhost:8000") as http,
    ):
        yield http


async def modern(method: str, params: dict[str, Any] | None = None) -> Any:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {**(params or {}), "_meta": META},
    }
    headers = {**ACCEPT, "mcp-protocol-version": MODERN, "mcp-method": method}
    async with served() as client:
        return await client.post("/", json=body, headers=headers)


async def legacy(method: str, params: dict[str, Any] | None = None) -> Any:
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": LEGACY,
            "capabilities": {},
            "clientInfo": {"name": "skills-test", "version": "0"},
        },
    }
    body = {"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}
    async with served() as client:
        initialized = await client.post("/", json=init, headers=ACCEPT)
        assert initialized.json()["result"]["protocolVersion"] == LEGACY
        return await client.post("/", json=body, headers={**ACCEPT, "mcp-protocol-version": LEGACY})


@pytest.mark.asyncio
async def test_discover_advertises_extension() -> None:
    response = await modern("server/discover")
    assert response.status_code == 200, response.text
    assert response.json()["result"]["capabilities"]["extensions"] == {EXTENSION_ID: {}}


@pytest.mark.asyncio
async def test_list_shape_and_byte_manifest() -> None:
    response = await modern("skills/list")
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert (result["ttlMs"], result["cacheScope"], result["resultType"]) == (
        300_000,
        "public",
        "complete",
    )
    assert "nextCursor" not in result
    skills = result["skills"]
    assert [s["uri"] for s in skills] == [e.uri for e in SKILLS]
    assert len(skills) == 13
    for skill, entry in zip(skills, SKILLS, strict=True):
        assert set(skill) == {"uri", "frontmatter", "resources"}
        assert skill["frontmatter"] == entry.frontmatter
        assert skill["uri"] in {r["uri"] for r in skill["resources"]}
        for resource in skill["resources"]:
            assert set(resource) == {"uri", "digest", "size"}
            path = SKILLS_DIR / resource["uri"].removeprefix(f"{SKILL_URI_PREFIX}/")
            raw = path.read_bytes()
            assert resource["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
            assert resource["size"] == len(raw)


@pytest.mark.asyncio
async def test_get_returns_one_skill() -> None:
    listed = (await modern("skills/list")).json()["result"]["skills"]
    response = await modern("skills/get", {"uri": BUNDLE})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert (result["ttlMs"], result["cacheScope"], result["resultType"]) == (
        300_000,
        "public",
        "complete",
    )
    assert result["skill"] == next(s for s in listed if s["uri"] == BUNDLE)


@pytest.mark.asyncio
@pytest.mark.parametrize("wire", ["modern", "legacy"])
@pytest.mark.parametrize(
    "uri",
    [
        "skill://nope/nope/SKILL.md",
        "skill://bunkerweb/bunkerweb/references/x.md",
        "not a uri",
        "",
    ],
)
async def test_get_unknown_or_malformed_uri_is_invalid_params(wire: str, uri: str) -> None:
    call = modern if wire == "modern" else legacy
    response = await call("skills/get", {"uri": uri})
    error = response.json()["error"]
    assert error["code"] == -32602
    assert uri in error["message"]


@pytest.mark.asyncio
async def test_get_without_uri_is_invalid_params() -> None:
    response = await modern("skills/get")
    assert response.json()["error"]["code"] == -32602


@pytest.mark.asyncio
async def test_legacy_wire_strips_cache_fields() -> None:
    listed = (await legacy("skills/list")).json()["result"]
    assert set(listed) == {"skills"}
    assert len(listed["skills"]) == 13
    got = (await legacy("skills/get", {"uri": BUNDLE})).json()["result"]
    assert set(got) == {"skill"}
    assert got["skill"]["uri"] == BUNDLE


@pytest.mark.asyncio
async def test_legacy_initialize_does_not_advertise_extension() -> None:
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": LEGACY,
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    async with served() as client:
        result = (await client.post("/", json=init, headers=ACCEPT)).json()["result"]
    assert "extensions" not in result["capabilities"]


def test_ttl_is_configurable() -> None:
    assert BunkerWebSkills(SKILLS, ttl_ms=1)._ttl_ms == 1  # noqa: SLF001
    assert BunkerWebSkills(SKILLS).settings() == {}


def test_tripwire_sdk_ships_skills() -> None:
    """Fails when the SDK ships Skills: swap this module for `mcp.server.skills`."""
    assert importlib.util.find_spec("mcp.server.skills") is None, (
        "SDK ships Skills: replace skills_extension, BW-284"
    )


def test_tripwire_extension_api_signature() -> None:
    """Fails when the 2.3.0 Extension / MethodBinding contract this module relies on changes."""
    assert [f.name for f in dataclasses.fields(MethodBinding)] == [
        "method",
        "params_type",
        "handler",
        "protocol_versions",
    ]
    assert dataclasses.fields(MethodBinding)[-1].default is None
    for name in ("settings", "methods"):
        assert list(inspect.signature(getattr(Extension, name)).parameters) == ["self"]
    assert "extensions" in inspect.signature(MCPServer.__init__).parameters
