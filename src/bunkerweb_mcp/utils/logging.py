"""Logging utilities for the MCP server."""

import json
import logging
import traceback
from typing import Any

# Their INFO lines hold tool arguments: the request URL, and the error text of a failed call.
_SDK_TOOL_LOGGER = "mcp.server.mcpserver.server"
_ARGUMENT_LOGGERS = ("httpx", _SDK_TOOL_LOGGER)


class JsonFormatter(logging.Formatter):
    """A compact JSON log formatter."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: D401
        payload: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "time": self.formatTime(record, self.datefmt),
        }
        safe_extra = getattr(record, "metrics", None)
        if isinstance(safe_extra, dict):
            payload.setdefault("metrics", safe_extra)
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        for key, value in record.__dict__.items():
            if key.startswith("_") or key in payload:
                continue
            if key in {"args", "msg", "message"}:
                continue
            payload[key] = value
        return json.dumps(payload, ensure_ascii=True)


def _drop_exception_text(record: logging.LogRecord) -> bool:
    """Keep the SDK's crash line, without the exception messages: they hold URLs and input values.

    The exception types and the frames of what the tool raised stay. ``DEBUG`` keeps it whole.
    """
    error = record.exc_info[1] if record.exc_info else None
    if error and not logging.getLogger().isEnabledFor(logging.DEBUG):
        # The SDK wraps what the tool raised; its frames show where in our code it failed.
        raised = error.__cause__ or error
        names = []
        link: BaseException | None = error
        while link is not None:
            names.append(type(link).__name__)
            link = link.__cause__ or (None if link.__suppress_context__ else link.__context__)
        record.error_type = " <- ".join(names)
        record.traceback_frames = "".join(traceback.format_tb(raised.__traceback__))
        record.exc_info = None
    return True


def _drop_query_string(record: logging.LogRecord) -> bool:
    """Cut the query string from uvicorn's request paths: ``/ws?token=`` is a credential."""
    if isinstance(record.args, tuple):
        record.args = tuple(
            arg.partition("?")[0] if isinstance(arg, str) and arg.startswith("/") else arg
            for arg in record.args
        )
    return True


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging handler for the application."""

    root_logger = logging.getLogger()
    root_logger.setLevel(level.upper())
    # Avoid duplicate handlers when reloading
    root_logger.handlers.clear()

    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root_logger.addHandler(handler)

    quiet = root_logger.level > logging.DEBUG
    for name in _ARGUMENT_LOGGERS:
        # Warnings and errors stay; NOTSET hands the logger back to the root level.
        logging.getLogger(name).setLevel(
            max(root_logger.level, logging.WARNING) if quiet else logging.NOTSET
        )
    # hpack logs every header it encodes at DEBUG, the BunkerWeb API token included.
    logging.getLogger("hpack").setLevel(max(root_logger.level, logging.INFO))
    logging.getLogger(_SDK_TOOL_LOGGER).addFilter(_drop_exception_text)
    # uvicorn has its own handlers, set up before the app is imported; the filters stay on them.
    for name in ("uvicorn.access", "uvicorn.error"):
        logging.getLogger(name).addFilter(_drop_query_string)
