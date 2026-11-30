"""SEP-2640 Skills extension (``io.modelcontextprotocol/skills``) for mcp 2.3.0.

mcp 2.3.0 ships no ``mcp.server.skills``; SDK ``main`` does. This module serves ``skills/list``
and ``skills/get`` from the bundled catalog using only the public ``Extension`` and
``MethodBinding`` API, shaped like SDK ``main`` so it can be swapped for it at the next release
(ADR 0010, BW-284). It adds no hashing or file reading: digests and sizes come from
``skill_catalog``.

``resources/directory/read`` is not served and ``directoryRead`` is not advertised.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from mcp.server.context import HandlerResult, ServerRequestContext
from mcp.server.extension import Extension, MethodBinding
from mcp.shared.exceptions import MCPError
from mcp_types import CacheableResult, PaginatedRequestParams, PaginatedResult, RequestParams
from mcp_types.jsonrpc import INVALID_PARAMS
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field

from bunkerweb_mcp.skill_catalog import SkillEntry

EXTENSION_ID = "io.modelcontextprotocol/skills"
METHOD_LIST = "skills/list"
METHOD_GET = "skills/get"
DEFAULT_TTL_MS = 300_000

__all__ = ["DEFAULT_TTL_MS", "EXTENSION_ID", "BunkerWebSkills"]

# Fields SEP-2549 defines for 2026-07-28 and later; a legacy wire must not carry them.
_MODERN_ONLY_FIELDS = ("ttlMs", "cacheScope", "resultType")


class SkillResource(BaseModel):
    """One file in a skill manifest."""

    uri: str
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    size: int = Field(ge=0)


class Skill(BaseModel):
    """A ``skills/list`` or ``skills/get`` entry."""

    uri: str
    frontmatter: dict[str, Any]
    resources: list[SkillResource] | Literal["dynamic"]


class ListSkillsParams(PaginatedRequestParams):
    """Parameters of ``skills/list``."""


class GetSkillParams(RequestParams):
    """Parameters of ``skills/get``."""

    uri: str


class ListSkillsResult(PaginatedResult, CacheableResult):
    """Result of ``skills/list``."""

    result_type: str = "complete"
    skills: list[Skill]


class GetSkillResult(CacheableResult):
    """Result of ``skills/get``."""

    result_type: str = "complete"
    skill: Skill


def _to_skill(entry: SkillEntry) -> Skill:
    return Skill(
        uri=entry.uri,
        frontmatter=entry.frontmatter,
        resources=[SkillResource(uri=f.uri, digest=f.digest, size=f.size) for f in entry.files],
    )


def _finalize(result: CacheableResult, protocol_version: str) -> HandlerResult:
    """Keep ``ttlMs``, ``cacheScope`` and ``resultType`` on 2026-07-28 and later only.

    Extension results skip the runner's per-version sieve, so a legacy connection would
    otherwise receive them. Same behaviour as SDK ``main``.
    """
    if protocol_version in MODERN_PROTOCOL_VERSIONS:
        return result
    dumped = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    for key in _MODERN_ONLY_FIELDS:
        dumped.pop(key, None)
    return dumped


class BunkerWebSkills(Extension):
    """Serve the bundled skills through ``skills/list`` and ``skills/get``.

    Args:
        skills: Catalog entries from ``skill_catalog.load_skills``.
        ttl_ms: Freshness hint, in milliseconds, sent on 2026-07-28 and later.
    """

    identifier = EXTENSION_ID

    def __init__(self, skills: Sequence[SkillEntry], ttl_ms: int = DEFAULT_TTL_MS) -> None:
        self._skills = {entry.uri: _to_skill(entry) for entry in skills}
        self._ttl_ms = ttl_ms

    def settings(self) -> dict[str, Any]:
        return {}

    def methods(self) -> Sequence[MethodBinding]:
        # protocol_versions stays None: served on every wire version, like SDK main.
        return [
            MethodBinding(METHOD_LIST, ListSkillsParams, self._list),
            MethodBinding(METHOD_GET, GetSkillParams, self._get),
        ]

    async def _list(
        self, ctx: ServerRequestContext[Any, Any], params: ListSkillsParams
    ) -> HandlerResult:
        result = ListSkillsResult(
            skills=list(self._skills.values()), ttl_ms=self._ttl_ms, cache_scope="public"
        )
        return _finalize(result, ctx.protocol_version)

    async def _get(
        self, ctx: ServerRequestContext[Any, Any], params: GetSkillParams
    ) -> HandlerResult:
        skill = self._skills.get(params.uri)
        if skill is None:
            raise MCPError(code=INVALID_PARAMS, message=f"No skill is served at {params.uri}")
        result = GetSkillResult(skill=skill, ttl_ms=self._ttl_ms, cache_scope="public")
        return _finalize(result, ctx.protocol_version)
