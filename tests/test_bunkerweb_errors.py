"""What a caller learns when BunkerWeb fails, and how often a request reaches it.

BunkerWeb is an ``httpx.MockTransport``; the server is driven over ``/mcp``, ``/rpc``, ``/ws``
and stdio. The 502 bodies are those of BunkerWeb 1.6 (``api/app/routers/instances.py``).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from asgi import WebSocketSession
from fastapi import FastAPI
from mcp import Client

from bunkerweb_mcp.cache import cache
from bunkerweb_mcp.client import BunkerWebClient
from bunkerweb_mcp.config import Settings, get_settings
from bunkerweb_mcp.main import create_app
from bunkerweb_mcp.mcp_adapter import create_fastmcp_server
from bunkerweb_mcp.redaction import policy_from_settings
from bunkerweb_mcp.tools import Tools
from bunkerweb_mcp.utils.logging import JsonFormatter

pytestmark = pytest.mark.asyncio

AsyncHTTPClient = httpx.AsyncClient
PASSWORD = "pw-7f3a9c"
TRANSPORTS = ["mcp", "rpc", "ws", "stdio"]
MAYBE = (
    "Hint: the change may have been applied, fully or in part; "
    "read the current state before trying again."
)
DIAGNOSE = "Hint: run diagnose_bunkerweb to check the API, authentication and instances."
NO_ANSWER = "BunkerWeb's API could not be reached or did not answer in time."
DELETE = ("delete_service", {"service": "app.example.com"})

# BunkerWeb's own 502 bodies: a map of instances for ping, a bare status for stop.
PING_PARTLY = {
    "bw-ok": {"status": "success", "msg": "pong"},
    "bw-bad": {"status": "error", "msg": "nginx is not running"},
}
STOP_FAILED = {"status": "error"}

Upstream = Callable[[httpx.Request], httpx.Response]


def _answer(code: int, body: Any = None) -> Upstream:
    body = {"status": "error", "message": "internal error"} if body is None else body
    return lambda request: httpx.Response(code, json=body)


def _fail(error: type[httpx.RequestError]) -> Upstream:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error(f"boom at {request.url}", request=request)

    return fail


class Counted:
    """An upstream that remembers what it received."""

    def __init__(self, upstream: Upstream) -> None:
        self.upstream = upstream
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.upstream(request)


@pytest_asyncio.fixture(autouse=True)
async def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    monkeypatch.setenv("CACHE_ENABLED", "false")
    get_settings.cache_clear()
    await cache.clear()
    yield
    get_settings.cache_clear()


def _settings(**env: Any) -> Settings:
    values: dict[str, Any] = {
        "BUNKERWEB_BASE_URL": f"https://admin:{PASSWORD}@bunkerweb.test",
        "BUNKERWEB_LOG_LEVEL": "DEBUG",
        "BUNKERWEB_MAX_RETRIES": 3,
        "BUNKERWEB_RETRY_BACKOFF_INITIAL": 0.0001,
        "BUNKERWEB_RETRY_BACKOFF_MAX": 0.0001,
        "SEARCH_MODE": "disabled",
        "MCP_ALLOW_UNAUTHENTICATED": True,
        "RATE_LIMIT_ENABLED": False,
        **env,
    }
    return Settings(_env_file=None, **values)


def _bunkerweb(settings: Settings, upstream: Upstream) -> BunkerWebClient:
    """The client as the server builds it, with only its transport replaced."""
    client = BunkerWebClient(settings=settings)
    client.client._transport = httpx.MockTransport(upstream)
    client.client._mounts = {}  # proxies from the environment
    return client


def _app(monkeypatch: pytest.MonkeyPatch, upstream: Upstream, **env: Any) -> FastAPI:
    settings = _settings(**env)
    monkeypatch.setattr("bunkerweb_mcp.main.get_settings", lambda: settings)
    monkeypatch.setattr(
        "bunkerweb_mcp.main.BunkerWebClient", lambda settings: _bunkerweb(settings, upstream)
    )
    return create_app()


@pytest.fixture
def logs() -> Iterator[Callable[[], str]]:
    """Every log line, tracebacks included, formatted as the server writes it.

    Call it after the app is built: ``configure_logging`` drops the root handlers.
    """
    sink = io.StringIO()
    handler = logging.StreamHandler(sink)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    level = root.level

    def attach() -> str:
        if handler not in root.handlers:
            root.addHandler(handler)
            root.setLevel(logging.DEBUG)
        return sink.getvalue()

    yield attach
    root.removeHandler(handler)
    root.setLevel(level)


@asynccontextmanager
async def _running(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        AsyncHTTPClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client,
    ):
        yield client


async def _call(
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
    tool: str,
    params: dict[str, Any],
    upstream: Upstream,
    logs: Callable[[], str] | None = None,
    **env: Any,
) -> str:
    """Run one tool and return the error text its caller sees."""
    if transport == "stdio":
        settings = _settings(**env)
        tools = Tools(_bunkerweb(settings, upstream), redaction=policy_from_settings(settings))
        server = create_fastmcp_server(settings, tools)
        if logs:
            logs()
        async with Client(server) as client:
            result = await client.call_tool(tool, params)
        assert result.is_error
        return str(result.content[0].text)
    app = _app(monkeypatch, upstream, **env)
    if logs:
        logs()
    async with _running(app) as client:
        if transport == "rpc":
            answer = await client.post("/rpc", json={"tool": tool, "params": params})
            assert answer.status_code == 502, answer.text
            return str(answer.json()["detail"])
        if transport == "ws":
            async with WebSocketSession(app, "/ws", host="localhost") as ws:
                await ws.send_json({"id": "1", "tool": tool, "params": params})
                error = (await ws.receive_json())["error"]
            assert error["code"] == "execution_error"
            return str(error["message"])
        response = await client.post(
            "/mcp/",
            headers={"accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": params},
            },
        )
        result = response.json()["result"]
        assert result["isError"]
        return str(result["content"][0]["text"])


# --- How often a request is sent ---------------------------------------------------------------


async def _sent(method: str, path: str, upstream: Upstream) -> int:
    counted = Counted(upstream)
    client = _bunkerweb(_settings(), counted)
    with pytest.raises(Exception):  # noqa: B017 - the count is the subject
        await client._request(method, path)
    await client.close()
    return len(counted.requests)


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
@pytest.mark.parametrize(
    "upstream",
    [
        _answer(500),
        _answer(502),
        _answer(503),
        _fail(httpx.ReadTimeout),
        _fail(httpx.WriteTimeout),
        _fail(httpx.ReadError),
        _fail(httpx.RemoteProtocolError),
    ],
    ids=["500", "502", "503", "read-timeout", "write-timeout", "read-error", "protocol"],
)
async def test_a_write_that_may_have_arrived_is_sent_once(method: str, upstream: Upstream) -> None:
    assert await _sent(method, "/services", upstream) == 1


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
@pytest.mark.parametrize(
    "error", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout], ids=lambda e: e.__name__
)
async def test_a_request_that_never_left_is_retried(
    method: str, error: type[httpx.RequestError]
) -> None:
    assert await _sent(method, "/services", _fail(error)) == 3


@pytest.mark.parametrize(
    "upstream", [_answer(502), _fail(httpx.ReadTimeout)], ids=["502", "read-timeout"]
)
async def test_reads_and_the_token_login_keep_their_retries(upstream: Upstream) -> None:
    assert await _sent("GET", "/instances", upstream) == 3
    assert await _sent("POST", "/auth", upstream) == 3


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_write_tool_with_a_502_sends_one_request(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    upstream = Counted(_answer(502))

    message = await _call(monkeypatch, transport, *DELETE, upstream)

    assert [(r.method, r.url.path) for r in upstream.requests] == [
        ("DELETE", "/services/app.example.com")
    ]
    assert "BunkerWeb answered 502: internal error" in message
    assert message.endswith(MAYBE)


# --- What the caller is told -------------------------------------------------------------------


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_read_tool_with_a_502_is_told_to_diagnose(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    message = await _call(monkeypatch, transport, "list_instances", {}, _answer(502))

    assert "BunkerWeb answered 502: internal error" in message
    assert MAYBE not in message
    assert (DIAGNOSE in message) == (transport in ("mcp", "stdio"))


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_partly_failed_ping_names_the_instances(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    message = await _call(monkeypatch, transport, "ping_instances", {}, _answer(502, PING_PARTLY))

    assert (
        "BunkerWeb answered 502. Results per instance: bw-bad: error (nginx is not running); "
        "bw-ok: success. An instance not listed did not answer."
    ) in message


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize(
    ("tool", "body"), [("ping_instances", PING_PARTLY), ("stop_instances", PING_PARTLY)]
)
async def test_redaction_leaves_only_the_status(
    monkeypatch: pytest.MonkeyPatch, transport: str, tool: str, body: Any
) -> None:
    arguments = {"all": True} if tool == "stop_instances" else {}

    message = await _call(
        monkeypatch,
        transport,
        tool,
        arguments,
        _answer(502, body),
        BUNKERWEB_REDACT_SECRETS=True,
    )

    assert "502" in message
    assert "bw-" not in message and "nginx" not in message
    assert (MAYBE in message) == (tool == "stop_instances")


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_failed_stop_says_that_it_may_have_been_applied(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    upstream = Counted(_answer(502, STOP_FAILED))

    message = await _call(monkeypatch, transport, "stop_instances", {"all": True}, upstream)

    assert len(upstream.requests) == 1
    assert f"BunkerWeb answered 502. {MAYBE}" in message


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_lost_answer_to_a_write(monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
    upstream = Counted(_fail(httpx.ReadTimeout))

    message = await _call(monkeypatch, transport, *DELETE, upstream)

    assert len(upstream.requests) == 1
    assert f"{NO_ANSWER} {MAYBE}" in message


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_write_that_never_left_is_not_reported_as_applied(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    upstream = Counted(_fail(httpx.ConnectError))

    message = await _call(monkeypatch, transport, *DELETE, upstream)

    assert len(upstream.requests) == 3
    assert NO_ANSWER in message and MAYBE not in message


async def test_a_token_login_is_not_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    message = await _call(monkeypatch, "mcp", "create_api_token", {}, _answer(502))

    assert message.endswith(DIAGNOSE)


async def test_a_long_result_list_is_cut_and_a_proxy_page_is_left_out() -> None:
    hosts = {f"bw-{n:04}": {"status": "success"} for n in range(500)}
    hosts["bw-last"] = {"status": "error", "msg": "x" * 5000}
    for upstream, expected in [
        (_answer(502, hosts), "BunkerWeb answered 502. Results per instance: bw-last: error"),
        (
            lambda request: httpx.Response(502, text="<html>proxy secret</html>"),
            "BunkerWeb answered 502.",
        ),
        (_answer(500, {"message": "y" * 5000}), "BunkerWeb answered 500: yyy"),
    ]:
        client = _bunkerweb(_settings(), upstream)
        with pytest.raises(Exception, match="BunkerWeb answered") as caught:
            await client.ping_instances()
        assert str(caught.value).startswith(expected)
        assert len(str(caught.value)) < 1200 and "proxy secret" not in str(caught.value)
        await client.close()


async def test_a_502_without_json_on_bans_is_an_error_too() -> None:
    client = _bunkerweb(_settings(), lambda request: httpx.Response(502, text="<html>gone</html>"))

    with pytest.raises(Exception, match=r"^BunkerWeb answered 502\.$"):
        await client.list_bans()
    await client.close()


async def test_a_failed_write_does_not_leave_the_old_state_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CACHE_ENABLED", "true")
    get_settings.cache_clear()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"status": "success", "data": {}})
        return httpx.Response(502, json=STOP_FAILED)

    upstream = Counted(handle)
    tools = Tools(_bunkerweb(_settings(), upstream))
    read, write = tools.get_tool("get_service"), tools.get_tool("delete_service")
    assert read and write
    name = {"service": "app.example.com"}
    await read(name)
    await read(name)
    assert len(upstream.requests) == 1  # cached

    with pytest.raises(Exception, match="502"):
        await write(name)
    await read(name)

    assert [r.method for r in upstream.requests] == ["GET", "DELETE", "GET"]


@pytest.mark.parametrize("tool", ["delete_service", "list_instances"])
async def test_the_ws_time_limit_warns_about_a_write(
    monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    real = asyncio.wait_for
    monkeypatch.setattr(
        "bunkerweb_mcp.main.asyncio",
        SimpleNamespace(wait_for=lambda aw, timeout: real(aw, 0.05), timeout=asyncio.timeout),
    )

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    app = _app(monkeypatch, slow)  # type: ignore[arg-type]
    async with _running(app), WebSocketSession(app, "/ws", host="localhost") as ws:
        arguments = {"service": "a.example"} if tool == "delete_service" else {}
        await ws.send_json({"id": "1", "tool": tool, "params": arguments})
        error = (await ws.receive_json())["error"]

    expected = "Tool execution exceeded 25s"
    assert error["message"] == (f"{expected}. {MAYBE}" if tool == "delete_service" else expected)


# --- The URL's credentials ---------------------------------------------------------------------


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize(
    "upstream",
    [_answer(502), _answer(404), _fail(httpx.ConnectError), _fail(httpx.ReadTimeout)],
    ids=["502", "404", "connect", "timeout"],
)
async def test_no_url_credential_in_a_message_or_a_log_line(
    monkeypatch: pytest.MonkeyPatch,
    logs: Callable[[], str],
    transport: str,
    upstream: Upstream,
) -> None:
    counted = Counted(upstream)

    messages = [
        await _call(monkeypatch, transport, *call, counted, logs)
        for call in (DELETE, ("list_instances", {}))
    ]

    # The URL's credentials still sign every request.
    assert counted.requests
    assert all(r.headers["authorization"].startswith("Basic ") for r in counted.requests)
    text = "\n".join([*messages, logs()])
    assert "HTTP Request" in text or "BunkerWeb API" in text  # the capture works
    assert PASSWORD not in text and "admin:" not in text


async def test_readiness_uses_the_credentials_without_logging_them(
    monkeypatch: pytest.MonkeyPatch, logs: Callable[[], str]
) -> None:
    upstream = Counted(_answer(200, {"status": "success"}))
    app = _app(monkeypatch, upstream)
    monkeypatch.setattr(
        "bunkerweb_mcp.main.httpx",
        SimpleNamespace(
            AsyncClient=lambda: AsyncHTTPClient(transport=httpx.MockTransport(upstream))
        ),
    )
    logs()
    async with _running(app) as client:
        assert (await client.get("/ready")).status_code == 200

    assert upstream.requests[-1].headers["authorization"].startswith("Basic ")
    assert PASSWORD not in logs()


async def test_the_stdio_start_line_has_no_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    from bunkerweb_mcp import cli

    lines: list[str] = []

    async def stop() -> None:
        return None

    monkeypatch.setattr(cli, "get_settings", _settings)
    monkeypatch.setattr(cli, "configure_logging", lambda level: None)
    monkeypatch.setattr(cli, "LOGGER", SimpleNamespace(info=lambda msg, *a: lines.append(msg)))
    monkeypatch.setattr(
        cli, "create_fastmcp_server", lambda *a: SimpleNamespace(run_stdio_async=stop)
    )

    await cli.run_stdio()

    assert any("https://bunkerweb.test" in line for line in lines)
    assert not any(PASSWORD in line for line in lines)


# --- The warning at start ----------------------------------------------------------------------

_OIDC = {
    "MCP_OIDC_ISSUER": "https://id.example.com",
    "MCP_OIDC_AUDIENCE": "bunkerweb-mcp",
    "MCP_PUBLIC_URL": "https://mcp.example.com/mcp",
}


@pytest.mark.parametrize(
    ("env", "warnings"),
    [
        ({"MCP_READ_TOKEN": "r" * 32}, 1),
        (_OIDC, 1),
        ({"MCP_READ_TOKEN": "r" * 32, "BUNKERWEB_REDACT_SECRETS": True}, 0),
        ({"BUNKERWEB_WEBSOCKET_TOKEN": "f" * 32}, 0),
        ({"MCP_ALLOW_UNAUTHENTICATED": True}, 0),
    ],
    ids=["read-token", "oidc", "masked", "full-token", "unauthenticated"],
)
async def test_readers_without_masking_are_warned_about(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, Any], warnings: int
) -> None:
    lines: list[str] = []
    monkeypatch.setattr(
        "bunkerweb_mcp.main.LOGGER.warning", lambda message, *args: lines.append(message % args)
    )

    _app(monkeypatch, _answer(200), **{"MCP_ALLOW_UNAUTHENTICATED": False, **env})

    found = [line for line in lines if "BUNKERWEB_REDACT_SECRETS=true" in line]
    assert len(found) == warnings
    assert all("r" * 32 not in line for line in lines)


# --- The ban tools under BUNKERWEB_REDACT_SECRETS -----------------------------------------------

MARK = "upstream-text-91c4"
# The ten fields of a ban row (BunkerWeb 1.6, bw/lua/bunkerweb/banlease.lua).
BAN = {
    "ip": "1.2.3.4",
    "reason": "bad behavior",
    "service": "app.example.com",
    "date": 1700000000,
    "country": "FR",
    "ban_scope": "global",
    "exp": 0,
    "permanent": True,
    "kind": "ip",
    "reason_data": {"id": "behavior", "count": 10},
}
BAN_TOOLS: dict[str, dict[str, Any]] = {
    "list_bans": {},
    "ban_ips": {"bans": [{"ip": "9.9.9.9", "exp": 60}]},
    "unban_ips": {"bans": [{"ip": "9.9.9.9"}]},
}
DIRTY_BAN = {**BAN, "extra": MARK, "message": MARK, "trace": {"text": MARK}}
FAILED_HOST = {"status": "error", "msg": MARK, "message": MARK, "data": MARK, "detail": MARK}
PARTLY = {
    "bw-ok": {
        "status": "success",
        "msg": MARK,
        "message": MARK,
        "extra": MARK,
        "data": [DIRTY_BAN, MARK, {"detail": MARK}],
    },
    "bw-bad": FAILED_HOST,
    "bw-odd": MARK,
    "detail": MARK,
    "errors": [MARK],
    "trace": {"text": MARK},
}
TEXTS = {"msg": MARK, "message": MARK, "detail": MARK}
# body, the status list_bans reports, whether the bans of an instance that answered remain
FAILED_BANS: dict[str, tuple[Any, str, bool]] = {
    "partly": (PARTLY, "partial", True),
    "all-failed": ({"bw-bad": FAILED_HOST, "detail": MARK}, "error", False),
    "free-text-host-status": ({"bw-bad": {"status": MARK}}, "error", False),
    "envelope": ({"status": "error", **TEXTS}, "error", False),
    "envelope-free-text-status": ({"status": MARK, **TEXTS}, "error", False),
    "envelope-claims-success": ({"status": "success", **TEXTS}, "error", False),
    "envelope-without-status": (TEXTS, "error", False),
    "data-bans": (
        {"status": "error", "data": [DIRTY_BAN, MARK, {"detail": MARK}], **TEXTS},
        "error",
        True,
    ),
    "data-instances": ({"status": "error", "data": PARTLY, **TEXTS}, "error", True),
    "success-without-rows": (
        {"bw-ok": {"status": "success", "data": MARK, "msg": MARK}},
        "partial",
        False,
    ),
    "data-text": ({"status": "error", "data": MARK}, "error", False),
    "data-object": ({"status": "error", "data": {"detail": MARK}}, "error", False),
    "data-claims-success": ({"status": "success", "data": MARK}, "error", False),
    "detail-only": ({"detail": MARK}, "error", False),
    "data-hostname-like": ({"data": FAILED_HOST}, "error", False),
    "list": ([MARK, {"detail": MARK}], "error", False),
    "text": (MARK, "error", False),
    "number": (7, "error", False),
    "empty": ({}, "error", False),
}


async def _ban_results(
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
    tool: str,
    upstream: Upstream,
    *,
    calls: int = 1,
    **env: Any,
) -> list[dict[str, Any]]:
    app = _app(monkeypatch, upstream, **env)
    results = []
    async with _running(app) as client:
        for _ in range(calls):
            if transport == "rpc":
                answer = await client.post("/rpc", json={"tool": tool, "params": BAN_TOOLS[tool]})
                assert answer.status_code == 200, answer.text
                results.append(answer.json()["result"])
                continue
            response = await client.post(
                "/mcp/",
                headers={"accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": BAN_TOOLS[tool]},
                },
            )
            result = response.json()["result"]
            assert not result.get("isError"), result
            results.append(json.loads(result["content"][0]["text"]))
    return results


@pytest.mark.parametrize("case", FAILED_BANS)
@pytest.mark.parametrize("transport", ["mcp", "rpc"])
async def test_a_failed_ban_list_passes_no_upstream_text_on_while_masking(
    monkeypatch: pytest.MonkeyPatch, transport: str, case: str
) -> None:
    body, listed, has_bans = FAILED_BANS[case]
    (result,) = await _ban_results(
        monkeypatch, transport, "list_bans", _answer(502, body), BUNKERWEB_REDACT_SECRETS=True
    )
    text = json.dumps(result)
    assert MARK not in text
    assert (json.dumps(BAN) in text) is has_bans
    assert result["status"] == listed


@pytest.mark.parametrize("case", FAILED_BANS)
@pytest.mark.parametrize("tool", ["ban_ips", "unban_ips"])
@pytest.mark.parametrize("transport", ["mcp", "rpc"])
async def test_a_failed_ban_or_unban_is_an_error_while_masking(
    monkeypatch: pytest.MonkeyPatch, transport: str, tool: str, case: str
) -> None:
    upstream = Counted(_answer(502, FAILED_BANS[case][0]))

    message = await _call(
        monkeypatch, transport, tool, BAN_TOOLS[tool], upstream, BUNKERWEB_REDACT_SECRETS=True
    )

    assert len(upstream.requests) == 1
    assert (
        "BunkerWeb API error (HTTP 502); details withheld because "
        "BUNKERWEB_REDACT_SECRETS is enabled"
    ) in message
    assert message.endswith(MAYBE)
    assert MARK not in message and "1.2.3.4" not in message


@pytest.mark.parametrize("case", ["partly", "envelope", "detail-only"])
@pytest.mark.parametrize("tool", BAN_TOOLS)
@pytest.mark.parametrize("transport", ["mcp", "rpc"])
async def test_a_failed_ban_call_keeps_upstream_text_without_masking(
    monkeypatch: pytest.MonkeyPatch, transport: str, tool: str, case: str
) -> None:
    (result,) = await _ban_results(monkeypatch, transport, tool, _answer(502, FAILED_BANS[case][0]))
    assert MARK in json.dumps(result)


@pytest.mark.parametrize("transport", ["mcp", "rpc"])
async def test_the_cached_ban_list_holds_no_upstream_text_either(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    monkeypatch.setenv("CACHE_ENABLED", "true")
    get_settings.cache_clear()
    upstream = Counted(_answer(502, PARTLY))
    first, second = await _ban_results(
        monkeypatch, transport, "list_bans", upstream, calls=2, BUNKERWEB_REDACT_SECRETS=True
    )
    assert len(upstream.requests) == 1
    assert first == second
    assert second["data"] == {
        "bw-ok": {"status": "success", "data": [BAN]},
        "bw-bad": {"status": "error"},
    }
    assert (
        second["message"] == "BunkerWeb answered 502: the ban list is incomplete. (bw-bad: error)"
    )


@pytest.mark.parametrize("tool", BAN_TOOLS)
async def test_masking_leaves_a_successful_ban_answer_whole(
    monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    body = {"status": "success", "message": "done", "data": [BAN]}
    (result,) = await _ban_results(
        monkeypatch, "rpc", tool, _answer(200, body), BUNKERWEB_REDACT_SECRETS=True
    )
    assert (result["status"], result["message"], result["data"]) == ("success", "done", [BAN])
