"""Who is calling and may they write: callers, the read token, the call log and the /mcp limit."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from asgi import WebSocketSession
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY

from bunkerweb_mcp.cli import run_stdio
from bunkerweb_mcp.config import Settings, get_settings
from bunkerweb_mcp.exceptions import BunkerWebError
from bunkerweb_mcp.main import create_app
from bunkerweb_mcp.search_client import SearchClient
from bunkerweb_mcp.tools import Tools
from bunkerweb_mcp.tools.registry import TOOL_EFFECTS
from bunkerweb_mcp.utils.logging import JsonFormatter

FULL = "full-token-7f3a"
READ = "read-token-9c1e"
MARKER = "marker-argument-51d2"
MODERN = "2026-07-28"
LEGACY = "2025-11-25"
TRANSPORTS = ("mcp-modern", "mcp-legacy", "rpc", "ws")
SEARCH = "search_bunkerweb_docs"
LOG_TOOLS = {"list_logs", "read_log"}

_FILE = {"filename": "a.conf", "content_base64": "YQ=="}
_CONFIG = {"type": "http", "name": "a"}
_CACHE = {"plugin": "p", "job_name": "j", "file_name": "f"}
# Valid arguments for every tool that exists.
ARGS: dict[str, dict[str, Any]] = {
    "create_api_token": {},
    "ping_api": {},
    "diagnose_bunkerweb": {},
    "list_instances": {},
    "ping_instances": {},
    "stop_instances": {"all": True},
    "get_instance": {"hostname": "bw"},
    "create_instance": {"hostname": "bw"},
    "update_instance": {"hostname": "bw", "name": "n"},
    "delete_instances": {"instances": ["bw"]},
    "reload_instances": {"all": True},
    "list_bans": {},
    "ban_ips": {"bans": [{"ip": "192.0.2.1"}]},
    "unban_ips": {"bans": [{"ip": "192.0.2.1"}]},
    "list_services": {},
    "get_service": {"service": "a.example"},
    "create_service": {"server_name": "a.example"},
    "update_service": {"service": "a.example", "is_draft": True},
    "delete_service": {"service": "a.example"},
    "get_global_config": {},
    "update_global_config": {"config": {"USE_ANTIBOT": "no"}},
    "list_configs": {},
    "get_config": _CONFIG,
    "create_config": {**_CONFIG, "data": "x"},
    "update_config": {**_CONFIG, "data": "x"},
    "delete_configs": {"configs": [_CONFIG]},
    "create_configs_from_files": {"config_type": "http", "files": [_FILE]},
    "update_config_from_file": {**_CONFIG, "file": _FILE},
    "list_plugins": {},
    "install_plugins": {"files": [_FILE]},
    "uninstall_plugin": {"plugin_id": "p"},
    "list_cache_files": {},
    "delete_cache_files": {"files": [_CACHE]},
    "get_cache_file": {**_CACHE, "service": "a.example"},
    "list_jobs": {},
    "run_jobs": {"jobs": [{"plugin": "p"}]},
    "list_logs": {},
    "read_log": {"source": "api.log"},
    SEARCH: {"query": "antibot"},
}
READ_TOOLS = sorted(name for name, effect in TOOL_EFFECTS.items() if effect.read_only)
WRITE_TOOLS = sorted(name for name, effect in TOOL_EFFECTS.items() if not effect.read_only)


class _Response(SimpleNamespace):
    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        return {"status": "success", "data": {}}


class FakeBunkerWeb:
    """Record every client method a handler reaches."""

    base_url = "http://bunkerweb.test"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.error: Exception | None = None

    async def close(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        async def method(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            await asyncio.sleep(0)
            if self.error is not None:
                raise self.error
            return {"status": "success"} if name == "fetch_cache_file" else _Response()

        return method


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.setFormatter(JsonFormatter())
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    def tool_calls(self) -> list[dict[str, Any]]:
        records = [json.loads(line) for line in self.lines]
        return [r["metrics"] for r in records if r["message"] == "tool_call"]


@pytest.fixture(autouse=True)
def no_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Read handlers call ``get_settings`` themselves."""
    for name in (
        "BUNKERWEB_WEBSOCKET_TOKEN",
        "MCP_READ_TOKEN",
        "MCP_ALLOW_UNAUTHENTICATED",
        "MCP_READ_ONLY",
        "BUNKERWEB_LOGS_PATH",
        "BUNKERWEB_REDACT_SECRETS",
        "RATE_LIMIT_ENABLED",
        "RATE_LIMIT_MCP",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CACHE_ENABLED", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _build(monkeypatch: pytest.MonkeyPatch, **env: Any) -> tuple[FastAPI, FakeBunkerWeb]:
    values: dict[str, Any] = {"SEARCH_MODE": "disabled", "CACHE_ENABLED": False, **env}
    settings = Settings(_env_file=None, **values)  # type: ignore[call-arg]
    upstream = FakeBunkerWeb()
    monkeypatch.setattr("bunkerweb_mcp.main.get_settings", lambda: settings)
    monkeypatch.setattr("bunkerweb_mcp.main.BunkerWebClient", lambda settings: upstream)
    return create_app(), upstream


def _build_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **env: Any
) -> tuple[FastAPI, FakeBunkerWeb]:
    """Both tokens, the log tools and the search tool: everything that can be registered."""
    (tmp_path / "api.log").write_text("ready\n")

    async def search(self: SearchClient, **kwargs: Any) -> list[Any]:
        upstream.calls.append("search")
        return []

    monkeypatch.setattr(SearchClient, "search", search)
    app, upstream = _build(
        monkeypatch,
        **{
            "BUNKERWEB_WEBSOCKET_TOKEN": FULL,
            "MCP_READ_TOKEN": READ,
            "BUNKERWEB_LOGS_PATH": tmp_path,
            "SEARCH_MODE": "remote",
            **env,
        },
    )
    return app, upstream


@pytest.fixture
def capture() -> Iterator[_Capture]:
    handler = _Capture()
    yield handler
    logging.getLogger().removeHandler(handler)


def _listen(capture: _Capture) -> None:
    """Attach after ``create_app``, which replaces the root handlers."""
    logging.getLogger().addHandler(capture)


@asynccontextmanager
async def _http(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as client,
    ):
        yield client


def _bearer(token: str | None) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"} if token else {}


async def _mcp(
    client: AsyncClient,
    method: str,
    params: dict[str, Any],
    token: str | None,
    version: str = MODERN,
) -> Any:
    headers = {
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": version,
        **_bearer(token),
    }
    if version == MODERN:
        params = {
            **params,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": MODERN,
                "io.modelcontextprotocol/clientInfo": {"name": "callers", "version": "0"},
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        }
        headers["mcp-method"] = method
        if "name" in params:
            headers["mcp-name"] = params["name"]
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return await client.post("/mcp/", json=body, headers=headers)


async def _call(
    app: FastAPI,
    client: AsyncClient,
    transport: str,
    tool: str,
    params: dict[str, Any],
    token: str | None,
) -> tuple[str, str]:
    """Call a tool and return (outcome as the endpoint reports it, raw answer)."""
    if transport == "rpc":
        response = await client.post(
            "/rpc", json={"tool": tool, "params": params}, headers=_bearer(token)
        )
        codes = {200: "success", 400: "validation_error", 403: "forbidden", 404: "unknown_tool"}
        codes[502] = "execution_error"
        return codes.get(response.status_code, str(response.status_code)), response.text
    if transport == "ws":
        async with WebSocketSession(app, "/ws", host="localhost", headers=_bearer(token)) as ws:
            await ws.send_json({"id": "1", "tool": tool, "params": params})
            text = await ws.receive_text()
        reply = json.loads(text)
        return reply["error"]["code"] if "error" in reply else "success", text
    version = MODERN if transport == "mcp-modern" else LEGACY
    call = {"name": tool, "arguments": params}
    response = await _mcp(client, "tools/call", call, token, version)
    if response.status_code != 200 or "result" not in response.json():
        return str(response.status_code), response.text
    if not response.json()["result"].get("isError"):
        return "success", response.text
    return ("forbidden" if "read-only" in response.text else "error"), response.text


async def _listed(client: AsyncClient, token: str | None, version: str = MODERN) -> set[str]:
    response = await _mcp(client, "tools/list", {}, token, version)
    assert response.status_code == 200, response.text
    return {tool["name"] for tool in response.json()["result"]["tools"]}


# --- The write matrix -------------------------------------------------------------------------


def test_the_argument_table_covers_every_tool() -> None:
    assert set(ARGS) == set(TOOL_EFFECTS)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_no_write_tool_runs_for_a_reader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transport: str
) -> None:
    app, upstream = _build_all(monkeypatch, tmp_path)
    outcomes = {}
    async with _http(app) as client:
        for tool in WRITE_TOOLS:
            outcomes[tool], answer = await _call(app, client, transport, tool, ARGS[tool], READ)
            assert "Hint:" not in answer
    assert outcomes == dict.fromkeys(WRITE_TOOLS, "forbidden")
    assert upstream.calls == []


async def _assert_runs(
    app: FastAPI,
    upstream: FakeBunkerWeb,
    transport: str,
    tools: list[str],
    token: str,
) -> None:
    async with _http(app) as client:
        for tool in tools:
            upstream.calls.clear()
            outcome, answer = await _call(app, client, transport, tool, ARGS[tool], token)
            if tool == SEARCH and transport == "ws":
                # /ws serves registry tools only.
                assert outcome == "unknown_tool"
            elif tool in LOG_TOOLS:
                assert outcome == "success", (tool, answer)
            else:
                # The handler reached BunkerWeb; the fake's empty answer may still fail it.
                assert upstream.calls, (tool, outcome, answer)
                assert outcome not in {"forbidden", "unknown_tool", "401"}, (tool, answer)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_reader_runs_every_read_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transport: str
) -> None:
    app, upstream = _build_all(monkeypatch, tmp_path)
    await _assert_runs(app, upstream, transport, READ_TOOLS, READ)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_full_token_runs_every_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transport: str
) -> None:
    app, upstream = _build_all(monkeypatch, tmp_path)
    await _assert_runs(app, upstream, transport, sorted(ARGS), FULL)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "transport"),
    [("ping_api", t) for t in TRANSPORTS] + [(SEARCH, "rpc"), (SEARCH, "mcp-modern")],
)
async def test_unknown_effect_is_a_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool: str, transport: str
) -> None:
    monkeypatch.delitem(TOOL_EFFECTS, tool)
    app, upstream = _build_all(monkeypatch, tmp_path)
    async with _http(app) as client:
        outcome, _ = await _call(app, client, transport, tool, ARGS[tool], READ)
        assert tool not in await _listed(client, READ)
    # A tool registered on the SDK alone has no read-only message on /mcp, only a tool error.
    assert outcome in ({"forbidden", "error"} if tool == SEARCH else {"forbidden"})
    assert upstream.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [MODERN, LEGACY])
async def test_tools_list_per_caller(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, version: str
) -> None:
    app, _ = _build_all(monkeypatch, tmp_path)
    async with _http(app) as client:
        lists = await asyncio.gather(
            *(_listed(client, READ if i % 2 else FULL, version) for i in range(40))
        )
    assert all(names == set(READ_TOOLS) for names in lists[1::2])
    assert all(names == set(ARGS) for names in lists[0::2])


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_concurrent_callers_keep_their_own_rights(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transport: str
) -> None:
    app, upstream = _build_all(monkeypatch, tmp_path)
    async with _http(app) as client:
        results = await asyncio.gather(
            *(
                _call(app, client, transport, "run_jobs", ARGS["run_jobs"], READ if i % 2 else FULL)
                for i in range(40)
            )
        )
    assert {outcome for outcome, _ in results[1::2]} == {"forbidden"}
    assert "forbidden" not in {outcome for outcome, _ in results[0::2]}
    assert upstream.calls.count("run_jobs") == 20


@pytest.mark.asyncio
async def test_missing_caller_refuses_writes() -> None:
    from bunkerweb_mcp.exceptions import ToolForbiddenError

    upstream = FakeBunkerWeb()
    http_tools = Tools(upstream, require_caller=True)  # type: ignore[arg-type]
    delete = http_tools.get_tool("delete_service")
    assert delete is not None
    with pytest.raises(ToolForbiddenError, match="read-only"):
        await delete(ARGS["delete_service"])
    assert upstream.calls == []

    stdio = Tools(upstream).get_tool("run_jobs")  # type: ignore[arg-type]
    assert stdio is not None
    await stdio(ARGS["run_jobs"])
    assert upstream.calls == ["run_jobs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_caller_does_not_leak(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, transport: str
) -> None:
    from bunkerweb_mcp.auth import current_caller

    app, upstream = _build_all(monkeypatch, tmp_path)
    async with _http(app) as client:
        await _call(app, client, transport, "run_jobs", ARGS["run_jobs"], FULL)
    assert upstream.calls == ["run_jobs"]
    assert current_caller.get() is None


@pytest.mark.asyncio
async def test_full_token_wins_over_the_read_token_and_principals_differ() -> None:
    from starlette.datastructures import Headers

    from bunkerweb_mcp.auth import Authenticator

    auth = Authenticator(full_token=FULL, read_token=READ, read_only=False)
    both = Headers({"authorization": f"Bearer {READ}", "x-mcp-token": FULL})
    writer = await auth.authenticate(both)
    reader = await auth.authenticate(Headers(_bearer(READ)))
    assert (writer.name, writer.can_write) == ("full-token", True)
    assert (reader.name, reader.can_write) == ("read-token", False)
    assert reader.principal() != writer.principal()
    assert reader.principal() == (await auth.authenticate(Headers(_bearer(READ)))).principal()


# --- Start-up ---------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env", "no_token", "reader", "writer"),
    [
        ({"BUNKERWEB_WEBSOCKET_TOKEN": FULL}, "401", "401", "success"),
        ({"MCP_READ_TOKEN": READ}, "401", "forbidden", "401"),
        ({"BUNKERWEB_WEBSOCKET_TOKEN": "", "MCP_READ_TOKEN": READ}, "401", "forbidden", "401"),
        ({"BUNKERWEB_WEBSOCKET_TOKEN": FULL, "MCP_READ_TOKEN": ""}, "401", "401", "success"),
        ({"MCP_ALLOW_UNAUTHENTICATED": True}, "success", "success", "success"),
    ],
    ids=["full", "read", "empty-full", "empty-read", "unauthenticated"],
)
async def test_startup_and_who_may_write(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, Any],
    no_token: str,
    reader: str,
    writer: str,
) -> None:
    app, _ = _build(monkeypatch, **env)
    async with _http(app) as client:
        for token, expected in ((None, no_token), (READ, reader), (FULL, writer)):
            outcome, _ = await _call(app, client, "rpc", "run_jobs", ARGS["run_jobs"], token)
            assert outcome == expected, token


@pytest.mark.asyncio
async def test_read_only_without_a_token_starts_and_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _build(monkeypatch, MCP_READ_ONLY=True)
    async with _http(app) as client:
        assert (await _call(app, client, "rpc", "ping_api", {}, None))[0] == "success"


@pytest.mark.parametrize(
    "env",
    [{}, {"BUNKERWEB_WEBSOCKET_TOKEN": "", "MCP_READ_TOKEN": ""}],
    ids=["nothing", "empty"],
)
def test_nothing_configured_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, Any]
) -> None:
    with pytest.raises(RuntimeError, match="Refusing to start"):
        _build(monkeypatch, **env)


def test_equal_tokens_refuse_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError) as exc:
        _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL, MCP_READ_TOKEN=FULL)
    message = str(exc.value)
    assert "BUNKERWEB_WEBSOCKET_TOKEN" in message
    assert "MCP_READ_TOKEN" in message
    assert FULL not in message


def test_logs_path_starts_with_the_read_token_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _build(monkeypatch, MCP_READ_TOKEN=READ, BUNKERWEB_LOGS_PATH=tmp_path)


def test_logs_path_without_a_token_refuses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="BUNKERWEB_WEBSOCKET_TOKEN is required"):
        _build(monkeypatch, BUNKERWEB_LOGS_PATH=tmp_path, MCP_READ_ONLY=True)


@pytest.mark.asyncio
async def test_read_only_server_has_no_write_tool_for_the_full_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, upstream = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL, MCP_READ_ONLY=True)
    async with _http(app) as client:
        assert not await _listed(client, FULL) & set(WRITE_TOOLS)
        outcome, _ = await _call(app, client, "rpc", "run_jobs", ARGS["run_jobs"], FULL)
    assert outcome == "unknown_tool"
    assert upstream.calls == []


@pytest.mark.asyncio
async def test_instructions_say_that_missing_write_tools_are_the_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentence = "Write tools that are not in the list are not available to this caller."
    writable, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL)
    read_only, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL, MCP_READ_ONLY=True)
    assert sentence in writable.state.fastmcp.instructions
    assert sentence not in read_only.state.fastmcp.instructions
    assert len(writable.state.fastmcp.instructions) <= 4096


# --- The call log and the metric --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize(
    ("tool", "params", "token", "outcome"),
    [
        ("ban_ips", {"bans": [{"ip": "192.0.2.1", "reason": MARKER}]}, FULL, "success"),
        # Wrong type: on /mcp the SDK's schema refuses it before any of our code.
        ("create_api_token", {"password": [MARKER]}, FULL, "validation_error"),
        # Right types: only our model refuses it.
        ("stop_instances", {"hostname": MARKER, "all": True}, FULL, "validation_error"),
        ("get_service", {"service": MARKER}, READ, "execution_error"),
        ("delete_service", {"service": MARKER}, READ, "forbidden"),
    ],
    ids=["success", "schema", "model", "execution", "forbidden"],
)
async def test_one_log_line_for_each_call(
    monkeypatch: pytest.MonkeyPatch,
    capture: _Capture,
    transport: str,
    tool: str,
    params: dict[str, Any],
    token: str,
    outcome: str,
) -> None:
    app, upstream = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL, MCP_READ_TOKEN=READ)
    if outcome == "execution_error":
        upstream.error = BunkerWebError("boom", status=500)
    _listen(capture)
    async with _http(app) as client:
        await _call(app, client, transport, tool, params, token)
    (record,) = capture.tool_calls()
    assert record.pop("duration_seconds", "missing") != "missing"
    assert record == {
        "tool": tool,
        "outcome": outcome,
        "caller": "full-token" if token == FULL else "read-token",
        "source": "token",
    }
    for secret in (FULL, READ, MARKER):
        assert not [line for line in capture.lines if secret in line]


def _statuses(tool: str) -> dict[str, float]:
    return {
        status: REGISTRY.get_sample_value(
            "mcp_tool_calls_total", {"tool_name": tool, "status": status}
        )
        or 0.0
        for status in ("success", "validation_error", "execution_error", "forbidden")
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_refused_write_counts_as_forbidden_only(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    app, _ = _build(monkeypatch, MCP_READ_TOKEN=READ)
    before = _statuses("delete_service")
    async with _http(app) as client:
        await _call(app, client, transport, "delete_service", ARGS["delete_service"], READ)
    after = _statuses("delete_service")
    assert {s: after[s] - before[s] for s in after if after[s] != before[s]} == {"forbidden": 1}


# --- /mcp rate limit --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env", "token", "first"),
    [
        ({"BUNKERWEB_WEBSOCKET_TOKEN": FULL}, FULL, 200),
        ({"BUNKERWEB_WEBSOCKET_TOKEN": FULL}, "wrong", 401),
        ({"MCP_ALLOW_UNAUTHENTICATED": True}, None, 200),
    ],
    ids=["right-token", "wrong-token", "no-token-configured"],
)
async def test_mcp_rate_limit(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, Any], token: str | None, first: int
) -> None:
    app, _ = _build(monkeypatch, RATE_LIMIT_ENABLED=True, RATE_LIMIT_MCP="2/minute", **env)
    async with _http(app) as client:
        responses = [await _mcp(client, "tools/list", {}, token) for _ in range(3)]
    assert [r.status_code for r in responses] == [first, first, 429]
    assert responses[2].headers["retry-after"] == "60"


@pytest.mark.asyncio
async def test_mcp_has_no_limit_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL, RATE_LIMIT_MCP="1/minute")
    async with _http(app) as client:
        responses = [await _mcp(client, "tools/list", {}, FULL) for _ in range(3)]
    assert [r.status_code for r in responses] == [200, 200, 200]


def test_bad_mcp_rate_limit_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="RATE_LIMIT_MCP"):
        _build(
            monkeypatch,
            BUNKERWEB_WEBSOCKET_TOKEN=FULL,
            RATE_LIMIT_ENABLED=True,
            RATE_LIMIT_MCP="soon",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["mcp", "rpc"])
async def test_refused_callers_do_not_use_up_the_limit_of_accepted_ones(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    limit = {f"RATE_LIMIT_{endpoint.upper()}": "2/minute"}
    app, _ = _build(monkeypatch, RATE_LIMIT_ENABLED=True, BUNKERWEB_WEBSOCKET_TOKEN=FULL, **limit)
    async with _http(app) as client:

        async def send(token: str | None, **headers: str) -> int:
            if endpoint == "mcp":
                return (await _mcp(client, "tools/list", {}, token)).status_code
            body = {"tool": "ping_api"}
            headers = {**_bearer(token), **headers}
            return (await client.post("/rpc", json=body, headers=headers)).status_code

        refused = [await send(None) for _ in range(3)]
        accepted = [await send(FULL) for _ in range(3)]
        if endpoint == "rpc":
            # A foreign Origin is a refusal too.
            assert await send(FULL, origin="http://evil.example") == 429

    assert refused == [401, 401, 429]
    assert accepted == [200, 200, 429]


_TOKEN_NAMES = ["BUNKERWEB_WEBSOCKET_TOKEN", "MCP_READ_TOKEN"]
_BLANKS = [" ", "  \n", "\t", "\r\n", "\x0b\x0c", "\u00a0", "\u2003\u3000"]


def _start_as_packaged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: dict[str, str]
) -> None:
    """Start the app from the environment, with the defaults of the Linux unit."""
    monkeypatch.chdir(tmp_path)  # no .env file
    monkeypatch.delenv("MCP_ALLOW_UNAUTHENTICATED", raising=False)
    for name, value in {"MCP_READ_ONLY": "true", "SEARCH_MODE": "disabled", **env}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    try:
        create_app()
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("blank", _BLANKS, ids=ascii)
@pytest.mark.parametrize("name", _TOKEN_NAMES)
def test_a_blank_token_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, blank: str
) -> None:
    with pytest.raises(ValueError, match=f"{name} holds only white space"):
        _start_as_packaged(monkeypatch, tmp_path, {name: blank})


@pytest.mark.parametrize(
    "credential",
    [
        {"BUNKERWEB_WEBSOCKET_TOKEN": FULL},
        {"MCP_READ_TOKEN": READ},
        {
            "MCP_OIDC_ISSUER": "https://id.example.com",
            "MCP_OIDC_AUDIENCE": "bunkerweb-mcp",
            "MCP_PUBLIC_URL": "https://mcp.example.com/mcp",
        },
    ],
    ids=["full-token", "read-token", "oidc"],
)
@pytest.mark.parametrize("name", _TOKEN_NAMES)
def test_a_blank_token_next_to_a_credential_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, credential: dict[str, str]
) -> None:
    with pytest.raises(ValueError, match=f"{name} holds only white space"):
        _start_as_packaged(monkeypatch, tmp_path, {**credential, name: " "})


@pytest.mark.parametrize("name", _TOKEN_NAMES)
def test_an_empty_token_is_unset(name: str) -> None:
    settings = Settings(_env_file=None, **{name: ""})  # type: ignore[call-arg]
    assert settings.get_websocket_token() is None
    assert settings.get_read_token() is None


@pytest.mark.parametrize("blank", _BLANKS, ids=ascii)
@pytest.mark.parametrize(
    "others",
    [
        {},
        {"MCP_OIDC_AUDIENCE": "bunkerweb-mcp", "MCP_PUBLIC_URL": "https://mcp.example.com/mcp"},
        {"BUNKERWEB_WEBSOCKET_TOKEN": FULL},
    ],
    ids=["alone", "complete", "next-to-token"],
)
def test_a_blank_oidc_issuer_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, others: dict[str, str], blank: str
) -> None:
    with pytest.raises(RuntimeError, match="MCP_OIDC_ISSUER"):
        _start_as_packaged(monkeypatch, tmp_path, {**others, "MCP_OIDC_ISSUER": blank})


@pytest.mark.parametrize("name", _TOKEN_NAMES)
@pytest.mark.asyncio
async def test_a_blank_token_stops_stdio_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(name, " ")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match=f"{name} holds only white space"):
            await run_stdio()
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(("full", "read"), [(FULL, f"{FULL}\n"), (f" {FULL}\n", FULL)])
def test_tokens_differing_only_in_spaces_are_the_same(
    monkeypatch: pytest.MonkeyPatch, full: str, read: str
) -> None:
    with pytest.raises(RuntimeError, match="must differ"):
        _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=full, MCP_READ_TOKEN=read)


@pytest.mark.asyncio
async def test_a_token_read_from_a_file_with_a_line_end_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=f"{FULL}\n")
    async with _http(app) as client:
        assert (await _mcp(client, "tools/list", {}, FULL)).status_code == 200


# --- BW-3376 ----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["rpc", "ws"])
async def test_argument_errors_name_the_field_and_not_the_value(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL)
    async with _http(app) as client:
        outcome, answer = await _call(
            app, client, transport, "create_api_token", {"password": [MARKER]}, FULL
        )
    assert outcome == "validation_error"
    assert "password: Input should be a valid string" in answer
    assert MARKER not in answer
