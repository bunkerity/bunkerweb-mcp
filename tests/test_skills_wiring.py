"""Wire-level checks that the production server serves ``skills/list`` and ``skills/get``.

Unlike ``test_skills_extension.py`` (a bare ``MCPServer``), these go through ``create_app`` and
the installed ``bunkerweb-mcp`` entry point, so they fail when the extension is not wired in.
"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.extensions.skills.types import EXTENSION_ID
from mcp_types import Request
from pydantic import TypeAdapter

from bunkerweb_mcp.config import Settings
from bunkerweb_mcp.main import create_app
from bunkerweb_mcp.skill_catalog import SKILL_URI_PREFIX, SKILLS_DIR, load_skills

MODERN = "2026-07-28"
TOKEN = "skills-wiring-token"
BEARER = {"authorization": f"Bearer {TOKEN}"}
BUNDLE = "skill://bunkerweb/bunkerweb/SKILL.md"
ACCEPT = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "skills-wiring", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
METHOD_NOT_FOUND = -32601
SKILL_COUNT = len(load_skills())


def _app(monkeypatch: pytest.MonkeyPatch, **env: Any) -> FastAPI:
    """Build the production app around a stub upstream; ``env`` are Settings aliases."""
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        SEARCH_MODE="disabled",
        CACHE_ENABLED=False,
        BUNKERWEB_WEBSOCKET_TOKEN=TOKEN,
        **env,
    )
    upstream = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr("bunkerweb_mcp.main.get_settings", lambda: settings)
    monkeypatch.setattr("bunkerweb_mcp.main.BunkerWebClient", lambda settings: upstream)
    return create_app()


@asynccontextmanager
async def _client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Start and stop the lifespan (the session manager) in one task."""
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as client,
    ):
        yield client


async def _rpc(
    client: AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> Response:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {**(params or {}), "_meta": META},
    }
    request_headers = {**ACCEPT, "mcp-protocol-version": MODERN, "mcp-method": method}
    if method == "resources/read":
        request_headers["mcp-name"] = body["params"]["uri"]  # type: ignore[index]
    return await client.post("/mcp/", json=body, headers={**request_headers, **(headers or {})})


# --- HTTP, through create_app ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_discover_advertises_the_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _client(_app(monkeypatch, MCP_ENABLE_SKILLS=True)) as client:
        response = await _rpc(client, "server/discover", headers=BEARER)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["capabilities"]["extensions"] == {EXTENSION_ID: {}}


@pytest.mark.asyncio
async def test_http_skills_list_matches_the_bytes_resources_read_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client(_app(monkeypatch, MCP_ENABLE_SKILLS=True)) as client:
        listed = await _rpc(client, "skills/list", headers=BEARER)
        assert listed.status_code == 200, listed.text
        skills = listed.json()["result"]["skills"]
        assert len(skills) == SKILL_COUNT == 13
        bundled = {d.name for d in SKILLS_DIR.iterdir() if d.is_dir()}
        assert {Path(s["uri"]).parent.name for s in skills} == bundled
        checked = 0
        for skill in skills:
            # The manifest lists every bundled file of the skill, each exactly once.
            skill_dir = SKILLS_DIR / Path(skill["uri"]).parent.name
            on_disk = sorted(
                f"{SKILL_URI_PREFIX}/{skill_dir.name}/{p.relative_to(skill_dir).as_posix()}"
                for p in skill_dir.rglob("*")
                if p.is_file()
            )
            assert sorted(r["uri"] for r in skill["resources"]) == on_disk, skill["uri"]
            for resource in skill["resources"]:
                read = await _rpc(client, "resources/read", {"uri": resource["uri"]}, BEARER)
                assert read.status_code == 200, read.text
                contents = read.json()["result"]["contents"]
                assert [c["uri"] for c in contents] == [resource["uri"]]
                raw = contents[0]["text"].encode("utf-8")
                assert resource["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
                assert resource["size"] == len(raw)
                checked += 1
        assert checked == sum(len(s["resources"]) for s in skills) > len(skills)


@pytest.mark.asyncio
async def test_http_skills_get_returns_the_listed_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _client(_app(monkeypatch, MCP_ENABLE_SKILLS=True)) as client:
        listed = (await _rpc(client, "skills/list", headers=BEARER)).json()["result"]["skills"]
        got = await _rpc(client, "skills/get", {"uri": BUNDLE}, BEARER)
    assert got.status_code == 200, got.text
    assert got.json()["result"]["skill"] == next(s for s in listed if s["uri"] == BUNDLE)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["server/discover", "skills/list"])
@pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer wrong"}])
async def test_http_unauthenticated_request_is_401(
    monkeypatch: pytest.MonkeyPatch, method: str, headers: dict[str, str]
) -> None:
    async with _client(_app(monkeypatch, MCP_ENABLE_SKILLS=True)) as client:
        response = await _rpc(client, method, headers=headers)
    assert response.status_code == 401
    assert "skills" not in response.text


@pytest.mark.asyncio
async def test_http_skills_disabled_serves_no_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _client(_app(monkeypatch, MCP_ENABLE_SKILLS=False)) as client:
        discover = await _rpc(client, "server/discover", headers=BEARER)
        listed = await _rpc(client, "skills/list", headers=BEARER)
        got = await _rpc(client, "skills/get", {"uri": BUNDLE}, BEARER)
    assert discover.status_code == 200, discover.text
    assert "extensions" not in discover.json()["result"]["capabilities"]
    assert listed.json()["error"]["code"] == METHOD_NOT_FOUND
    assert got.json()["error"]["code"] == METHOD_NOT_FOUND


# --- stdio, through the installed entry point -------------------------------------------------

ENTRY_POINT = Path(sys.executable).parent / "bunkerweb-mcp"
RAW = TypeAdapter(dict[str, Any])


def _stdio_params(cwd: Path, **env: str) -> StdioServerParameters:
    """No token, writes on, no ``.env`` (cwd is an empty directory), nothing from the parent env."""
    assert ENTRY_POINT.exists(), f"{ENTRY_POINT} missing: pip install -e . first"
    return StdioServerParameters(
        command=str(ENTRY_POINT),
        args=[],
        env={
            "SEARCH_MODE": "disabled",
            "MCP_ENABLE_SKILLS": "true",
            "BUNKERWEB_BASE_URL": "http://127.0.0.1:9",
            "CACHE_ENABLED": "false",
            "LOG_LEVEL": "WARNING",
            **env,
        },
        cwd=cwd,
    )


async def _raw(client: Client, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    request = Request[dict[str, Any], str](method=method, params=params or {})
    return await client.session.send_request(request, RAW)


@pytest.mark.asyncio
async def test_stdio_serves_skills_on_the_modern_protocol(tmp_path: Path) -> None:
    async with Client(_stdio_params(tmp_path)) as client:
        assert client.protocol_version == MODERN
        capabilities = client.server_capabilities.model_dump(
            by_alias=True, mode="json", exclude_none=True
        )
        assert capabilities["extensions"] == {EXTENSION_ID: {}}
        listed = await _raw(client, "skills/list")
        assert len(listed["skills"]) == SKILL_COUNT == 13
        assert listed["resultType"] == "complete"
        assert BUNDLE in {skill["uri"] for skill in listed["skills"]}
        got = await _raw(client, "skills/get", {"uri": BUNDLE})
        assert got["skill"]["uri"] == BUNDLE


@pytest.mark.asyncio
async def test_stdio_skills_disabled_serves_no_extension(tmp_path: Path) -> None:
    async with Client(_stdio_params(tmp_path, MCP_ENABLE_SKILLS="false")) as client:
        assert client.protocol_version == MODERN
        capabilities = client.server_capabilities.model_dump(
            by_alias=True, mode="json", exclude_none=True
        )
        assert "extensions" not in capabilities
        with pytest.raises(Exception, match="-32601|not found") as raised:
            await _raw(client, "skills/list")
        assert "32601" in str(raised.value) or "not found" in str(raised.value).lower()


# --- Operator runbooks (MCP_SKILLS_PATH) --------------------------------------------------------

RUNBOOK = "skill://acme-unban/SKILL.md"


def _runbook(root: Path, name: str = "acme-unban") -> Path:
    skill_dir = root / name
    skill_dir.mkdir()
    front = f"---\nname: {name}\ndescription: Unban an Acme client.\n---\n"
    (skill_dir / "SKILL.md").write_bytes(f"{front}# Steps\r\n".encode())
    return skill_dir


@pytest.mark.asyncio
async def test_http_serves_operator_skills(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (_runbook(tmp_path) / "FAQ #1.md").write_text("Why banned?\n")
    app = _app(monkeypatch, MCP_ENABLE_SKILLS=True, MCP_SKILLS_PATH=str(tmp_path))
    async with _client(app) as client:
        listed = (await _rpc(client, "skills/list", headers=BEARER)).json()["result"]["skills"]
        got = await _rpc(client, "skills/get", {"uri": RUNBOOK}, BEARER)
        assert len(listed) == SKILL_COUNT + 1 == 14
        runbook = got.json()["result"]["skill"]
        assert runbook == next(s for s in listed if s["uri"] == RUNBOOK)
        assert {r["uri"] for r in runbook["resources"]} == {
            RUNBOOK,
            "skill://acme-unban/FAQ%20%231.md",
        }
        for resource in runbook["resources"]:
            read = await _rpc(client, "resources/read", {"uri": resource["uri"]}, BEARER)
            assert read.status_code == 200, read.text
            raw = read.json()["result"]["contents"][0]["text"].encode("utf-8")
            assert resource["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
            assert resource["size"] == len(raw)
        resources = (await _rpc(client, "resources/list", headers=BEARER)).json()["result"]
        names = {r["uri"]: r["name"] for r in resources["resources"]}
    assert names[RUNBOOK] == "acme-unban"
    assert names["skill://acme-unban/FAQ%20%231.md"] == "FAQ #1.md"


@pytest.mark.asyncio
async def test_stdio_serves_operator_skills(tmp_path: Path) -> None:
    runbooks = tmp_path / "runbooks"
    runbooks.mkdir()
    _runbook(runbooks)
    async with Client(_stdio_params(tmp_path, MCP_SKILLS_PATH=str(runbooks))) as client:
        listed = await _raw(client, "skills/list")
    assert len(listed["skills"]) == SKILL_COUNT + 1 == 14
    assert RUNBOOK in {skill["uri"] for skill in listed["skills"]}


def test_bad_skills_path_stops_the_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "forgot").mkdir()
    with pytest.raises(RuntimeError, match=r"MCP_SKILLS_PATH.*no SKILL\.md"):
        _app(monkeypatch, MCP_ENABLE_SKILLS=True, MCP_SKILLS_PATH=str(tmp_path))


def test_bundled_name_stops_the_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _runbook(tmp_path, "bunkerweb")
    with pytest.raises(RuntimeError, match="MCP_SKILLS_PATH.*bunkerweb.*bundled"):
        _app(monkeypatch, MCP_ENABLE_SKILLS=True, MCP_SKILLS_PATH=str(tmp_path))


def test_disabled_skills_ignore_a_bad_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _app(monkeypatch, MCP_ENABLE_SKILLS=False, MCP_SKILLS_PATH=str(tmp_path / "missing"))
