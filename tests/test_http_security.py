"""Fail-closed HTTP auth and Host/Origin policy on /mcp, /rpc, /ws and /tools."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgi import WebSocketSession
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect

from bunkerweb_mcp.config import Settings
from bunkerweb_mcp.main import create_app
from bunkerweb_mcp.schemas.core import PingResponse

TOKEN = "s3cret-token"
BEARER = {"authorization": f"Bearer {TOKEN}"}
ALIAS = {"x-mcp-token": TOKEN}
INITIALIZE = {
    "protocolVersion": "2025-11-25",
    "capabilities": {},
    "clientInfo": {"name": "http-security-test", "version": "1.0"},
}
MCP_HEADERS = {"accept": "application/json, text/event-stream"}
RPC_PING = {"id": "1", "tool": "ping_api", "params": {}}
CHALLENGE = 'Bearer realm="bunkerweb-mcp"'
_AUTH_ENV = (
    "BUNKERWEB_WEBSOCKET_TOKEN",
    "MCP_ALLOW_UNAUTHENTICATED",
    "MCP_READ_ONLY",
    "BUNKERWEB_LOGS_PATH",
    "MCP_ALLOWED_HOSTS",
    "MCP_ALLOWED_ORIGINS",
    "MCP_ENABLE_DNS_REBINDING_PROTECTION",
)


def _build(monkeypatch: pytest.MonkeyPatch, **env: Any) -> tuple[FastAPI, SimpleNamespace]:
    """Build the production app around a stub upstream; ``env`` are Settings aliases."""
    # ``_env_file=None`` still reads process env: an exported escape hatch or token would change
    # the no-token cases. Each test passes the values it depends on explicitly.
    for name in _AUTH_ENV:
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, SEARCH_MODE="disabled", CACHE_ENABLED=False, **env)  # type: ignore[call-arg]
    upstream = SimpleNamespace(
        close=AsyncMock(),
        ping=AsyncMock(return_value=PingResponse(status="success", message="pong")),
    )
    monkeypatch.setattr("bunkerweb_mcp.main.get_settings", lambda: settings)
    monkeypatch.setattr("bunkerweb_mcp.main.BunkerWebClient", lambda settings: upstream)
    return create_app(), upstream


@asynccontextmanager
async def _client(app: FastAPI, host: str = "localhost") -> AsyncIterator[AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app), base_url=f"http://{host}") as client,
    ):
        yield client


def _initialize(client: AsyncClient, headers: dict[str, str] | None = None) -> Any:
    return client.post(
        "/mcp/",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INITIALIZE},
        headers={**MCP_HEADERS, **(headers or {})},
    )


# --- Startup precedence (items 1 and 2) ---------------------------------------------------


def test_writes_without_token_refuse_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError) as exc:
        _build(monkeypatch)
    message = str(exc.value)
    assert "BUNKERWEB_WEBSOCKET_TOKEN" in message
    assert "MCP_READ_ONLY" in message
    assert "MCP_ALLOW_UNAUTHENTICATED" in message


def test_empty_token_counts_as_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="Refusing to start"):
        _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN="")


@pytest.mark.parametrize("escape", [{"MCP_READ_ONLY": True}, {"MCP_ALLOW_UNAUTHENTICATED": True}])
def test_logs_path_requires_token_even_with_an_escape_hatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, escape: dict[str, bool]
) -> None:
    with pytest.raises(RuntimeError, match="BUNKERWEB_WEBSOCKET_TOKEN is required"):
        _build(monkeypatch, BUNKERWEB_LOGS_PATH=tmp_path, **escape)


@pytest.mark.asyncio
@pytest.mark.parametrize("escape", [{"MCP_READ_ONLY": True}, {"MCP_ALLOW_UNAUTHENTICATED": True}])
async def test_configured_token_is_enforced_even_with_an_escape_hatch(
    monkeypatch: pytest.MonkeyPatch, escape: dict[str, bool]
) -> None:
    app, upstream = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN, **escape)
    async with _client(app) as client:
        assert (await _initialize(client)).status_code == 401
        assert (await client.post("/rpc", json=RPC_PING)).status_code == 401
        assert (await _initialize(client, BEARER)).status_code == 200
    upstream.ping.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("escape", "reason"),
    [({"MCP_READ_ONLY": True}, "read-only"), ({"MCP_ALLOW_UNAUTHENTICATED": True}, "MCP_ALLOW")],
)
async def test_no_token_with_escape_hatch_starts_warns_and_leaves_mcp_open(
    monkeypatch: pytest.MonkeyPatch,
    escape: dict[str, bool],
    reason: str,
) -> None:
    warning = MagicMock()
    monkeypatch.setattr("bunkerweb_mcp.main.LOGGER.warning", warning)
    app, _ = _build(monkeypatch, **escape)
    warning.assert_called_once()
    template, *args = warning.call_args.args
    message = template % tuple(args)
    assert "unauthenticated" in message
    assert reason in message
    async with _client(app) as client:
        response = await _initialize(client)
    assert response.status_code == 200
    assert response.json()["result"]["protocolVersion"] == "2025-11-25"


# --- Import-time app, clean environment, stdio (item 3) -----------------------------------


def _clean_env(**extra: str) -> dict[str, str]:
    """Environment with no token, no override and no `.env`: only what Python needs."""
    keep = {k: v for k, v in os.environ.items() if k in {"PATH", "PYTHONPATH", "SYSTEMROOT"}}
    return {**keep, "SEARCH_MODE": "disabled", **extra}


def test_importing_main_refuses_without_token_in_a_clean_environment(tmp_path: Path) -> None:
    refused = subprocess.run(
        [sys.executable, "-c", "import bunkerweb_mcp.main"],
        env=_clean_env(),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert refused.returncode != 0
    assert "Refusing to start the HTTP server" in refused.stderr
    assert "MCP_ALLOW_UNAUTHENTICATED" in refused.stderr

    allowed = subprocess.run(
        [sys.executable, "-c", "import bunkerweb_mcp.main"],
        env=_clean_env(MCP_ALLOW_UNAUTHENTICATED="true"),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert allowed.returncode == 0, allowed.stderr


@pytest.mark.asyncio
async def test_stdio_starts_without_token_and_keeps_write_tools(tmp_path: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "bunkerweb_mcp.cli",
        env=_clean_env(),
        cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stdin is not None and process.stdout is not None

    async def rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        process.stdin.write((json.dumps(request) + "\n").encode())  # type: ignore[union-attr]
        await process.stdin.drain()  # type: ignore[union-attr]
        line = await asyncio.wait_for(process.stdout.readline(), timeout=20)  # type: ignore[union-attr]
        return json.loads(line)  # type: ignore[no-any-return]

    try:
        assert (await rpc("initialize", INITIALIZE))["result"]["protocolVersion"]
        process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        await process.stdin.drain()
        names = {t["name"] for t in (await rpc("tools/list"))["result"]["tools"]}
        assert {"delete_service", "ping_api"} <= names
        process.stdin.close()
        assert await asyncio.wait_for(process.wait(), timeout=20) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


# --- /mcp (item 4) ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [BEARER, ALIAS, {**BEARER, "x-mcp-token": "wrong"}])
async def test_mcp_accepts_bearer_and_deprecated_header(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    async with _client(app) as client:
        assert (await _initialize(client, headers)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": "Bearer wrong"},
        {"authorization": f"Basic {TOKEN}"},
        {"authorization": TOKEN},
        {"authorization": "Bearer "},
        {"x-mcp-token": "wrong"},
        {"x-mcp-token": ""},
    ],
)
async def test_mcp_rejects_with_challenge(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    async with _client(app) as client:
        response = await _initialize(client, headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == CHALLENGE
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"detail": "Invalid MCP token"}
    assert TOKEN not in response.text


@pytest.mark.asyncio
async def test_mcp_non_ascii_authorization_is_rejected_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    async with _client(app) as client:
        response = await client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INITIALIZE},
            headers=[
                (b"accept", MCP_HEADERS["accept"].encode()),
                (b"authorization", b"Bearer \xff"),
            ],
        )
    assert response.status_code == 401


# --- /rpc (item 5) ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [BEARER, ALIAS])
async def test_rpc_accepts_bearer_and_deprecated_header(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    app, upstream = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    async with _client(app) as client:
        response = await client.post("/rpc", json=RPC_PING, headers=headers)
    assert response.status_code == 200
    assert response.json()["result"]["message"] == "pong"
    upstream.ping.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),
        ({"authorization": "Bearer wrong"}, 401),
        ({**BEARER, "host": "evil.example"}, 421),
        ({**BEARER, "origin": "http://evil.example"}, 403),
        # Host/Origin are checked before the token: a bad Host never reaches the token check.
        ({"authorization": "Bearer wrong", "host": "evil.example"}, 421),
        ({"authorization": "Bearer wrong", "origin": "http://evil.example"}, 403),
    ],
)
async def test_rpc_rejections_run_no_tool(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], status: int
) -> None:
    app, upstream = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    async with _client(app) as client:
        response = await client.post("/rpc", json=RPC_PING, headers=headers)
    assert response.status_code == status
    if status == 401:
        assert response.headers["www-authenticate"] == CHALLENGE
    upstream.ping.assert_not_awaited()


@pytest.mark.asyncio
async def test_rpc_checks_the_token_before_reading_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    async with _client(app) as client:
        unauthorized = await client.post(
            "/rpc", content=b"{not json", headers={"content-type": "application/json"}
        )
        authorized = await client.post(
            "/rpc", content=b"{not json", headers={**BEARER, "content-type": "application/json"}
        )
    assert unauthorized.status_code == 401
    assert authorized.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    [
        None,
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
        "application/json-seq",
        "application/jsonx",
        "application/json-seq; charset=utf-8",
    ],
)
async def test_rpc_requires_json_content_type(
    monkeypatch: pytest.MonkeyPatch, content_type: str | None
) -> None:
    app, upstream = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    headers = dict(BEARER)
    if content_type:
        headers["content-type"] = content_type
    async with _client(app) as client:
        response = await client.post("/rpc", content=json.dumps(RPC_PING), headers=headers)
    assert response.status_code == 415
    upstream.ping.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    ["application/json; charset=utf-8", "Application/JSON", " application/json ;charset=UTF-8"],
)
async def test_rpc_accepts_json_content_type_with_charset(
    monkeypatch: pytest.MonkeyPatch, content_type: str
) -> None:
    app, upstream = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    async with _client(app) as client:
        response = await client.post(
            "/rpc",
            content=json.dumps(RPC_PING),
            headers={**BEARER, "content-type": content_type},
        )
    assert response.status_code == 200
    upstream.ping.assert_awaited_once()


@pytest.mark.asyncio
async def test_rpc_without_token_configured_still_checks_host_origin_and_content_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, upstream = _build(monkeypatch, MCP_ALLOW_UNAUTHENTICATED=True)
    async with _client(app) as client:
        ok = await client.post("/rpc", json=RPC_PING)
        bad_origin = await client.post("/rpc", json=RPC_PING, headers={"origin": "http://evil"})
        bad_type = await client.post("/rpc", content=b"{}", headers={"content-type": "text/plain"})
    assert (ok.status_code, bad_origin.status_code, bad_type.status_code) == (200, 403, 415)
    upstream.ping.assert_awaited_once()


# --- /ws (item 6) -------------------------------------------------------------------------


async def _refused(app: FastAPI, url: str, **kwargs: Any) -> int:
    with pytest.raises(WebSocketDisconnect) as exc:
        async with WebSocketSession(app, url, **kwargs):
            pass
    return int(exc.value.code)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "kwargs"),
    [
        ("/ws?token=" + TOKEN, {"headers": {}}),
        ("/ws", {"headers": BEARER}),
        ("/ws", {"headers": {**BEARER, "origin": "http://app.example"}}),
        ("/ws?token=wrong", {"headers": BEARER}),
    ],
)
async def test_ws_accepts_bearer_and_deprecated_query_token(
    monkeypatch: pytest.MonkeyPatch, url: str, kwargs: dict[str, Any]
) -> None:
    app, upstream = _build(
        monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN, MCP_ALLOWED_ORIGINS="http://app.example"
    )
    async with WebSocketSession(app, url, host="localhost", **kwargs) as ws:
        await ws.send_json(RPC_PING)
        message = await ws.receive_json()
    assert isinstance(message, dict)
    assert message["result"]["message"] == "pong"
    upstream.ping.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "kwargs"),
    [
        ("/ws", {}),
        ("/ws?token=wrong", {}),
        ("/ws", {"headers": {"authorization": "Bearer wrong"}}),
        ("/ws", {"headers": {"authorization": f"Basic {TOKEN}"}}),
        # The x-mcp-token alias is HTTP-only: /ws takes Bearer or the deprecated ?token=.
        ("/ws", {"headers": ALIAS}),
        # A valid token does not excuse a bad Host or Origin.
        ("/ws?token=" + TOKEN, {"host": "evil.example"}),
        ("/ws", {"host": "evil.example", "headers": BEARER}),
        ("/ws", {"headers": {**BEARER, "origin": "http://evil.example"}}),
        ("/ws?token=" + TOKEN, {"headers": {"origin": "http://evil.example"}}),
    ],
)
async def test_ws_refuses_before_accept_and_runs_no_tool(
    monkeypatch: pytest.MonkeyPatch, url: str, kwargs: dict[str, Any]
) -> None:
    app, upstream = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    kwargs = {"host": "localhost", **kwargs}
    # WebSocketSession raises on a close sent before any accept: the handshake never completed.
    assert await _refused(app, url, **kwargs) == 1008
    upstream.ping.assert_not_awaited()


@pytest.mark.asyncio
async def test_ws_without_token_configured_still_checks_host_and_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _build(monkeypatch, MCP_ALLOW_UNAUTHENTICATED=True)
    assert await _refused(app, "/ws", host="evil.example") == 1008
    assert await _refused(app, "/ws", host="localhost", headers={"origin": "http://evil"}) == 1008
    async with WebSocketSession(app, "/ws", host="localhost") as ws:
        await ws.send_json(RPC_PING)
        assert isinstance(await ws.receive_json(), dict)


# --- Host/Origin policy and /tools (item 7) -----------------------------------------------


@pytest.mark.asyncio
async def test_tools_is_public_but_behind_host_and_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = _build(
        monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN, MCP_ALLOWED_ORIGINS="http://app.example"
    )
    async with _client(app) as client:
        assert (await client.get("/tools")).status_code == 200
        assert (
            await client.get("/tools", headers={"origin": "http://app.example"})
        ).status_code == 200
        assert (await client.get("/tools", headers={"host": "evil.example"})).status_code == 421
        assert (
            await client.get("/tools", headers={"origin": "http://evil.example"})
        ).status_code == 403


@pytest.mark.asyncio
async def test_host_with_allowed_port_and_wildcard_follow_mcp_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _build(
        monkeypatch,
        BUNKERWEB_WEBSOCKET_TOKEN=TOKEN,
        MCP_ALLOWED_HOSTS="localhost,bw-mcp:*",
    )
    async with _client(app) as client:
        assert (await client.get("/tools", headers={"host": "bw-mcp:8080"})).status_code == 200
        assert (await client.get("/tools", headers={"host": "bw-mcp"})).status_code == 421
        assert (await client.get("/tools", headers={"host": "other:8080"})).status_code == 421


@pytest.mark.asyncio
async def test_dns_rebinding_protection_off_skips_host_and_origin_everywhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _build(
        monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN, MCP_ENABLE_DNS_REBINDING_PROTECTION=False
    )
    async with _client(app, host="anything.example") as client:
        headers = {**BEARER, "origin": "http://evil.example"}
        assert (await client.get("/tools", headers=headers)).status_code == 200
        assert (await client.post("/rpc", json=RPC_PING, headers=headers)).status_code == 200
    async with WebSocketSession(
        app, "/ws", host="anything.example", headers={**BEARER, "origin": "http://evil.example"}
    ):
        pass


class _UnreachableUpstream:
    """Make /ready fail fast instead of dialing localhost."""

    async def __aenter__(self) -> _UnreachableUpstream:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get(self, *args: object, **kwargs: object) -> None:
        raise OSError("unreachable")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health", "/metrics", "/ready"])
async def test_probes_and_metrics_ignore_host_origin_and_token(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=TOKEN)
    monkeypatch.setattr("bunkerweb_mcp.main.httpx.AsyncClient", _UnreachableUpstream)
    async with _client(app, host="10.1.2.3:8080") as client:
        response = await client.get(path, headers={"origin": "http://evil.example"})
    assert response.status_code in {200, 503}
    assert response.status_code != 421
