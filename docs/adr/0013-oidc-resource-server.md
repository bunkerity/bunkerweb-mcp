# 13. OIDC sign-in: the server as an OAuth resource server

Date: 2026-12-23

## Status

Accepted

## Context

Static tokens ([ADR 0012](0012-callers-and-read-token.md)) do not identify a person, never expire
and have to be copied to each client. Many operators already run an identity provider. MCP clients
can sign a person in through it and send the access token to the server. The MCP
[authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
specification describes this. It also forbids passing a user's token on to another service.

## Options Considered

### Who checks the token

- **Signature check in the server** (chosen)
  - Advantages: no secret to store, and no call to the provider for each request.
  - Disadvantages: a token stays valid until it expires.
- **Token introspection**
  - Advantages: a revoked token stops at once.
  - Disadvantages: one call to the provider for each request, and a client secret to store.
- **The SDK's `AuthSettings`**
  - Advantages: less code of our own.
  - Disadvantages: it covers `/mcp/` only, its metadata lands at a wrong path behind our mount, and
    its audience check does not fit Authentik.

### Where the permission comes from

- **A claim that the operator names** (chosen): scopes by default, or a claim such as `groups`.
- **Scopes only**: unsafe on a default Authentik, which puts every requested scope that it knows
  into the token.

The server does not act as an authorization server, register clients or accept opaque tokens.

## Decision

OIDC is off by default. `MCP_OIDC_ISSUER` turns it on, and then `MCP_OIDC_AUDIENCE` and
`MCP_PUBLIC_URL` are required. A half-finished configuration stops the start. Static tokens keep
working next to it and are checked first.

- **Accepted in** `Authorization: Bearer` only, on `/mcp/`, `/rpc` and `/ws`. Never in `?token=` or
  `x-mcp-token`.
- **Signature** by the provider's published keys, with RS, PS, ES or EdDSA algorithms only. `HS*`
  and `none` are refused.
- **Claims.** `exp`, `iss`, `aud` and `sub` are required. `iss` matches the setting exactly and
  `aud` holds one of the accepted values. 30 seconds of clock tolerance.
- **Access tokens only.** ID tokens and refresh tokens are refused (`typ`, `at_hash`, `c_hash`).
  An Authentik ID token carries none of these, so a token must also show that it is an access token:
  `scope`, `scp`, the claim `typ` `Bearer`, or the header `typ` `at+jwt`.
- **Permission.** `MCP_OIDC_CLAIM` (default `scope`) must hold one of `MCP_OIDC_READ_VALUES` or
  `MCP_OIDC_WRITE_VALUES`. A valid token with neither gets `403`, never read access by default.
  A string is split on spaces for `scope` and `scp` only. With one of those two, the server logs a
  warning at start.
- **Keys** come from discovery on first use, so a provider that is down does not stop the start.
  HTTPS only, except for localhost, which never goes through a proxy. Each request has one 5-second
  deadline and a 1 MB cap, and both use the system trust store. Keys are cached for
  5 minutes, with at most one forced refresh each 30 seconds. A provider that cannot be reached
  gives `503` (`403` on `/ws`), not `401`, so that clients keep their token.
- **Discovery for clients.** `401` and `403` answers name the metadata document
  (`/.well-known/oauth-protected-resource`) and the scopes. Its content comes from the settings,
  never from the `Host` header. Its `resource` is `MCP_PUBLIC_URL` without a final slash, because
  Claude Code refuses the slash when it connects to the address without it.
- **`/ws`** closes when the token of the connection expires.
- No user token is passed on to BunkerWeb.
- PyJWT parses the key set; the server fetches it with `httpx`. `PyJWKClient` bounds each read, not
  the whole answer, so a slow answer could stop all sign-in.

## Consequences

### Positive

- People sign in with their own account, and the log names them.
- Access ends by itself when the token expires.
- No new runtime package: `pyjwt` and `cryptography` were already in the lock, and `pyjwt` is now a
  direct dependency.

### Negative

- Removing a person's rights takes effect when the token expires. Use short access tokens.
- Who gets write access depends on the provider setup. A scope is something the client asks for:
  with the default values, a provider that grants any requested scope gives write access to anyone
  who can sign in. See [docs/security.md](../security.md#who-gets-write-access).
- The key address (`jwks_uri`) is read once. A provider that moves it needs a server restart.
- A provider whose access tokens carry none of the signs above is refused.

### Neutral

- Keycloak and Authentik setups are described in [docs/integrations.md](../integrations.md#sign-in-with-oidc).
  Sign-in was run against Keycloak 26.5.2 and Authentik 2026.11.1. Entra ID is untested.

## Notes

- Code: `oidc.py`, `Authenticator` in `auth.py`, the metadata route in `main.py`.
- Related: ADR 0009 (fail closed), ADR 0012 (callers).
