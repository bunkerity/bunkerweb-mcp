import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
import pytest_asyncio
from asgi import WebSocketSession
from httpx import ASGITransport, AsyncClient
from starlette.websockets import WebSocketDisconnect

from bunkerweb_mcp.exceptions import ToolExecutionError, ToolValidationError
from bunkerweb_mcp.main import create_app
from bunkerweb_mcp.redaction import RedactionPolicy


class StubSettings(SimpleNamespace):
    log_level: str = "INFO"
    websocket_token: str | None = "secret"
    bunkerweb_base_url: str = "http://testserver"
    bunkerweb_api_token: str | None = None
    request_timeout_seconds: float = 1.0
    max_retries: int = 1
    retry_backoff_initial: float = 0.1
    retry_backoff_max: float = 0.1
    rate_limit_enabled: bool = False
    bunkerweb_logs_path: Path | None = None
    mcp_enable_dns_rebinding_protection: bool = True
    mcp_allowed_hosts: str = "testserver"
    mcp_allowed_origins: str = "http://testserver"
    redact_secrets: bool = False
    redact_pattern: str | None = None
    read_only: bool = False
    allow_unauthenticated: bool = False
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    public_url: str | None = None
    confirm_destructive: bool = False
    state_key: str | None = None

    def get_websocket_token(self) -> str | None:
        """Get WebSocket token value for testing."""
        return self.websocket_token

    def get_api_token(self) -> str | None:
        """Get API token value for testing."""
        return self.bunkerweb_api_token

    def get_read_token(self) -> str | None:
        """No read-only token in these tests."""
        return None

    rate_limit_tools: str = "30/minute"
    rate_limit_rpc: str = "100/minute"
    rate_limit_ws: str = "500/minute"
    rate_limit_mcp: str = "120/minute"
    cache_enabled: bool = False


class StubParamsModel:
    """Stub params model for testing."""

    @staticmethod
    def model_json_schema():
        return {}


class StubTools:
    def __init__(self) -> None:
        self.handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.client: StubClient | None = None
        self.prompts: dict[str, str] = {}
        self.redaction: RedactionPolicy | None = None

    def list_descriptors(self) -> list[dict[str, Any]]:
        return [
            {
                "name": name,
                "description": "",
                "input_schema": {},
                **({"prompt": self.prompts[name]} if name in self.prompts else {}),
            }
            for name in sorted(self.handlers)
        ]

    def iter_registered(self):
        """Yield metadata for each registered tool."""
        for name in sorted(self.handlers):
            handler = self.handlers[name]
            description = ""
            prompt_text = self.prompts.get(name)
            yield name, StubParamsModel, handler, description, prompt_text

    def get_tool(self, name: str) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None:
        handler = self.handlers.get(name)
        if handler is None:
            return None

        async def wrapper(params: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((name, params))
            return await handler(params)

        return wrapper

    def get_prompt(self, name: str) -> str | None:
        return self.prompts.get(name)


class StubClient:
    def __init__(self, settings: StubSettings) -> None:
        self.settings = settings
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class StubFastMCP:
    """Stub FastMCP server for testing."""

    async def list_tools(self) -> list[Any]:
        return []

    def streamable_http_app(self, **kwargs):
        """Return a stub ASGI app."""
        from fastapi import FastAPI

        stub_app = FastAPI()
        return stub_app


class StubPromptCatalog:
    """Stub prompt catalog for testing."""

    def __init__(self, prompts=None):
        self._prompts = prompts or {}

    def get(self, name: str):
        return self._prompts.get(name)

    def descriptors(self):
        return self._prompts


def _build_stubbed_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    logs_path: Path | None = None,
    token: str | None = "secret",
    redact_secrets: bool = False,
    **overrides: Any,
):
    tools = StubTools()
    settings = StubSettings(**overrides)
    settings.bunkerweb_logs_path = logs_path
    settings.websocket_token = token
    settings.redact_secrets = redact_secrets

    monkeypatch.setattr("bunkerweb_mcp.main.get_settings", lambda: settings)
    monkeypatch.setattr("bunkerweb_mcp.main.BunkerWebClient", lambda settings: StubClient(settings))
    monkeypatch.setattr("bunkerweb_mcp.main.load_catalog", lambda settings: StubPromptCatalog())

    def tools_factory(
        client: StubClient,
        prompt_catalog=None,
        logs_path=None,
        redaction=None,
        read_only=False,
        require_caller=False,
    ) -> StubTools:
        tools.client = client
        tools.redaction = redaction
        if prompt_catalog is not None:
            tools.prompts = prompt_catalog.descriptors()
        return tools

    monkeypatch.setattr("bunkerweb_mcp.main.Tools", tools_factory)

    # Mock the FastMCP server creation
    def stub_create_fastmcp_server(settings, tools):
        return StubFastMCP()

    monkeypatch.setattr("bunkerweb_mcp.main.create_fastmcp_server", stub_create_fastmcp_server)

    app = create_app()
    return app, tools, settings


@pytest.fixture
def app_fixture(monkeypatch: pytest.MonkeyPatch):
    return _build_stubbed_app(monkeypatch)


def test_create_app_disables_redaction_by_default(app_fixture) -> None:
    _, tools, _ = app_fixture
    assert tools.redaction is None


def test_create_app_passes_redaction_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    _, tools, _ = _build_stubbed_app(monkeypatch, redact_secrets=True)
    assert isinstance(tools.redaction, RedactionPolicy)


@pytest_asyncio.fixture
async def async_client(app_fixture):
    app, tools, settings = app_fixture
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, tools, settings


@pytest.mark.asyncio
async def test_list_tools_returns_descriptors(async_client) -> None:
    client, tools, _ = async_client

    async def handler(_: dict[str, Any]) -> dict[str, Any]:
        return {"status": "success"}

    tools.handlers["ping_api"] = handler

    response = await client.get("/tools")

    assert response.status_code == 200
    expected_descriptor = {"name": "ping_api", "description": "", "input_schema": {}}
    if "ping_api" in tools.prompts:
        expected_descriptor["prompt"] = tools.prompts["ping_api"]
    assert response.json() == [expected_descriptor]


@pytest.mark.asyncio
async def test_rpc_invokes_tool(async_client) -> None:
    client, tools, _ = async_client

    async def echo_handler(params: dict[str, Any]) -> dict[str, Any]:
        return {"echo": params}

    tools.handlers["echo"] = echo_handler

    response = await client.post(
        "/rpc",
        headers={"x-mcp-token": "secret"},
        json={"id": "req-1", "tool": "echo", "params": {"value": 1}},
    )

    assert response.status_code == 200
    expected_response = {"id": "req-1", "result": {"echo": {"value": 1}}}
    prompt_value = tools.get_prompt("echo")
    if prompt_value:
        expected_response["prompt"] = prompt_value
    assert response.json() == expected_response
    assert tools.calls == [("echo", {"value": 1})]


@pytest.mark.asyncio
async def test_rpc_missing_tool_field(async_client) -> None:
    client, _, _ = async_client

    response = await client.post(
        "/rpc",
        headers={"x-mcp-token": "secret"},
        json={"id": "req-1"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Missing 'tool' field"


@pytest.mark.asyncio
async def test_rpc_unknown_tool(async_client) -> None:
    client, tools, _ = async_client
    tools.handlers.clear()

    response = await client.post(
        "/rpc",
        headers={"x-mcp-token": "secret"},
        json={"id": "req-1", "tool": "unknown", "params": {}},
    )

    assert response.status_code == 404
    assert "Unknown tool" in response.json()["detail"]


@pytest.mark.asyncio
async def test_rpc_validation_error(async_client) -> None:
    client, tools, _ = async_client

    async def handler(_: dict[str, Any]) -> dict[str, Any]:
        raise ToolValidationError("invalid")

    tools.handlers["validate"] = handler

    response = await client.post(
        "/rpc",
        headers={"x-mcp-token": "secret"},
        json={"id": "req-1", "tool": "validate", "params": {}},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "invalid"


@pytest.mark.asyncio
async def test_rpc_execution_error(async_client) -> None:
    client, tools, _ = async_client

    async def handler(_: dict[str, Any]) -> dict[str, Any]:
        raise ToolExecutionError("boom")

    tools.handlers["fail"] = handler

    response = await client.post(
        "/rpc",
        headers={"x-mcp-token": "secret"},
        json={"id": "req-1", "tool": "fail", "params": {}},
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "boom"


@pytest.mark.asyncio
async def test_rpc_token_mismatch(async_client) -> None:
    client, tools, settings = async_client

    async def handler(_: dict[str, Any]) -> dict[str, Any]:
        return {"status": "success"}

    tools.handlers["echo"] = handler
    settings.websocket_token = "secret"

    response = await client.post(
        "/rpc",
        headers={"x-mcp-token": "wrong"},
        json={"id": "req-1", "tool": "echo", "params": {}},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid MCP token"


def test_logs_require_token_for_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="BUNKERWEB_WEBSOCKET_TOKEN is required"):
        _build_stubbed_app(monkeypatch, logs_path=tmp_path, token=None)


@pytest.mark.asyncio
async def test_logs_protect_streamable_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, _ = _build_stubbed_app(monkeypatch, logs_path=tmp_path)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        denied = await client.get("/mcp/")
        allowed = await client.get("/mcp/", headers={"x-mcp-token": "secret"})

    assert denied.status_code == 401
    assert denied.json()["detail"] == "Invalid MCP token"
    assert allowed.status_code == 404


NON_ASCII_TOKENS = [b"\xff", "é".encode(), b"secret\xff"]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_token", NON_ASCII_TOKENS)
async def test_rpc_non_ascii_token_returns_401(async_client, raw_token: bytes) -> None:
    client, _, settings = async_client
    settings.websocket_token = "secret"

    response = await client.post(
        "/rpc",
        headers=[(b"x-mcp-token", raw_token)],
        json={"id": "req-1", "tool": "echo", "params": {}},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid MCP token"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_token", NON_ASCII_TOKENS)
async def test_mcp_non_ascii_token_returns_401(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_token: bytes
) -> None:
    app, _, _ = _build_stubbed_app(monkeypatch, logs_path=tmp_path)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/mcp/", headers=[(b"x-mcp-token", raw_token)])

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid MCP token"


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["\xff", "é", "secret\xff"])
async def test_websocket_non_ascii_token_rejected(app_fixture, token: str) -> None:
    app, _, settings = app_fixture
    settings.websocket_token = "secret"

    with pytest.raises(WebSocketDisconnect) as exc:
        async with WebSocketSession(app, f"/ws?token={quote(token)}"):
            pass
    assert exc.value.code == 1008


@pytest.mark.asyncio
async def test_websocket_rejects_invalid_token(app_fixture) -> None:
    app, tools, settings = app_fixture
    settings.websocket_token = "secret"

    async def handler(_: dict[str, Any]) -> dict[str, Any]:
        return {"status": "ok"}

    tools.handlers["echo"] = handler

    with pytest.raises(WebSocketDisconnect) as exc:
        async with WebSocketSession(app, "/ws?token=wrong"):
            pass
    assert exc.value.code == 1008


@pytest.mark.asyncio
async def test_websocket_executes_tool(app_fixture) -> None:
    app, tools, settings = app_fixture
    settings.websocket_token = "secret"

    async def handler(params: dict[str, Any]) -> dict[str, Any]:
        return {"ok": params.get("value")}

    tools.handlers["echo"] = handler

    async with WebSocketSession(app, "/ws?token=secret") as ws:
        await ws.send_text(json.dumps({"id": "req-1", "tool": "echo", "params": {"value": 42}}))
        message = json.loads(await ws.receive_text())
        assert message == {"id": "req-1", "result": {"ok": 42}}


@pytest.mark.asyncio
async def test_websocket_handles_unknown_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    app, tools, _ = _build_stubbed_app(monkeypatch, token=None, allow_unauthenticated=True)
    tools.handlers.clear()

    async with WebSocketSession(app, "/ws") as ws:
        await ws.send_text(json.dumps({"id": "req-1", "tool": "missing", "params": {}}))
        message = json.loads(await ws.receive_text())
        assert message["error"]["code"] == "unknown_tool"


@pytest.mark.asyncio
async def test_ws_rate_limit_follows_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _, _ = _build_stubbed_app(
        monkeypatch,
        token=None,
        allow_unauthenticated=True,
        rate_limit_enabled=True,
        rate_limit_ws="2/minute",
    )

    async with WebSocketSession(app, "/ws") as ws:
        replies = []
        for index in range(3):
            await ws.send_text(json.dumps({"id": index, "tool": "missing", "params": {}}))
            replies.append(json.loads(await ws.receive_text()))

    assert [r["error"]["code"] for r in replies] == [
        "unknown_tool",
        "unknown_tool",
        "rate_limit_exceeded",
    ]
    assert replies[2]["error"]["message"] == "Rate limit exceeded: max 2 messages per 60s"


def test_invalid_ws_rate_limit_names_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="RATE_LIMIT_WS"):
        _build_stubbed_app(monkeypatch, rate_limit_ws="often")
