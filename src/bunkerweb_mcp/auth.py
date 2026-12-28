"""Who is calling the HTTP server, and may they write."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from secrets import compare_digest
from typing import TYPE_CHECKING, Literal

from starlette.datastructures import Headers

if TYPE_CHECKING:
    from .oidc import OidcVerifier

_BEARER_CHALLENGE = {"WWW-Authenticate": 'Bearer realm="bunkerweb-mcp"'}
_INVALID_TOKEN = "Invalid MCP token"


@dataclass(frozen=True, slots=True)
class Caller:
    """One authenticated caller. ``name`` is for the log, ``principal()`` identifies it."""

    name: str
    source: Literal["token", "oidc", "anonymous"]
    can_write: bool
    expires_at: int | None = None
    issuer: str | None = None
    subject: str | None = None

    def principal(self) -> str:
        """Return a stable identifier that survives a token refresh."""
        return json.dumps([self.source, self.issuer, self.subject or self.name])


#: Set by each HTTP endpoint around the tool call; None on stdio.
current_caller: ContextVar[Caller | None] = ContextVar("current_caller", default=None)


@contextmanager
def as_caller(caller: Caller) -> Iterator[None]:
    """Make ``caller`` the current one for the duration of the block."""
    token = current_caller.set(caller)
    try:
        yield
    finally:
        current_caller.reset(token)


class AuthRefused(Exception):  # noqa: N818 - a refusal, not a fault
    """The request carries no acceptable credential."""

    def __init__(self, status: int, detail: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.headers = headers or {}


def _token_matches(provided: str | bytes, expected: str) -> bool:
    """Constant-time token comparison that never raises on non-ASCII input.

    ``compare_digest`` raises ``TypeError`` on non-ASCII ``str`` operands, so both
    sides are compared as bytes.
    """
    if isinstance(provided, str):
        provided = provided.encode("utf-8", "surrogatepass")
    return compare_digest(provided, expected.encode("utf-8", "surrogatepass"))


def _bearer(headers: Headers) -> str | None:
    """The value of ``Authorization: Bearer``, or None."""
    authorization = headers.get("authorization", "")
    return authorization[7:].strip() if authorization[:7].lower() == "bearer " else None


def _candidates(headers: Headers, query_token: str | None, header_alias: bool) -> list[str | bytes]:
    """``Authorization: Bearer``, the deprecated ``x-mcp-token`` and a query token.

    Starlette decodes header values as latin-1; re-encoding recovers the raw bytes.
    """
    candidates: list[str | bytes] = []
    bearer = _bearer(headers)
    if bearer is not None:
        candidates.append(bearer.encode("latin-1"))
    alias = headers.get("x-mcp-token") if header_alias else None
    if alias is not None:
        candidates.append(alias.encode("latin-1"))
    if query_token is not None:
        candidates.append(query_token)
    return candidates


class Authenticator:
    """Turn request headers into a ``Caller``, or refuse."""

    def __init__(
        self,
        *,
        full_token: str | None,
        read_token: str | None,
        read_only: bool,
        oidc: OidcVerifier | None = None,
        metadata_url: str | None = None,
        scopes: Sequence[str] = (),
    ) -> None:
        if full_token and full_token == read_token:
            raise RuntimeError(
                "BUNKERWEB_WEBSOCKET_TOKEN and MCP_READ_TOKEN must differ: "
                "the same value cannot both allow and forbid writes."
            )
        # The full token comes first: a request that presents both may write.
        self._tokens = [
            (Caller(name, "token", can_write), token)
            for name, token, can_write in (
                ("full-token", full_token, not read_only),
                ("read-token", read_token, False),
            )
            if token
        ]
        self._anonymous = Caller("anonymous", "anonymous", can_write=not read_only)
        self._oidc = oidc
        self._read_only = read_only
        # RFC 9728: tell the client where the metadata is and which scopes to request.
        self._challenge = _BEARER_CHALLENGE["WWW-Authenticate"]
        if oidc is not None and metadata_url is not None:
            self._challenge += f', resource_metadata="{metadata_url}", scope="{" ".join(scopes)}"'

    @property
    def configured(self) -> bool:
        """Whether a credential is required."""
        return bool(self._tokens) or self._oidc is not None

    async def authenticate(
        self, headers: Headers, *, query_token: str | None = None, header_alias: bool = True
    ) -> Caller:
        """Identify the caller. ``/ws`` passes ``header_alias=False`` and its ``?token=``.

        Static tokens come first. A provider token counts in ``Authorization: Bearer`` only:
        the MCP specification forbids access tokens in a URL.

        Raises:
            AuthRefused: A credential is configured and the request presents no acceptable one.
        """
        if not self.configured:
            return self._anonymous
        candidates = _candidates(headers, query_token, header_alias)
        # Compare every candidate with every token: no early exit on the first match.
        granted = [
            caller
            for caller, token in self._tokens
            for candidate in candidates
            if _token_matches(candidate, token)
        ]
        if granted:
            return granted[0]
        bearer = _bearer(headers)
        if self._oidc is None or bearer is None:
            raise self._refused(401, _INVALID_TOKEN)
        return await self._verify(self._oidc, bearer)

    def _refused(self, status: int, detail: str, error: str | None = None) -> AuthRefused:
        challenge = self._challenge
        if error is not None and self._oidc is not None:
            challenge += f', error="{error}"'
        return AuthRefused(status, detail, {"WWW-Authenticate": challenge})

    async def _verify(self, oidc: OidcVerifier, token: str) -> Caller:
        # Imported here: oidc.py imports Caller from this module.
        from .oidc import FAILURE_HOLD, InvalidToken, NoPermission, ProviderUnavailable

        try:
            caller = await oidc.verify(token)
        except InvalidToken:
            raise self._refused(401, _INVALID_TOKEN, "invalid_token") from None
        except NoPermission:
            raise self._refused(
                403, "This token grants no access to this server", "insufficient_scope"
            ) from None
        except ProviderUnavailable:
            # Not 401: the token may be good, so the client should keep it and retry.
            raise AuthRefused(
                503, "The sign-in provider is unavailable", {"Retry-After": str(FAILURE_HOLD)}
            ) from None
        # The verifier knows nothing about MCP_READ_ONLY.
        return replace(caller, can_write=False) if self._read_only else caller
