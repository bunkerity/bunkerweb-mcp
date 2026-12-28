"""OIDC sign-in on the HTTP server: start-up, the three endpoints, metadata and ``/ws`` expiry."""

from __future__ import annotations

import json
import logging
import socket
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import test_callers
import test_oidc
from asgi import WebSocketSession
from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.websockets import WebSocketDisconnect
from test_callers import (
    ARGS,
    FULL,
    READ,
    TRANSPORTS,
    FakeBunkerWeb,
    _bearer,
    _build,
    _call,
    _Capture,
    _http,
    _listed,
    _listen,
    _mcp,
)
from test_oidc import AUDIENCE, Provider, token

from bunkerweb_mcp.auth import Authenticator
from bunkerweb_mcp.oidc import OidcVerifier

PUBLIC = "https://mcp.example.com/mcp"
METADATA = "/.well-known/oauth-protected-resource"
METADATA_URL = f"https://mcp.example.com{METADATA}/mcp"
PLAIN = 'Bearer realm="bunkerweb-mcp"'
CHALLENGE = f'{PLAIN}, resource_metadata="{METADATA_URL}", scope="bunkerweb:read bunkerweb:write"'
ENDPOINTS = ("mcp", "rpc")

# Fixtures of the two neighbouring files; ``no_cache`` applies itself to every test here.
capture = test_callers.capture
no_cache = test_callers.no_cache
provider = test_oidc.provider


@pytest.fixture(autouse=True)
def no_oidc_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ISSUER", "AUDIENCE", "CLAIM", "READ_VALUES", "WRITE_VALUES", "SCOPES"):
        monkeypatch.delenv(f"MCP_OIDC_{name}", raising=False)
    monkeypatch.delenv("MCP_PUBLIC_URL", raising=False)


@pytest.fixture
def verified(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every value the verifier is handed."""
    seen: list[str] = []
    real = OidcVerifier.verify

    async def spy(self: OidcVerifier, value: str) -> Any:
        seen.append(value)
        return await real(self, value)

    monkeypatch.setattr(OidcVerifier, "verify", spy)
    return seen


@pytest.fixture
def down() -> Iterator[str]:
    """An issuer nobody listens on: the port is bound, never put to listening."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{probe.getsockname()[1]}"


def _env(issuer: str, **extra: Any) -> dict[str, Any]:
    return {
        "MCP_OIDC_ISSUER": issuer,
        "MCP_OIDC_AUDIENCE": AUDIENCE,
        "MCP_PUBLIC_URL": PUBLIC,
        **extra,
    }


def _app(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, **extra: Any
) -> tuple[FastAPI, FakeBunkerWeb]:
    return _build(monkeypatch, **_env(provider.issuer, **extra))


def _reader(provider: Provider, **changes: Any) -> str:
    return token(provider, **changes)


def _writer(provider: Provider, **changes: Any) -> str:
    return token(provider, scope="bunkerweb:write", **changes)


# --- Start-up ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({"MCP_OIDC_ISSUER": "https://id.example.com"}, ["MCP_OIDC_AUDIENCE", "MCP_PUBLIC_URL"]),
        ({"MCP_OIDC_ISSUER": "https://id.example.com", "MCP_PUBLIC_URL": PUBLIC}, ["AUDIENCE"]),
        ({"MCP_OIDC_ISSUER": "https://id.example.com", "MCP_OIDC_AUDIENCE": "a"}, ["PUBLIC_URL"]),
        ({"MCP_OIDC_AUDIENCE": "a"}, ["MCP_OIDC_ISSUER"]),
        ({"MCP_PUBLIC_URL": PUBLIC}, ["MCP_OIDC_ISSUER"]),
        ({"MCP_OIDC_ISSUER": "", "MCP_OIDC_AUDIENCE": "a"}, ["MCP_OIDC_ISSUER"]),
        (_env("https://id.example.com", MCP_OIDC_CLAIM="groups"), ["MCP_OIDC_SCOPES"]),
        (_env("https://id.example.com", MCP_OIDC_CLAIM=""), ["MCP_OIDC_CLAIM"]),
        (_env("https://id.example.com", MCP_OIDC_AUDIENCE=" , "), ["MCP_OIDC_AUDIENCE"]),
        (_env("https://id.example.com", MCP_OIDC_READ_VALUES=""), ["MCP_OIDC_READ_VALUES"]),
        (_env("https://id.example.com", MCP_OIDC_READ_VALUES=","), ["MCP_OIDC_READ_VALUES"]),
        (_env("https://id.example.com", MCP_OIDC_WRITE_VALUES=""), ["MCP_OIDC_WRITE_VALUES"]),
        (_env("http://id.example.com"), ["MCP_OIDC_ISSUER", "https"]),
        (
            _env("https://id.example.com", MCP_PUBLIC_URL="http://mcp.example.com/mcp"),
            ["MCP_PUBLIC_URL", "https"],
        ),
        (
            _env("https://id.example.com", MCP_PUBLIC_URL="https://u:p@mcp.example.com/mcp"),
            ["MCP_PUBLIC_URL"],
        ),
        (_env("https://id.example.com", MCP_PUBLIC_URL=f"{PUBLIC}?a=1"), ["MCP_PUBLIC_URL"]),
        (_env("https://id.example.com", MCP_PUBLIC_URL=f'{PUBLIC}"'), ["MCP_PUBLIC_URL"]),
        (_env("https://id.example.com", MCP_OIDC_SCOPES='a b"c'), ["MCP_OIDC_SCOPES"]),
        (_env("https://u:hunter2@id.example.com"), ["MCP_OIDC_ISSUER"]),
        (_env("https://user@id.example.com/o/"), ["MCP_OIDC_ISSUER"]),
        (_env("https://id.example.com/o/?key=hunter2"), ["MCP_OIDC_ISSUER"]),
        (_env("https://id.example.com/o/#hunter2"), ["MCP_OIDC_ISSUER"]),
    ],
    ids=[
        "issuer-alone",
        "no-audience",
        "no-public-url",
        "audience-without-issuer",
        "public-url-without-issuer",
        "empty-issuer",
        "claim-without-scopes",
        "empty-claim",
        "empty-audience",
        "empty-read-values",
        "comma-read-values",
        "empty-write-values",
        "plain-http-issuer",
        "plain-http-public-url",
        "public-url-password",
        "public-url-query",
        "public-url-quote",
        "scope-quote",
        "issuer-password",
        "issuer-user",
        "issuer-query",
        "issuer-fragment",
    ],
)
def test_bad_settings_refuse_to_start(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, Any], named: list[str]
) -> None:
    # The full token is set, so only the OIDC settings can be the reason.
    with pytest.raises(RuntimeError) as exc:
        _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL, **env)
    for name in named:
        assert name in str(exc.value)
    assert "hunter2" not in str(exc.value)


@pytest.mark.parametrize("host", ["localhost:8080", "127.0.0.1", "[::1]"])
def test_plain_http_is_accepted_on_this_machine(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    _build(monkeypatch, **_env(f"http://{host}", MCP_PUBLIC_URL=f"http://{host}/mcp"))


def test_oidc_alone_starts_with_writes_and_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app, _ = _build(
        monkeypatch, **_env("https://id.example.com", BUNKERWEB_LOGS_PATH=str(tmp_path))
    )
    assert "Write tools that are not in the list" in app.state.fastmcp.instructions


def test_a_provider_that_is_down_does_not_stop_the_start(
    monkeypatch: pytest.MonkeyPatch, down: str
) -> None:
    _build(monkeypatch, **_env(down))


def test_a_claim_with_its_scopes_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    _build(
        monkeypatch,
        **_env(
            "https://id.example.com",
            MCP_OIDC_CLAIM="groups",
            MCP_OIDC_SCOPES="openid profile",
            MCP_OIDC_READ_VALUES="BunkerWeb Readers",
        ),
    )


def test_empty_oidc_settings_leave_oidc_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Compose file passes an unset variable through as an empty one."""
    _build(
        monkeypatch,
        BUNKERWEB_WEBSOCKET_TOKEN=FULL,
        MCP_OIDC_ISSUER="",
        MCP_OIDC_AUDIENCE="",
        MCP_PUBLIC_URL="",
        MCP_OIDC_SCOPES="",
    )


@pytest.mark.parametrize(
    ("extra", "warned"),
    [
        ({}, 1),
        ({"MCP_OIDC_CLAIM": "scp", "MCP_OIDC_SCOPES": "openid"}, 1),
        ({"MCP_OIDC_CLAIM": "groups", "MCP_OIDC_SCOPES": "openid"}, 0),
        ({"MCP_READ_ONLY": True}, 0),
    ],
    ids=["default", "scp", "groups", "read-only"],
)
def test_a_scope_claim_warns_once_at_start(
    monkeypatch: pytest.MonkeyPatch, capture: _Capture, extra: dict[str, Any], warned: int
) -> None:
    logger = logging.getLogger("bunkerweb_mcp.main")  # create_app replaces the root handlers
    logger.addHandler(capture)
    try:
        _build(monkeypatch, **_env("https://id.example.com", **extra))
    finally:
        logger.removeHandler(capture)
    lines = [line for line in capture.lines if "MCP_OIDC_CLAIM" in line]
    assert len(lines) == warned
    assert all("write" in line for line in lines)


# --- Callers ----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_oidc_reader_and_writer(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, transport: str
) -> None:
    app, upstream = _app(monkeypatch, provider)
    async with _http(app) as client:
        read, answer = await _call(app, client, transport, "ping_api", {}, _reader(provider))
        assert read == "success", answer
        refused, _ = await _call(
            app, client, transport, "run_jobs", ARGS["run_jobs"], _reader(provider)
        )
        assert refused == "forbidden"
        assert "run_jobs" not in upstream.calls
        await _call(app, client, transport, "run_jobs", ARGS["run_jobs"], _writer(provider))
        assert upstream.calls.count("run_jobs") == 1
        if transport.startswith("mcp"):
            assert "run_jobs" not in await _listed(client, _reader(provider))
            assert "run_jobs" in await _listed(client, _writer(provider))


@pytest.mark.asyncio
async def test_a_read_only_server_gives_no_write_to_an_oidc_writer(provider: Provider) -> None:
    verifier = OidcVerifier(
        issuer=provider.issuer,
        audiences=[AUDIENCE],
        claim="scope",
        read_values=["bunkerweb:read"],
        write_values=["bunkerweb:write"],
    )
    headers = Headers(_bearer(_writer(provider)))
    for read_only in (True, False):
        auth = Authenticator(full_token=None, read_token=None, read_only=read_only, oidc=verifier)
        assert auth.configured
        caller = await auth.authenticate(headers)
        assert (caller.source, caller.can_write) == ("oidc", not read_only)


@pytest.mark.asyncio
async def test_only_the_first_authorization_header_counts(
    monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> None:
    app, upstream = _app(monkeypatch, provider)
    headers = [("authorization", "Bearer nope"), ("authorization", f"Bearer {_writer(provider)}")]
    async with _http(app) as client:
        response = await client.post("/rpc", json={"tool": "ping_api"}, headers=headers)
    assert response.status_code == 401
    assert upstream.calls == []


# --- Static tokens next to OIDC ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("state", ["up", "down"])
async def test_static_tokens_work_next_to_oidc(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, down: str, transport: str, state: str
) -> None:
    provider.issuer = down if state == "down" else provider.url
    app, upstream = _app(monkeypatch, provider, BUNKERWEB_WEBSOCKET_TOKEN=FULL, MCP_READ_TOKEN=READ)
    async with _http(app) as client:
        refused, _ = await _call(app, client, transport, "run_jobs", ARGS["run_jobs"], READ)
        await _call(app, client, transport, "run_jobs", ARGS["run_jobs"], FULL)
    assert refused == "forbidden"
    assert upstream.calls == ["run_jobs"]
    assert provider.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_static_token_is_checked_before_the_provider_is_asked(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, verified: list[str], transport: str
) -> None:
    """A full token that the provider would accept as a reader stays the full token."""
    full = _reader(provider)
    app, upstream = _app(monkeypatch, provider, BUNKERWEB_WEBSOCKET_TOKEN=full)
    async with _http(app) as client:
        await _call(app, client, transport, "run_jobs", ARGS["run_jobs"], full)
    assert upstream.calls == ["run_jobs"]
    assert verified == []
    assert provider.requests == []


# --- Where a provider token is accepted -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("static", [{}, {"BUNKERWEB_WEBSOCKET_TOKEN": FULL}], ids=["oidc", "both"])
async def test_a_provider_token_outside_authorization_is_never_verified(
    monkeypatch: pytest.MonkeyPatch,
    provider: Provider,
    verified: list[str],
    static: dict[str, Any],
) -> None:
    app, upstream = _app(monkeypatch, provider, **static)
    jwt = _writer(provider)
    body = {"tool": "run_jobs", "params": ARGS["run_jobs"]}
    async with _http(app) as client:
        for path, headers in (
            (f"/rpc?token={jwt}", {}),
            ("/rpc", {"x-mcp-token": jwt}),
            (f"/mcp/?token={jwt}", {}),
            ("/mcp/", {"x-mcp-token": jwt}),
        ):
            response = await client.post(path, json=body, headers=headers)
            assert response.status_code == 401, path
        for url, headers in ((f"/ws?token={jwt}", {}), ("/ws", {"x-mcp-token": jwt})):
            with pytest.raises(WebSocketDisconnect) as closed:
                async with WebSocketSession(app, url, host="localhost", headers=headers):
                    pass
            assert closed.value.code == 1008
    assert verified == []
    assert provider.requests == []
    assert upstream.calls == []


# --- Statuses and challenges ------------------------------------------------------------------


async def _post(client: Any, endpoint: str, value: str | None) -> Any:
    if endpoint == "mcp":
        return await _mcp(client, "tools/list", {}, value)
    return await client.post("/rpc", json={"tool": "ping_api"}, headers=_bearer(value))


async def _ws_close_code(app: FastAPI, value: str | None) -> int:
    with pytest.raises(WebSocketDisconnect) as closed:
        async with WebSocketSession(app, "/ws", host="localhost", headers=_bearer(value)):
            pass
    return closed.value.code


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ENDPOINTS)
async def test_statuses_and_challenges(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, endpoint: str
) -> None:
    app, upstream = _app(monkeypatch, provider)
    cases = [
        (None, 401, CHALLENGE),
        ("not-a-token", 401, f'{CHALLENGE}, error="invalid_token"'),
        (_writer(provider, aud="other"), 401, f'{CHALLENGE}, error="invalid_token"'),
        (token(provider, scope="openid"), 403, f'{CHALLENGE}, error="insufficient_scope"'),
    ]
    async with _http(app) as client:
        for value, status, challenge in cases:
            response = await _post(client, endpoint, value)
            assert response.status_code == status, response.text
            assert response.headers["www-authenticate"] == challenge
            assert "retry-after" not in response.headers
            assert await _ws_close_code(app, value) == 1008
    assert upstream.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ENDPOINTS)
async def test_provider_down_is_503_without_a_challenge(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, down: str, endpoint: str
) -> None:
    provider.issuer = down
    app, _ = _app(monkeypatch, provider)
    value = _writer(provider)
    async with _http(app) as client:
        response = await _post(client, endpoint, value)
        assert await _ws_close_code(app, value) == 1008
    assert response.status_code == 503
    assert response.headers["retry-after"] == "10"
    assert "www-authenticate" not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ENDPOINTS)
async def test_without_oidc_the_challenge_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL)
    async with _http(app) as client:
        for value in (None, "wrong", "a.b.c"):
            response = await _post(client, endpoint, value)
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == PLAIN
            assert response.json() == {"detail": "Invalid MCP token"}


# --- Protected resource metadata (RFC 9728) ---------------------------------------------------


@pytest.mark.asyncio
async def test_metadata(monkeypatch: pytest.MonkeyPatch, provider: Provider) -> None:
    app, _ = _app(monkeypatch, provider)
    expected = {
        "resource": PUBLIC,
        "authorization_servers": [provider.issuer],
        "scopes_supported": ["bunkerweb:read", "bunkerweb:write"],
        "bearer_methods_supported": ["header"],
    }
    async with _http(app) as client:
        for path in (METADATA, f"{METADATA}/mcp", f"{METADATA}/mcp/"):
            for headers in ({}, {"host": "evil.example", "origin": "https://evil.example"}):
                response = await client.get(path, headers=headers)
                assert response.status_code == 200, path
                assert response.json() == expected
        for path in (f"{METADATA}/other", f"{METADATA}/mcp/other", f"{METADATA}x", f"{METADATA}/"):
            assert (await client.get(path)).status_code == 404, path
    assert provider.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("written", "resource", "path"),
    [
        ("https://mcp.example.com/", "https://mcp.example.com", ""),
        ("https://mcp.example.com", "https://mcp.example.com", ""),
        (f"{PUBLIC}/", PUBLIC, "/mcp"),
    ],
)
async def test_metadata_resource_has_no_final_slash(
    monkeypatch: pytest.MonkeyPatch, written: str, resource: str, path: str
) -> None:
    """Claude Code refuses ``resource`` ending in ``/`` when it connects without it."""
    app, _ = _build(monkeypatch, **_env("https://id.example.com", MCP_PUBLIC_URL=written))
    async with _http(app) as client:
        for one in (METADATA, f"{METADATA}{path}", f"{METADATA}{path}/"):
            response = await client.get(one)
            assert response.json()["resource"] == resource, one
        if not path:
            assert (await client.get(f"{METADATA}/mcp")).status_code == 404
        challenge = (await _post(client, "rpc", None)).headers["www-authenticate"]
    assert f'resource_metadata="https://mcp.example.com{METADATA}{path}"' in challenge


@pytest.mark.asyncio
async def test_no_metadata_without_oidc(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = _build(monkeypatch, BUNKERWEB_WEBSOCKET_TOKEN=FULL)
    async with _http(app) as client:
        for path in (METADATA, f"{METADATA}/mcp", f"{METADATA}/mcp/"):
            assert (await client.get(path)).status_code == 404


# --- /ws ends with its token ------------------------------------------------------------------


@pytest.fixture
def server_time(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The clock ``/ws`` reads; set ``server_time[0]`` to move it."""
    now = [time.time()]
    monkeypatch.setattr("bunkerweb_mcp.main.time", SimpleNamespace(time=lambda: now[0]))
    return now


async def _ping(ws: WebSocketSession) -> Any:
    await ws.send_json({"tool": "ping_api", "params": {}})
    return await ws.receive_json()


def _socket(app: FastAPI, value: str) -> WebSocketSession:
    return WebSocketSession(app, "/ws", host="localhost", headers=_bearer(value))


@pytest.mark.asyncio
async def test_ws_keeps_a_token_accepted_inside_the_leeway(
    monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> None:
    app, _ = _app(monkeypatch, provider)
    async with _socket(app, _reader(provider, exp=int(time.time()) - 10)) as ws:
        assert "result" in await _ping(ws)
        assert "result" in await _ping(ws)


@pytest.mark.asyncio
async def test_ws_idle_connection_closes_when_the_token_expires(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, server_time: list[float]
) -> None:
    app, _ = _app(monkeypatch, provider)
    exp = int(time.time()) + 600
    # 0.2 s before exp plus the verifier's 30 s of leeway.
    server_time[0] = exp + 30 - 0.2
    async with _socket(app, _reader(provider, exp=exp)) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            await ws.receive_text()
    assert closed.value.code == 1008


@pytest.mark.asyncio
async def test_ws_busy_connection_closes_before_its_next_call(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, server_time: list[float]
) -> None:
    app, upstream = _app(monkeypatch, provider)
    exp = int(time.time()) + 600

    async def ping() -> Any:
        upstream.calls.append("ping")
        server_time[0] = exp + 30  # the token expires while this call runs
        return SimpleNamespace(model_dump=lambda **_: {"status": "success"})

    upstream.ping = ping  # type: ignore[attr-defined]
    async with _socket(app, _reader(provider, exp=exp)) as ws:
        # Both are queued before the server reads either: it never waits for the second.
        await ws.send_json({"id": 1, "tool": "ping_api", "params": {}})
        await ws.send_json({"id": 2, "tool": "ping_api", "params": {}})
        assert (await ws.receive_json())["id"] == 1
        with pytest.raises(WebSocketDisconnect) as closed:
            await ws.receive_text()
    assert closed.value.code == 1008
    assert upstream.calls == ["ping"]


@pytest.mark.asyncio
async def test_ws_with_a_static_token_has_no_deadline(
    monkeypatch: pytest.MonkeyPatch, provider: Provider, server_time: list[float]
) -> None:
    app, _ = _app(monkeypatch, provider, BUNKERWEB_WEBSOCKET_TOKEN=FULL)
    server_time[0] = time.time() + 10**9
    async with _socket(app, FULL) as ws:
        assert "result" in await _ping(ws)


# --- The log ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_log_line_of_an_oidc_call(
    monkeypatch: pytest.MonkeyPatch,
    provider: Provider,
    capture: _Capture,
) -> None:
    app, _ = _app(monkeypatch, provider)
    name = 'alice\n{"message": "tool_call"}'
    good = _writer(provider, preferred_username=name)
    bad = _writer(provider, aud="other")
    logging.getLogger().setLevel(logging.DEBUG)
    _listen(capture)
    async with _http(app) as client:
        await _post(client, "rpc", bad)
        await _post(client, "rpc", good)
    (record,) = capture.tool_calls()
    assert (record["caller"], record["source"], record["subject"]) == (name, "oidc", "user-42")
    assert all("\n" not in line and json.loads(line) for line in capture.lines)
    for line in capture.lines:
        assert good not in line and bad not in line
