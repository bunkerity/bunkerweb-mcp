# 12. Callers and the read token

Date: 2026-12-23

## Status

Accepted

## Context

One shared token opened everything ([ADR 0009](0009-fail-closed-http-auth.md)). An operator could
not give a dashboard or a colleague read access, and nobody could tell afterwards who deleted a
service. The server has to answer two questions for each HTTP call: who is calling, and may they
write.

## Options Considered

### Where to check the right to write

- **In the wrapper that every tool call passes** (chosen)
  - Advantages: `/mcp/`, `/rpc` and `/ws` share one check. A tool added later is covered.
  - Disadvantages: the check runs late, after the endpoint has parsed the request.
- **In an SDK middleware**
  - Advantages: it can hide the write tools.
  - Disadvantages: it does not check every call, and it never sees `/rpc` or `/ws`.

### How to name the callers

- **A second static token that can only read** (chosen)
  - Advantages: one setting. A leaked read token cannot change BunkerWeb.
  - Disadvantages: all holders look the same in the log.
- **Several named static tokens**
  - Advantages: the log could tell clients apart.
  - Disadvantages: a token store to configure and rotate. OIDC gives a real identity
    ([ADR 0013](0013-oidc-resource-server.md)).
- **Permissions per tool**
  - Advantages: finer control.
  - Disadvantages: a policy that the operator has to maintain as tools change.

## Decision

- Each HTTP request gets a caller: a name for the log, a source (`token`, `oidc` or `anonymous`) and
  one right, to write or not. A caller reads, or reads and writes.
- `BUNKERWEB_WEBSOCKET_TOKEN` is the full token. `MCP_READ_TOKEN` can only read. The two must
  differ, or the server does not start. Every token is compared, in constant time. A request that
  carries both may write.
- The guard sits in the shared tool wrapper (`tools/registry.py`). A tool with no declared effect
  counts as a write. In the HTTP server, a call with no caller cannot write. `create_api_token` is a
  write.
- A reader does not see write tools in `tools/list` on `/mcp/`. A direct call is refused: a tool
  error on `/mcp/`, `403` on `/rpc`, the code `forbidden` on `/ws`.
- `MCP_READ_ONLY=true` wins over every caller.
- Start-up: ADR 0009 asked for the full token. Now any one of the full token, the read token or OIDC
  sign-in counts. `MCP_READ_ONLY` and `MCP_ALLOW_UNAUTHENTICATED` keep their meaning.
  `BUNKERWEB_LOGS_PATH` still needs a credential.
- Each finished tool call writes one `tool_call` log line with the caller, the tool, the outcome and
  the duration. It holds no argument and no token. The caller is never a metric label, because the
  number of callers has no limit.
- `/mcp/` gets a rate limit, `RATE_LIMIT_MCP`, when `RATE_LIMIT_ENABLED=true`. On `/mcp/` and
  `/rpc`, refused and accepted requests have separate counters with the same limit, so a stranger
  behind the same address cannot lock out a caller with a credential.
- Spaces and line ends around both static tokens are removed. An empty token counts as unset; one
  made only of white space stops the start, so that it never leaves a read-only server open.
- `read_log` always masks `Authorization`, `Proxy-Authorization`, `x-mcp-token`, bearer values and
  `token` in a query string, whatever `BUNKERWEB_REDACT_SECRETS` says. Otherwise a reader could
  take a writer's token from a BunkerWeb log.
- No caller check on stdio: it runs as the local user.

## Consequences

### Positive

- A dashboard or a colleague can get read access only.
- A log line says who called which tool, and what came of it.
- Refused writes are counted as `forbidden`, apart from failures.

### Negative

- The read token reads everything that the read tools return, secrets included, unless
  `BUNKERWEB_REDACT_SECRETS=true`. See
  [what a read token exposes](../security.md#what-a-read-token-exposes).
- The rate limit does not stop token guessing: a right token is accepted after the counter of
  refused requests is full. Tokens must be long and random.
- Static tokens name a role, not a person. Use OIDC for that.
- BunkerWeb still sees one account: the server's own.

### Neutral

- `GET /tools` stays public and lists every tool.

## Notes

- Code: `auth.py`, `guard_writes` in `tools/registry.py`, `record_tool_call` in `metrics.py`.
- Operator guide: [docs/security.md](../security.md#who-may-do-what).
- Related: [ADR 0006](0006-tool-effects-and-read-only-mode.md) (tool effects).
