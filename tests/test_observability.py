"""Tests for observability endpoints (metrics, health, readiness)."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from prometheus_client import REGISTRY

from bunkerweb_mcp.config import Settings
from bunkerweb_mcp.main import create_app
from bunkerweb_mcp.metrics import active_websockets

HTTPXAsyncClient = httpx.AsyncClient


class ASGIClient:
    """Minimal synchronous wrapper for HTTP-only ASGI tests."""

    def __init__(self, app) -> None:  # type: ignore[no-untyped-def]
        self.app = app

    def get(self, path: str) -> httpx.Response:
        async def request() -> httpx.Response:
            async with HTTPXAsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://test",
            ) as client:
                return await client.get(path)

        return asyncio.run(request())


class UnavailableUpstreamClient:
    """Fail readiness probes immediately."""

    async def __aenter__(self):  # type: ignore[no-untyped-def]
        return self

    async def __aexit__(self, *args) -> None:  # type: ignore[no-untyped-def]
        return None

    async def get(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise httpx.ConnectError("unavailable")


@pytest.fixture(autouse=True)
def open_http_settings(monkeypatch):
    """Probes and metrics need no token; start the app without one."""
    settings = Settings(MCP_ALLOW_UNAUTHENTICATED=True)
    monkeypatch.setattr("bunkerweb_mcp.main.get_settings", lambda: settings)


@pytest.fixture
def client():
    """Create a test client."""
    app = create_app()
    with patch(
        "bunkerweb_mcp.main.httpx.AsyncClient",
        return_value=UnavailableUpstreamClient(),
    ):
        yield ASGIClient(app)


class TestMetricsEndpoint:
    """Tests for the /metrics endpoint."""

    def test_metrics_endpoint_exists(self, client):
        """Test that /metrics endpoint is accessible."""
        response = client.get("/metrics")
        assert response.status_code == 200

    def test_metrics_content_type(self, client):
        """Test that /metrics returns Prometheus format."""
        response = client.get("/metrics")
        assert "text/plain" in response.headers["content-type"]

    def test_metrics_contains_active_websockets(self, client):
        """Test that metrics include active WebSocket gauge."""
        response = client.get("/metrics")
        assert response.status_code == 200
        assert b"mcp_active_websockets" in response.content

    def test_metrics_server_info(self, client):
        """Test that server info metric is present."""
        response = client.get("/metrics")
        assert response.status_code == 200
        assert b"mcp_server_info" in response.content


class TestHealthEndpoint:
    """Tests for the /health endpoint (liveness probe)."""

    def test_health_endpoint_exists(self, client):
        """Test that /health endpoint is accessible."""
        response = client.get("/health")
        assert response.status_code == 200

    def test_health_returns_json(self, client):
        """Test that /health returns JSON response."""
        response = client.get("/health")
        assert response.headers["content-type"] == "application/json"

    def test_health_status_healthy(self, client):
        """Test that /health returns healthy status."""
        response = client.get("/health")
        data = response.json()

        assert data["status"] == "healthy"
        assert "timestamp" in data

    def test_health_timestamp_format(self, client):
        """Test that timestamp is in ISO format."""
        response = client.get("/health")
        data = response.json()

        timestamp = data["timestamp"]
        assert "T" in timestamp  # ISO 8601 format
        assert timestamp.endswith("Z") or "+" in timestamp


class TestReadinessEndpoint:
    """Tests for the /ready endpoint (readiness probe)."""

    def test_readiness_endpoint_exists(self, client):
        """Test that /ready endpoint is accessible."""
        response = client.get("/ready")
        assert response.status_code in [200, 503]

    def test_readiness_returns_json(self, client):
        """Test that /ready returns JSON response."""
        response = client.get("/ready")
        assert response.headers["content-type"] == "application/json"

    def test_readiness_all_checks_pass(self, client):
        """Test readiness when all checks pass."""
        # Note: In test mode, readiness checks may fail due to unavailable dependencies
        # This is expected behavior
        response = client.get("/ready")
        data = response.json()

        assert response.status_code in [200, 503]
        assert data["status"] in ["ready", "not_ready"]
        assert "checks" in data
        assert "timestamp" in data

    def test_readiness_bunkerweb_api_down(self, client):
        """Test readiness when BunkerWeb API is down."""
        # In test environment, BunkerWeb API is unavailable
        response = client.get("/ready")
        data = response.json()

        # Should return not_ready status
        assert response.status_code == 503
        assert data["status"] == "not_ready"
        assert "bunkerweb_api" in data["checks"]

    def test_readiness_checks_structure(self, client):
        """Test that readiness response has expected structure."""
        response = client.get("/ready")
        data = response.json()

        assert "status" in data
        assert "checks" in data
        assert "timestamp" in data
        assert "bunkerweb_api" in data["checks"]
        assert "search_service" in data["checks"]

    def test_readiness_timestamp_format(self, client):
        """Test that timestamp is in ISO format."""
        response = client.get("/ready")
        data = response.json()

        timestamp = data["timestamp"]
        assert "T" in timestamp  # ISO 8601 format


class TestMetricsCollection:
    """Tests for metrics collection during operations."""

    def test_metrics_collection_structure(self, client):
        """Test that metrics collection infrastructure is in place."""
        # Get metrics from /metrics endpoint
        response = client.get("/metrics")
        content = response.content.decode()

        # Verify key metrics are defined (may have zero values)
        assert "mcp_tool_calls" in content or "# HELP mcp_tool_calls" in content
        assert "mcp_tool_duration_seconds" in content
        assert "mcp_active_websockets" in content

    def test_websocket_gauge_exists(self, client):
        """Test that WebSocket gauge metric exists and is accessible."""
        # Active websockets gauge should exist
        initial_value = active_websockets._value.get()
        assert isinstance(initial_value, (int, float))
        assert initial_value >= 0


def _get_metric_value(metric_name: str, **labels) -> float:
    """Helper to get current value of a metric with specific labels.

    Args:
        metric_name: Name of the metric
        **labels: Label key-value pairs

    Returns:
        Current metric value
    """
    for family in REGISTRY.collect():
        if family.name == metric_name:
            for sample in family.samples:
                if all(sample.labels.get(k) == v for k, v in labels.items()):
                    return sample.value
    return 0.0


class TestTracingIntegration:
    """Tests for OpenTelemetry tracing integration."""

    def test_tracing_setup_does_not_crash(self, client):
        """Test that tracing setup doesn't cause errors."""
        # If the app started successfully, tracing is working
        response = client.get("/health")
        assert response.status_code == 200

    @patch.dict("os.environ", {"OTEL_TRACING_ENABLED": "false"})
    def test_tracing_can_be_disabled(self):
        """Test that tracing can be disabled via environment variable."""
        app = create_app()
        test_client = ASGIClient(app)

        response = test_client.get("/health")
        assert response.status_code == 200

    @patch.dict("os.environ", {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://custom-jaeger:4317"})
    def test_custom_otlp_endpoint(self):
        """Test that custom OTLP endpoint can be configured."""
        app = create_app()
        test_client = ASGIClient(app)

        response = test_client.get("/health")
        assert response.status_code == 200


# A subprocess: the tracer provider, both instrumentations and the semantic convention are
# set once per process.
_TRACED_REQUESTS = """
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.testclient import TestClient

from bunkerweb_mcp import tracing

memory = InMemorySpanExporter()
tracing.OTLPSpanExporter = lambda **_: memory
from bunkerweb_mcp.main import app

with TestClient(app) as client:
    for token in ("probe-accepted-token", "probe-refused-token"):
        try:
            with client.websocket_connect(f"/ws?token={token}") as ws:
                ws.send_text('{"id": 1, "tool": "no_such_tool", "params": {}}')
                ws.receive_text()
        except Exception:
            assert token == "probe-refused-token"
    for path in ("/health", "/tools", "/rpc", "/mcp", "/mcp/", "/no-such-path"):
        client.post(f"{path}?token=probe-accepted-token&x=probe%23encoded")
        client.get(f"{path}?probe-bare-query")

trace.get_tracer_provider().force_flush()
spans = memory.get_finished_spans()
assert sum(span.kind is trace.SpanKind.SERVER for span in spans) >= 14
leaks = [(span.name, span.to_json()) for span in spans if "probe" in span.to_json()]
assert not leaks, leaks[:3]
urls = [str(span.attributes.get(key)) for span in spans for key in ("http.url", "url.path")]
assert any(url.endswith("/ws") for url in urls), urls
"""


@pytest.mark.parametrize("semconv", ["", "http", "http/dup"])
def test_spans_hold_no_query_string(semconv: str, tmp_path: Path) -> None:
    """A query string can be a credential (``/ws?token=``), so no span may hold one."""
    env = os.environ | {
        "BUNKERWEB_WEBSOCKET_TOKEN": "probe-accepted-token",
        "BUNKERWEB_BASE_URL": "http://127.0.0.1:9",
        "MCP_ALLOWED_HOSTS": "testserver",
        "OTEL_SEMCONV_STABILITY_OPT_IN": semconv,
        "OTEL_TRACING_ENABLED": "true",
        "SEARCH_MODE": "disabled",
    }
    child = subprocess.run(
        [sys.executable, "-c", _TRACED_REQUESTS],
        cwd=tmp_path,  # away from the checkout's ``.env``
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert child.returncode == 0, child.stderr[-3000:]


# Every header captured on both sides, with a stub in BunkerWeb's place.
_TRACED_HEADERS = """
import asyncio
import base64
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from starlette.testclient import TestClient

sent = []


class Stub(BaseHTTPRequestHandler):
    def do_GET(self):
        sent.append(self.headers["Authorization"])
        self.send_response(200)
        for name, value in (
            ("Content-Type", "application/json"),
            ("Content-Length", "2"),
            ("Set-Cookie", "session=probe-upstream-cookie"),
            ("X-Stub", "kept-answer"),
        ):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(b"{}")


stub = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
threading.Thread(target=stub.serve_forever, daemon=True).start()
os.environ["BUNKERWEB_BASE_URL"] = f"http://127.0.0.1:{stub.server_port}"

from bunkerweb_mcp import tracing

memory = InMemorySpanExporter()
tracing.OTLPSpanExporter = lambda **_: memory
from bunkerweb_mcp.client import BunkerWebClient
from bunkerweb_mcp.config import Settings
from bunkerweb_mcp.main import app

headers = {
    "Authorization": "Bearer probe-accepted-token",
    "Proxy-Authorization": "Basic probe-proxy",
    "x-mcp-token": "probe-accepted-token",
    "Cookie": "session=probe-cookie",
    "X-Operator-Secret": "probe-operator",
    "X-Harmless": "kept-value",
}


async def basic_ping():
    settings = Settings(
        BUNKERWEB_API_TOKEN="",
        BUNKERWEB_BASIC_USERNAME="user",
        BUNKERWEB_BASIC_PASSWORD="probe-password",
    )
    client = BunkerWebClient(settings)
    await client.ping()
    await client.close()


with TestClient(app) as client:
    with client.websocket_connect("/ws", headers=headers) as ws:
        ws.send_text('{"id": 1, "tool": "ping_api", "params": {}}')
        ws.receive_text()
    client.get("/tools", headers=headers)
    redirect = client.post(
        "/mcp?token=probe-query-token", headers=headers, follow_redirects=False
    )
    assert "probe-query-token" in redirect.headers["location"]
asyncio.run(basic_ping())

basic = base64.b64encode(b"user:probe-password").decode()
assert sent == ["Bearer probe-api-token", f"Basic {basic}"], sent

# A second setup must not grow the list of masked fields.
name = "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS"
masked = os.environ.get(name)
tracing.setup_tracing(app)
assert os.environ.get(name) == masked

trace.get_tracer_provider().force_flush()
spans = memory.get_finished_spans()
secrets = ["probe-accepted", "probe-api", "probe-proxy", "probe-cookie", "probe-upstream"]
secrets += ["probe-query", "probe-password", basic]
if os.environ.get(name, "").startswith("x-operator-secret"):
    secrets.append("probe-operator")
leaks = [
    (span.name, secret, span.to_json())
    for span in spans
    for secret in secrets
    if secret in span.to_json()
]
assert not leaks, leaks[:3]
attributes = [item for span in spans for item in span.attributes.items()]
for item in (
    ("http.request.header.x_harmless", ("kept-value",)),
    ("http.response.header.x_stub", ("kept-answer",)),
    ("http.request.header.authorization", ("[REDACTED]",)),
):
    assert item in attributes, item
"""


@pytest.mark.parametrize("operator", ["", "x-operator-secret"])
@pytest.mark.parametrize("semconv", ["", "http/dup"])
def test_spans_mask_credential_headers(semconv: str, operator: str, tmp_path: Path) -> None:
    """Capturing every header records no credential, and keeps the operator's own masks."""
    env = os.environ | {
        "BUNKERWEB_API_TOKEN": "probe-api-token",
        "BUNKERWEB_WEBSOCKET_TOKEN": "probe-accepted-token",
        "MCP_ALLOWED_HOSTS": "testserver",
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS": operator,
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST": ".*",
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE": ".*",
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": ".*",
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": ".*",
        "OTEL_SEMCONV_STABILITY_OPT_IN": semconv,
        "OTEL_TRACING_ENABLED": "true",
        "SEARCH_MODE": "disabled",
    }
    child = subprocess.run(
        [sys.executable, "-c", _TRACED_HEADERS],
        cwd=tmp_path,  # away from the checkout's ``.env``
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert child.returncode == 0, child.stderr[-3000:]


def test_dashboard_success_rate_leaves_out_refused_calls() -> None:
    """A refused or declined call is not a failure, as in the ``HighToolErrorRate`` alert."""
    dashboards = Path(__file__).resolve().parents[1] / "deploy" / "grafana" / "dashboards"
    ratios = [
        target["expr"]
        for path in dashboards.glob("*.json")
        for panel in json.loads(path.read_text())["panels"]
        for target in panel.get("targets", [])
        if 'status="success"' in target["expr"] and "mcp_tool_calls_total" in target["expr"]
    ]
    assert len(ratios) == 2
    for expr in ratios:
        assert 'mcp_tool_calls_total{status!~"forbidden|declined"}' in expr
