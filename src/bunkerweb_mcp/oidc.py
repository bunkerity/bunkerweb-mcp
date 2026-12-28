"""Check access tokens issued by the operator's OpenID Connect provider."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt
from jwt import PyJWK, PyJWKSet

from .auth import Caller

LOGGER = logging.getLogger(__name__)

# Public-key algorithms only: with HS* a published key or a client secret could sign tokens.
_ALGORITHMS = (
    "RS256",
    "RS384",
    "RS512",
    "PS256",
    "PS384",
    "PS512",
    "ES256",
    "ES384",
    "ES512",
    "EdDSA",
)
_HMAC = ("HS256", "HS384", "HS512")
_REQUIRED = ["exp", "iss", "aud", "sub"]
_NOT_ACCESS_TYPES = ("ID", "Refresh", "Offline")
_ACCESS_HEADER_TYPES = ("at+jwt", "application/at+jwt")  # RFC 9068
_SCOPE_CLAIMS = ("scope", "scp")  # space-separated text (RFC 8693, Entra ID)
_MAX_TOKEN = 16 * 1024
LEEWAY = 30  # seconds a token stays valid past ``exp``, here and on /ws
_TIMEOUT: float = 5  # one request to the provider, its whole answer included
_WAIT: float = 10  # one caller waiting for discovery and keys
FAILURE_HOLD = 10
_WARN_EVERY = 60
_KEYS_TTL = 300  # seconds the key set is kept
_REFRESH_GAP = 30  # seconds between two fetches that an unknown ``kid`` may cause
_MAX_ANSWER = 1024 * 1024  # bytes of a discovery document or key set

_REASONS: tuple[tuple[type[jwt.PyJWTError], str], ...] = (
    (jwt.ExpiredSignatureError, "expired"),
    (jwt.ImmatureSignatureError, "not_yet_valid"),
    (jwt.InvalidSignatureError, "signature"),
    (jwt.MissingRequiredClaimError, "missing_claim"),
)


class InvalidToken(Exception):  # noqa: N818 - a refusal, not a fault
    """The token is not acceptable (401). The message is a fixed word, never token text."""


class NoPermission(Exception):  # noqa: N818 - a refusal, not a fault
    """A valid token without any of the configured values (403)."""


class ProviderUnavailable(Exception):  # noqa: N818 - the name the endpoints map to 503
    """The provider could not be asked, so the token cannot be judged (503)."""


def is_secure(url: str) -> bool:
    """HTTPS, or plain HTTP to this machine."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if parts.scheme == "http":
        return host in ("localhost", "127.0.0.1", "::1")
    return parts.scheme == "https" and bool(host)


def _signs(key: PyJWK) -> bool:
    """A key that PyJWT counts as a signing key: it has a name and is not for encryption."""
    return bool(key.key_id) and key.public_key_use in ("sig", None)


def _retrieve(task: asyncio.Task[PyJWK]) -> None:
    """A fetch whose callers all left still has its error read, so asyncio does not report it."""
    if not task.cancelled():
        task.exception()


class OidcVerifier:
    """Turn an access token into a ``Caller``, or refuse it."""

    def __init__(
        self,
        *,
        issuer: str,
        audiences: Sequence[str],
        claim: str,
        read_values: Sequence[str],
        write_values: Sequence[str],
    ) -> None:
        if not is_secure(issuer):
            raise RuntimeError(
                "MCP_OIDC_ISSUER must use https (http is accepted for localhost only)."
            )
        parts = urlsplit(issuer)
        if "@" in parts.netloc or parts.query or parts.fragment:  # it is published
            raise RuntimeError(
                "MCP_OIDC_ISSUER must be given without user, password, query or fragment."
            )
        self._issuer = issuer
        self._audiences = list(audiences)
        self._claim = claim
        self._read_values = frozenset(read_values)
        self._write_values = frozenset(write_values)
        # One context for both requests: the system store, and SSL_CERT_FILE or _DIR.
        self._tls = ssl.create_default_context()
        self._jwks_uri: str | None = None
        self._keys: list[PyJWK] = []  # signing keys only
        self._fetched_at = float("-inf")
        self._lock = asyncio.Lock()
        self._fetching: asyncio.Task[PyJWK] | None = None
        self._retry_at = 0.0
        self._warn_at = 0.0

    async def verify(self, token: str) -> Caller:
        """Check the token and name its caller.

        Args:
            token: The bearer value as received.

        Raises:
            InvalidToken: The token is not one we accept.
            NoPermission: The token is valid and grants nothing here.
            ProviderUnavailable: The provider's keys could not be read.
        """
        kid = self._precheck(token)
        key = await self._key(kid)
        try:
            decoded = jwt.decode_complete(
                token,
                key,
                algorithms=list(_ALGORITHMS),
                audience=self._audiences,
                issuer=self._issuer,
                leeway=LEEWAY,
                options={"require": _REQUIRED},
            )
        except jwt.PyJWTError as error:
            reason = next((word for kind, word in _REASONS if isinstance(error, kind)), "invalid")
            raise InvalidToken(reason) from None
        return self._caller(decoded["header"], decoded["payload"])

    def _precheck(self, token: str) -> str:
        """Refuse on the unverified content, so that a stranger's token causes no request.

        Returns:
            The ``kid`` to verify with. Nothing read here is trusted.
        """
        if len(token) > _MAX_TOKEN:
            raise InvalidToken("too_large")
        if not token.isascii() or token.count(".") != 2:
            raise InvalidToken("malformed")
        try:
            unverified = jwt.decode_complete(token, options={"verify_signature": False})
        except (jwt.PyJWTError, ValueError, TypeError, RecursionError):
            raise InvalidToken("malformed") from None
        header, claims = unverified["header"], unverified["payload"]
        algorithm = header.get("alg")
        # Keycloak signs its refresh and offline tokens with HS512 by design.
        if (
            algorithm in _HMAC
            and claims.get("iss") == self._issuer
            and claims.get("typ") not in ("Refresh", "Offline")
        ):
            self._warn_hmac(algorithm)
        if algorithm not in _ALGORITHMS:
            raise InvalidToken("algorithm")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise InvalidToken("no_kid")
        if claims.get("iss") != self._issuer:
            raise InvalidToken("issuer")
        audience = claims.get("aud")
        if isinstance(audience, str):
            audience = [audience]
        if not isinstance(audience, list) or not any(one in self._audiences for one in audience):
            raise InvalidToken("audience")
        return kid

    def _warn_hmac(self, algorithm: str) -> None:
        if time.monotonic() < self._warn_at:
            return
        self._warn_at = time.monotonic() + _WARN_EVERY
        LOGGER.warning(
            "A token of the configured issuer is signed with %s, which is refused: set a "
            "signing key on the provider (Authentik: 'Signing Key').",
            algorithm,
        )

    def _caller(self, header: dict[str, Any], claims: dict[str, Any]) -> Caller:
        """Apply the checks on verified claims that a signature does not cover."""
        kind = claims.get("typ")
        if kind in _NOT_ACCESS_TYPES or "at_hash" in claims or "c_hash" in claims:
            raise InvalidToken("token_type")
        # An ID token need not carry any of the three above (Authentik's code grant has
        # none), so an access token has to show that it is one.
        header_type = header.get("typ")
        if not (
            "scope" in claims
            or "scp" in claims
            or kind == "Bearer"  # Keycloak
            or (isinstance(header_type, str) and header_type.lower() in _ACCESS_HEADER_TYPES)
        ):
            raise InvalidToken("token_type")
        subject = claims["sub"]
        if not subject:
            raise InvalidToken("missing_claim")
        # A claim whose own name holds a dot (a URL, often) wins over the dotted path.
        value: Any = claims.get(self._claim)
        if self._claim not in claims:
            value = claims
            for part in self._claim.split("."):
                value = value.get(part) if isinstance(value, dict) else None
        if isinstance(value, str):
            # Another claim holds one value: splitting would read a role out of a group name.
            granted = set(value.split()) if self._claim in _SCOPE_CLAIMS else {value}
        elif isinstance(value, list):
            granted = {item for item in value if isinstance(item, str)}
        else:
            granted = set()
        can_write = bool(granted & self._write_values)
        if not can_write and not granted & self._read_values:
            raise NoPermission("no_permission")
        username = claims.get("preferred_username")
        return Caller(
            name=username if isinstance(username, str) and username else subject,
            source="oidc",
            can_write=can_write,
            expires_at=int(claims["exp"]),
            issuer=self._issuer,
            subject=subject,
        )

    def _cached_key(self, kid: str) -> PyJWK | None:
        """Look ``kid`` up without the lock, so that a fetch for another one delays nobody."""
        if time.monotonic() - self._fetched_at > _KEYS_TTL:
            return None
        return next((key for key in self._keys if key.key_id == kid), None)

    async def _key(self, kid: str) -> PyJWK:
        """The signing key named ``kid``; one request to the provider at a time."""
        if key := self._cached_key(kid):
            return key
        try:
            async with asyncio.timeout(_WAIT), self._lock:
                # A caller that left does not stop its fetch: finish that one, never add a second.
                if self._fetching and not self._fetching.done():
                    await asyncio.wait([self._fetching])
                if key := self._cached_key(kid):
                    return key
                if time.monotonic() < self._retry_at:
                    raise ProviderUnavailable("provider")
                if time.monotonic() - self._fetched_at < _REFRESH_GAP:
                    raise InvalidToken("unknown_key")
                self._fetching = asyncio.create_task(self._fetch(kid))
                self._fetching.add_done_callback(_retrieve)
                return await asyncio.shield(self._fetching)
        except TimeoutError:
            raise ProviderUnavailable("timeout") from None

    async def _fetch(self, kid: str) -> PyJWK:
        """Ask the provider, and hold further requests back after a failure."""
        try:
            if self._jwks_uri is None:
                # shortcut: jwks_uri is read once; a provider that moves it needs a restart.
                self._jwks_uri = await self._discover()
            key_set = PyJWKSet.from_dict(await self._get_json(self._jwks_uri))
            keys = [key for key in key_set.keys if _signs(key)]
            if not keys:
                raise ValueError("the key set holds no signing key")
        except Exception as error:  # whatever goes wrong here is the provider's side
            self._retry_at = time.monotonic() + FAILURE_HOLD
            LOGGER.warning("OIDC provider unavailable: %s: %s", type(error).__name__, error)
            raise ProviderUnavailable("provider") from None
        self._keys, self._fetched_at = keys, time.monotonic()
        if key := self._cached_key(kid):
            return key
        raise InvalidToken("unknown_key")

    async def _get_json(self, url: str) -> Any:
        """One document of the provider: no redirect, one deadline, a size cap."""
        # Plain http is this machine (``is_secure``): a proxy from the environment must not
        # answer in its place.
        proxies = urlsplit(url).scheme == "https"
        body = bytearray()
        async with (
            asyncio.timeout(_TIMEOUT),
            httpx.AsyncClient(verify=self._tls, trust_env=proxies, timeout=_TIMEOUT) as client,
            client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response,
        ):
            response.raise_for_status()  # a redirect too: httpx follows none unless told to
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > _MAX_ANSWER:
                    raise ValueError("the answer is larger than 1 MB")
        return json.loads(body)

    async def _discover(self) -> str:
        """Return ``jwks_uri`` from the provider's discovery document."""
        url = f"{self._issuer.rstrip('/')}/.well-known/openid-configuration"
        document = await self._get_json(url)
        if not isinstance(document, dict) or document.get("issuer") != self._issuer:
            raise ValueError("the discovery document is not for MCP_OIDC_ISSUER")
        jwks_uri = document.get("jwks_uri")
        if not isinstance(jwks_uri, str) or not is_secure(jwks_uri):
            raise ValueError("jwks_uri must use https (http is accepted for localhost only)")
        return jwks_uri
