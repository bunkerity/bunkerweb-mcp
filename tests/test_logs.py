import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bunkerweb_mcp.config import Settings
from bunkerweb_mcp.exceptions import ToolExecutionError
from bunkerweb_mcp.tools import Tools
from bunkerweb_mcp.tools.log_handlers import MAX_CONTENT_BYTES, MAX_SCAN_BYTES, LogReader
from bunkerweb_mcp.tools.params import EmptyParams, LogsReadParams


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def test_empty_logs_path_is_disabled() -> None:
    assert Settings(BUNKERWEB_LOGS_PATH="").bunkerweb_logs_path is None


@pytest.mark.asyncio
async def test_logs_list_allowlists_runtime_files(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    _write(root / "api.log", b"current\n")
    _write(root / "api.log.1", b"rotated\n")
    _write(root / "scheduler.log-2026-08-04", b"dated\n")
    _write(root / "api.log.2.gz", b"compressed\n")
    _write(root / "notes.txt", b"ignored\n")
    _write(root / "nested" / "worker.log", b"nested\n")
    _write(root / "letsencrypt" / "certbot.log.1", b"certificate\n")
    outside = tmp_path / "secret.log"
    _write(outside, b"secret\n")
    (root / "escape.log").symlink_to(outside)

    now = 1_800_000_000
    for index, path in enumerate(
        [root / "api.log", root / "api.log.1", root / "scheduler.log-2026-08-04"]
    ):
        os.utime(path, (now + index, now + index))

    result = await LogReader(root).list_logs(EmptyParams())

    sources = [item["source"] for item in result["data"]]
    assert sources == [
        "scheduler.log-2026-08-04",
        "api.log.1",
        "api.log",
        "letsencrypt/certbot.log.1",
    ]
    assert all(item["rotated"] for item in result["data"] if item["source"] != "api.log")


@pytest.mark.asyncio
async def test_logs_read_filters_and_paginates_without_overlap(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    _write(root / "api.log", b"INFO zero\nERROR one\ninfo two\nERROR three\nERROR four\n")
    reader = LogReader(root)

    first = await reader.read_logs(LogsReadParams(source="api.log", query="error", limit=2))
    second = await reader.read_logs(
        LogsReadParams(source="api.log", query="ERROR", limit=2, cursor=first["next_cursor"])
    )

    assert first["lines"] == ["ERROR three", "ERROR four"]
    assert first["has_more"] is True
    assert second["lines"] == ["ERROR one"]
    assert second["has_more"] is False


@pytest.mark.asyncio
async def test_logs_read_bounds_scan_and_output(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    _write(root / "api.log", b"old\n" + b"x" * (MAX_SCAN_BYTES + MAX_CONTENT_BYTES))

    result = await LogReader(root).read_logs(LogsReadParams(source="api.log"))

    assert result["scanned_bytes"] == MAX_SCAN_BYTES
    assert sum(len(line.encode()) for line in result["lines"]) <= MAX_CONTENT_BYTES
    assert result["content_truncated"] is True
    assert result["has_more"] is True


@pytest.mark.asyncio
async def test_logs_read_replaces_invalid_utf8_and_resets_large_cursor(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    _write(root / "api.log", b"valid\ninvalid:\xff\n")

    result = await LogReader(root).read_logs(LogsReadParams(source="api.log", cursor=10_000))

    assert result["lines"] == ["valid", "invalid:\ufffd"]
    assert result["cursor_reset"] is True


@pytest.mark.asyncio
async def test_log_tools_are_opt_in_and_reject_unknown_sources(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    _write(root / "api.log", b"safe\n")
    client = SimpleNamespace()

    assert Tools(client).get_tool("list_logs") is None  # type: ignore[arg-type]

    tools = Tools(client, logs_path=root)  # type: ignore[arg-type]
    assert tools.get_tool("list_logs") is not None
    read = tools.get_tool("read_log")
    assert read is not None
    with pytest.raises(ToolExecutionError, match="Unknown log source"):
        await read({"source": "../secret.log"})


@pytest.mark.asyncio
async def test_logs_list_reports_missing_configured_directory(tmp_path: Path) -> None:
    with pytest.raises(ToolExecutionError, match="Cannot read the BunkerWeb logs directory"):
        await LogReader(tmp_path / "missing").list_logs(EmptyParams())


def _refuse(monkeypatch: pytest.MonkeyPatch, method: str, name: str, error: type[OSError]) -> None:
    """Make one ``Path`` method fail for one file name, which works as root too."""
    original = getattr(Path, method)

    def refuse(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == name:
            raise error(13, "refused", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, refuse)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["iterdir", "is_dir"])
async def test_logs_skip_a_subfolder_that_cannot_be_listed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: str,
) -> None:
    _write(tmp_path / "error.log", b"line\n")
    _write(tmp_path / "letsencrypt" / "certbot.log", b"line\n")
    _refuse(monkeypatch, method, "letsencrypt", PermissionError)
    reader = LogReader(tmp_path)

    listed = await reader.list_logs(EmptyParams())
    read = await reader.read_logs(LogsReadParams(source="error.log"))

    assert [item["source"] for item in listed["data"]] == ["error.log"]
    assert read["lines"] == ["line"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [f"Skipping the log folder {tmp_path / 'letsencrypt'}: PermissionError"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "error"),
    [("is_file", PermissionError), ("stat", FileNotFoundError), ("is_symlink", OSError)],
)
async def test_logs_skip_an_entry_that_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, error: type[OSError]
) -> None:
    _write(tmp_path / "error.log", b"line\n")
    _write(tmp_path / "rotated.log", b"line\n")
    _refuse(monkeypatch, method, "rotated.log", error)

    listed = await LogReader(tmp_path).list_logs(EmptyParams())

    assert [item["source"] for item in listed["data"]] == ["error.log"]


@pytest.mark.asyncio
async def test_logs_say_what_to_fix_when_the_main_folder_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "error.log", b"line\n")
    reader = LogReader(tmp_path)
    _refuse(monkeypatch, "iterdir", tmp_path.name, PermissionError)

    with pytest.raises(ToolExecutionError) as caught:
        await reader.list_logs(EmptyParams())

    assert str(caught.value) == (
        f"Cannot read the BunkerWeb logs directory {tmp_path.resolve()} (PermissionError): check "
        "BUNKERWEB_LOGS_PATH and that the server's user may read and enter it."
    )


@pytest.mark.asyncio
async def test_logs_read_reports_a_file_it_cannot_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "error.log", b"line\n")

    def refuse(path: Any, *args: Any, **kwargs: Any) -> int:
        raise PermissionError(13, "refused", str(path))

    monkeypatch.setattr(os, "open", refuse)

    with pytest.raises(ToolExecutionError) as caught:
        await LogReader(tmp_path).read_logs(LogsReadParams(source="error.log"))

    assert str(caught.value) == (
        "Cannot open log source error.log (PermissionError): check that the server's user may "
        "read the file."
    )


SECRET = "s3cr3t-Value_9"

# F3: how BunkerWeb can write a caller's credential to a log.
CREDENTIAL_LINES = [
    # NGINX access and error logs
    f'1.2.3.4 - - [23/Dec/2026] "GET /ws?token={SECRET} HTTP/1.1" 101 0 "-" "ua"',
    f'"GET /ws?a=1&token={SECRET}&b=2 HTTP/1.1" 101',
    f'referer "https://x/?next=%2Fws%3Ftoken%3D{SECRET}%26a%3D1"',
    f'referer "https://x/?next=%252Fws%253Ftoken%253D{SECRET}"',
    f'request: "GET /ws?token={SECRET} HTTP/1.1", upstream: "http://10.0.0.2/ws?token={SECRET}"',
    f'"-" "Bearer {SECRET}" 200',
    f'authorization="Bearer {SECRET}" status=200',
    # ModSecurity audit log, native format (header lines)
    f"Authorization: Bearer {SECRET}",
    f"authorization: basic {SECRET}",
    f"Proxy-Authorization: Basic {SECRET}",
    f"x-mcp-token: {SECRET}",
    f'Authorization: Digest username="u", response="{SECRET}"',
    f"Authorization: {SECRET}",
    # ModSecurity audit log, JSON format
    f'{{"headers":{{"Host":"h","Authorization":"Bearer {SECRET}"}}}}',
    f'{{"headers": {{"x-mcp-token": "{SECRET}"}}}}',
    f'{{"proxy-authorization":["Basic {SECRET}"]}}',
    f'{{"Authorization":"Digest u=\\"a\\", r={SECRET}"}}',
    f'{{"raw":"{{\\"Authorization\\":\\"Custom {SECRET}\\"}}"}}',
    f'{{"uri":"/ws?token={SECRET}"}}',
    # ModSecurity rule messages that quote the header or argument
    f"against variable `REQUEST_HEADERS:Authorization' (Value: `Custom {SECRET}' )",
    f"against variable `ARGS:token' (Value: `{SECRET}' )",
    f'[data "Matched Data: {SECRET} found within REQUEST_HEADERS:x-mcp-token: {SECRET}"]',
    f'[data "found within ARGS:token: {SECRET}"]',
    # A value that begins like a marker or a list, in the middle of a line.
    f"upstream sent header: Authorization: *{SECRET}",
    f"upstream sent header: x-mcp-token: [{SECRET}",
    f"upstream sent header: x-mcp-token: \\{SECRET}",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("line", CREDENTIAL_LINES)
async def test_logs_read_masks_credentials(tmp_path: Path, line: str) -> None:
    root = tmp_path / "logs"
    _write(root / "access.log", line.encode() + b"\n")
    reader = LogReader(root)

    result = await reader.read_logs(LogsReadParams(source="access.log"))
    # The filter sees the masked text, so it cannot confirm a token letter by letter.
    probe = await reader.read_logs(LogsReadParams(source="access.log", query=SECRET[:4]))

    assert SECRET not in result["lines"][0]
    assert "***REDACTED***" in result["lines"][0]
    assert probe["lines"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "line",
    [
        "client sent no Authorization header",
        '"GET /a?api_token_id=3&tokens=4 HTTP/1.1" 200',
        '{"Authorization":"x","uri":"/kept"}',
    ],
)
async def test_logs_read_keeps_the_rest_of_the_line(tmp_path: Path, line: str) -> None:
    root = tmp_path / "logs"
    _write(root / "access.log", line.encode() + b"\n")

    result = await LogReader(root).read_logs(LogsReadParams(source="access.log"))

    assert result["lines"] == [line.replace('"x"', '"***REDACTED***"')]


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [b"", b"\n"])
async def test_logs_read_never_shows_a_line_without_its_beginning(
    tmp_path: Path, tail: bytes
) -> None:
    root = tmp_path / "logs"
    # The window starts right after "Authorization: Bearer ", so the name is outside it.
    head = b"old\nAuthorization: Bearer "
    rest = SECRET.encode() + b" " * (MAX_SCAN_BYTES - len(SECRET) - len(tail)) + tail
    _write(root / "api.log", head + rest)
    reader = LogReader(root)

    result = await reader.read_logs(LogsReadParams(source="api.log"))

    assert result["lines"] == []
    assert result["content_truncated"] is True
    # Paging moves back instead of repeating the same window.
    assert result["next_cursor"] == len(head)
    older = await reader.read_logs(LogsReadParams(source="api.log", cursor=len(head)))
    assert older["lines"] == ["old"]


@pytest.mark.asyncio
async def test_logs_read_keeps_a_line_that_starts_at_the_window(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    _write(root / "api.log", b"old\n" + b"y" * (MAX_SCAN_BYTES - 1) + b"\n")

    result = await LogReader(root).read_logs(LogsReadParams(source="api.log"))

    assert result["lines"][0].startswith("yyy")
    assert result["next_cursor"] == 4
