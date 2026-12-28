"""Confirmations: a destructive tool asks the person first, on clients that can answer."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
import unicodedata
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp_types import ElicitResult
from prometheus_client import REGISTRY

from bunkerweb_mcp.auth import Caller
from bunkerweb_mcp.cache import cache
from bunkerweb_mcp.config import Settings, get_settings
from bunkerweb_mcp.main import create_app
from bunkerweb_mcp.oidc import OidcVerifier
from bunkerweb_mcp.schemas.cache import CacheResponse
from bunkerweb_mcp.schemas.common import ApiResponse
from bunkerweb_mcp.schemas.configs import ConfigsResponse
from bunkerweb_mcp.schemas.instances import InstancesResponse
from bunkerweb_mcp.schemas.plugins import PluginsResponse
from bunkerweb_mcp.schemas.services import ServiceResponse, ServicesResponse
from bunkerweb_mcp.utils.logging import JsonFormatter

FULL = "full-token-7f3a"
READ = "read-token-9c1e"
MODERN = "2026-07-28"
LEGACY = "2025-11-25"
FORMS: dict[str, Any] = {"elicitation": {"form": {}}}
DECLINED = {"status": "declined", "message": "Nothing was changed."}


def _setting(method: str = "api", *, inherited: bool = False) -> dict[str, Any]:
    return {"value": "v", "method": method, "global": inherited}


def _service_settings(count: int) -> dict[str, Any]:
    """``count`` stored settings, next to the entries a delete does not take with it."""
    return {
        **{f"SETTING_{n}": _setting() for n in range(count)},
        "INHERITED": _setting(inherited=True),
        "IS_DRAFT": _setting("default"),
    }


def _config(name: str, service: str = "a.example", **extra: Any) -> dict[str, Any]:
    return {
        "service": service,
        "type": "modsec_crs",
        "name": name,
        "method": "api",
        "data": "one\ntwo\n",
        **extra,
    }


class FakeBunkerWeb:
    """A BunkerWeb API with a little data in it. ``writes`` holds what changed it.

    The three deletes apply the name rules of BunkerWeb v1.6.20 (``schemas.py`` and the routers),
    and ``deleted`` holds what they removed. ``old`` switches the cache delete to v1.6.14 and
    earlier. ``loose`` compares names as a case-insensitive MariaDB collation does.
    """

    base_url = "http://bunkerweb.test"

    def __init__(self) -> None:
        self.reads: list[str] = []
        self.writes: list[str] = []
        self.error: Exception | None = None
        self.delay = 0.0
        self.deleted: list[str] = []
        self.old = False
        self.loose = False
        self.settings = _service_settings(42)
        self.configs = [
            _config("one"),
            _config("two"),
            _config("three"),
            _config("from-template", method="default"),
            _config("other", "b.example"),
        ]
        self.instances = [
            {"hostname": "bw-1", "method": "api"},
            {"hostname": "bw-2", "method": "ui"},
            {"hostname": "bw-3", "method": "scheduler"},
        ]
        self.plugins = [{"id": "p", "name": "My Plugin", "version": "1.2", "settings": {"A": {}}}]
        self.cache_files = [
            {"service": "global", "plugin": "p", "job_name": "j", "file_name": "f"},
        ]

    async def close(self) -> None:
        return None

    async def _read(self, name: str) -> None:
        self.reads.append(name)
        await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error

    def _write(self, name: str) -> ApiResponse:
        self.writes.append(name)
        return ApiResponse(status="success")

    async def get_service(self, service: str, **kwargs: Any) -> ServiceResponse:
        await self._read("get_service")
        return ServiceResponse(status="success", data=self.settings)

    async def list_services(self, **kwargs: Any) -> ServicesResponse:
        await self._read("list_services")
        return ServicesResponse(status="success", data=[])

    async def list_configs(
        self, *, service: str | None, with_data: bool, **kwargs: Any
    ) -> ConfigsResponse:
        await self._read("list_configs")
        rows = [c for c in self.configs if service is None or c["service"] == service]
        if not with_data:
            rows = [{k: v for k, v in c.items() if k != "data"} for c in rows]
        return ConfigsResponse(status="success", data=rows)

    async def list_instances(self) -> InstancesResponse:
        await self._read("list_instances")
        return InstancesResponse(status="success", data=list(self.instances))

    async def list_plugins(self, **kwargs: Any) -> PluginsResponse:
        await self._read("list_plugins")
        return PluginsResponse(status="success", data=self.plugins)

    async def list_cache(self, **kwargs: Any) -> CacheResponse:
        await self._read("list_cache")
        return CacheResponse(status="success", data=self.cache_files)

    async def delete_service(self, service: str) -> ApiResponse:
        return self._write("delete_service")

    def _same(self, stored: str, asked: str) -> bool:
        """The database comparison: exact, or blind to case, accents and trailing spaces."""
        if not self.loose:
            return stored == asked

        def fold(text: str) -> str:
            decomposed = unicodedata.normalize("NFD", text.casefold())
            return "".join(c for c in decomposed if not unicodedata.combining(c)).rstrip(" ")

        return fold(stored) == fold(asked)

    async def delete_instances(self, payload: Any) -> InstancesResponse:
        self.writes.append("delete_instances")
        # The router compares hostnames itself, exactly.
        gone = [
            r
            for r in self.instances
            if r["hostname"] in payload.instances and r["method"] in ("api", "ui")
        ]
        self.instances = [r for r in self.instances if r not in gone]
        self.deleted += [r["hostname"] for r in gone]
        return InstancesResponse(status="success")

    async def delete_configs(self, payload: Any) -> ApiResponse:
        for key in payload.model_dump(by_alias=True, exclude_none=True)["configs"]:
            service = key.get("service")
            service = "global" if service in (None, "", "global") else service
            kind = key["type"].strip().replace("-", "_").lower()
            name = key["name"].strip()
            gone = [
                r
                for r in self.configs
                if self._same(r["service"], service)
                and r["type"] == kind
                and self._same(r["name"], name)
                and r["method"] in ("api", "ui")
            ]
            self.configs = [r for r in self.configs if r not in gone]
            self.deleted += [r["name"] for r in gone]
        return self._write("delete_configs")

    async def delete_plugin(self, plugin_id: str) -> ApiResponse:
        return self._write("uninstall_plugin")

    async def stop_instance(self, hostname: str) -> ApiResponse:
        return self._write("stop_instances")

    async def stop_instances(self) -> ApiResponse:
        return self._write("stop_instances")

    async def delete_cache_files(self, payload: Any) -> ApiResponse:
        for key in payload.model_dump(by_alias=True, exclude_none=True)["cache_files"]:
            service = key.get("service")
            service = "global" if service in (None, "", "global") else service
            plugin, job, name = (key[k].strip() for k in ("plugin", "jobName", "fileName"))
            if name.startswith("folder:"):
                name = name.replace("_", "/")
                if self.old:
                    name = name[len("folder:") :]
            gone = [
                r
                for r in self.cache_files
                if self._same(r["service"], service)
                and self._same(r["job_name"], job)
                and self._same(r["file_name"], name)
                # Since v1.6.15 the plugin must own the job.
                and (self.old or self._same(r["plugin"], plugin))
            ]
            self.cache_files = [r for r in self.cache_files if r not in gone]
            self.deleted += [r["file_name"] for r in gone]
        return self._write("delete_cache_files")


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.setFormatter(JsonFormatter())
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    def outcomes(self) -> list[tuple[str, str]]:
        records = [json.loads(line) for line in self.lines]
        return [
            (r["metrics"]["tool"], r["metrics"]["outcome"])
            for r in records
            if r["message"] == "tool_call"
        ]


@pytest_asyncio.fixture(autouse=True)
async def clean(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Read handlers call ``get_settings`` themselves, and share one cache."""
    for name in (
        "BUNKERWEB_WEBSOCKET_TOKEN",
        "MCP_READ_TOKEN",
        "MCP_READ_ONLY",
        "MCP_CONFIRM_DESTRUCTIVE",
        "MCP_STATE_KEY",
        "WORKERS",
        "BUNKERWEB_REDACT_SECRETS",
        "RATE_LIMIT_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CACHE_ENABLED", "false")
    get_settings.cache_clear()
    await cache.clear()
    yield
    get_settings.cache_clear()
    await cache.clear()


@pytest.fixture
def capture() -> Iterator[_Capture]:
    handler = _Capture()
    yield handler
    logging.getLogger().removeHandler(handler)


def _build(monkeypatch: pytest.MonkeyPatch, **env: Any) -> tuple[FastAPI, FakeBunkerWeb]:
    values: dict[str, Any] = {
        "SEARCH_MODE": "disabled",
        "CACHE_ENABLED": False,
        "MCP_CONFIRM_DESTRUCTIVE": True,
        "BUNKERWEB_WEBSOCKET_TOKEN": FULL,
        "MCP_READ_TOKEN": READ,
        **env,
    }
    # The two settings of this feature go through the environment, as an operator sets them.
    for name in ("MCP_CONFIRM_DESTRUCTIVE", "MCP_STATE_KEY"):
        if name in values:
            monkeypatch.setenv(name, str(values.pop(name)))
        else:
            monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, **values)  # type: ignore[call-arg]
    upstream = FakeBunkerWeb()
    monkeypatch.setattr("bunkerweb_mcp.main.get_settings", lambda: settings)
    monkeypatch.setattr("bunkerweb_mcp.main.BunkerWebClient", lambda settings: upstream)
    return create_app(), upstream


@asynccontextmanager
async def _http(app: FastAPI, capture: _Capture | None = None) -> AsyncIterator[AsyncClient]:
    if capture is not None:
        # After create_app, which replaces the root handlers.
        logging.getLogger().addHandler(capture)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as client,
    ):
        yield client


async def _rpc(
    client: AsyncClient,
    method: str,
    params: dict[str, Any],
    *,
    token: str = FULL,
    version: str = MODERN,
    caps: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": version,
        "authorization": f"Bearer {token}",
    }
    if version == MODERN:
        params = {
            **params,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": MODERN,
                "io.modelcontextprotocol/clientInfo": {"name": "confirm", "version": "0"},
                "io.modelcontextprotocol/clientCapabilities": FORMS if caps is None else caps,
            },
        }
        headers["mcp-method"] = method
        if "name" in params:
            headers["mcp-name"] = params["name"]
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    response = await client.post("/mcp/", json=body, headers=headers)
    reply: dict[str, Any] = response.json()
    return reply


async def _call(
    client: AsyncClient, tool: str, arguments: dict[str, Any], **kwargs: Any
) -> dict[str, Any]:
    return await _rpc(client, "tools/call", {"name": tool, "arguments": arguments}, **kwargs)


class _Question:
    """What the server asked, and how to answer it."""

    def __init__(self, reply: dict[str, Any], tool: str, arguments: dict[str, Any]) -> None:
        result = reply["result"]
        assert result["resultType"] == "input_required", result
        ((self.key, request),) = result["inputRequests"].items()
        self.message: str = request["params"]["message"]
        self.schema: dict[str, Any] = request["params"]["requestedSchema"]
        self.state: str = result["requestState"]
        self.tool = tool
        self.arguments = arguments

    async def answer(
        self,
        client: AsyncClient,
        action: str = "accept",
        content: dict[str, Any] | None = None,
        *,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        state: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        response: dict[str, Any] = {"action": action}
        if action == "accept":
            response["content"] = {"confirm": True} if content is None else content
        params = {
            "name": tool or self.tool,
            "arguments": arguments or self.arguments,
            "inputResponses": {self.key: response},
        }
        if state:
            params["requestState"] = self.state
        return await _rpc(client, "tools/call", params, **kwargs)


async def _ask(
    client: AsyncClient, tool: str, arguments: dict[str, Any], **kwargs: Any
) -> _Question:
    return _Question(await _call(client, tool, arguments, **kwargs), tool, arguments)


def _payload(reply: dict[str, Any]) -> Any:
    result = reply["result"]
    assert result.get("resultType", "complete") == "complete", result
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def _count(tool: str, outcome: str) -> float:
    labels = {"tool_name": tool, "status": outcome}
    return REGISTRY.get_sample_value("mcp_tool_calls_total", labels) or 0.0


def _counts(tool: str) -> list[float]:
    outcomes = ("success", "declined", "validation_error", "execution_error", "forbidden")
    return [_count(tool, outcome) for outcome in outcomes]


DELETE_SERVICE = {"service": "a.example"}
_CONFIG = {"type": "modsec-crs", "name": "one", "service": "a.example"}
_CACHE = {"plugin": "p", "job_name": "j", "file_name": "f"}
# (tool, arguments, the question when BunkerWeb answers, the question when it does not)
CASES: list[tuple[str, dict[str, Any], str, str]] = [
    (
        "delete_service",
        DELETE_SERVICE,
        "Delete service a.example? It has 42 settings and 3 custom configs.",
        "Delete service a.example?",
    ),
    (
        "delete_instances",
        {"instances": ["bw-1"]},
        "Delete instance bw-1? 3 instances are registered; the hosts keep running.",
        "Delete instance bw-1?",
    ),
    (
        "delete_instances",
        {"instances": ["bw-2", "bw-3", "gone"]},
        "Delete 3 instances: bw-2, bw-3, gone? 3 instances are registered; the hosts keep "
        "running. 2 named here will be skipped (unknown, or not added by the UI or API).",
        "Delete 3 instances: bw-2, bw-3, gone?",
    ),
    (
        "delete_configs",
        {"configs": [_CONFIG]},
        "Delete custom config modsec-crs/one (a.example)? It holds 2 lines.",
        "Delete custom config modsec-crs/one (a.example)?",
    ),
    (
        "delete_configs",
        {"configs": [_CONFIG, {**_CONFIG, "name": "two"}, {**_CONFIG, "name": "gone"}]},
        "Delete 3 custom configs: modsec-crs/one (a.example), modsec-crs/two (a.example), "
        "modsec-crs/gone (a.example)? They hold 4 lines. 1 named here will be skipped "
        "(missing, or not managed by the UI or API).",
        "Delete 3 custom configs: modsec-crs/one (a.example), modsec-crs/two (a.example), "
        "modsec-crs/gone (a.example)?",
    ),
    (
        "uninstall_plugin",
        {"plugin_id": "p"},
        'Uninstall plugin p? It is "My Plugin" version 1.2, with 1 setting. Its setting values, '
        "jobs and cache files are removed too.",
        "Uninstall plugin p?",
    ),
    (
        "stop_instances",
        {"hostname": "bw-1"},
        "Stop instance bw-1? It is 1 of 3 registered instances. It stops serving traffic and "
        "no tool here can start it again.",
        "Stop instance bw-1?",
    ),
    (
        "stop_instances",
        {"all": True},
        "Stop every instance? That is 3 instances: bw-1, bw-2, bw-3. They stop serving "
        "traffic and no tool here can start them again.",
        "Stop every instance?",
    ),
    (
        "delete_cache_files",
        {"files": [_CACHE]},
        "Delete cache file p/j/f (global)? BunkerWeb holds it; it comes back only when its job "
        "runs again.",
        "Delete cache file p/j/f (global)?",
    ),
    (
        "delete_cache_files",
        {"files": [_CACHE, {**_CACHE, "file_name": "gone"}]},
        "Delete 2 cache files: p/j/f (global), p/j/gone (global)? BunkerWeb holds 1 of them; "
        "they come back only when their jobs run again.",
        "Delete 2 cache files: p/j/f (global), p/j/gone (global)?",
    ),
]
CONFIRMED = sorted({case[0] for case in CASES})
IDS = [f"{case[0]}-{n}" for n, case in enumerate(CASES)]


@pytest.mark.asyncio
async def test_off_every_call_runs_and_tools_list_is_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lists = []
    for env in ({}, {"MCP_CONFIRM_DESTRUCTIVE": False, "MCP_STATE_KEY": "short"}):
        monkeypatch.delenv("MCP_CONFIRM_DESTRUCTIVE", raising=False)
        app, upstream = _build(monkeypatch, **{"MCP_CONFIRM_DESTRUCTIVE": False, **env})
        async with _http(app) as client:
            lists.append((await _rpc(client, "tools/list", {}))["result"]["tools"])
            for tool, arguments, _, _ in CASES:
                assert _payload(await _call(client, tool, arguments))["status"] == "success"
        assert upstream.writes == [case[0] for case in CASES]
    assert lists[0] == lists[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [MODERN, LEGACY])
async def test_on_tools_list_does_not_change(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    lists = []
    for on in (False, True):
        app, _ = _build(monkeypatch, MCP_CONFIRM_DESTRUCTIVE=on)
        async with _http(app) as client:
            reply = await _rpc(client, "tools/list", {}, version=version)
        lists.append(reply["result"]["tools"])
    assert lists[0] == lists[1]


@pytest.mark.asyncio
async def test_delete_service_asks_and_writes_only_once_accepted(
    monkeypatch: pytest.MonkeyPatch, capture: _Capture
) -> None:
    app, upstream = _build(monkeypatch)
    before = _counts("delete_service")
    async with _http(app, capture) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE)
        assert (
            question.message == "Delete service a.example? It has 42 settings and 3 custom configs."
        )
        assert question.schema["properties"]["confirm"]["type"] == "boolean"
        # A question is not a finished call: nothing written, logged or counted.
        assert upstream.writes == []
        assert capture.outcomes() == []
        assert _counts("delete_service") == before
        assert _payload(await question.answer(client))["status"] == "success"
    assert upstream.writes == ["delete_service"]
    assert capture.outcomes() == [("delete_service", "success")]
    assert _counts("delete_service") == [before[0] + 1, *before[1:]]


@pytest.mark.asyncio
async def test_singular_forms(monkeypatch: pytest.MonkeyPatch) -> None:
    app, upstream = _build(monkeypatch)
    upstream.settings = _service_settings(1)
    upstream.configs = [_config("one")]
    async with _http(app) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE)
    assert question.message == "Delete service a.example? It has 1 setting and 1 custom config."


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "arguments", "asked", "bare"), CASES, ids=IDS)
async def test_each_tool_names_its_target_and_what_goes_with_it(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any], asked: str, bare: str
) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app) as client:
        question = await _ask(client, tool, arguments)
        assert question.message == asked
        assert upstream.writes == []
        assert _payload(await question.answer(client))["status"] == "success"
    assert upstream.writes == [tool]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "arguments", "asked", "bare"), CASES, ids=IDS)
async def test_a_preview_that_fails_names_the_target_only(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any], asked: str, bare: str
) -> None:
    app, upstream = _build(monkeypatch)
    upstream.error = RuntimeError("upstream is down")
    async with _http(app) as client:
        question = await _ask(client, tool, arguments)
    assert question.message == bare
    assert upstream.writes == []


@pytest.mark.asyncio
async def test_the_time_limit_covers_the_whole_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    from bunkerweb_mcp import confirm

    assert confirm.PREVIEW_TIMEOUT == 5.0
    app, upstream = _build(monkeypatch)
    # delete_service reads twice, one after the other: each read is under the limit, both are not.
    monkeypatch.setattr(confirm, "PREVIEW_TIMEOUT", 0.5)
    upstream.delay = 0.3
    async with _http(app) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE)
    assert question.message == "Delete service a.example?"


@pytest.mark.asyncio
async def test_five_targets_are_named_and_the_rest_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, upstream = _build(monkeypatch)
    upstream.error = RuntimeError("down")
    async with _http(app) as client:
        question = await _ask(client, "delete_instances", {"instances": list("abcdefgh")})
        assert question.message == "Delete 8 instances: a, b, c, d, e and 3 more?"
        long = [f"modsec-{n}-" + "x" * 400 + f"-end{n}" for n in range(9)]
        upstream.error = None
        upstream.plugins = [{"id": "p", "name": "n" * 900, "version": "v" * 900}]
        for tool, arguments in (
            ("delete_instances", {"instances": long}),
            ("delete_configs", {"configs": [{**_CONFIG, "name": n, "service": n} for n in long]}),
            ("delete_cache_files", {"files": [{**_CACHE, "file_name": n} for n in long]}),
            ("uninstall_plugin", {"plugin_id": "p"}),
            ("delete_service", {"service": "s" * 900}),
        ):
            message = (await _ask(client, tool, arguments)).message
            assert len(message) < 500, (tool, len(message))
            if tool.startswith("delete_") and tool != "delete_service":
                # The end of a long name stays visible, and nothing is cut off the question.
                assert "and 4 more?" in message, message
                assert "-end4" in message, message


@pytest.mark.asyncio
async def test_control_characters_are_marked_in_the_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, upstream = _build(monkeypatch)
    hostile = "a\x00.exa\x1b[2Jm\u202epl\u200be\r\n\u2028\ud800"
    upstream.plugins = [{"id": "p", "name": 'My"\n\u202ePlugin', "version": "1\x07.2"}]
    async with _http(app) as client:
        service = await _ask(client, "delete_service", {"service": "a\x00.\u202eexample\n"})
        plugin = await _ask(client, "uninstall_plugin", {"plugin_id": "p"})
        instance = await _ask(client, "stop_instances", {"hostname": hostile[:-1]})
    for message in (service.message, plugin.message, instance.message):
        assert not [c for c in message if unicodedata.category(c)[0] == "C"], repr(message)
        assert "\u2028" not in message
    mark = "\ufffd"
    assert service.message.startswith(f"Delete service a{mark}.{mark}example{mark}?")
    assert f'It is "My\'{mark}{mark}Plugin" version ?, with 0 settings.' in plugin.message
    assert instance.message.startswith(
        f"Stop instance a{mark}.exa{mark}[2Jm{mark}pl{mark}e{mark}{mark}{mark}?"
    )


@pytest.mark.asyncio
async def test_previews_read_past_the_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CACHE_ENABLED", "true")
    app, upstream = _build(monkeypatch, CACHE_ENABLED=True)
    async with _http(app) as client:
        _payload(await _call(client, "get_service", DELETE_SERVICE))
        _payload(await _call(client, "list_instances", {}))
        upstream.reads.clear()
        _payload(await _call(client, "get_service", DELETE_SERVICE))
        assert upstream.reads == [], "the cache is not on"
        question = await _ask(client, "delete_service", DELETE_SERVICE)
        upstream.settings = _service_settings(7)
        upstream.instances = upstream.instances[:1]
        again = _Question(await question.answer(client), "delete_service", DELETE_SERVICE)
        stop = await _ask(client, "stop_instances", {"all": True})
    assert again.message == "Delete service a.example? It has 7 settings and 3 custom configs."
    assert stop.message.startswith("Stop every instance? That is 1 instance: bw-1.")
    assert upstream.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "content"),
    [("decline", None), ("cancel", None), ("accept", {"confirm": False}), ("accept", {})],
    ids=["decline", "cancel", "unticked", "empty-form"],
)
@pytest.mark.parametrize("tool", CONFIRMED)
async def test_anything_but_a_ticked_accept_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capture: _Capture,
    tool: str,
    action: str,
    content: dict[str, Any] | None,
) -> None:
    app, upstream = _build(monkeypatch)
    arguments = next(case[1] for case in CASES if case[0] == tool)
    before = _counts(tool)
    async with _http(app, capture) as client:
        question = await _ask(client, tool, arguments)
        reply = await question.answer(client, action, content)
    assert _payload(reply) == DECLINED
    assert upstream.writes == []
    assert capture.outcomes() == [(tool, "declined")]
    assert _counts(tool) == [before[0], before[1] + 1, *before[2:]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "caps"),
    [
        (MODERN, {}),
        (MODERN, {"elicitation": {"url": {}}}),
        (LEGACY, {}),
    ],
    ids=["modern-no-elicitation", "modern-url-only", "legacy"],
)
async def test_a_client_that_cannot_answer_runs_the_tool(
    monkeypatch: pytest.MonkeyPatch, version: str, caps: dict[str, Any]
) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app) as client:
        for tool, arguments, _, _ in CASES:
            reply = await _call(client, tool, arguments, version=version, caps=caps)
            assert _payload(reply)["status"] == "success", (tool, reply)
    assert upstream.writes == [case[0] for case in CASES]
    assert not {"get_service", "list_configs", "list_plugins", "list_cache"} & set(upstream.reads)


@pytest.mark.asyncio
async def test_a_bare_elicitation_capability_counts_as_forms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app) as client:
        await _ask(client, "delete_service", DELETE_SERVICE, caps={"elicitation": {}})
    assert upstream.writes == []


@pytest.mark.asyncio
async def test_rpc_and_ws_never_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app) as client:
        response = await client.post(
            "/rpc",
            json={"tool": "delete_service", "params": DELETE_SERVICE},
            headers={"authorization": f"Bearer {FULL}"},
        )
    assert response.status_code == 200, response.text
    assert upstream.writes == ["delete_service"]


@pytest.mark.asyncio
async def test_a_reader_is_refused_once_and_sees_no_preview(
    monkeypatch: pytest.MonkeyPatch, capture: _Capture
) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app, capture) as client:
        for tool, arguments, _, _ in CASES:
            reply = await _call(client, tool, arguments, token=READ)
            assert reply["result"]["isError"], reply
            assert "read-only" in reply["result"]["content"][0]["text"]
    assert upstream.reads == []
    assert upstream.writes == []
    assert capture.outcomes() == [(case[0], "forbidden") for case in CASES]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("delete_service", {"service": ""}),
        ("delete_service", {}),
        ("stop_instances", {}),
        ("stop_instances", {"hostname": "bw-1", "all": True}),
        ("delete_instances", {"instances": []}),
        ("delete_configs", {"configs": "nope"}),
    ],
    ids=["empty", "missing", "no-target", "two-targets", "empty-list", "wrong-type"],
)
async def test_invalid_arguments_are_refused_once_without_a_question(
    monkeypatch: pytest.MonkeyPatch,
    capture: _Capture,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app, capture) as client:
        reply = await _call(client, tool, arguments)
    assert reply["result"]["isError"], reply
    assert capture.outcomes() == [(tool, "validation_error")]
    assert upstream.reads == []
    assert upstream.writes == []


# --- Replay: an answer counts only for the same caller, tool, arguments and question ------------

_PEOPLE = {
    # token: (subject, display name). Alice's token is refreshed, and her name claim changes.
    "alice-1": ("sub-alice", "alice"),
    "alice-2": ("sub-alice", "alice.renamed"),
    "bob": ("sub-bob", "alice"),
}


def _build_oidc(monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, FakeBunkerWeb]:
    async def verify(self: OidcVerifier, token: str) -> Caller:
        subject, name = _PEOPLE[token]
        return Caller(name, "oidc", True, issuer="https://idp.test", subject=subject)

    monkeypatch.setattr(OidcVerifier, "verify", verify)
    return _build(
        monkeypatch,
        MCP_OIDC_ISSUER="https://idp.test",
        MCP_OIDC_AUDIENCE="mcp",
        MCP_PUBLIC_URL="http://localhost/mcp",
    )


def _rejected(reply: dict[str, Any]) -> bool:
    return reply.get("error", {}).get("message") == "Invalid or expired requestState"


@pytest.mark.asyncio
async def test_an_answer_from_another_caller_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    app, upstream = _build_oidc(monkeypatch)
    async with _http(app) as client:
        for asker, other in (("alice-1", "bob"), (FULL, "alice-1"), ("bob", FULL)):
            question = await _ask(client, "delete_service", DELETE_SERVICE, token=asker)
            reply = await question.answer(client, token=other)
            assert _rejected(reply), (asker, other, reply)
    assert upstream.writes == []


@pytest.mark.asyncio
async def test_the_same_person_with_a_refreshed_token_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, upstream = _build_oidc(monkeypatch)
    async with _http(app) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE, token="alice-1")
        reply = await question.answer(client, token="alice-2")
    assert _payload(reply)["status"] == "success"
    assert upstream.writes == ["delete_service"]


@pytest.mark.asyncio
async def test_an_answer_for_another_target_or_tool_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE)
        other_target = await question.answer(client, arguments={"service": "b.example"})
        other_tool = await question.answer(
            client, tool="uninstall_plugin", arguments={"plugin_id": "p"}
        )
        forged = _Question(
            await question.answer(client, state=False), "delete_service", DELETE_SERVICE
        )
    assert _rejected(other_target), other_target
    assert _rejected(other_tool), other_tool
    assert forged.message == question.message
    assert upstream.writes == []


@pytest.mark.asyncio
async def test_a_changed_preview_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE)
        upstream.settings = _service_settings(43)
        again = _Question(await question.answer(client), "delete_service", DELETE_SERVICE)
        assert again.message == "Delete service a.example? It has 43 settings and 3 custom configs."
        assert upstream.writes == []
        assert _payload(await again.answer(client))["status"] == "success"
    assert upstream.writes == ["delete_service"]


@pytest.mark.asyncio
async def test_a_preview_lost_before_the_answer_is_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE)
        upstream.error = RuntimeError("down")
        again = _Question(await question.answer(client), "delete_service", DELETE_SERVICE)
        assert again.message == "Delete service a.example?"
        assert upstream.writes == []
        assert _payload(await again.answer(client))["status"] == "success"
    assert upstream.writes == ["delete_service"]


@pytest.mark.asyncio
async def test_a_decline_sent_without_the_capability_still_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client was asked: what it declares on the answer does not undo that."""
    app, upstream = _build(monkeypatch)
    async with _http(app) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE)
        reply = await question.answer(client, "decline", caps={})
    assert _payload(reply) == DECLINED
    assert upstream.writes == []


# --- The key ------------------------------------------------------------------------------------

KEY = "k" * 32


@pytest.mark.parametrize("key", ["s3cret-value", "k" * 31], ids=["short", "one-under"])
def test_a_short_state_key_is_refused_without_showing_it(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    with pytest.raises(RuntimeError, match="MCP_STATE_KEY") as refused:
        _build(monkeypatch, MCP_STATE_KEY=key)
    text = str(refused.value)
    assert key not in text
    assert str(len(key)) not in text.replace("32", "")


def test_the_key_length_is_counted_in_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    _build(monkeypatch, MCP_STATE_KEY="é" * 16)


def test_several_workers_need_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKERS", "2")
    for env in ({}, {"MCP_STATE_KEY": ""}):
        with pytest.raises(RuntimeError, match="MCP_STATE_KEY"):
            _build(monkeypatch, **env)
    _build(monkeypatch, MCP_STATE_KEY=KEY)
    _build(monkeypatch, MCP_CONFIRM_DESTRUCTIVE=False)
    for workers in ("1", "", "auto"):
        monkeypatch.setenv("WORKERS", workers)
        _build(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False], ids=["shared-key", "own-keys"])
async def test_two_instances_complete_one_question_only_with_a_shared_key(
    monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    env = {"MCP_STATE_KEY": KEY} if shared else {}
    first, first_upstream = _build(monkeypatch, **env)
    second, second_upstream = _build(monkeypatch, **env)
    async with _http(first) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE)
    async with _http(second) as client:
        reply = await question.answer(client)
    assert first_upstream.writes == []
    if shared:
        assert _payload(reply)["status"] == "success"
        assert second_upstream.writes == ["delete_service"]
    else:
        assert _rejected(reply), reply
        assert second_upstream.writes == []


# --- Stdio --------------------------------------------------------------------------------------


class _Api(BaseHTTPRequestHandler):
    """Just enough of the BunkerWeb API, on localhost, for a stdio server to delete a service."""

    writes: list[str] = []

    def _reply(self, body: dict[str, Any]) -> None:
        payload = json.dumps({"status": "success", **body}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self._reply({"configs": []} if "/configs" in self.path else {"config": {}})

    def do_DELETE(self) -> None:  # noqa: N802
        self.writes.append(self.path)
        self._reply({})

    def log_message(self, format: str, *args: Any) -> None:
        return None


@pytest.fixture
def api() -> Iterator[str]:
    _Api.writes = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [MODERN, "legacy"])
async def test_stdio_asks_a_modern_client_with_forms_only(
    api: str, tmp_path: Path, mode: str
) -> None:
    asked: list[str] = []

    async def answer(context: Any, params: Any) -> ElicitResult:
        asked.append(params.message)
        return ElicitResult(action="decline")

    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "bunkerweb_mcp.cli"],
        env={
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "BUNKERWEB_BASE_URL": api,
            "SEARCH_MODE": "disabled",
            "MCP_ENABLE_SKILLS": "false",
            "MCP_CONFIRM_DESTRUCTIVE": "true",
        },
        cwd=tmp_path,
    )
    async with Client(server, mode=mode, elicitation_callback=answer) as client:
        result = await client.call_tool("delete_service", DELETE_SERVICE)
    assert not result.is_error, result
    if mode == MODERN:
        assert asked == ["Delete service a.example? It has 0 settings and 0 custom configs."]
        assert json.loads(result.content[0].text) == DECLINED  # type: ignore[union-attr]
        assert _Api.writes == []
    else:
        assert asked == []
        assert _Api.writes == ["/services/a.example"]


# --- What the question says about names is what the call does -----------------------------------

_CERT = {"plugin": "letsencrypt", "job_name": "certbot-renew", "file_name": "cert.pem"}
_STORED_CERT = "letsencrypt/certbot-renew/cert.pem (global)"
_HELD = "BunkerWeb holds it; it comes back only when its job runs again."
_NEAR = "BunkerWeb holds no exact match, but may delete the stored "
_BACK = " What is deleted comes back only when its job runs again."


def _cert_files(*names: str) -> list[dict[str, str]]:
    return [{"service": "global", **_CERT, "file_name": name} for name in names or ["cert.pem"]]


async def _ask_and_accept(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any], **upstream_data: Any
) -> tuple[str, list[str]]:
    """The question asked, and what an accept then removed."""
    app, upstream = _build(monkeypatch)
    for name, value in upstream_data.items():
        setattr(upstream, name, value)
    async with _http(app) as client:
        question = await _ask(client, tool, arguments)
        _payload(await question.answer(client))
    return question.message, upstream.deleted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [{"file_name": "cert.pem "}, {"job_name": "certbot-renew\n"}, {"plugin": " letsencrypt"}],
    ids=["padded-file", "newline-job", "padded-plugin"],
)
async def test_a_padded_cache_key_is_held_as_the_api_strips_it(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, str]
) -> None:
    message, deleted = await _ask_and_accept(
        monkeypatch,
        "delete_cache_files",
        {"files": [{**_CERT, **change}]},
        cache_files=_cert_files(),
    )
    assert message == f"Delete cache file {_STORED_CERT}? {_HELD}"
    assert deleted == ["cert.pem"]


@pytest.mark.asyncio
@pytest.mark.parametrize("old", [False, True], ids=["v1.6.20", "v1.6.14"])
@pytest.mark.parametrize(
    ("change", "shown"),
    [
        ({"plugin": "nothing"}, "nothing/certbot-renew/cert.pem (global)"),
        ({"file_name": "folder:cert.pem"}, "letsencrypt/certbot-renew/folder:cert.pem (global)"),
    ],
    ids=["other-plugin", "folder-prefix"],
)
async def test_a_key_that_some_versions_delete_is_named(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, str], shown: str, old: bool
) -> None:
    message, deleted = await _ask_and_accept(
        monkeypatch,
        "delete_cache_files",
        {"files": [{**_CERT, **change}]},
        cache_files=_cert_files(),
        old=old,
    )
    assert message == f"Delete cache file {shown}? {_NEAR}{_STORED_CERT}.{_BACK}"
    assert deleted == (["cert.pem"] if old else [])


@pytest.mark.asyncio
async def test_two_files_one_padded_are_both_held(monkeypatch: pytest.MonkeyPatch) -> None:
    message, deleted = await _ask_and_accept(
        monkeypatch,
        "delete_cache_files",
        {"files": [{**_CERT, "file_name": "cert.pem "}, {**_CERT, "file_name": " key.pem"}]},
        cache_files=_cert_files("cert.pem", "key.pem"),
    )
    assert "BunkerWeb holds 2 of them" in message
    assert deleted == ["cert.pem", "key.pem"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"name": "one "}, {"type": " modsec"}], ids=["name", "type"])
async def test_a_padded_config_key_is_held_as_the_api_strips_it(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, str]
) -> None:
    key = {"type": "modsec", "name": "one", **change}
    message, deleted = await _ask_and_accept(
        monkeypatch,
        "delete_configs",
        {"configs": [key]},
        configs=[_config("one", "global", type="modsec")],
    )
    assert message == "Delete custom config modsec/one (global)? It holds 2 lines."
    assert deleted == ["one"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "asked"),
    [("cert.pem", "CERT.PEM"), ("cert.pem", "c\u00e9rt.pem"), ("cert.pem  ", "cert.pem")],
    ids=["case", "accent", "stored-trailing-space"],
)
async def test_a_cache_file_the_database_may_match_is_named(
    monkeypatch: pytest.MonkeyPatch, stored: str, asked: str
) -> None:
    message, deleted = await _ask_and_accept(
        monkeypatch,
        "delete_cache_files",
        {"files": [{**_CERT, "file_name": asked}]},
        cache_files=_cert_files(stored),
        loose=True,
    )
    assert f"{_NEAR}{_STORED_CERT}." in message
    assert "does not hold" not in message
    assert deleted == [stored]


@pytest.mark.asyncio
async def test_a_config_the_database_may_match_is_named_not_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message, deleted = await _ask_and_accept(
        monkeypatch,
        "delete_configs",
        {"configs": [{**_CONFIG, "name": "ONE"}]},
        loose=True,
    )
    assert message == (
        "Delete custom config modsec-crs/ONE (a.example)? BunkerWeb holds no exact match, but may "
        "delete the stored modsec_crs/one (a.example)."
    )
    assert deleted == ["one"]


@pytest.mark.asyncio
async def test_an_exact_and_a_close_name_are_both_told(monkeypatch: pytest.MonkeyPatch) -> None:
    message, _ = await _ask_and_accept(
        monkeypatch,
        "delete_cache_files",
        {"files": [_CERT, {**_CERT, "file_name": "KEY.pem"}, {**_CERT, "file_name": "gone"}]},
        cache_files=_cert_files("cert.pem", "key.pem"),
    )
    assert "BunkerWeb holds 1 of them" in message
    assert "It may also delete the stored letsencrypt/certbot-renew/key.pem (global)." in message


@pytest.mark.asyncio
async def test_a_folder_entry_with_an_underscore_is_held_but_out_of_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = "folder:/a_b.tgz"
    message, deleted = await _ask_and_accept(
        monkeypatch,
        "delete_cache_files",
        {"files": [{**_CERT, "file_name": stored}]},
        cache_files=_cert_files(stored),
    )
    assert "does not hold" not in message
    assert message.endswith(
        f"BunkerWeb holds the stored letsencrypt/certbot-renew/{stored} (global), but cannot "
        "delete it by name: its API reads every _ in a folder: name as /."
    )
    assert deleted == []


@pytest.mark.asyncio
async def test_a_folder_entry_without_underscore_is_held_and_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = "folder:/var/cache/etc.tgz"
    message, deleted = await _ask_and_accept(
        monkeypatch,
        "delete_cache_files",
        {"files": [{**_CERT, "file_name": "folder:_var_cache_etc.tgz"}]},
        cache_files=_cert_files(stored),
    )
    assert message.endswith(_HELD)
    assert deleted == [stored]


# --- A single target in full, and what is acted on first ----------------------------------------


@pytest.mark.asyncio
async def test_two_long_names_give_two_questions(monkeypatch: pytest.MonkeyPatch) -> None:
    app, upstream = _build(monkeypatch)
    upstream.error = RuntimeError("down")
    names = [f"shop.frontend.eu-west-1.{env}.customers.example-company.com" for env in "ab"]
    long = "n" * 100 + "Q" + "n" * 100
    async with _http(app) as client:
        for name in names:
            question = await _ask(client, "delete_service", {"service": name})
            assert question.message == f"Delete service {name}?"
        for tool, arguments in (
            ("delete_instances", {"instances": [long]}),
            ("delete_configs", {"configs": [{**_CONFIG, "name": long}]}),
            ("delete_cache_files", {"files": [{**_CACHE, "file_name": long}]}),
        ):
            assert long in (await _ask(client, tool, arguments)).message, tool
        huge = (await _ask(client, "delete_service", {"service": "s" * 9000})).message
    assert len(huge) < 300


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments", "first"),
    [
        ("delete_instances", {"instances": [*"abcde", "bw-1"]}, "Delete 6 instances: bw-1, a, "),
        (
            "delete_configs",
            {"configs": [{**_CONFIG, "name": n} for n in [*"abcde", "one"]]},
            "Delete 6 custom configs: modsec-crs/one (a.example), modsec-crs/a ",
        ),
        (
            "delete_cache_files",
            {"files": [{**_CACHE, "file_name": n} for n in [*"abcde", "f"]]},
            "Delete 6 cache files: p/j/f (global), p/j/a ",
        ),
    ],
    ids=["instances", "configs", "cache"],
)
async def test_names_that_are_acted_on_come_first(
    monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any], first: str
) -> None:
    app, _ = _build(monkeypatch)
    async with _http(app) as client:
        question = await _ask(client, tool, arguments)
    assert question.message.startswith(first), question.message


# --- One answer runs once ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", CONFIRMED)
async def test_an_accepted_answer_runs_once(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    app, upstream = _build(monkeypatch)
    arguments = next(case[1] for case in CASES if case[0] == tool)
    async with _http(app) as client:
        question = await _ask(client, tool, arguments)
        # The same data again, as after a restart of the stopped host.
        data = (list(upstream.configs), list(upstream.instances), list(upstream.cache_files))
        _payload(await question.answer(client))
        upstream.configs, upstream.instances, upstream.cache_files = data
        replay = await question.answer(client)
    assert _rejected(replay), replay
    assert upstream.writes == [tool]


@pytest.mark.asyncio
async def test_a_declined_question_cannot_be_accepted_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, upstream = _build(monkeypatch)
    async with _http(app) as client:
        question = await _ask(client, "delete_service", DELETE_SERVICE)
        _payload(await question.answer(client, "decline"))
        replay = await question.answer(client)
    assert _rejected(replay), replay
    assert upstream.writes == []


def test_used_questions_are_forgotten_when_they_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    from bunkerweb_mcp import mcp_adapter

    codec = mcp_adapter._SingleUseCodec(KEY.encode(), 600.0)
    now = [1000.0]
    monkeypatch.setattr(mcp_adapter.time, "monotonic", lambda: now[0])
    for _ in range(3):
        codec.unseal(codec.seal(b"x"))
    now[0] += 601
    codec.unseal(codec.seal(b"x"))
    assert len(codec._used) == 1


# --- Hidden characters and plugin text -----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "char",
    ["\u200b", "\u3164", "\u034f", "\ufe0f", "\u2800", "\u115f", "\uffa0", "\U000e0100"],
    ids=lambda c: f"U+{ord(c):04X}",
)
async def test_a_hidden_character_is_marked(monkeypatch: pytest.MonkeyPatch, char: str) -> None:
    app, upstream = _build(monkeypatch)
    upstream.error = RuntimeError("down")
    async with _http(app) as client:
        question = await _ask(client, "delete_service", {"service": f"a{char}.example"})
    assert question.message == "Delete service a\ufffd.example?"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "version", ["1.0, with 0 settings", "", "1", "1.2.3.4", "v1.2", "1.2\n", None]
)
async def test_a_version_that_is_not_one_is_unknown(
    monkeypatch: pytest.MonkeyPatch, version: str | None
) -> None:
    app, upstream = _build(monkeypatch)
    upstream.plugins = [{"id": "p", "name": "P", "version": version}]
    async with _http(app) as client:
        question = await _ask(client, "uninstall_plugin", {"plugin_id": "p"})
    assert 'It is "P" version ?, with 0 settings.' in question.message


@pytest.mark.asyncio
async def test_a_plugin_name_cannot_leave_its_quotes(monkeypatch: pytest.MonkeyPatch) -> None:
    app, upstream = _build(monkeypatch)
    name = 'x\u201d \u201c\u00ab\u00bb\u2018\u2019\u201a\u201e\u300c\u300d\uff02`"'
    name += "[l](u) <b> \uff1cb\uff1e {y} \u27e8z\u27e9"
    upstream.plugins = [{"id": "p", "name": name, "version": "1.2.3"}]
    async with _http(app) as client:
        question = await _ask(client, "uninstall_plugin", {"plugin_id": "p"})
    shown = question.message.split('It is "')[1].split('" version 1.2.3,')[0]
    assert shown == "x' " + "'" * 7 + " " + "'" * 3 + " l (u) b b y z", shown
