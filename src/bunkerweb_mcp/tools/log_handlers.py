"""Bounded read-only access to local BunkerWeb log files."""

from __future__ import annotations

import logging
import os
import re
import stat
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..exceptions import ToolExecutionError
from ..redaction import REDACTED
from .params import EmptyParams, LogsReadParams

LOGGER = logging.getLogger(__name__)
_UNLISTABLE: set[Path] = set()  # subfolders already warned about

MAX_SCAN_BYTES = 1024 * 1024
MAX_CONTENT_BYTES = 64 * 1024
LOG_NAME = re.compile(r"^.+\.log(?:[.-]\d.*)?$")


# Credentials BunkerWeb can write to a log. They are masked for every caller, whatever
# BUNKERWEB_REDACT_SECRETS says: reading a log must not hand out the right to write.
# Each pattern keeps group 1 and replaces the rest of its match.
_HEADER = r"(?:authorization|x[-_]mcp[-_]token)"  # "authorization" covers Proxy-Authorization
_NAMED = rf"(?:{_HEADER}|ARGS(?:_GET)?:token)"
_QUOTED_KEY = rf"{_HEADER}(?:\\*[\"'])?\s*[:=]\s*(?:\[\s*)?"
# Before "token": the start of a word, or a percent-encoded "?" or "&".
_TOKEN = r"token(?:(?<![\w-]token)|(?<=3Ftoken)|(?<=26token))"
_CREDENTIALS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # A quoted value: JSON audit log, quoted log format.
        rf'({_QUOTED_KEY}")[^"\\]*(?:\\.[^"\\]*)*',
        rf"""({_QUOTED_KEY}(?:\\+"|'))[^"']*""",
        # A header line of the native audit log: the whole value, quotes included.
        rf"^([ \t]*(?:proxy-)?{_HEADER}[ \t]*:[ \t]*)(?=[^ \t]).*",
        # The same inside a longer line, up to the next quote.
        rf"""({_NAMED}\s*:\s*)(?!\s|(?:\[\s*)?\\*["'])[^"]+""",
        rf"""({_HEADER}=(?:(?:bearer|basic)(?:\s|%20|\+)+)?)[^\s&"']+""",
        r"""(bearer(?:\s|%20|\+)+)[^\s"'\\]{8,}""",
        # ModSecurity rule messages that quote the value of a header or argument.
        rf"""((?:REQUEST_HEADERS|ARGS(?:_GET)?):(?:proxy-)?(?:{_HEADER}|token)'\s*\(Value:\s*`)[^']*""",
        rf"(Matched Data: )[^\n]{{0,512}}?(?= found within [A-Z_]+:(?:proxy-)?(?:{_HEADER}|token)\b)",
        # The query string, plain and percent-encoded.
        rf"""({_TOKEN}=)[^\s&"]+""",
        rf"""({_TOKEN}%(?:25)*3D)(?:(?!%(?:25)*26)[^\s&"])+""",
    )
)


def _mask_credentials(line: str) -> str:
    lowered = line.casefold()
    if not any(word in lowered for word in ("authorization", "token", "bearer")):
        return line
    for pattern in _CREDENTIALS:
        line = pattern.sub(rf"\1{REDACTED}", line)
    return line


def _modified_at(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


class LogReader:
    """List and query a configured BunkerWeb log directory."""

    def __init__(self, root: Path) -> None:
        self._root = root.expanduser().resolve()

    def _inventory(self) -> dict[str, tuple[Path, os.stat_result]]:
        files: dict[str, tuple[Path, os.stat_result]] = {}
        for directory in (self._root, self._root / "letsencrypt"):
            for path in self._entries(directory):
                try:
                    if (
                        path.is_symlink()
                        or path.name.endswith(".gz")
                        or LOG_NAME.fullmatch(path.name) is None
                        or not path.is_file()
                    ):
                        continue
                    resolved = path.resolve(strict=True)
                    if not resolved.is_relative_to(self._root):
                        continue
                    file_stat = resolved.stat()
                except OSError:
                    continue  # rotated away since the listing, or not readable
                if not stat.S_ISREG(file_stat.st_mode):
                    continue
                files[resolved.relative_to(self._root).as_posix()] = (resolved, file_stat)
        return files

    def _entries(self, directory: Path) -> list[Path]:
        """List a log folder. Only the main one must be readable."""
        try:
            if directory != self._root and not directory.is_dir():
                return []
            # A folder may be listable but not searchable: then no entry could be read.
            os.stat(os.path.join(directory, "."))
            return list(directory.iterdir())
        except OSError as exc:
            if directory == self._root:
                raise ToolExecutionError(
                    f"Cannot read the BunkerWeb logs directory {self._root} "
                    f"({type(exc).__name__}): check BUNKERWEB_LOGS_PATH and that the server's "
                    "user may read and enter it."
                ) from exc
            if directory not in _UNLISTABLE:
                _UNLISTABLE.add(directory)
                LOGGER.warning("Skipping the log folder %s: %s", directory, type(exc).__name__)
            return []

    async def list_logs(self, params: EmptyParams) -> dict[str, Any]:
        """List readable active and uncompressed rotated logs."""
        del params
        return self._list_logs()

    def _list_logs(self) -> dict[str, Any]:
        sources = [
            {
                "source": source,
                "size": file_stat.st_size,
                "modified_at": _modified_at(file_stat.st_mtime),
                "rotated": not source.endswith(".log"),
            }
            for source, (_, file_stat) in self._inventory().items()
        ]
        sources.sort(key=lambda item: (str(item["modified_at"]), str(item["source"])), reverse=True)
        return {"status": "success", "data": sources}

    async def read_logs(self, params: LogsReadParams) -> dict[str, Any]:
        """Read a bounded window from one allowlisted log source."""
        return self._read_logs(params)

    def _read_logs(self, params: LogsReadParams) -> dict[str, Any]:
        entry = self._inventory().get(params.source)
        if entry is None:
            raise ToolExecutionError(f"Unknown log source: {params.source}")
        path, _ = entry

        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise ToolExecutionError(
                f"Cannot open log source {params.source} ({type(exc).__name__}): "
                "check that the server's user may read the file."
            ) from exc
        with os.fdopen(descriptor, "rb") as log_file:
            file_stat = os.fstat(log_file.fileno())
            if not stat.S_ISREG(file_stat.st_mode):
                raise ToolExecutionError(f"Log source is not a regular file: {params.source}")

            size = file_stat.st_size
            cursor_reset = params.cursor is not None and params.cursor > size
            end = size if params.cursor is None else min(params.cursor, size)
            window_start = max(0, end - MAX_SCAN_BYTES)
            # One byte more than the window tells whether it starts on a line.
            read_start = max(0, window_start - 1)
            log_file.seek(read_start)
            content = log_file.read(end - read_start)

            if end < size and end > 0:
                log_file.seek(end - 1)
                if log_file.read(1) != b"\n":
                    last_newline = content.rfind(b"\n")
                    content = b"" if last_newline < 0 else content[: last_newline + 1]

        content_start = window_start
        partial_window = False
        if window_start > 0:
            # A line cut at its beginning is never shown: the name in front of a
            # credential could be the part that is missing.
            first_newline = content.find(b"\n")
            if first_newline < 0 or first_newline == len(content) - 1:
                partial_window = True
                content = b""
            else:
                content_start = read_start + first_newline + 1
                content = content[first_newline + 1 :]

        query = params.query.casefold() if params.query else None
        matches: deque[tuple[int, str]] = deque(maxlen=params.limit)
        matched_in_window = 0
        position = content_start
        for raw_line in content.splitlines(keepends=True):
            line_start = position
            position += len(raw_line)
            # Masked before the filter, which would otherwise confirm a token letter by letter.
            text = _mask_credentials(raw_line.rstrip(b"\r\n").decode("utf-8", errors="replace"))
            if query is None or query in text.casefold():
                matched_in_window += 1
                matches.append((line_start, text))

        selected = list(matches)
        kept_reversed: list[tuple[int, str]] = []
        content_bytes = 0
        content_truncated = partial_window
        for offset, text in reversed(selected):
            encoded = text.encode("utf-8")
            remaining = MAX_CONTENT_BYTES - content_bytes
            if len(encoded) > remaining:
                content_truncated = True
                if not kept_reversed and remaining > 0:
                    text = encoded[:remaining].decode("utf-8", errors="ignore")
                    kept_reversed.append((offset, text))
                break
            kept_reversed.append((offset, text))
            content_bytes += len(encoded)

        kept = list(reversed(kept_reversed))
        has_older_content = content_start > 0
        has_more = has_older_content or matched_in_window > len(selected) or content_truncated
        next_cursor = (kept[0][0] if kept else content_start) if has_more else None

        return {
            "status": "success",
            "source": params.source,
            "file_size": size,
            "modified_at": _modified_at(file_stat.st_mtime),
            "lines": [text for _, text in kept],
            "count": len(kept),
            "scanned_bytes": end - window_start,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "content_truncated": content_truncated,
            "cursor_reset": cursor_reset,
        }
