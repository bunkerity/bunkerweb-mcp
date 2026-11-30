"""Bounded pages for the list tools.

A tool result can reach a host's output cap (Claude Code spills text over 50,000 characters to a
file), so the four list tools return one page of end items: a service, a ban, a job or a cache
file, never a container. Pages are cut after the cache, so the cached payload stays complete.

A page only adds keys to the upstream result: ``total``, ``returned``, ``next_offset`` (None on the
last page) and, while more items remain, a one-line ``note``. Resource reads, which must stay
complete, wrap their call in :func:`unbounded`.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from pydantic import Field

MAX_LIMIT = 1000

# Defaults keep a typical page under about 40,000 characters. Estimates per item, compact JSON:
# service ~250 (id, method, draft flag, two ISO dates, template, security mode), ban ~200,
# cache file ~330 (the checksum alone is 128), job ~1,500 (up to 10 history rows plus its
# cache files).
DEFAULT_SERVICES_LIMIT = 100
DEFAULT_BANS_LIMIT = 100
DEFAULT_JOBS_LIMIT = 20
DEFAULT_CACHE_FILES_LIMIT = 100
# Inline file contents are unbounded per file, so a page of them is much shorter.
DEFAULT_CACHE_FILES_WITH_DATA_LIMIT = 10

_UNBOUNDED: ContextVar[bool] = ContextVar("bunkerweb_mcp_unbounded", default=False)


def limit_field(default: int, extra: str = "") -> Any:
    """Build the `limit` parameter field of a list tool."""
    return Field(
        default=None,
        ge=1,
        le=MAX_LIMIT,
        description=f"Maximum items to return, 1 to {MAX_LIMIT}; default {default}{extra}",
    )


def offset_field() -> Any:
    """Build the `offset` parameter field of a list tool."""
    return Field(
        default=0,
        ge=0,
        description="Items to skip; pass next_offset from the previous page to read the next one",
    )


@contextmanager
def unbounded() -> Generator[None, None, None]:
    """Return complete lists, with no paging keys, for the calls made inside the block."""
    token = _UNBOUNDED.set(True)
    try:
        yield
    finally:
        _UNBOUNDED.reset(token)


def _finish(
    result: dict[str, Any], data: Any, *, total: int, offset: int, returned: int
) -> dict[str, Any]:
    """Copy `result` with `data` replaced by one page and the paging keys added."""
    next_offset = offset + returned if offset + returned < total else None
    page = {
        **result,
        "data": data,
        "total": total,
        "returned": returned,
        "next_offset": next_offset,
    }
    if next_offset is not None:
        page["note"] = (
            f"Showing {returned} of {total} items from offset {offset}; "
            f"call again with offset={next_offset} for the next page."
        )
    return page


def _window(total: int, limit: int | None, default_limit: int, offset: int) -> tuple[int, int]:
    start = min(offset, total)
    return start, min(start + (limit if limit is not None else default_limit), total)


def page_list(
    result: dict[str, Any], *, limit: int | None, offset: int, default_limit: int
) -> dict[str, Any]:
    """Page `result["data"]` when it is a list; any other shape comes back unchanged."""
    data = result.get("data")
    if _UNBOUNDED.get() or not isinstance(data, list):
        return result
    start, end = _window(len(data), limit, default_limit, offset)
    return _finish(result, data[start:end], total=len(data), offset=offset, returned=end - start)


def page_jobs(
    result: dict[str, Any], *, limit: int | None, offset: int, default_limit: int
) -> dict[str, Any]:
    """Page `result["data"]` when it maps job names to jobs, keeping upstream order."""
    data = result.get("data")
    if _UNBOUNDED.get() or not isinstance(data, dict):
        return result
    keys = list(data)
    start, end = _window(len(keys), limit, default_limit, offset)
    page = {key: data[key] for key in keys[start:end]}
    return _finish(result, page, total=len(keys), offset=offset, returned=end - start)


def page_bans(
    result: dict[str, Any], *, limit: int | None, offset: int, default_limit: int
) -> dict[str, Any]:
    """Page bans, which arrive as a list or as a mapping of instance to its own reply.

    For the mapping, bans are counted across instances in sorted instance-key order, then in
    upstream order. Every instance stays in the answer with its other keys intact; only its
    inner ``data`` list is cut, so an instance outside the window shows an empty list.
    """
    data = result.get("data")
    if _UNBOUNDED.get():
        return result
    if isinstance(data, list):
        return page_list(result, limit=limit, offset=offset, default_limit=default_limit)
    if not isinstance(data, dict):
        return result
    lists = {
        key: value["data"]
        for key, value in data.items()
        if isinstance(value, dict) and isinstance(value.get("data"), list)
    }
    total = sum(len(items) for items in lists.values())
    start, end = _window(total, limit, default_limit, offset)
    kept: dict[str, list[Any]] = {}
    seen = 0
    for key in sorted(lists, key=str):
        items = lists[key]
        kept[key] = items[max(start - seen, 0) : max(end - seen, 0)]
        seen += len(items)
    page = {
        key: ({**value, "data": kept[key]} if key in kept else value) for key, value in data.items()
    }
    return _finish(result, page, total=total, offset=offset, returned=end - start)
