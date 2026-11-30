"""Tests for rate limiting functionality."""

import pytest
from httpx import ASGITransport, AsyncClient

from bunkerweb_mcp.config import Settings
from bunkerweb_mcp.main import create_app


def _use_settings(monkeypatch, **overrides):
    """Start the HTTP app without a token: these tests only exercise the rate limiter."""
    settings = Settings(MCP_ALLOW_UNAUTHENTICATED=True, **overrides)
    monkeypatch.setattr("bunkerweb_mcp.main.get_settings", lambda: settings)


@pytest.fixture
def app_with_rate_limiting(monkeypatch):
    """Create the app with rate limiting really enabled and small per-endpoint limits."""
    _use_settings(
        monkeypatch,
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_TOOLS="3/minute",
        RATE_LIMIT_RPC="2/minute",
    )
    return create_app()


@pytest.mark.asyncio
async def test_tools_endpoint_with_rate_limiting_enabled(app_with_rate_limiting):
    """/tools answers until the limit, then 429 with Retry-After."""
    transport = ASGITransport(app=app_with_rate_limiting)
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        statuses = [(await client.get("/tools")).status_code for _ in range(3)]
        limited = await client.get("/tools")
    assert statuses == [200, 200, 200]
    assert limited.status_code == 429
    assert "retry-after" in limited.headers


@pytest.mark.asyncio
async def test_rpc_endpoint_with_rate_limiting_enabled(app_with_rate_limiting):
    """/rpc runs until the limit, then 429 before any tool runs."""
    transport = ASGITransport(app=app_with_rate_limiting)
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        payload = {"tool": "mcp__bunkerweb__ping", "params": {}, "id": 1}
        first = [(await client.post("/rpc", json=payload)).status_code for _ in range(2)]
        limited = await client.post("/rpc", json=payload)
    assert all(code in (200, 404, 502) for code in first)
    assert limited.status_code == 429


@pytest.mark.asyncio
async def test_rate_limits_are_per_app_and_per_endpoint(monkeypatch):
    """A fresh app starts at zero, and /tools hits do not count against /rpc."""
    _use_settings(
        monkeypatch,
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_TOOLS="1/minute",
        RATE_LIMIT_RPC="1/minute",
    )
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        assert (await client.get("/tools")).status_code == 200
        assert (await client.get("/tools")).status_code == 429
        payload = {"tool": "mcp__bunkerweb__ping", "params": {}, "id": 1}
        assert (await client.post("/rpc", json=payload)).status_code != 429
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        assert (await client.get("/tools")).status_code == 200


@pytest.mark.parametrize("name", ["RATE_LIMIT_TOOLS", "RATE_LIMIT_RPC"])
def test_invalid_http_rate_limit_fails_at_startup(monkeypatch, name):
    """A bad limit with limiting on stops startup and names the setting and value."""
    _use_settings(monkeypatch, RATE_LIMIT_ENABLED=True, **{name: "typo"})
    with pytest.raises(RuntimeError, match=rf"{name}.*'typo'"):
        create_app()


@pytest.mark.parametrize("name", ["RATE_LIMIT_TOOLS", "RATE_LIMIT_RPC"])
def test_invalid_http_rate_limit_ignored_when_disabled(monkeypatch, name):
    """With limiting off, an invalid limit is never parsed."""
    _use_settings(monkeypatch, RATE_LIMIT_ENABLED=False, **{name: "typo"})
    create_app()


@pytest.mark.asyncio
async def test_rate_limiting_disabled_by_default(monkeypatch):
    """Test that rate limiting is disabled by default."""
    _use_settings(monkeypatch)
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        # Make many requests - should not be rate limited
        for _ in range(50):
            response = await client.get("/tools")
            assert response.status_code == 200


@pytest.mark.asyncio
async def test_websocket_rate_limiter():
    """Test WebSocket rate limiter class."""
    from bunkerweb_mcp.rate_limiter import WebSocketRateLimiter

    limiter = WebSocketRateLimiter(max_messages=5, window_seconds=60)
    connection_id = "test-connection"

    # First 5 messages should be allowed
    for _ in range(5):
        assert not limiter.check_rate_limit(connection_id)

    # 6th message should be rate limited
    assert limiter.check_rate_limit(connection_id)

    # Cleanup should remove tracking data
    limiter.cleanup_connection(connection_id)
    assert connection_id not in limiter._message_times
