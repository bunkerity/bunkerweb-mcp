"""Prometheus metrics for MCP BunkerWeb server.

This module provides Prometheus metrics for monitoring the MCP server:
- Tool call metrics (count, duration, success/error rate)
- BunkerWeb API metrics
- Cache metrics
- WebSocket connection metrics
"""

import functools
import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import ParamSpec, TypeVar

from prometheus_client import Counter, Gauge, Histogram, Info

from .auth import current_caller
from .exceptions import ToolForbiddenError, ToolValidationError

LOGGER = logging.getLogger(__name__)

P = ParamSpec("P")
R = TypeVar("R")

# Server info
mcp_info = Info("mcp_server", "MCP BunkerWeb server information")

# Tool call metrics
tool_calls_total = Counter(
    "mcp_tool_calls_total", "Total number of tool calls", ["tool_name", "status"]
)

tool_duration_seconds = Histogram(
    "mcp_tool_duration_seconds",
    "Tool execution duration in seconds",
    ["tool_name"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 7.5, 10.0),
)

# BunkerWeb API metrics
api_requests_total = Counter(
    "bunkerweb_api_requests_total", "Total BunkerWeb API requests", ["endpoint", "method", "status"]
)

api_errors_total = Counter(
    "bunkerweb_api_errors_total", "Total BunkerWeb API errors", ["endpoint", "error_type"]
)

api_duration_seconds = Histogram(
    "bunkerweb_api_duration_seconds",
    "BunkerWeb API request duration in seconds",
    ["endpoint", "method"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

# Connection metrics
active_websockets = Gauge("mcp_active_websockets", "Number of active WebSocket connections")

# Cache metrics
cache_hits_total = Counter("mcp_cache_hits_total", "Total number of cache hits", ["cache_type"])

cache_misses_total = Counter(
    "mcp_cache_misses_total", "Total number of cache misses", ["cache_type"]
)

# Search metrics (for semantic search)
search_queries_total = Counter(
    "mcp_search_queries_total", "Total number of search queries", ["mode", "status"]
)

search_duration_seconds = Histogram(
    "mcp_search_duration_seconds",
    "Search query duration in seconds",
    ["mode"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

search_results_count = Histogram(
    "mcp_search_results_count",
    "Number of search results returned",
    buckets=(0, 1, 5, 10, 25, 50, 100),
)


#: Set by a caller of ``record_tool_call`` who needs to know whether a call was recorded.
recorded_calls: ContextVar[list[str] | None] = ContextVar("recorded_calls", default=None)


def record_tool_call(name: str, outcome: str, duration: float | None = None) -> None:
    """Count and log one finished tool call: who, which tool, the outcome, how long.

    Args:
        name: Registered tool name, used as the metric label.
        outcome: ``success``, ``validation_error``, ``execution_error``, ``forbidden`` or
            ``declined``.
        duration: Seconds the handler ran; None when the call was refused before it.
    """
    tool_calls_total.labels(tool_name=name, status=outcome).inc()
    if duration is not None:
        tool_duration_seconds.labels(tool_name=name).observe(duration)
    seen = recorded_calls.get()
    if seen is not None:
        seen.append(outcome)
    # Never a metric label: the number of callers has no limit. No arguments, no token.
    caller = current_caller.get()
    fields: dict[str, object] = {
        "tool": name,
        "outcome": outcome,
        "caller": caller.name[:200] if caller else None,
        "source": caller.source if caller else None,
        "duration_seconds": duration,
    }
    if caller and caller.subject:
        fields["subject"] = caller.subject[:200]
    LOGGER.info("tool_call", extra={"metrics": fields})


def count_tool_calls(name: str, handler: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Count and time every call of a tool handler.

    Args:
        name: Registered tool name, used as the label.
        handler: Tool handler. Its signature is kept, because the SDK reads it.

    Returns:
        The wrapped handler.
    """

    @functools.wraps(handler)
    async def counted(*args: P.args, **kwargs: P.kwargs) -> R:
        start = time.monotonic()
        # Stays on any other exception, cancellation (the /ws timeout) included.
        status = "execution_error"
        try:
            result = await handler(*args, **kwargs)
            status = "success"
            return result
        except ToolValidationError:
            status = "validation_error"
            raise
        except ToolForbiddenError:
            status = "forbidden"
            raise
        finally:
            record_tool_call(name, status, time.monotonic() - start)

    return counted


def initialize_metrics(version: str = "unknown") -> None:
    """Initialize server information metrics.

    Args:
        version: Server version string
    """
    mcp_info.info({"version": version, "server": "mcp-bunkerweb"})
