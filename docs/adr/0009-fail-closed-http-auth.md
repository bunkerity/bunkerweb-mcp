# 9. Fail-Closed HTTP Authentication

Date: 2026-11-27

## Status

Accepted. Extended by [ADR 0012](0012-callers-and-read-token.md) (callers and a read token) and
[ADR 0013](0013-oidc-resource-server.md) (OIDC sign-in). The start-up rule now accepts any one of
the full token, the read token or OIDC sign-in.

## Context

Before 0.8.0 the HTTP server started with write tools enabled and no client token. Anyone who could
reach the port could then delete services, stop instances, install plugins and mint BunkerWeb API
tokens with `create_api_token`. The shared secret `BUNKERWEB_WEBSOCKET_TOKEN` existed, but each
endpoint treated it differently:

- `/mcp/` checked it only when `BUNKERWEB_LOGS_PATH` was set.
- `/rpc` checked an `x-mcp-token` header when a token was set.
- `/ws` took the token in a `?token=` query parameter, which leaks into proxy and access logs.
- `/tools` checked nothing.
- Only `/mcp/` applied the Host and Origin checks.

The MCP 2026-07-28
[authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
specification and the
[security best practices](https://modelcontextprotocol.io/docs/tutorials/security/security_best_practices)
guide expect a `Bearer` credential, a `401` with a `WWW-Authenticate` challenge, and origin
validation on every HTTP transport. The server's other protections (`MCP_READ_ONLY`, redaction)
assume that only trusted clients reach the tools.

## Options Considered

- **Fail closed, `Authorization: Bearer`, deprecated aliases, one override flag**
  - Advantages: no silent exposure; matches the spec's credential shape; existing clients keep
    working through the aliases; the override keeps trusted-network setups possible.
  - Disadvantages: a breaking start-up change for deployments that never set a token.
- **Keep failing open and log a warning**
  - Advantages: no breaking change.
  - Disadvantages: a writable server stays open by default, and a warning in a log is easy to miss.
- **Make the server an OAuth 2.1 resource server now**
  - Advantages: standard, per-client scopes and expiry.
  - Disadvantages: needs an authorization server, token validation and audience binding. Most
    deployments here run one trusted client and one secret. The server has no per-client roles to
    attach scopes to.
- **Split read and write tokens**
  - Advantages: a leaked read token cannot change BunkerWeb.
  - Disadvantages: two secrets to rotate and route. `MCP_READ_ONLY` already gives a read-only
    deployment.
- **Rename the token to `MCP_AUTH_TOKEN`**
  - Advantages: the name no longer says "websocket".
  - Disadvantages: it breaks the name in Compose files, packages (`mcp.env`) and the Helm chart
    (`websocket-token`) for no security gain.

## Decision

Fail closed in 0.8.0, and authenticate with `Authorization: Bearer`.

- **Start-up.** `create_app` refuses to start the HTTP server when write tools are enabled and
  `BUNKERWEB_WEBSOCKET_TOKEN` is empty or unset. `MCP_READ_ONLY=true` or
  `MCP_ALLOW_UNAUTHENTICATED=true` (default `false`) lets it start with a logged warning.
- **A configured token is always enforced** on `/mcp/`, `/rpc` and `/ws`, whatever the two
  switches say. They only decide whether a missing token stops the start.
- **`BUNKERWEB_LOGS_PATH` always needs a token.** Neither switch lifts that: log lines are free
  text that can hold secrets.
- **Credentials.** `Authorization: Bearer <token>` everywhere. `x-mcp-token` on `/mcp/` and
  `/rpc`, and `?token=` on `/ws`, stay as deprecated aliases. `/ws` does not accept the header
  alias.
- **Refusals.** `401` with `WWW-Authenticate: Bearer realm="bunkerweb-mcp"`; `/ws` calls
  `ws.close(1008)` before it accepts the handshake, which Uvicorn answers with an HTTP `403`. Tokens are compared in constant time, and the token
  is read once at startup.
- **One Host and Origin policy** covers `/mcp/`, `/rpc`, `/ws` and `/tools` (`421`, `403`).
  `/rpc` also answers `415` unless `Content-Type` is `application/json`. `/tools`, `/health`,
  `/ready` and `/metrics` take no token.
- **Stdio is unaffected.** It has no HTTP listener and no client token.

## Consequences

### Positive

- A writable server is never open by accident. The default start-up error names the three ways out.
- The credential shape and the refusal match the MCP authorization specification, so standard
  clients can connect with a header.
- Browser and DNS-rebinding checks now cover `/rpc`, `/ws` and `/tools`, not only `/mcp/`.

### Negative

- Deployments that ran without a token stop at start-up (Compose stacks, CI jobs that start the
  image, Helm pods with no `websocket-token` key). Mitigation: the error message, the upgrade note
  in the README, and `MCP_ALLOW_UNAUTHENTICATED=true` for a deliberate open setup.
- Clients that reach `/rpc`, `/ws` or `/tools` through another hostname get `421` until it is in
  `MCP_ALLOWED_HOSTS`. Browser requests with an `Origin` header get `403` until it is in
  `MCP_ALLOWED_ORIGINS`.
- The deprecated aliases stay until a later release removes them; no date is set.
- One shared secret gives every client full access to the enabled tools. Rotating it means a
  restart.

### Neutral

- `MCP_READ_ONLY=true` with no token still starts and leaves `/mcp/` open, with a warning. Read
  tools stay reachable by anyone who can reach the port.
- The approval metadata `anthropic/requiresUserInteraction` is a client hint, not a control of this
  decision.

## Notes

- Code: `create_app`, `_token_authorized` and `guard_http` in `src/bunkerweb_mcp/main.py`;
  `Settings.allow_unauthenticated` in `src/bunkerweb_mcp/config.py`.
- Operator guide: [docs/security.md](../security.md#authentication).
- Related: [ADR 0006](0006-tool-effects-and-read-only-mode.md) (read-only mode).
