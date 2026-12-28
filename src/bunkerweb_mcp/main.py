"""FastAPI application exposing MCP-compatible endpoints."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import Any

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
from .client import BunkerWebClient
from .config import get_settings
from .exceptions import ToolExecutionError, ToolForbiddenError, ToolValidationError
from .mcp_adapter import create_fastmcp_server
from .metrics import active_websockets, initialize_metrics, record_tool_call
from .prompt_catalog import load_catalog
from .rate_limiter import WebSocketRateLimiter
from .redaction import policy_from_settings
from .tools import Tools
from .tools.registry import effect_for
from .tracing import setup_tracing
from .utils.logging import configure_logging

LOGGER = logging.getLogger(__name__)


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    logs_path = settings.bunkerweb_logs_path
    authenticator = Authenticator(
        full_token=settings.get_websocket_token(),
        read_token=settings.get_read_token(),
        read_only=settings.read_only,
    )
    if logs_path is not None and not authenticator.configured:
        raise RuntimeError(
            "BUNKERWEB_WEBSOCKET_TOKEN is required when BUNKERWEB_LOGS_PATH is configured "
            "(MCP_READ_TOKEN also counts)"
        )
    if not authenticator.configured:
        if not (settings.read_only or settings.allow_unauthenticated):
            raise RuntimeError(
                "Refusing to start the HTTP server: write tools are enabled and "
                "BUNKERWEB_WEBSOCKET_TOKEN is not set, so anyone who can reach the port could "
                "change BunkerWeb. Set BUNKERWEB_WEBSOCKET_TOKEN or MCP_READ_TOKEN, or set "
                "MCP_READ_ONLY=true, or set MCP_ALLOW_UNAUTHENTICATED=true to accept the risk."
            )
        LOGGER.warning(
            "HTTP endpoints are unauthenticated (BUNKERWEB_WEBSOCKET_TOKEN is not set, %s)",
            "read-only mode" if settings.read_only else "MCP_ALLOW_UNAUTHENTICATED=true",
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

    def enforce_rate_limit(request: Request, endpoint: str) -> None:
        """Raise 429 once the caller's address exhausts the limit on ``endpoint``."""
        entry = http_items.get(endpoint)
        if entry is None:
            return
        item, spec = entry
        if not http_limits.hit(item, endpoint, get_remote_address(request)):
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
            enforce_rate_limit(request, "mcp")
            caller = await authenticate(request)
        except HTTPException as exc:
            response = JSONResponse(
                status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers
            )
            await response(scope, receive, send)
            return
        with as_caller(caller):
            await mcp_app(scope, receive, send)

    app.mount("/mcp", guarded_mcp)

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
        enforce_rate_limit(request, "rpc")

        # Host/Origin, then token; both run before the body is read.
        await check_http_origin(request)
        caller = await authenticate(request)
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
        with as_caller(caller):
            await serve_ws(ws, tools)

    async def serve_ws(ws: WebSocket, tools: Tools) -> None:
        active_websockets.inc()
        connection_id = f"{ws.client.host}:{ws.client.port}" if ws.client else "unknown"

        try:
            while True:
                raw = await ws.receive_text()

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
                    await ws.send_text(
                        json.dumps(
                            {
                                "id": request_id,
                                "error": {
                                    "code": "timeout",
                                    "message": "Tool execution exceeded 25s",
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
                response = await http_client.get(f"{settings.bunkerweb_base_url}/ping", timeout=5.0)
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
