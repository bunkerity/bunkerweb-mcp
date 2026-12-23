"""Every exposed metric records, driven by real calls over ``/mcp``, ``/rpc``, ``/ws`` and stdio.

The upstreams (BunkerWeb and the search service) are ``httpx.MockTransport`` handlers. No test
increments a metric itself: each reads a sample before a call and checks how far it moved.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
import yaml
from asgi import WebSocketSession
from fastapi import FastAPI
from mcp import Client
from prometheus_client import REGISTRY
from prometheus_client.metrics import MetricWrapperBase

from bunkerweb_mcp import metrics as server_metrics
from bunkerweb_mcp.cache import CACHE_TTL, cache
from bunkerweb_mcp.client import BunkerWebClient
from bunkerweb_mcp.config import Settings, get_settings
from bunkerweb_mcp.main import create_app
from bunkerweb_mcp.mcp_adapter import create_fastmcp_server
from bunkerweb_mcp.tools import Tools

pytestmark = pytest.mark.asyncio

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "metrics", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
SEARCH = "search_bunkerweb_docs"
AsyncHTTPClient = httpx.AsyncClient

Upstream = Callable[[httpx.Request], Any]


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"status": "success"})


def _answer(code: int) -> Upstream:
    return lambda request: httpx.Response(code, json={"status": "error", "message": "nope"})


class Delta:
    """How far one sample moved since this object was built."""

    def __init__(self, sample: str, **labels: str) -> None:
        self.sample, self.labels = sample, labels
        self.before = self._read()

    def _read(self) -> float:
        return REGISTRY.get_sample_value(self.sample, self.labels) or 0.0

    def __call__(self) -> float:
        return self._read() - self.before


def _family_total(sample: str) -> float:
    return sum(s.value for family in REGISTRY.collect() for s in family.samples if s.name == sample)


class ToolDeltas:
    def __init__(self, tool: str) -> None:
        self.statuses = {
            status: Delta("mcp_tool_calls_total", tool_name=tool, status=status)
            for status in ("success", "validation_error", "execution_error")
        }
        self.duration = Delta("mcp_tool_duration_seconds_count", tool_name=tool)

    def counts(self) -> dict[str, float]:
        return {status: delta() for status, delta in self.statuses.items() if delta()}


@pytest_asyncio.fixture(autouse=True)
async def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Read handlers call ``get_settings`` themselves; caching is off unless a test turns it on."""
    monkeypatch.setenv("CACHE_ENABLED", "false")
    get_settings.cache_clear()
    await cache.clear()
    yield
    get_settings.cache_clear()


def _cache_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CACHE_ENABLED", "true")
    get_settings.cache_clear()


def _settings(**env: Any) -> Settings:
    values: dict[str, Any] = {
        "SEARCH_MODE": "disabled",
        "MCP_ALLOW_UNAUTHENTICATED": True,
        "RATE_LIMIT_ENABLED": False,
        "BUNKERWEB_MAX_RETRIES": 3,
        "BUNKERWEB_RETRY_BACKOFF_INITIAL": 0.0001,
        "BUNKERWEB_RETRY_BACKOFF_MAX": 0.0001,
        **env,
    }
    return Settings(_env_file=None, **values)


def _bunkerweb(settings: Settings, upstream: Upstream) -> BunkerWebClient:
    async def handle(request: httpx.Request) -> httpx.Response:
        response = upstream(request)
        return await response if asyncio.iscoroutine(response) else response

    http = AsyncHTTPClient(base_url="http://bunkerweb.test", transport=httpx.MockTransport(handle))
    return BunkerWebClient(settings=settings, client=http)


def _app(monkeypatch: pytest.MonkeyPatch, upstream: Upstream = _ok, **env: Any) -> FastAPI:
    settings = _settings(**env)
    monkeypatch.setattr("bunkerweb_mcp.main.get_settings", lambda: settings)
    monkeypatch.setattr(
        "bunkerweb_mcp.main.BunkerWebClient", lambda settings: _bunkerweb(settings, upstream)
    )
    return create_app()


def _search_app(monkeypatch: pytest.MonkeyPatch, search: Upstream) -> FastAPI:
    def client(**kwargs: Any) -> httpx.AsyncClient:
        return AsyncHTTPClient(transport=httpx.MockTransport(search), **kwargs)

    stub = SimpleNamespace(AsyncClient=client, HTTPError=httpx.HTTPError)
    monkeypatch.setattr("bunkerweb_mcp.search_client.httpx", stub)
    return _app(monkeypatch, SEARCH_MODE="remote")


@asynccontextmanager
async def _http(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        AsyncHTTPClient(transport=httpx.ASGITransport(app), base_url="http://localhost") as client,
    ):
        yield client


async def _mcp(
    client: httpx.AsyncClient, method: str, params: dict[str, Any], *, modern: bool = True
) -> dict[str, Any]:
    headers = {"accept": "application/json, text/event-stream"}
    if modern:
        params = {**params, "_meta": META}
        headers |= {"mcp-protocol-version": MODERN, "mcp-method": method}
        headers["mcp-name"] = params.get("name") or params["uri"]
    else:
        headers["mcp-protocol-version"] = LEGACY
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    response = await client.post("/mcp/", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _rpc(client: httpx.AsyncClient, tool: str, params: dict[str, Any]) -> httpx.Response:
    return await client.post("/rpc", json={"id": "1", "tool": tool, "params": params})


async def _ws(app: FastAPI, tool: str, params: dict[str, Any]) -> Any:
    async with WebSocketSession(app, "/ws", host="localhost") as ws:
        await ws.send_json({"id": "1", "tool": tool, "params": params})
        return await ws.receive_json()


async def _call(app: FastAPI, transport: str, tool: str, params: dict[str, Any]) -> None:
    async with _http(app) as client:
        if transport == "rpc":
            await _rpc(client, tool, params)
        elif transport == "ws":
            await _ws(app, tool, params)
        else:
            call = {"name": tool, "arguments": params}
            await _mcp(client, "tools/call", call, modern=transport == "mcp-modern")


# --- Tool calls -------------------------------------------------------------------------------


@pytest.mark.parametrize("transport", ["mcp-modern", "mcp-legacy", "rpc", "ws"])
async def test_tool_call_counts_once(monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
    app = _app(monkeypatch)
    tool = ToolDeltas("ping_api")
    await _call(app, transport, "ping_api", {})
    assert tool.counts() == {"success": 1}
    assert tool.duration() == 1


async def test_stdio_tool_call_counts_once() -> None:
    settings = _settings()
    server = create_fastmcp_server(settings, Tools(_bunkerweb(settings, _ok)))
    tool = ToolDeltas("ping_api")
    async with Client(server) as client:
        result = await client.call_tool("ping_api", {})
    assert not result.is_error
    assert tool.counts() == {"success": 1}
    assert tool.duration() == 1


@pytest.mark.parametrize("transport", ["mcp-modern", "rpc", "ws"])
async def test_upstream_404_is_an_execution_error(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    app = _app(monkeypatch, _answer(404))
    tool = ToolDeltas("get_service")
    requests = Delta(
        "bunkerweb_api_requests_total", endpoint="/services", method="GET", status="404"
    )
    errors = _family_total("bunkerweb_api_errors_total")
    await _call(app, transport, "get_service", {"service": "missing"})
    assert tool.counts() == {"execution_error": 1}
    assert tool.duration() == 1
    assert requests() == 1
    assert _family_total("bunkerweb_api_errors_total") == errors


@pytest.mark.parametrize("transport", ["rpc", "ws"])
async def test_invalid_arguments_count_once(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    app = _app(monkeypatch)
    tool = ToolDeltas("get_service")
    requests = _family_total("bunkerweb_api_requests_total")
    await _call(app, transport, "get_service", {})
    assert tool.counts() == {"validation_error": 1}
    assert tool.duration() == 0
    assert _family_total("bunkerweb_api_requests_total") == requests


@pytest.mark.parametrize(
    ("tool_name", "params"), [("stop_instances", {}), ("get_service", {"service": ""})]
)
async def test_arguments_refused_by_the_model_on_mcp_count_once(
    monkeypatch: pytest.MonkeyPatch, tool_name: str, params: dict[str, Any]
) -> None:
    """These pass the SDK's schema check and fail in our own parameter model."""
    app = _app(monkeypatch)
    tool = ToolDeltas(tool_name)
    await _call(app, "mcp-modern", tool_name, params)
    assert tool.counts() == {"validation_error": 1}
    assert tool.duration() == 0


async def test_ws_timeout_counts_once(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return _ok(request)

    app = _app(monkeypatch, slow)
    wait_for = asyncio.wait_for
    stub = SimpleNamespace(wait_for=lambda awaitable, timeout: wait_for(awaitable, 0.01))
    monkeypatch.setattr("bunkerweb_mcp.main.asyncio", stub)
    tool = ToolDeltas("ping_api")
    requests = Delta(
        "bunkerweb_api_requests_total", endpoint="/ping", method="GET", status="cancelled"
    )
    duration = Delta("bunkerweb_api_duration_seconds_count", endpoint="/ping", method="GET")
    errors = _family_total("bunkerweb_api_errors_total")
    async with _http(app):
        reply = await _ws(app, "ping_api", {})
    assert reply["error"]["code"] == "timeout"
    assert tool.counts() == {"execution_error": 1}
    assert tool.duration() == 1
    assert (requests(), duration()) == (1, 1)
    assert _family_total("bunkerweb_api_errors_total") == errors


@pytest.mark.parametrize("transport", ["rpc", "ws"])
async def test_unknown_tool_is_not_a_label(monkeypatch: pytest.MonkeyPatch, transport: str) -> None:
    app = _app(monkeypatch)
    async with _http(app) as client:
        if transport == "rpc":
            assert (await _rpc(client, "nope-xyz", {})).status_code == 404
        else:
            assert (await _ws(app, "nope-xyz", {}))["error"]["code"] == "unknown_tool"
        metrics = (await client.get("/metrics")).text
    assert "nope-xyz" not in metrics


async def test_resource_read_counts_as_its_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(monkeypatch)
    tool = ToolDeltas("list_bans")
    async with _http(app) as client:
        read = await _mcp(client, "resources/read", {"uri": "bans://active"})
    assert "result" in read, read
    assert tool.counts() == {"success": 1}


# --- BunkerWeb API ------------------------------------------------------------------------------


async def test_retries_count_each_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(monkeypatch, _answer(503))
    tool = ToolDeltas("ping_api")
    requests = Delta("bunkerweb_api_requests_total", endpoint="/ping", method="GET", status="503")
    errors = Delta("bunkerweb_api_errors_total", endpoint="/ping", error_type="http_5xx")
    duration = Delta("bunkerweb_api_duration_seconds_count", endpoint="/ping", method="GET")
    await _call(app, "rpc", "ping_api", {})
    assert tool.counts() == {"execution_error": 1}
    assert (requests(), errors(), duration()) == (3, 3, 3)


async def test_an_allowed_5xx_is_still_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(monkeypatch, _answer(502))
    tool = ToolDeltas("list_bans")
    requests = Delta("bunkerweb_api_requests_total", endpoint="/bans", method="GET", status="502")
    errors = Delta("bunkerweb_api_errors_total", endpoint="/bans", error_type="http_5xx")
    await _call(app, "rpc", "list_bans", {})
    assert tool.counts() == {"success": 1}
    assert (requests(), errors()) == (1, 1)


@pytest.mark.parametrize(
    ("failure", "error_type"),
    [(httpx.ReadTimeout, "timeout"), (httpx.ConnectError, "connection")],
    ids=["timeout", "connection"],
)
async def test_transport_failures(
    monkeypatch: pytest.MonkeyPatch, failure: type[httpx.RequestError], error_type: str
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise failure("boom", request=request)

    app = _app(monkeypatch, fail)
    requests = Delta("bunkerweb_api_requests_total", endpoint="/ping", method="GET", status="error")
    errors = Delta("bunkerweb_api_errors_total", endpoint="/ping", error_type=error_type)
    duration = Delta("bunkerweb_api_duration_seconds_count", endpoint="/ping", method="GET")
    await _call(app, "rpc", "ping_api", {})
    assert (requests(), errors(), duration()) == (3, 3, 3)


async def test_names_never_reach_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(monkeypatch)
    async with _http(app) as client:
        assert (await _rpc(client, "get_service", {"service": "customer.example"})).is_success
        metrics = (await client.get("/metrics")).text
    assert "customer.example" not in metrics
    assert 'endpoint="/services"' in metrics


# --- Cache ------------------------------------------------------------------------------------


async def test_cache_miss_then_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    _cache_on(monkeypatch)
    app = _app(monkeypatch)
    hits = Delta("mcp_cache_hits_total", cache_type="get_global_config")
    misses = Delta("mcp_cache_misses_total", cache_type="get_global_config")
    async with _http(app) as client:
        assert (await _rpc(client, "get_global_config", {})).is_success
        assert (hits(), misses()) == (0, 1)
        assert (await _rpc(client, "get_global_config", {})).is_success
    assert (hits(), misses()) == (1, 1)


async def test_cache_series_exist_before_use() -> None:
    code = (
        "from bunkerweb_mcp.cache import CACHE_TTL\n"
        "from prometheus_client import REGISTRY\n"
        "for key in CACHE_TTL:\n"
        "    for name in ('mcp_cache_hits_total', 'mcp_cache_misses_total'):\n"
        "        print(key, REGISTRY.get_sample_value(name, {'cache_type': key}))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout
    assert len(CACHE_TTL) == 6
    assert out.splitlines() == [f"{key} 0.0" for key in CACHE_TTL for _ in range(2)]


# --- Search -----------------------------------------------------------------------------------


class SearchDeltas:
    def __init__(self) -> None:
        self.success = Delta("mcp_search_queries_total", mode="remote", status="success")
        self.error = Delta("mcp_search_queries_total", mode="remote", status="error")
        self.duration = Delta("mcp_search_duration_seconds_count", mode="remote")
        self.results = Delta("mcp_search_results_count_count")

    def all(self) -> tuple[float, float, float, float]:
        return self.success(), self.error(), self.duration(), self.results()


async def test_rpc_search_success(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _search_app(monkeypatch, lambda request: httpx.Response(200, json={"results": []}))
    tool, search = ToolDeltas(SEARCH), SearchDeltas()
    async with _http(app) as client:
        response = await _rpc(client, SEARCH, {"query": "antibot"})
    assert response.status_code == 200, response.text
    assert tool.counts() == {"success": 1}
    assert tool.duration() == 1
    assert search.all() == (1, 0, 1, 1)


async def test_mcp_search_counts_once(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _search_app(monkeypatch, lambda request: httpx.Response(200, json={"results": []}))
    tool, search = ToolDeltas(SEARCH), SearchDeltas()
    await _call(app, "mcp-modern", SEARCH, {"query": "antibot"})
    assert tool.counts() == {"success": 1}
    assert search.all() == (1, 0, 1, 1)


@pytest.mark.parametrize(
    "params", [{}, {"query": "x", "nope": 1}], ids=["missing query", "unknown argument"]
)
async def test_rpc_search_bad_arguments(
    monkeypatch: pytest.MonkeyPatch, params: dict[str, Any]
) -> None:
    app = _search_app(monkeypatch, _ok)
    tool, search = ToolDeltas(SEARCH), SearchDeltas()
    async with _http(app) as client:
        response = await _rpc(client, SEARCH, params)
    assert response.status_code == 400, response.text
    assert tool.counts() == {"validation_error": 1}
    assert search.all() == (0, 0, 0, 0)


async def test_search_upstream_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _search_app(monkeypatch, _answer(500))
    tool, search = ToolDeltas(SEARCH), SearchDeltas()
    async with _http(app) as client:
        response = await _rpc(client, SEARCH, {"query": "antibot"})
    assert response.json()["result"]["num_results"] == 0
    assert tool.counts() == {"success": 1}
    assert search.all() == (0, 1, 1, 0)


# --- Dashboards, alerts and docs ----------------------------------------------------------------

SUFFIXES = {
    "counter": ("_total",),
    "gauge": ("",),
    "histogram": ("_bucket", "_sum", "_count"),
    "info": ("_info",),
}


def _exprs(node: Any) -> list[str]:
    """Every ``expr`` value of a parsed rule file or dashboard."""
    if isinstance(node, list):
        return [expr for item in node for expr in _exprs(item)]
    if not isinstance(node, dict):
        return []
    found = [node["expr"]] if "expr" in node else []
    return found + _exprs(list(node.values()))


async def test_dashboards_and_alerts_use_real_metrics() -> None:
    root = Path(__file__).parents[1]
    texts = {"docs/OBSERVABILITY.md": (root / "docs/OBSERVABILITY.md").read_text()}
    dashboards = sorted(root.glob("deploy/grafana/dashboards/*.json"))
    assert len(dashboards) == 2
    for path in [root / "deploy/prometheus/alerts.yml", *dashboards]:
        load = json.loads if path.suffix == ".json" else yaml.safe_load
        exprs = _exprs(load(path.read_text()))
        assert exprs, path
        texts[path.name] = "\n".join(exprs)

    real = {
        family.name + suffix
        for collector in vars(server_metrics).values()
        if isinstance(collector, MetricWrapperBase)
        for family in collector.describe()
        for suffix in SUFFIXES[family.type]
    }
    unknown = {
        (where, name)
        for where, text in texts.items()
        for name in re.findall(r"\b(?:mcp|bunkerweb_api)_[a-z_]+", text)
        if name not in real
    }
    assert not unknown
