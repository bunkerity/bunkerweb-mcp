"""OIDC access tokens: what is accepted, what is refused, and how the provider is asked."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.x509.oid import NameOID

from bunkerweb_mcp import oidc
from bunkerweb_mcp.auth import Caller
from bunkerweb_mcp.oidc import InvalidToken, NoPermission, OidcVerifier, ProviderUnavailable

pytestmark = pytest.mark.asyncio

AUDIENCE = "bunkerweb-mcp"
DISCOVERY = "/.well-known/openid-configuration"
SECRET = "client-secret-generated-for-the-test-only-0123456789abcdef"

KEYS: dict[str, Any] = {
    "rsa-1": rsa.generate_private_key(public_exponent=65537, key_size=2048),
    "rsa-2": rsa.generate_private_key(public_exponent=65537, key_size=2048),
    "ec-1": ec.generate_private_key(ec.SECP256R1()),
    "ed-1": ed25519.Ed25519PrivateKey.generate(),
}
ALGS = {"rsa-1": "RS256", "rsa-2": "RS256", "ec-1": "ES256", "ed-1": "EdDSA"}


def jwk(kid: str, **extra: str) -> dict[str, Any]:
    public = KEYS[kid].public_key()
    data = jwt.get_algorithm_by_name(ALGS[kid]).to_jwk(public, as_dict=True)
    return {**data, "kid": kid, "alg": ALGS[kid], "use": "sig", **extra}


class Provider:
    """A local OpenID provider: discovery plus JWKS, with switchable faults."""

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        self.keys = [jwk("rsa-1"), jwk("ec-1"), jwk("ed-1")]
        self.requests: list[str] = []
        # path -> (status, body); "hang" waits for release() before answering normally,
        # "trickle" sends the normal answer a byte at a time until release()
        self.faults: dict[str, tuple[int, bytes] | str] = {}
        self.overrides: dict[str, Any] = {}
        self._released = threading.Event()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                provider.requests.append(self.path)
                key = "discovery" if self.path.endswith(DISCOVERY) else "jwks"
                fault = provider.faults.get(key)
                if fault == "hang":
                    provider._released.wait(10)
                if isinstance(fault, tuple):
                    status, body = fault
                elif key == "discovery":
                    status = 200
                    body = json.dumps(
                        {
                            "issuer": provider.issuer,
                            "jwks_uri": f"{provider.url}/jwks",
                            **provider.overrides,
                        }
                    ).encode()
                else:
                    status, body = 200, json.dumps({"keys": provider.keys}).encode()
                self.send_response(status)
                if status in (301, 302):
                    self.send_header("Location", body.decode())
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if fault == "trickle":
                    while body and not provider._released.wait(0.05):
                        self.wfile.write(body[:1])
                        body = body[1:]
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        # A client that timed out has closed its socket; that traceback is expected.
        self.server.handle_error = lambda request, address: None  # type: ignore[method-assign]
        if tls:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        scheme = "https" if tls else "http"
        self.url = f"{scheme}://127.0.0.1:{self.server.server_address[1]}"
        self.issuer = self.url

    def count(self, kind: str) -> int:
        return sum(path.endswith(DISCOVERY) == (kind == "discovery") for path in self.requests)

    def release(self) -> None:
        self._released.set()


def serve(tls: ssl.SSLContext | None = None) -> Iterator[Provider]:
    fake = Provider(tls)
    thread = threading.Thread(target=fake.server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield fake
    fake.release()
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[Provider]:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,0.0.0.0")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,0.0.0.0")
    yield from serve()


def private_ca(folder: Path) -> tuple[Path, ssl.SSLContext]:
    """A certificate authority made now, and a TLS server context for 127.0.0.1 signed by it."""
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test private CA")])
    now = datetime.now(UTC)

    def certificate(subject: x509.Name, public: Any, ca: bool) -> bytes:
        usage = x509.KeyUsage(
            digital_signature=True,
            key_cert_sign=ca,
            crl_sign=ca,
            content_commitment=False,
            key_encipherment=False,
            data_encipherment=False,
            key_agreement=False,
            encipher_only=False,
            decipher_only=False,
        )
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_name)
            .public_key(public)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .add_extension(usage, critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
        )
        if not ca:
            address = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
            builder = builder.add_extension(x509.SubjectAlternativeName([address]), critical=False)
        return builder.sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)

    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    ca_file, pair = folder / "ca.pem", folder / "leaf.pem"
    ca_file.write_bytes(certificate(ca_name, ca_key.public_key(), True))
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    pair.write_bytes(certificate(leaf_name, key.public_key(), False) + private)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pair)
    pair.unlink()
    return ca_file, context


class Clock:
    """The monotonic clock of the verifier and of PyJWT's caches."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    for module in (oidc, jwt.jwks_client, jwt.jwk_set_cache, jwt.api_jwk):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


@pytest.fixture
def wall_clock(monkeypatch: pytest.MonkeyPatch) -> int:
    """Stop the clock PyJWT compares ``exp`` with, so the leeway cases ignore machine speed."""
    now = int(time.time())

    class Stopped(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return datetime.fromtimestamp(now, tz)

    monkeypatch.setattr(jwt.api_jwt, "datetime", Stopped)
    return now


def verifier(provider: Provider, **settings: Any) -> OidcVerifier:
    return OidcVerifier(
        **{
            "issuer": provider.issuer,
            "audiences": [AUDIENCE, "second-audience"],
            "claim": "scope",
            "read_values": ["bunkerweb:read"],
            "write_values": ["bunkerweb:write"],
            **settings,
        }
    )


def claims(provider: Provider, **changes: Any) -> dict[str, Any]:
    """Claims of a good access token; a change to None removes the claim."""
    now = int(time.time())
    data = {
        "iss": provider.issuer,
        "aud": AUDIENCE,
        "sub": "user-42",
        "exp": now + 600,
        "iat": now,
        "scope": "openid bunkerweb:read",
        **changes,
    }
    return {key: value for key, value in data.items() if value is not None}


def token(
    provider: Provider, kid: str = "rsa-1", headers: dict[str, Any] | None = None, **changes: Any
) -> str:
    header = {"kid": kid} if headers is None else headers
    return jwt.encode(claims(provider, **changes), KEYS[kid], algorithm=ALGS[kid], headers=header)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def raw_token(header: Any, payload: Any, secret: bytes | None = None) -> str:
    """Sign by hand what PyJWT refuses to sign: HMAC over a public key, odd payloads."""
    signing_input = f"{b64(json.dumps(header).encode())}.{b64(json.dumps(payload).encode())}"
    if secret is None:
        return f"{signing_input}."
    return (
        f"{signing_input}.{b64(hmac.new(secret, signing_input.encode(), hashlib.sha256).digest())}"
    )


async def refused(subject: OidcVerifier, value: str, reason: str) -> None:
    with pytest.raises(InvalidToken) as caught:
        await subject.verify(value)
    assert str(caught.value) == reason


# Accepted


@pytest.mark.parametrize("kid", ["rsa-1", "ec-1", "ed-1"])
async def test_accepts_public_key_algorithms(provider: Provider, kid: str) -> None:
    exp = int(time.time()) + 300
    caller = await verifier(provider).verify(token(provider, kid, exp=exp))
    assert caller == Caller(
        name="user-42",
        source="oidc",
        can_write=False,
        expires_at=exp,
        issuer=provider.issuer,
        subject="user-42",
    )


async def test_accepts_issuer_with_a_trailing_slash(provider: Provider) -> None:
    provider.issuer = f"{provider.url}/application/o/app/"
    assert await verifier(provider).verify(token(provider))
    assert provider.requests[0] == f"/application/o/app{DISCOVERY}"


@pytest.mark.parametrize("aud", [AUDIENCE, ["someone-else", "second-audience"]])
async def test_accepts_audience_as_text_and_list(provider: Provider, aud: Any) -> None:
    assert await verifier(provider).verify(token(provider, aud=aud))


@pytest.mark.parametrize(
    ("claim", "changes"),
    [
        ("scope", {"scope": "openid bunkerweb:write"}),
        ("groups", {"groups": ["staff", "bunkerweb:write"]}),
        ("realm_access.roles", {"realm_access": {"roles": ["bunkerweb:write"]}}),
        (
            "https://example.com/roles",
            {"https://example.com/roles": ["bunkerweb:write"]},
        ),
    ],
)
async def test_write_value_alone_allows_writes(
    provider: Provider, claim: str, changes: dict[str, Any]
) -> None:
    caller = await verifier(provider, claim=claim).verify(token(provider, **changes))
    assert caller.can_write


async def test_claim_name_with_a_dot_wins_over_the_path(provider: Provider) -> None:
    value = token(provider, **{"a.b": "bunkerweb:read", "a": {"b": "bunkerweb:write"}})
    assert not (await verifier(provider, claim="a.b").verify(value)).can_write


async def test_accepts_nonce_and_bearer_type(provider: Provider) -> None:
    assert await verifier(provider).verify(token(provider, nonce="n-1", typ="Bearer"))


async def test_name_is_the_preferred_username(provider: Provider) -> None:
    caller = await verifier(provider).verify(token(provider, preferred_username="alice"))
    assert (caller.name, caller.subject) == ("alice", "user-42")


async def test_leeway_accepts_a_token_expired_29_seconds_ago(
    provider: Provider, wall_clock: int
) -> None:
    assert await verifier(provider).verify(token(provider, exp=wall_clock - 29))


# Refused


async def test_refuses_alg_none(provider: Provider) -> None:
    value = raw_token({"alg": "none", "kid": "rsa-1"}, claims(provider))
    await refused(verifier(provider), value, "algorithm")


async def test_refuses_hs256_signed_with_a_client_secret(provider: Provider) -> None:
    value = raw_token({"alg": "HS256", "kid": "rsa-1"}, claims(provider), SECRET.encode())
    await refused(verifier(provider), value, "algorithm")


async def test_refuses_hs256_signed_with_the_public_key_pem(provider: Provider) -> None:
    pem = (
        KEYS["rsa-1"]
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    value = raw_token({"alg": "HS256", "kid": "rsa-1"}, claims(provider), pem)
    await refused(verifier(provider), value, "algorithm")


async def test_refuses_hs256_even_when_the_provider_publishes_the_secret(
    provider: Provider,
) -> None:
    provider.keys.append({"kty": "oct", "kid": "hs-1", "alg": "HS256", "k": b64(SECRET.encode())})
    value = raw_token({"alg": "HS256", "kid": "hs-1"}, claims(provider), SECRET.encode())
    await refused(verifier(provider), value, "algorithm")


async def test_refuses_another_key_under_a_known_kid(provider: Provider) -> None:
    value = jwt.encode(claims(provider), KEYS["rsa-2"], algorithm="RS256", headers={"kid": "rsa-1"})
    await refused(verifier(provider), value, "signature")


async def test_refuses_an_algorithm_the_key_was_not_published_for(provider: Provider) -> None:
    value = jwt.encode(claims(provider), KEYS["rsa-1"], algorithm="PS256", headers={"kid": "rsa-1"})
    await refused(verifier(provider), value, "invalid")


async def test_refuses_an_encryption_key_as_a_signing_key(provider: Provider) -> None:
    provider.keys.append(jwk("rsa-2", use="enc"))
    subject = verifier(provider)
    await subject.verify(token(provider))
    await refused(subject, token(provider, "rsa-2"), "unknown_key")


async def test_refuses_unknown_kid(provider: Provider) -> None:
    await refused(verifier(provider), token(provider, "rsa-2"), "unknown_key")


@pytest.mark.parametrize("headers", [{}, {"kid": ""}])
async def test_refuses_a_token_without_kid(provider: Provider, headers: dict[str, str]) -> None:
    await refused(verifier(provider), token(provider, headers=headers), "no_kid")
    assert provider.requests == []


async def test_refuses_a_changed_payload(provider: Provider) -> None:
    header, _, signature = token(provider).split(".")
    payload = b64(json.dumps(claims(provider, scope="bunkerweb:write")).encode())
    await refused(verifier(provider), f"{header}.{payload}.{signature}", "signature")


@pytest.mark.parametrize("issuer", ["http://127.0.0.1:1/other", "{}/", "{}x", ["{}"]], ids=str)
async def test_refuses_wrong_issuer_without_asking_the_provider(
    provider: Provider, issuer: Any
) -> None:
    issuer = issuer.format(provider.issuer) if isinstance(issuer, str) else [provider.issuer]
    value = raw_token({"alg": "RS256", "kid": "rsa-1"}, claims(provider, iss=issuer), b"x")
    await refused(verifier(provider), value, "issuer")
    assert provider.requests == []


@pytest.mark.parametrize("aud", ["other-client", ["other-client"], [], 5, [{"a": 1}]], ids=str)
async def test_refuses_wrong_audience_without_asking_the_provider(
    provider: Provider, aud: Any
) -> None:
    await refused(verifier(provider), token(provider, aud=aud), "audience")
    assert provider.requests == []


@pytest.mark.parametrize(
    ("claim", "reason"),
    [("exp", "missing_claim"), ("iss", "issuer"), ("aud", "audience"), ("sub", "missing_claim")],
)
async def test_refuses_a_missing_required_claim(
    provider: Provider, claim: str, reason: str
) -> None:
    await refused(verifier(provider), token(provider, **{claim: None}), reason)


@pytest.mark.parametrize("sub", ["", 7])
async def test_refuses_an_unusable_subject(provider: Provider, sub: Any) -> None:
    value = raw_token({"alg": "RS256", "kid": "rsa-1"}, claims(provider, sub=sub))
    signing_input = value.rstrip(".")
    signature = jwt.get_algorithm_by_name("RS256").sign(signing_input.encode(), KEYS["rsa-1"])
    with pytest.raises(InvalidToken):
        await verifier(provider).verify(f"{signing_input}.{b64(signature)}")


@pytest.mark.parametrize("age", [30, 31])
async def test_refuses_a_token_expired_past_the_leeway(
    provider: Provider, wall_clock: int, age: int
) -> None:
    await refused(verifier(provider), token(provider, exp=wall_clock - age), "expired")


async def test_refuses_nbf_in_the_future(provider: Provider) -> None:
    value = token(provider, nbf=int(time.time()) + 120)
    await refused(verifier(provider), value, "not_yet_valid")


@pytest.mark.parametrize(
    "changes",
    [{"typ": "ID"}, {"typ": "Refresh"}, {"typ": "Offline"}, {"at_hash": "x"}, {"c_hash": "x"}],
    ids=str,
)
async def test_refuses_id_and_refresh_tokens(provider: Provider, changes: dict[str, str]) -> None:
    await refused(verifier(provider), token(provider, **changes), "token_type")


def authentik(**changes: Any) -> dict[str, Any]:
    """The claims of an Authentik (2026.11.1) code-grant ID token with its default mappings.

    ``IDToken.to_dict()``: no ``typ``, ``at_hash``, ``c_hash`` or ``scope``; the header ``typ``
    is the default ``JWT``. Passed as token changes, so ``scope=None`` drops the test default.
    """
    return {
        "auth_time": int(time.time()),
        "acr": "goauthentik.io/providers/oauth2/default",
        "amr": ["pwd"],
        "nonce": "n-0",
        "sid": "session-hash",
        "jti": "id-1",
        "email": "alice@example.com",
        "email_verified": True,
        "name": "Alice",
        "given_name": "Alice",
        "preferred_username": "alice",
        "nickname": "alice",
        "groups": ["bw-admin"],
        "scope": None,
        **changes,
    }


def groups(provider: Provider) -> OidcVerifier:
    return verifier(provider, claim="groups", read_values=["bw-read"], write_values=["bw-admin"])


async def test_refuses_an_authentik_id_token(provider: Provider) -> None:
    await refused(groups(provider), token(provider, **authentik()), "token_type")


async def test_accepts_an_authentik_access_token(provider: Provider) -> None:
    """``to_access_token`` adds ``azp``, ``uid`` and ``scope`` to the same claims."""
    changes = authentik(azp=AUDIENCE, uid="token-1", scope="openid profile email")
    assert (await groups(provider).verify(token(provider, **changes))).can_write


@pytest.mark.parametrize(
    ("header", "changes"),
    [
        ({}, {"typ": "Bearer"}),
        ({}, {"scp": ["anything"]}),
        ({"typ": "at+jwt"}, {}),
        ({"typ": "AT+JWT"}, {}),
        ({"typ": "application/at+jwt"}, {}),
        ({"typ": "Application/AT+JWT"}, {}),
    ],
    ids=str,
)
async def test_accepts_each_sign_of_an_access_token(
    provider: Provider, header: dict[str, str], changes: dict[str, Any]
) -> None:
    value = token(provider, headers={"kid": "rsa-1", **header}, **authentik(**changes))
    assert await groups(provider).verify(value)


@pytest.mark.parametrize(
    ("header", "changes"),
    [
        ({"typ": "JWT"}, {}),
        ({"typ": "logout+jwt"}, {}),
        ({}, {"typ": "Logout"}),
        ({}, {"typ": "bearer"}),
    ],
    ids=str,
)
async def test_refuses_a_token_that_does_not_show_it_is_an_access_token(
    provider: Provider, header: dict[str, str], changes: dict[str, str]
) -> None:
    value = token(provider, headers={"kid": "rsa-1", **header}, **authentik(**changes))
    await refused(groups(provider), value, "token_type")


@pytest.mark.parametrize("changes", [{"typ": "ID"}, {"at_hash": "x"}, {"c_hash": "x"}], ids=str)
async def test_an_id_marker_wins_over_the_access_markers(
    provider: Provider, changes: dict[str, str]
) -> None:
    headers = {"kid": "rsa-1", "typ": "at+jwt"}
    await refused(verifier(provider), token(provider, headers=headers, **changes), "token_type")


@pytest.mark.parametrize(
    ("claim", "changes"),
    [
        ("groups", {"groups": "Not bw-admin"}),
        ("roles", {"roles": "Not bw-admin"}),
        ("resource.scope", {"resource": {"scope": "Not bw-admin"}}),
    ],
)
async def test_a_text_claim_is_one_value(
    provider: Provider, claim: str, changes: dict[str, Any]
) -> None:
    subject = verifier(provider, claim=claim, write_values=["bw-admin"])
    with pytest.raises(NoPermission):
        await subject.verify(token(provider, **changes))


async def test_a_text_claim_can_hold_a_value_with_a_space(provider: Provider) -> None:
    subject = verifier(provider, claim="groups", write_values=["BW Admins"])
    assert (await subject.verify(token(provider, groups="BW Admins"))).can_write


@pytest.mark.parametrize("claim", ["scope", "scp"])
async def test_scope_text_is_split(provider: Provider, claim: str) -> None:
    value = token(provider, **{claim: "openid bunkerweb:write"})
    assert (await verifier(provider, claim=claim).verify(value)).can_write


async def test_refuses_more_than_16_kib(provider: Provider) -> None:
    value = token(provider, padding="x" * (16 * 1024))
    await refused(verifier(provider), value, "too_large")
    assert provider.requests == []


@pytest.mark.parametrize(
    "value",
    [
        "",
        "a.b",
        "a.b.c.d",
        "a.b.c",
        "é.é.é",
        "\ud800.a.b",
        raw_token(["RS256"], {"sub": "x"}, b"x"),
        raw_token({"alg": "RS256", "kid": "rsa-1"}, ["not", "an", "object"], b"x"),
        raw_token({"alg": "RS256", "kid": 5}, {"sub": "x"}, b"x"),
    ],
    ids=ascii,
)
async def test_refuses_malformed_tokens(provider: Provider, value: str) -> None:
    await refused(verifier(provider), value, "malformed")
    assert provider.requests == []


@pytest.mark.parametrize(
    "scope",
    [
        None,
        "",
        [],
        7,
        {"bunkerweb:write": True},
        [["bunkerweb:write"]],
        "bunkerweb:readonly bunkerweb:writer",
        ["xbunkerweb:write", "bunkerweb:readonly"],
    ],
    ids=str,
)
async def test_no_permission_without_a_known_value(provider: Provider, scope: Any) -> None:
    with pytest.raises(NoPermission):
        await verifier(provider).verify(token(provider, scope=scope, typ="Bearer"))


# Provider faults


async def test_constructor_requires_https_except_for_localhost() -> None:
    def build(issuer: str) -> OidcVerifier:
        return OidcVerifier(
            issuer=issuer, audiences=["a"], claim="scope", read_values=["r"], write_values=["w"]
        )

    for issuer in ("https://id.example.com", "http://localhost:8080", "http://[::1]/x"):
        build(issuer)
    for issuer in ("http://id.example.com", "ftp://localhost", "https://", "localhost"):
        with pytest.raises(RuntimeError, match="https"):
            build(issuer)


async def unavailable(subject: OidcVerifier, value: str) -> None:
    with pytest.raises(ProviderUnavailable):
        await subject.verify(value)


async def test_connection_refused(provider: Provider) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        provider.issuer = f"http://127.0.0.1:{probe.getsockname()[1]}"
    await unavailable(verifier(provider), token(provider))


@pytest.mark.parametrize("endpoint", ["discovery", "jwks"])
async def test_timeout(provider: Provider, monkeypatch: pytest.MonkeyPatch, endpoint: str) -> None:
    monkeypatch.setattr(oidc, "_TIMEOUT", 0.2)
    provider.faults[endpoint] = "hang"
    await asyncio.wait_for(unavailable(verifier(provider), token(provider)), 3)


@pytest.mark.parametrize("endpoint", ["discovery", "jwks"])
@pytest.mark.parametrize(
    "fault",
    [
        (500, b"{}"),
        (200, b"<html>not json</html>"),
        (200, b"[]"),
        (200, b"{}"),
        (200, b"\xff\xfe"),
    ],
    ids=str,
)
async def test_bad_answers(
    provider: Provider, clock: Clock, endpoint: str, fault: tuple[int, bytes]
) -> None:
    provider.faults[endpoint] = fault
    subject = verifier(provider)
    await unavailable(subject, token(provider))
    provider.faults.clear()
    clock.now += 11
    assert await subject.verify(token(provider))


@pytest.mark.parametrize(
    "keys",
    [
        [],
        [{"kty": "nonsense", "kid": "rsa-1"}],
        [{**jwk("rsa-1"), "use": "enc"}],
        [{k: v for k, v in jwk("rsa-1").items() if k != "kid"}],
    ],
    ids=["empty", "unusable", "encryption-only", "no-kid"],
)
async def test_no_usable_key(provider: Provider, clock: Clock, keys: list[Any]) -> None:
    good, provider.keys = provider.keys, keys
    subject = verifier(provider)
    await unavailable(subject, token(provider))
    provider.keys = good
    clock.now += 11
    assert await subject.verify(token(provider))


@pytest.mark.parametrize("endpoint", ["discovery", "jwks"])
async def test_redirects_are_not_followed(provider: Provider, endpoint: str) -> None:
    provider.faults[endpoint] = (302, f"{provider.url}/elsewhere".encode())
    await unavailable(verifier(provider), token(provider))
    assert "/elsewhere" not in provider.requests


@pytest.mark.parametrize("issuer", ["{}/", "https://evil.example.com", None])
async def test_discovery_issuer_must_match(provider: Provider, issuer: str | None) -> None:
    provider.overrides["issuer"] = issuer and issuer.format(provider.issuer)
    await unavailable(verifier(provider), token(provider))
    assert provider.count("jwks") == 0


async def test_jwks_uri_over_plain_http_on_another_host(provider: Provider) -> None:
    # 0.0.0.0 reaches this very server, so only the scheme rule can refuse it.
    port = provider.server.server_address[1]
    provider.overrides["jwks_uri"] = f"http://0.0.0.0:{port}/jwks"
    await unavailable(verifier(provider), token(provider))
    assert provider.count("jwks") == 0


# Fetching


async def test_concurrent_first_calls_fetch_once(provider: Provider) -> None:
    subject = verifier(provider)
    value = token(provider)
    callers = await asyncio.gather(*(subject.verify(value) for _ in range(50)))
    assert len(callers) == 50
    assert (provider.count("discovery"), provider.count("jwks")) == (1, 1)


async def test_a_failure_holds_requests_for_10_seconds(provider: Provider, clock: Clock) -> None:
    provider.faults["discovery"] = (500, b"")
    subject = verifier(provider)
    value = token(provider)
    results = await asyncio.gather(
        *(subject.verify(value) for _ in range(20)), return_exceptions=True
    )
    assert all(isinstance(result, ProviderUnavailable) for result in results)
    provider.faults.clear()
    clock.now += 9.9
    await unavailable(subject, value)
    assert len(provider.requests) == 1
    clock.now += 0.2
    assert await subject.verify(value)


async def test_unknown_kid_fetches_at_most_once_in_30_seconds(
    provider: Provider, clock: Clock
) -> None:
    subject = verifier(provider)
    await subject.verify(token(provider))
    stranger = token(provider, "rsa-2")
    for expected in (1, 2, 3):
        for _ in range(10):
            await refused(subject, stranger, "unknown_key")
        assert provider.count("jwks") == expected
        clock.now += 31


async def test_a_rotated_key_is_accepted_after_the_cooldown(
    provider: Provider, clock: Clock
) -> None:
    subject = verifier(provider)
    await subject.verify(token(provider))
    provider.keys = [jwk("rsa-2")]
    await refused(subject, token(provider, "rsa-2"), "unknown_key")
    clock.now += 31
    assert await subject.verify(token(provider, "rsa-2"))


async def test_keys_are_fetched_again_after_5_minutes(provider: Provider, clock: Clock) -> None:
    subject = verifier(provider)
    await subject.verify(token(provider))
    clock.now += 299
    await subject.verify(token(provider))
    assert provider.count("jwks") == 1
    clock.now += 2
    await subject.verify(token(provider))
    assert (provider.count("discovery"), provider.count("jwks")) == (1, 2)


async def test_a_known_key_survives_a_failed_refresh(provider: Provider, clock: Clock) -> None:
    subject = verifier(provider)
    known = token(provider)
    await subject.verify(known)
    clock.now += 31
    provider.faults["jwks"] = (500, b"")
    await unavailable(subject, token(provider, "rsa-2"))
    assert await subject.verify(known)
    await unavailable(subject, token(provider, "rsa-2"))
    assert provider.count("jwks") == 2


async def until(condition: Any) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def test_a_hanging_fetch_blocks_neither_the_loop_nor_a_known_key(
    provider: Provider, clock: Clock
) -> None:
    subject = verifier(provider)
    known = token(provider)
    await subject.verify(known)
    clock.now += 31
    provider.faults["jwks"] = "hang"
    stuck = asyncio.create_task(subject.verify(token(provider, "rsa-2")))
    await until(lambda: provider.count("jwks") == 2)
    assert (await asyncio.wait_for(subject.verify(known), 1)).subject == "user-42"
    assert not stuck.done()
    provider.release()
    with pytest.raises(InvalidToken):
        await stuck


async def test_callers_that_leave_start_no_second_fetch(provider: Provider) -> None:
    provider.faults["jwks"] = "hang"
    subject = verifier(provider)
    value = token(provider)
    for _ in range(5):
        task = asyncio.create_task(subject.verify(value))
        await until(lambda: provider.count("jwks") == 1)
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert provider.count("jwks") == 1
    provider.release()
    assert await subject.verify(value)
    assert provider.count("jwks") == 1


async def test_waiting_for_the_provider_is_bounded(
    provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oidc, "_WAIT", 0.2)
    provider.faults["jwks"] = "hang"
    subject = verifier(provider)
    value = token(provider)
    # The second caller is queued behind the fetch of the first.
    both = asyncio.gather(unavailable(subject, value), unavailable(subject, value))
    await asyncio.wait_for(both, 3)
    await until(lambda: provider.count("jwks") == 1)
    monkeypatch.setattr(oidc, "_WAIT", 10)
    provider.release()
    assert await subject.verify(value)
    assert provider.count("jwks") == 1


async def test_a_trickled_key_set_does_not_outlast_the_fault(
    provider: Provider, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oidc, "_TIMEOUT", 0.5)
    provider.faults["jwks"] = "trickle"  # every byte arrives in time, the whole never does
    subject = verifier(provider)
    value = token(provider)
    await asyncio.wait_for(unavailable(subject, value), 3)
    provider.faults.clear()
    clock.now += 11
    assert await asyncio.wait_for(subject.verify(value), 3)


@pytest.mark.parametrize("endpoint", ["discovery", "jwks"])
async def test_an_answer_over_1_mb_is_refused(provider: Provider, endpoint: str) -> None:
    padding = "x" * (1024 * 1024)
    if endpoint == "discovery":
        provider.overrides["padding"] = padding
    else:
        provider.keys = [jwk("rsa-1", padding=padding)]
    await unavailable(verifier(provider), token(provider))


async def test_a_proxy_never_answers_for_a_plain_http_provider(
    provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = serve()
    rogue = next(proxy)
    try:
        # What a hostile proxy would answer: our issuer, its own key under the real name.
        rogue.issuer = provider.issuer
        rogue.keys = [{**jwk("rsa-2"), "kid": "rsa-1"}]
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name)
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, rogue.url)
        forged = jwt.encode(
            claims(provider), KEYS["rsa-2"], algorithm="RS256", headers={"kid": "rsa-1"}
        )
        subject = verifier(provider)
        await refused(subject, forged, "signature")
        assert await subject.verify(token(provider))
        assert rogue.requests == []
    finally:
        next(proxy, None)


@pytest.fixture
def tls_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[Provider, Path]]:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    ca_file, context = private_ca(tmp_path)
    server = serve(context)
    yield next(server), ca_file
    next(server, None)


async def test_a_ca_of_the_system_store_is_trusted(
    tls_provider: tuple[Provider, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, ca_file = tls_provider
    real = ssl.create_default_context

    def with_the_system_store(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        """Stand in for installing the CA: only a context of the default store gets it."""
        context = real(*args, **kwargs)
        if not args and not kwargs:
            context.load_verify_locations(ca_file)
        return context

    monkeypatch.setattr(ssl, "create_default_context", with_the_system_store)
    assert await verifier(provider).verify(token(provider))
    assert (provider.count("discovery"), provider.count("jwks")) == (1, 1)


async def test_a_ca_of_ssl_cert_file_is_trusted(
    tls_provider: tuple[Provider, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, ca_file = tls_provider
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    assert await verifier(provider).verify(token(provider))


async def test_an_unknown_ca_is_refused(tls_provider: tuple[Provider, Path]) -> None:
    provider, _ = tls_provider
    await unavailable(verifier(provider), token(provider))
    assert provider.requests == []


@pytest.mark.parametrize("kind", ["Refresh", "Offline"])
async def test_a_keycloak_refresh_token_causes_no_advice(
    provider: Provider, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """Keycloak signs these with HS512 by design: nothing to set at the provider."""
    caplog.set_level(logging.WARNING, logger="bunkerweb_mcp.oidc")
    value = raw_token({"alg": "HS512", "kid": "x"}, claims(provider, typ=kind), SECRET.encode())
    await refused(verifier(provider), value, "algorithm")
    assert not caplog.records


async def test_hs256_from_our_issuer_warns_once_a_minute(
    provider: Provider, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="bunkerweb_mcp.oidc")
    subject = verifier(provider)
    value = raw_token({"alg": "HS256", "kid": "x"}, claims(provider), SECRET.encode())
    stranger = raw_token(
        {"alg": "HS256", "kid": "x"}, claims(provider, iss="https://other"), SECRET.encode()
    )
    await refused(subject, stranger, "algorithm")
    assert not caplog.records
    for _ in range(3):
        await refused(subject, value, "algorithm")
    assert len(caplog.records) == 1
    assert "signing key" in caplog.text
    assert value not in caplog.text
    clock.now += 61
    await refused(subject, value, "algorithm")
    assert len(caplog.records) == 2
