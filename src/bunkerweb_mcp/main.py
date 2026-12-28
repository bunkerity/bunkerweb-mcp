"""FastAPI application exposing MCP-compatible endpoints."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
import limits
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import JSONResponse, Response
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from slowapi.util import get_remote_address
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .auth import Authenticator, AuthRefused, Caller, as_caller
from .client import BunkerWebClient, split_credentials
from .config import Settings, get_settings
from .exceptions import ToolExecutionError, ToolForbiddenError, ToolValidationError
from .mcp_adapter import create_fastmcp_server
from .metrics import active_websockets, initialize_metrics, record_tool_call
from .oidc import LEEWAY, OidcVerifier, is_secure
from .prompt_catalog import load_catalog
from .rate_limiter import WebSocketRateLimiter
from .redaction import policy_from_settings
from .tools import Tools
from .tools.registry import UNCONFIRMED_WRITE_HINT, effect_for, is_write
from .tracing import setup_tracing
from .utils.logging import configure_logging

LOGGER = logging.getLogger(__name__)

_METADATA_PATH = "/.well-known/oauth-protected-resource"
# What may stand between quotes in a WWW-Authenticate header (RFC 6749, NQCHAR).
_QUOTABLE = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")


@dataclass(frozen=True, slots=True)
class _Oidc:
    """What OIDC sign-in adds to the app."""

    verifier: OidcVerifier
    metadata: dict[str, Any]
    metadata_url: str
    path: str  # of MCP_PUBLIC_URL, without a final slash
    scopes: list[str]


def _listed(name: str, value: str) -> list[str]:
    """Split a comma-separated setting, refusing an empty one."""
    items = [item.strip() for item in value.split(",") if item.strip()]
    if not items:
        raise RuntimeError(f"{name} is empty.")
    return items


def _build_oidc(settings: Settings) -> _Oidc | None:
    """Read the OIDC settings. A half-finished configuration stops the start.

    Raises:
        RuntimeError: A setting is missing, empty or unusable. The message names it.
    """
    issuer, audience, public_url = (
        settings.oidc_issuer,
        settings.oidc_audience,
        settings.public_url,
    )
    if issuer is None:
        if audience is not None or public_url is not None:
            raise RuntimeError(
                "MCP_OIDC_AUDIENCE or MCP_PUBLIC_URL is set without MCP_OIDC_ISSUER: set the "
                "issuer to turn OIDC sign-in on, or unset both."
            )
        return None
    if audience is None or public_url is None:
        missing = [
            name
            for name, value in (("MCP_OIDC_AUDIENCE", audience), ("MCP_PUBLIC_URL", public_url))
            if value is None
        ]
        raise RuntimeError(f"MCP_OIDC_ISSUER is set: also set {' and '.join(missing)}.")

    claim = settings.oidc_claim.strip()
    if not claim:
        raise RuntimeError("MCP_OIDC_CLAIM is empty.")
    read_values = _listed("MCP_OIDC_READ_VALUES", settings.oidc_read_values)
    write_values = _listed("MCP_OIDC_WRITE_VALUES", settings.oidc_write_values)
    if settings.oidc_scopes is not None:
        scopes = settings.oidc_scopes.replace(",", " ").split()
    elif claim == "scope":
        scopes = read_values + write_values
    else:
        raise RuntimeError(
            "MCP_OIDC_SCOPES is required when MCP_OIDC_CLAIM is not 'scope': name the scopes "
            "a client has to request."
        )
    if not scopes or not all(_QUOTABLE.fullmatch(scope) for scope in scopes):
        raise RuntimeError(
            "MCP_OIDC_SCOPES (or the read and write values) must hold scope names without "
            "spaces, quotes, backslashes or non-ASCII characters."
        )

    parts = urlsplit(public_url)
    if (
        not is_secure(public_url)
        or not _QUOTABLE.fullmatch(public_url)
        or "@" in parts.netloc  # it is published as is, so no user or password
        or parts.query
        or parts.fragment
    ):
        raise RuntimeError(
            "MCP_PUBLIC_URL must be an https URL (http is accepted for localhost only) "
            "without user, query or fragment."
        )
    if claim in ("scope", "scp") and not settings.read_only:
        LOGGER.warning(
            "MCP_OIDC_CLAIM is '%s': everyone to whom the provider gives a write scope can "
            "write. Limit who gets it at the provider, or use a group or role claim.",
            claim,
        )
    path = parts.path.rstrip("/")
    return _Oidc(
        verifier=OidcVerifier(
            issuer=issuer,
            audiences=_listed("MCP_OIDC_AUDIENCE", audience),
            claim=claim,
            read_values=read_values,
            write_values=write_values,
        ),
        # Built from the settings only: the request's Host header has no say.
        metadata={
            # Claude Code refuses a final slash when it connects to the address without one.
            "resource": public_url.rstrip("/"),
            "authorization_servers": [issuer],
            "scopes_supported": scopes,
            "bearer_methods_supported": ["header"],
        },
        metadata_url=f"{parts.scheme}://{parts.netloc}{_METADATA_PATH}{path}",
        path=unquote(path),
        scopes=scopes,
    )


def _several_workers() -> bool:
    """Whether the container starts more than one server process (WORKERS, see the Dockerfile)."""
    try:
        return int(os.environ.get("WORKERS", "")) > 1
    except ValueError:
        return False


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    logs_path = settings.bunkerweb_logs_path
    oidc = _build_oidc(settings)
    authenticator = Authenticator(
        full_token=settings.get_websocket_token(),
        read_token=settings.get_read_token(),
        read_only=settings.read_only,
        oidc=oidc.verifier if oidc else None,
        metadata_url=oidc.metadata_url if oidc else None,
        scopes=oidc.scopes if oidc else (),
    )
    if logs_path is not None and not authenticator.configured:
        raise RuntimeError(
            "BUNKERWEB_WEBSOCKET_TOKEN is required when BUNKERWEB_LOGS_PATH is configured "
            "(MCP_READ_TOKEN or MCP_OIDC_ISSUER also counts)"
        )
    if not authenticator.configured:
        if not (settings.read_only or settings.allow_unauthenticated):
            raise RuntimeError(
                "Refusing to start the HTTP server: write tools are enabled and "
                "BUNKERWEB_WEBSOCKET_TOKEN is not set, so anyone who can reach the port could "
                "change BunkerWeb. Set BUNKERWEB_WEBSOCKET_TOKEN, MCP_READ_TOKEN or "
                "MCP_OIDC_ISSUER, or set MCP_READ_ONLY=true, or set "
                "MCP_ALLOW_UNAUTHENTICATED=true to accept the risk."
            )
        LOGGER.warning(
            "HTTP endpoints are unauthenticated (BUNKERWEB_WEBSOCKET_TOKEN is not set, %s)",
            "read-only mode" if settings.read_only else "MCP_ALLOW_UNAUTHENTICATED=true",
        )
    if settings.confirm_destructive and settings.state_key is None and _several_workers():
        raise RuntimeError(
            "MCP_STATE_KEY is required with MCP_CONFIRM_DESTRUCTIVE=true and WORKERS above 1: "
            "every worker must seal a question with the same key."
        )
    # Only these two make a reader: the full token writes, and no credential is warned above.
    if (settings.get_read_token() or oidc) and not settings.redact_secrets:
        LOGGER.warning(
            "Readers can read passwords, private keys and BunkerWeb's own API token, some of "
            "which allow writes by another way; set BUNKERWEB_REDACT_SECRETS=true"
        )
    client = BunkerWebClient(settings=settings)
    prompt_catalog = load_catalog(settings)
    tools = Tools(
        client,
        prompt_catalog=prompt_catalog,
        logs_path=logs_path,
        redaction=policy_from_settings(settings),
        read_only=settings.read_only,
        require_caller=True,
    )
    fastmcp_server = create_fastmcp_server(settings, tools)

    try:
        ws_rate = limits.parse(settings.rate_limit_ws)
    except ValueError as exc:
        raise RuntimeError(f"Invalid RATE_LIMIT_WS {settings.rate_limit_ws!r}: {exc}") from exc
    ws_rate_limiter = WebSocketRateLimiter(
        max_messages=ws_rate.amount, window_seconds=ws_rate.get_expiry()
    )

    # One Host/Origin policy for /mcp (inside the SDK), /rpc, /ws and /tools.
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=settings.mcp_enable_dns_rebinding_protection,
        allowed_hosts=[h.strip() for h in settings.mcp_allowed_hosts.split(",") if h.strip()],
        allowed_origins=[o.strip() for o in settings.mcp_allowed_origins.split(",") if o.strip()],
    )
    host_origin_policy = TransportSecurityMiddleware(transport_security)

    async def check_host_origin(connection: HTTPConnection) -> Response | None:
        # The SDK check only reads headers; a websocket scope is re-typed to satisfy Request.
        request = Request({**connection.scope, "type": "http"})
        return await host_origin_policy.validate_request(request)

    # Create the streamable HTTP app first to initialize the session manager
    mcp_app: ASGIApp = fastmcp_server.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        transport_security=transport_security,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        # Initialize the FastMCP server's task group for streamable HTTP
        async with fastmcp_server.session_manager.run():
            try:
                yield
            finally:
                await client.close()

    app = FastAPI(title="BunkerWeb MCP Server", version=__version__, lifespan=lifespan)
    app.state.fastmcp = fastmcp_server

    # Initialize metrics
    initialize_metrics(version=__version__)

    # Initialize tracing
    setup_tracing(app, service_name="mcp-bunkerweb")

    async def get_tools() -> Tools:
        return tools

    http_limits = limits.strategies.MovingWindowRateLimiter(limits.storage.MemoryStorage())

    # Parsed once so a bad value stops startup instead of failing each request.
    http_items: dict[str, tuple[limits.RateLimitItem, str]] = {}
    if settings.rate_limit_enabled:
        for endpoint, setting, spec in (
            ("tools", "RATE_LIMIT_TOOLS", settings.rate_limit_tools),
            ("rpc", "RATE_LIMIT_RPC", settings.rate_limit_rpc),
            ("mcp", "RATE_LIMIT_MCP", settings.rate_limit_mcp),
        ):
            try:
                http_items[endpoint] = (limits.parse(spec), spec)
            except ValueError as exc:
                raise RuntimeError(f"Invalid {setting} {spec!r}: {exc}") from exc

    def enforce_rate_limit(request: Request, endpoint: str, *, refused: bool = False) -> None:
        """Raise 429 once the caller's address exhausts the limit on ``endpoint``.

        Refused and accepted requests have their own counters, so that a stranger behind the
        same address cannot lock out the holder of a credential.
        """
        entry = http_items.get(endpoint)
        if entry is None:
            return
        item, spec = entry
        bucket = f"{endpoint}-refused" if refused else endpoint
        if not http_limits.hit(item, bucket, get_remote_address(request)):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Rate limit exceeded: {spec}",
                headers={"Retry-After": str(item.get_expiry())},
            )

    async def authenticate(request: Request) -> Caller:
        try:
            return await authenticator.authenticate(request.headers)
        except AuthRefused as exc:
            raise HTTPException(
                status_code=exc.status, detail=exc.detail, headers=exc.headers
            ) from None

    async def check_http_origin(request: Request) -> None:
        denied = await check_host_origin(request)
        if denied is not None:
            raise HTTPException(
                status_code=denied.status_code, detail=bytes(denied.body).decode("utf-8")
            )

    async def guarded_mcp(scope: Scope, receive: Receive, send: Send) -> None:
        """Rate limit, then caller, in front of the SDK app (which checks Host/Origin)."""
        if scope["type"] != "http":
            await mcp_app(scope, receive, send)
            return
        request = Request(scope)
        try:
            try:
                caller = await authenticate(request)
            except HTTPException:
                enforce_rate_limit(request, "mcp", refused=True)
                raise
            enforce_rate_limit(request, "mcp")
        except HTTPException as exc:
            response = JSONResponse(
                status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers
            )
            await response(scope, receive, send)
            return
        with as_caller(caller):
            await mcp_app(scope, receive, send)

    app.mount("/mcp", guarded_mcp)

    if oidc is not None:
        # Public by design (RFC 9728): no token and no Host check, the content is fixed.
        @app.get(_METADATA_PATH + "{suffix:path}", include_in_schema=False)
        async def protected_resource_metadata(suffix: str) -> dict[str, Any]:
            if suffix not in ("", oidc.path, f"{oidc.path}/"):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            return oidc.metadata

    @app.get("/tools")
    async def list_tools(
        request: Request, tools: Tools = Depends(get_tools)
    ) -> list[dict[str, Any]]:
        enforce_rate_limit(request, "tools")
        # Public discovery (tool descriptors only): no token, but the same Host/Origin policy.
        await check_http_origin(request)

        # Get BunkerWeb API tools
        tool_list = tools.list_descriptors()

        # Add FastMCP tools (like search_bunkerweb_docs) if available
        # FastMCP tools are registered in fastmcp_server but not in the Tools object
        fastmcp_server = request.app.state.fastmcp
        fastmcp_tools = await fastmcp_server.list_tools()
        for tool in fastmcp_tools:
            tool_name = tool.name
            # Skip if already in the list (avoid duplicates)
            if not any(t.get("name") == tool_name for t in tool_list):
                effect = effect_for(tool_name)
                tool_list.append(
                    {
                        "name": tool_name,
                        "description": tool.description or "",
                        "input_schema": tool.input_schema
                        if isinstance(tool.input_schema, dict)
                        else {},
                        "read_only": effect.read_only,
                        "destructive": effect.destructive,
                    }
                )

        return tool_list

    @app.post("/rpc")
    async def rpc_endpoint(
        request: Request,
        tools: Tools = Depends(get_tools),
    ) -> JSONResponse:
        # Host/Origin, then token; both run before the body is read.
        try:
            await check_http_origin(request)
            caller = await authenticate(request)
        except HTTPException:
            enforce_rate_limit(request, "rpc", refused=True)
            raise
        enforce_rate_limit(request, "rpc")
        with as_caller(caller):
            return await run_rpc(request, tools)

    async def run_rpc(request: Request, tools: Tools) -> JSONResponse:
        # A cross-site form post cannot send JSON, so this closes the simple-request route.
        media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media_type != "application/json":
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="Content-Type must be application/json",
            )

        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload"
            ) from exc

        tool_name = payload.get("tool")
        params = payload.get("params", {})
        request_id = payload.get("id")

        if not tool_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Missing 'tool' field"
            )

        # Try to get handler from BunkerWeb API tools first
        handler = tools.get_tool(tool_name)
        prompt_text = tools.get_prompt(tool_name) if handler else None
        is_async_handler = True  # BunkerWeb tools are async
        is_fastmcp_tool = False

        # If not found, try FastMCP tools (like search_bunkerweb_docs)
        if handler is None:
            fastmcp_server = request.app.state.fastmcp
            if hasattr(fastmcp_server, "_tool_manager"):
                # ponytail: private _tool_manager for the raw fn; switch when MCPServer exposes get_tool
                fastmcp_tool = fastmcp_server._tool_manager.get_tool(tool_name)
                if fastmcp_tool is not None:
                    handler = fastmcp_tool.fn
                    is_async_handler = fastmcp_tool.is_async
                    is_fastmcp_tool = True
                else:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown tool '{tool_name}'"
                    )
            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown tool '{tool_name}'"
                )

        if is_fastmcp_tool:
            # The SDK function is called as is, so its argument names are checked here.
            try:
                inspect.signature(handler).bind(**params)
            except TypeError as exc:
                record_tool_call(tool_name, "validation_error")
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
                ) from exc

        try:
            # FastMCP tools expect **kwargs, BunkerWeb tools expect a dict
            if is_fastmcp_tool:
                if is_async_handler:
                    result = await handler(**params)  # type: ignore[call-arg]
                else:
                    result = handler(**params)  # type: ignore[call-arg]
            else:
                result = await handler(params)
        except ToolForbiddenError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except ToolValidationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except ToolExecutionError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

        response_payload: dict[str, Any] = {"id": request_id, "result": result}
        if prompt_text:
            response_payload["prompt"] = prompt_text

        return JSONResponse(response_payload)

    @app.websocket("/ws")
    async def websocket_endpoint(
        ws: WebSocket,
        tools: Tools = Depends(get_tools),
    ) -> None:
        # Refuse before the handshake completes: Host/Origin first, then the token
        # (Authorization: Bearer, or the deprecated ?token= query parameter).
        caller: Caller | None = None
        if await check_host_origin(ws) is None:
            with suppress(AuthRefused):
                caller = await authenticator.authenticate(
                    ws.headers, query_token=ws.query_params.get("token"), header_alias=False
                )
        if caller is None:
            await ws.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        await ws.accept()
        # A connection does not outlive its token, with the verifier's leeway.
        deadline = None if caller.expires_at is None else caller.expires_at + LEEWAY
        with as_caller(caller):
            await serve_ws(ws, tools, deadline)

    async def serve_ws(ws: WebSocket, tools: Tools, deadline: int | None) -> None:
        active_websockets.inc()
        connection_id = f"{ws.client.host}:{ws.client.port}" if ws.client else "unknown"

        try:
            while True:
                if deadline is None:
                    raw = await ws.receive_text()
                else:
                    expired = True
                    with suppress(TimeoutError):
                        async with asyncio.timeout(deadline - time.time()):
                            raw = await ws.receive_text()
                            # A queued message is read without waiting, past the timeout.
                            expired = time.time() >= deadline
                    if expired:
                        await ws.close(code=status.WS_1008_POLICY_VIOLATION)
                        return

                # Check rate limit if enabled
                if settings.rate_limit_enabled and ws_rate_limiter.check_rate_limit(connection_id):
                    await ws.send_text(
                        json.dumps(
                            {
                                "error": {
                                    "code": "rate_limit_exceeded",
                                    "message": f"Rate limit exceeded: max {ws_rate_limiter.max_messages} messages per {ws_rate_limiter.window_seconds}s",
                                }
                            }
                        )
                    )
                    continue

                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    await ws.send_text(
                        json.dumps({"error": {"code": "invalid_json", "message": "Invalid JSON"}})
                    )
                    continue

                request_id = message.get("id")
                tool_name = message.get("tool")
                params = message.get("params", {})

                if not tool_name:
                    await ws.send_text(
                        json.dumps(
                            {
                                "id": request_id,
                                "error": {
                                    "code": "missing_tool",
                                    "message": "Missing 'tool' field",
                                },
                            }
                        )
                    )
                    continue

                handler = tools.get_tool(tool_name)
                if handler is None:
                    await ws.send_text(
                        json.dumps(
                            {
                                "id": request_id,
                                "error": {
                                    "code": "unknown_tool",
                                    "message": f"Unknown tool '{tool_name}'",
                                },
                            }
                        )
                    )
                    continue
                prompt_text = tools.get_prompt(tool_name)

                try:
                    result = await asyncio.wait_for(handler(params), timeout=25.0)
                    message_payload = {"id": request_id, "result": result}
                    if prompt_text:
                        message_payload["prompt"] = prompt_text
                    await ws.send_text(json.dumps(message_payload))
                except TimeoutError:
                    message = "Tool execution exceeded 25s"
                    if is_write(tool_name):
                        message = f"{message}. {UNCONFIRMED_WRITE_HINT}"
                    await ws.send_text(
                        json.dumps(
                            {
                                "id": request_id,
                                "error": {
                                    "code": "timeout",
                                    "message": message,
                                },
                            }
                        )
                    )
                except ToolForbiddenError as exc:
                    await ws.send_text(
                        json.dumps(
                            {
                                "id": request_id,
                                "error": {"code": "forbidden", "message": str(exc)},
                            }
                        )
                    )
                except ToolValidationError as exc:
                    await ws.send_text(
                        json.dumps(
                            {
                                "id": request_id,
                                "error": {"code": "validation_error", "message": str(exc)},
                            }
                        )
                    )
                except ToolExecutionError as exc:
                    await ws.send_text(
                        json.dumps(
                            {
                                "id": request_id,
                                "error": {"code": "execution_error", "message": str(exc)},
                            }
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    LOGGER.exception("Unhandled tool error", extra={"tool": tool_name})
                    await ws.send_text(
                        json.dumps(
                            {
                                "id": request_id,
                                "error": {"code": "internal_error", "message": str(exc)},
                            }
                        )
                    )
        except WebSocketDisconnect:
            return
        finally:
            # Cleanup rate limiter tracking data on disconnect
            active_websockets.dec()
            if settings.rate_limit_enabled:
                ws_rate_limiter.cleanup_connection(connection_id)

    @app.get("/metrics")
    async def metrics() -> Response:
        """Prometheus metrics endpoint.

        Returns:
            Prometheus-formatted metrics data
        """
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        """Liveness probe - is the server running?

        Returns:
            Health status with timestamp
        """
        return {"status": "healthy", "timestamp": datetime.now(UTC).isoformat()}

    @app.get("/ready")
    async def readiness() -> JSONResponse:
        """Readiness probe - can the server handle requests?

        Checks:
        - BunkerWeb API connectivity
        - Search service availability (if remote mode)

        Returns:
            Readiness status with individual check results
        """
        checks: dict[str, bool] = {
            "bunkerweb_api": False,
            "search_service": False,
        }

        # Check BunkerWeb API
        try:
            async with httpx.AsyncClient() as http_client:
                url, auth = split_credentials(str(settings.bunkerweb_base_url).rstrip("/"))
                response = await http_client.get(f"{url}/ping", auth=auth, timeout=5.0)
                checks["bunkerweb_api"] = response.status_code == 200
        except Exception:  # noqa: S110
            pass

        # Check search service
        if settings.search_mode == "remote":
            try:
                async with httpx.AsyncClient() as http_client:
                    response = await http_client.get(
                        f"{settings.search_api_url}/health", timeout=5.0
                    )
                    checks["search_service"] = response.status_code == 200
            except Exception:  # noqa: S110
                pass
        else:
            checks["search_service"] = True  # Local mode always ready

        all_ready = all(checks.values())
        status_code = 200 if all_ready else 503

        return JSONResponse(
            status_code=status_code,
            content={
                "status": "ready" if all_ready else "not_ready",
                "checks": checks,
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    return app


app = create_app()
