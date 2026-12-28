"""No tool argument, query string or token reaches the logs at the default level.

The server runs as a real process against a local stand-in for the BunkerWeb API. A fake client
object makes no ``httpx`` line and ``ASGITransport`` no uvicorn line, so neither shows the defect.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from hpack import Encoder
from websockets.sync.client import connect

from bunkerweb_mcp.utils.logging import configure_logging

SRC = Path(__file__).resolve().parents[1] / "src"
ARG = "zq7marker"  # in every argument value and every query string the tests send
FULL, READ, API = "tok-full-8d1f", "tok-read-2b7c", "tok-api-5a9e"
MODERN = "2026-07-28"

# One call for each outcome; the suffix tells the stand-in how to answer.
CALLS: list[tuple[str, dict[str, Any]]] = [
    ("get_service", {"service": f"{ARG}-ok"}),
    ("list_cache_files", {"plugin": f"{ARG}-ok"}),  # the argument goes into a query string
    ("get_service", {"service": f"{ARG}-404"}),
    ("get_service", {"service": f"{ARG}-500"}),
    ("get_service", {"service": f"{ARG}-drop"}),  # no answer at all
    ("get_service", {"service": f"{ARG}-garbage"}),  # 200 with an unexpected shape
    ("get_service", {"service": f"{ARG}-ok", "full": ARG}),  # refused by the model
    ("get_service", {"service": f"{ARG}/x"}),  # refused by the client
    (f"{ARG}_tool", {}),  # unknown tool
]
WRITE = ("delete_service", {"service": f"{ARG}-ok"})  # sent with the read token


class _BunkerWeb(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = self.path.partition("?")[0]
        if path.endswith("-drop"):
            self.close_connection = True
            return
        status = next((code for code in (404, 500) if path.endswith(f"-{code}")), 200)
        body: dict[str, Any] = {"status": "success", "data": {}}
        if path == "/cache":
            body["data"] = []
        if path.endswith("-garbage"):
            body["data"] = f"{ARG}-upstream"
        if status != 200:
            body = {"status": "error", "message": f"service {path} failed"}
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture(scope="module")
def upstream() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _BunkerWeb)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _env(upstream: str, level: str, **extra: str) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(SRC),
        "BUNKERWEB_BASE_URL": upstream,
        "BUNKERWEB_API_TOKEN": API,
        "BUNKERWEB_LOG_LEVEL": level,
        "BUNKERWEB_MAX_RETRIES": "1",
        "CACHE_ENABLED": "false",
        "SEARCH_MODE": "disabled",
        **extra,
    }


def _call_params(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "arguments": arguments}


def _http_calls(base: str) -> None:
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientInfo": {"name": "privacy", "version": "0"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    with httpx.Client(base_url=base, timeout=20) as client:
        for token, (name, arguments) in [*((FULL, call) for call in CALLS), (READ, WRITE)]:
            auth = {"authorization": f"Bearer {token}"}
            answer = client.post(
                f"/mcp/?note={ARG}",
                headers={
                    **auth,
                    "accept": "application/json, text/event-stream",
                    "mcp-protocol-version": MODERN,
                    "mcp-method": "tools/call",
                    "mcp-name": name,
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {**_call_params(name, arguments), "_meta": meta},
                },
            )
            assert answer.status_code in (200, 400), answer.text
            client.post(f"/rpc?note={ARG}", headers=auth, json={"tool": name, "params": arguments})
    ws = base.replace("http://", "ws://")
    for token, calls in ((FULL, CALLS), (READ, [WRITE])):
        # The deprecated query token, which uvicorn would write next to the path.
        with connect(f"{ws}/ws?token={token}&note={ARG}") as socket_:
            for name, arguments in calls:
                socket_.send(json.dumps({"tool": name, "params": arguments}))
                socket_.recv(timeout=20)


def _run_http(env: dict[str, str], tmp: Path) -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **env,
        "BUNKERWEB_WEBSOCKET_TOKEN": FULL,
        "MCP_READ_TOKEN": READ,
        "MCP_ALLOWED_HOSTS": f"127.0.0.1:{port}",
    }
    base = f"http://127.0.0.1:{port}"
    output = tmp / "http.log"
    with output.open("w") as sink:
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "bunkerweb_mcp.main:app", "--port", str(port)],
            env=env,
            cwd=tmp,
            stdout=sink,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 60
            while True:
                try:
                    httpx.get(f"{base}/health", timeout=5)
                    break
                except httpx.TransportError:
                    assert server.poll() is None and time.monotonic() < deadline, output.read_text()
                    time.sleep(0.1)
            _http_calls(base)
        finally:
            server.terminate()
            server.wait(timeout=30)
    return output.read_text()


def _run_stdio(env: dict[str, str], tmp: Path) -> str:
    output = tmp / "stdio.log"
    with output.open("w") as sink:
        server = subprocess.Popen(
            [sys.executable, "-m", "bunkerweb_mcp.cli"],
            env=env,
            cwd=tmp,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sink,
            text=True,
        )
        assert server.stdin and server.stdout
        killer = threading.Timer(60, server.kill)
        killer.start()

        def send(message: dict[str, Any]) -> None:
            assert server.stdin
            server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            server.stdin.flush()

        try:
            init = {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "privacy", "version": "0"},
            }
            send({"id": 0, "method": "initialize", "params": init})
            assert server.stdout.readline(), output.read_text()
            send({"method": "notifications/initialized"})
            for number, (name, arguments) in enumerate([*CALLS, WRITE], start=1):
                params = _call_params(name, arguments)
                send({"id": number, "method": "tools/call", "params": params})
                assert server.stdout.readline(), output.read_text()
            server.stdin.close()
            server.wait(timeout=30)
        finally:
            killer.cancel()
            server.kill()
            server.wait()
    return output.read_text()


RUNNERS = {"http": _run_http, "stdio": _run_stdio}


@pytest.mark.parametrize("transport", RUNNERS)
def test_default_level_logs_no_argument_or_token(
    transport: str, upstream: str, tmp_path: Path
) -> None:
    logs = RUNNERS[transport](_env(upstream, "INFO"), tmp_path)

    leaks = [line for line in logs.splitlines() if ARG in line or "tok-" in line]
    assert not leaks, "\n".join(leaks)
    # Quiet about arguments, not about calls or crashes.
    assert '"message": "tool_call"' in logs
    crashes = [
        record
        for record in map(json.loads, (x for x in logs.splitlines() if x.startswith("{")))
        if record["logger"] == "mcp.server.mcpserver.server"
    ]
    assert {record["level"] for record in crashes} == {"ERROR"}
    assert "ValidationError" in " ".join(record["error_type"] for record in crashes)
    # A BunkerWeb failure is an expected one: the client's line names it.
    assert "BunkerWeb API GET /services answered 500" in logs
    assert "BunkerWeb API GET /services failed: RemoteProtocolError" in logs
    assert all("client.py" in record["traceback_frames"] for record in crashes)
    if transport == "http":
        for line in ('"POST /rpc HTTP/1.1"', '"WebSocket /ws" [accepted]'):
            assert line in logs


@pytest.mark.parametrize("transport", RUNNERS)
def test_debug_level_keeps_the_detail(transport: str, upstream: str, tmp_path: Path) -> None:
    logs = RUNNERS[transport](_env(upstream, "DEBUG"), tmp_path)

    assert f"HTTP Request: GET {upstream}/services/{ARG}-ok" in logs
    assert "Tool 'get_service' failed" in logs
    assert f"HTTP Request: GET {upstream}/services/{ARG}-500" in logs
    # A token in a query string is never worth logging.
    assert FULL not in logs and READ not in logs


def test_hpack_never_logs_headers_at_debug(capsys: pytest.CaptureFixture[str]) -> None:
    """``hpack`` logs every header it encodes, the BunkerWeb API token included."""
    root = logging.getLogger()
    level, handlers = root.level, root.handlers[:]
    try:
        configure_logging("DEBUG")
        Encoder().encode([("authorization", f"Bearer {API}")])
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)

    assert API not in capsys.readouterr().err
