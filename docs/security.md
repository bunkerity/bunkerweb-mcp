# Security Configuration Guide

This page covers client authentication, the Host and Origin checks, and secret redaction for the
HTTP transport. Stdio has no HTTP listener and no client token: it runs with your local process
permissions and the BunkerWeb API credentials. For the model behind these rules, read the MCP
[authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
specification and the
[security best practices](https://modelcontextprotocol.io/docs/tutorials/security/security_best_practices)
guide.

## Authentication

HTTP clients prove who they are in one of three ways. You can use them together:

| Way | Setting | What the holder may do |
| --- | --- | --- |
| Full token | `BUNKERWEB_WEBSOCKET_TOKEN` | Read and write |
| Read token | `MCP_READ_TOKEN` | Read only |
| OIDC sign-in | `MCP_OIDC_ISSUER` and [its settings](#oidc-sign-in) | Read, or read and write, as the access token says |

These are separate from `BUNKERWEB_API_TOKEN` and the Basic credentials, which authenticate the
server to BunkerWeb. BunkerWeb sees one account, whoever calls the MCP server, and no user token is
passed on to it. There are no permissions per tool.

Clients send `Authorization: Bearer <token>`. The server reads the two static tokens once at
startup, so restart it after you change one. The comparison is constant-time and never raises on
non-ASCII input. The tokens are `SecretStr`: logs mask them. Spaces and line ends around a token
are removed, so a token read from a file works. The two must differ, or the server refuses to
start. A request that presents both may write.

### Startup rules (fail closed)

An empty value counts as unset. A value made only of white space in `BUNKERWEB_WEBSOCKET_TOKEN`,
`MCP_READ_TOKEN` or `MCP_OIDC_ISSUER` stops the start, whatever the other settings are. A
**credential** below means one of these three. The server decides at startup, before it listens:

| Credential | `MCP_READ_ONLY` | `MCP_ALLOW_UNAUTHENTICATED` | `BUNKERWEB_LOGS_PATH` | Result | What is enforced |
| --- | --- | --- | --- | --- | --- |
| set | any | any | any | Starts | The credential on `/mcp/`, `/rpc` and `/ws` |
| unset | `false` | `false` | unset | **Refuses to start** (`Refusing to start the HTTP server: ...`) | None: it never listens |
| unset | `true` | any | unset | Starts, logs a warning | Nothing: `/mcp/`, `/rpc` and `/ws` are open, with read tools only |
| unset | `false` | `true` | unset | Starts, logs a warning | Nothing: they are open, with write tools |
| unset | any | any | set | **Refuses to start** (`BUNKERWEB_WEBSOCKET_TOKEN is required when BUNKERWEB_LOGS_PATH is configured (MCP_READ_TOKEN or MCP_OIDC_ISSUER also counts)`) | None |

Two rules follow from the table:

- A configured credential is always enforced. `MCP_READ_ONLY` and `MCP_ALLOW_UNAUTHENTICATED` only
  decide whether a missing one stops the server from starting.
- Log tools always need a credential. Log lines are free text that can hold secrets.

A read token alone is a valid setup: every caller then reads only.

`MCP_ALLOW_UNAUTHENTICATED=true` is an escape hatch for a trusted network boundary. With writes
on, anyone who can reach the port can delete services, install plugins, stop instances and mint
API tokens through `create_api_token`. Prefer a credential, or `MCP_READ_ONLY=true`.

### What each endpoint checks

| Endpoint | Credential accepted | Refusal |
| --- | --- | --- |
| `/mcp/` | `Authorization: Bearer <token>` (static or OIDC), or the deprecated `x-mcp-token: <token>` (static only) | `401` with body `{"detail":"Invalid MCP token"}` and header `WWW-Authenticate: Bearer realm="bunkerweb-mcp"`. In order: the token, then Host and Origin (`421`, `403`). With the [rate limit](#rate-limit) on, an exhausted counter answers `429` instead. |
| `/rpc` | `Authorization: Bearer <token>` (static or OIDC), or the deprecated `x-mcp-token: <token>` (static only) | In order: Host `421`, Origin `403`, token `401` with the same challenge (an exhausted [rate limit](#rate-limit) counter answers `429` instead of any of these), then `415` unless `Content-Type` is `application/json` (parameters such as `; charset=utf-8` are fine). The body is read only after all of these pass, so a refused call runs no tool. |
| `/ws` | `Authorization: Bearer <token>` (static or OIDC), or the deprecated `?token=<token>` query parameter (static only). `x-mcp-token` is **not** accepted. | The handshake is refused before it is accepted: the server calls `ws.close(1008)` before `accept`, and under Uvicorn a client sees an HTTP `403` handshake response, not a `1008` close frame. Host and Origin are checked first, then the token. |
| `/tools` | None. It returns tool descriptors only. | Host `421` and Origin `403` still apply. |
| `/health`, `/ready`, `/metrics` | None. No Host check, so probes and scrapers keep working. | None |
| `/.well-known/oauth-protected-resource` | None. It exists only with OIDC on. No Host check. | `404` for any other path below it. |

The `x-mcp-token` header and the `?token=` query parameter are deprecated aliases that remain for
clients written against 0.7.x and older. A token in a URL leaks into the logs of a proxy in front
(the server cuts the query string from its own logs and trace spans), so move `/ws` clients to the
`Authorization` header.
Never put an OIDC token in a URL: the server refuses it, but a proxy may already have written it to
its log.

A request with a missing or wrong token gets the same `401`. With OIDC on, the header also names the
metadata document and the scopes, and a refused access token adds `error="invalid_token"`:

| Answer | Meaning |
| --- | --- |
| `401` | No token, or a token that is not accepted. |
| `403` with `error="insufficient_scope"` | The access token is valid and holds none of the read or write values. |
| `503` with `Retry-After: 10` | The server cannot reach the identity provider, so it cannot judge the token. |

On `/ws` all three refuse the handshake with HTTP `403`, a provider that is down included.

A refused sign-in (`401` or `403`) writes no `tool_call` line and names nobody. It shows in the access
log only.

## Who may do what

| Caller | `/mcp/` | `/rpc` | `/ws` |
| --- | --- | --- | --- |
| Full token, or OIDC writer | All tools | All tools | All tools, except `search_bunkerweb_docs` |
| Read token, or OIDC reader: read tools | Yes | Yes | Yes, except `search_bunkerweb_docs` |
| Read token, or OIDC reader: write tools | Not in `tools/list`; a direct call returns a tool error that says the caller is read-only | `403` | Error code `forbidden` |
| No credential configured | As the [startup rules](#startup-rules-fail-closed) say | The same | The same |

- `create_api_token` is a write tool.
- `MCP_READ_ONLY=true` wins over every caller, OIDC writers included. The write tools then do not
  exist, so a call gets the answer for an unknown tool.
- A reader can read everything that the read tools and resources return. See
  [what a read token exposes](#what-a-read-token-exposes).
- `GET /tools` stays public and lists every tool that the server has. `/metrics`, `/health` and
  `/ready` stay public too. Restrict them at your proxy or firewall if that matters.
- Each tool call writes one log line with the caller. See
  [Tool call log](OBSERVABILITY.md#tool-call-log).

## What a read token exposes

A reader, with the read token or an OIDC read value, cannot write through this server:
`create_api_token` and every other write tool are refused. What it can read is another matter.
The HTTP server logs a warning at start when a reader can exist and masking is off.

**With masking off (`BUNKERWEB_REDACT_SECRETS=false`, the default), a read token can read passwords
and private keys, some of which can change BunkerWeb by another way.** It gets in clear everything
the server can read: all settings (DNS provider credentials, the Redis password, `DATABASE_URI`, an
`API_TOKEN` setting), every job cache file, private keys and the failover backup included, custom
configurations, plugin data and bans. A database URI or an API token lets its holder change
BunkerWeb without this server, if the database or the API is reachable. Treat such a read token as
an administrator secret.

**With masking on (`true`), the protection is by setting name and by cache file.** Still readable:
custom configuration text, operator runbooks, log lines, plugin data, client IP addresses, settings
whose name does not match the [pattern](#sensitive-pattern), a password inside a URL (also in the
cache of a downloaded list, which records its source URL), and cache files outside the
[denylist](#job-cache).

In both cases, when the log tools are on, `read_log` [masks](#credentials-in-log-lines) the
credentials that clients send to this server. It returns everything else that BunkerWeb logged.

## OIDC sign-in

The server is an OAuth resource server. The person signs in at your identity provider in their
browser, the MCP client gets an access token, and the server checks that token. The server registers
no client and issues no token. Step by step: [Sign in with OIDC](integrations.md#sign-in-with-oidc).

| Setting | Default | Meaning |
| --- | --- | --- |
| `MCP_OIDC_ISSUER` | unset | Issuer URL. Setting it turns OIDC on. |
| `MCP_OIDC_AUDIENCE` | unset | Required. Accepted `aud` values, comma-separated. |
| `MCP_PUBLIC_URL` | unset | Required. Public URL of the MCP endpoint, for example `https://mcp.example.com/mcp`. |
| `MCP_OIDC_CLAIM` | `scope` | Claim that carries the permission. |
| `MCP_OIDC_READ_VALUES` | `bunkerweb:read` | Values that allow reading, comma-separated. |
| `MCP_OIDC_WRITE_VALUES` | `bunkerweb:write` | Values that allow writing, and so reading, comma-separated. |
| `MCP_OIDC_SCOPES` | unset | Scopes that clients are told to request. Unset means the read and write values when the claim is `scope`. Required for any other claim. |

The server does not start when the settings are incomplete or unusable, and the message names the
setting. Examples: the issuer without the audience or the public URL; the audience or the public URL
without the issuer; an `http://` issuer or public URL on a host other than localhost; an issuer or
public URL with a user, password, query or fragment. A provider that is down does **not** stop the
start.

### Who gets write access

This is the main risk of OIDC, so read it before you turn it on.

A **scope** is something that the **client asks for**. Some providers put every requested scope that
they know into the token. Authentik does, and Keycloak does too unless the scope is tied to a role.
With the default settings (`MCP_OIDC_CLAIM=scope`), anyone who can sign in could then ask for
`bunkerweb:write` and get write access. The server logs a warning at start when `MCP_OIDC_CLAIM` is
`scope` or `scp` and writes are enabled.

This was seen live on Keycloak 26.5.2: with a `bunkerweb:write` client scope tied to no role, a
person with no role at all asked for it, got it, and could write. The
[Keycloak steps](integrations.md#keycloak) tie the scope to a role.

Do one of these:

- Use a claim that the person cannot choose, such as a groups or roles claim: set `MCP_OIDC_CLAIM`,
  `MCP_OIDC_READ_VALUES`, `MCP_OIDC_WRITE_VALUES` and `MCP_OIDC_SCOPES`.
- Or keep scopes, and configure the provider so that only the right people receive the write scope.

Then test with an account that should only read. It must not see the write tools.

A valid token that holds none of the values gets `403`. It never gets read access by default.

### What the server checks in a token

- The signature, with the provider's published keys. Only RS, PS, ES and EdDSA algorithms. `HS256`,
  `HS384`, `HS512` and `none` are refused. Authentik signs with `HS256` when the provider has no
  signing key, and the server then logs a warning that names it. It does not warn for a token whose
  `typ` is `Refresh` or `Offline`: Keycloak signs those with `HS512` by design.
- `iss` equals `MCP_OIDC_ISSUER` exactly, final slash included.
- `aud` holds one of the `MCP_OIDC_AUDIENCE` values.
- `exp`, `iss`, `aud` and `sub` are present, and the token names its key (`kid`).
- The token has not expired, with 30 seconds of clock tolerance.
- It is an access token, and it shows it: a `scope` or `scp` claim, the claim `typ` `Bearer`
  (Keycloak), or the header `typ` `at+jwt` or `application/at+jwt` (RFC 9068, any letter case).
  ID tokens and refresh tokens are refused: `typ` `ID`, `Refresh` or `Offline`, `at_hash` and
  `c_hash` are refused whatever else the token holds. An access token with none of the signs gets
  `401`.
- It is a signed JWT of 16 KiB at most. Encrypted tokens and opaque tokens are refused.

The claim may be a string or a list. A string is split on spaces only when `MCP_OIDC_CLAIM` is
`scope` or `scp`; for any other claim the whole string is one value. A dotted name such as
`realm_access.roles` reaches into nested objects; a claim whose own name holds a dot wins over that
path.

### Tokens stay valid until they expire

The server does not ask the provider about each request. When you remove a person, or their group or
role, a token that they already have **keeps working until it expires**, plus 30 seconds. The change
counts at the next token refresh. Set short access token lifetimes at the provider. A `/ws`
connection closes when its token expires.

Signing a user out at the provider does **not** end a Claude Code session that holds an offline token
(Claude Code asked Keycloak and Authentik for `offline_access`). Disabling the user does. Revoking the
user's consent for the client ends it with Keycloak but not with Authentik, where you delete the
refresh token instead. The access token in hand still works until it expires.

### When the provider is down

Static tokens keep working. The server keeps the provider's keys for 5 minutes, so signed-in callers
may keep working for that long. After that, and for unknown keys, OIDC callers get `503` and can
keep their token and retry. `/ws` answers `403` instead.

The server must reach the issuer URL itself. It gives each request 5 seconds and reads 1 MB at most,
and follows no redirect. A proxy from the environment is used for `https://` only.

The provider's certificate is checked against the system trust store, so a private certificate
authority installed there needs no setting. `SSL_CERT_FILE` (a PEM file) also works. That variable
also replaces the trusted authorities of the BunkerWeb API client, so the file must then hold every
authority that the server needs.

### Signing keys

The server keeps the provider's keys in memory for 5 minutes:

- A key that the provider stops publishing, because you removed it or it leaked, stays trusted for
  up to 5 minutes. Restart the server to drop it at once.
- A token signed with a new key can get `401` for up to 30 seconds, because the server fetches the
  keys for an unknown key once in 30 seconds at most.

### Behind a reverse proxy

- Forward `/.well-known/oauth-protected-resource` and the paths below it to the server. For
  `MCP_PUBLIC_URL=https://host/prefix/mcp`, clients fetch
  `https://host/.well-known/oauth-protected-resource/prefix/mcp`, outside the prefix.
- Add the public host name to `MCP_ALLOWED_HOSTS`. `MCP_PUBLIC_URL` does not add it.
- Tell Uvicorn which proxy to trust with `FORWARDED_ALLOW_IPS` (default `127.0.0.1,::1`). Without it,
  a redirect from `/mcp` to `/mcp/` can point to `http://`.

### Host and Origin

One policy covers `/mcp/`, `/rpc`, `/ws` and `/tools`. `MCP_ENABLE_DNS_REBINDING_PROTECTION=false`
turns both checks off on all four. The rest of this page explains them.

Browsers send an `Origin` header; command-line and desktop MCP clients do not. With the default
empty `MCP_ALLOWED_ORIGINS`, any request that carries an `Origin` header gets `403`.

### Approval hint

Eight write tools carry `_meta` `anthropic/requiresUserInteraction: true`:
`create_api_token`, `delete_configs`, `delete_instances`, `delete_service`, `install_plugins`,
`stop_instances`, `uninstall_plugin` and `update_global_config`. Hosts that honour the key, such as
Claude Code, ask a person before they run the tool. It is a **hint to the client, not a server
control**: a client that ignores it, and any direct `/rpc` or `/ws` caller, runs these tools with no
prompt. The server instructions tell the agent to confirm other destructive writes itself. The
controls that bind are the caller check (tokens or OIDC), `MCP_READ_ONLY` and your network.

### Kubernetes

Pass the token from an existing Kubernetes Secret, never in the values file. With the
`bunkerweb-helm` chart (`mcp.enabled: true`):

```yaml
mcp:
  secrets:
    existingSecret: mcp-creds # keys: websocket-token, plus api-token or admin-username and admin-password
```

```bash
kubectl create secret generic mcp-creds \
  --from-literal=api-token='<api-token>' \
  --from-literal=websocket-token="$(openssl rand -hex 32)"
```

The chart reads these keys through `secretKeyRef` and marks each one `optional: true`
(`charts/bunkerweb/templates/mcp-deployment.yaml`, the `BUNKERWEB_WEBSOCKET_TOKEN` entry reads key
`websocket-token`). A missing `websocket-token` key therefore starts the pod with no token, and the
0.8.0 server refuses to start with writes on, so the pod crashes. Create the key before you roll the
pod out.

The chart also has `mcp.secrets.websocketToken`
(`charts/bunkerweb/values.yaml`). It writes the value into a chart-made Secret that the pod loads
as environment variables only while `mcp.secrets.existingSecret` is empty. Prefer `existingSecret`.
To start read-only, set `MCP_READ_ONLY` through `mcp.extraEnvs` (`charts/bunkerweb/values.yaml`),
if your chart release has that value; the chart's changelog says which release added it.
`mcp.extraEnvs` also takes `MCP_READ_TOKEN` (use `valueFrom.secretKeyRef`) and the OIDC settings. The
comments on the chart's `mcp` ingress and route values still say the server has no built-in `/mcp`
authentication. That text predates the token check.

## Rate limit

With `RATE_LIMIT_ENABLED=true`, `/mcp/` is limited by `RATE_LIMIT_MCP` (default `120/minute`) and
`/rpc` by `RATE_LIMIT_RPC` (default `100/minute`), per client address. Refused and accepted requests
are counted apart, each up to the limit, so anonymous calls cannot lock out the holder of a
credential behind the same address. A request over its limit gets `429` with `Retry-After`. The
limit does not stop token guessing: once the refused counter is full, a wrong token gets `429` and a
right one still works, so use long random tokens. Behind a reverse proxy all clients share one
address, unless `FORWARDED_ALLOW_IPS` names the proxy. `/ws` handshakes have no rate limit.

## Confirmations

With `MCP_CONFIRM_DESTRUCTIVE=true` (default `false`), `delete_service`, `delete_instances`,
`delete_configs`, `uninstall_plugin`, `stop_instances` and `delete_cache_files` ask the person
first.

**This is not a security control.** It prevents mistakes. A client can say that it has no forms, and
`/rpc` and `/ws` never ask. To stop a caller from deleting, give it read access only, or set
`MCP_READ_ONLY=true`.

**Who is asked.** A client that speaks MCP 2026-07-28 or later and declares form support, over
`/mcp/` or stdio. Every other client runs the tool as it does with the setting off. A read-only
caller is refused before any question.

**The answer.** The tool runs only on an accepted form with the box ticked. Decline, cancel or an
unticked box changes nothing: the result is
`{"status": "declined", "message": "Nothing was changed."}`, not an error. An answer is bound to the
caller, the tool and its arguments, and can be given for 10 minutes. If the question's text changes
before the answer arrives, the person is asked again.

**Once per process.** A server process accepts one answer to a question, and refuses the next with
`Invalid or expired requestState`. This includes a client that retries after a lost response: call
the tool again. Each process keeps its own list, so with several workers or replicas the same answer
can still reach another process within the 10 minutes, and run the tool again there.

**What the question says.** It names the target and what goes with it: counts, host names, a
plugin's name and version, never a setting value or a configuration's content.

- Names are compared as the BunkerWeb API compares them. A stored name that the database (MariaDB
  and MySQL can ignore case, accents and trailing spaces) or an older BunkerWeb may also match is
  named. The comparison approximates the database's collation; it is not the collation itself.
- Hidden characters show as `�`. A single target is shown up to 255 characters. A list shows
  five names, cut to 60 characters, then counts the rest.
- If BunkerWeb cannot be read within 5 seconds, the question names the target only.
- Only what the text says is checked again. A target can change and give the same text, for
  example a configuration with other content and the same number of lines.

**Several workers or replicas.** Set the same `MCP_STATE_KEY` (at least 32 bytes) on all of them.
With confirmations on, `WORKERS` above 1 and no key, the server does not start. It cannot see how
many replicas you run. Without a key, an answer that reaches another process, or arrives after a
restart, is refused and nothing runs.

## Operator runbooks

`MCP_SKILLS_PATH` serves your own files to the AI as skills (see
[Your own runbooks](../README.md#your-own-runbooks)).

- Runbooks are sent to the AI as they are. `BUNKERWEB_REDACT_SECRETS` does not cover them, so they
  must not hold secrets.
- Anyone who can call `/mcp/` can read them, readers included. With no credential configured, that
  is anyone who can reach the port.
- Whoever can write to the folder can instruct the AI. Mount it read-only.

A link in the folder is followed only when it stays inside the folder. A link that leaves it stops
the start, so a runbook cannot expose another file that the server can read.

## DNS Rebinding Protection

The MCP server includes built-in protection against DNS rebinding attacks. This security feature validates incoming request headers to ensure they come from trusted sources.

### What is DNS Rebinding?

DNS rebinding is an attack where:
1. An attacker controls a malicious domain (e.g., `evil.com`)
2. The DNS is configured to first resolve to a public IP, then switch to your internal IP
3. A victim's browser visits the malicious domain
4. The attacker's JavaScript makes requests to your internal MCP server, bypassing Same-Origin Policy

### How Protection Works

The server validates the HTTP `Host` header against a whitelist of allowed hosts on `/mcp/`, `/rpc`, `/ws` and `/tools`. Requests from unauthorized hosts receive a `421 Misdirected Request` error with the message "Invalid Host header". A request with an `Origin` header that is not in `MCP_ALLOWED_ORIGINS` receives `403` with "Invalid Origin header"; on `/ws` the handshake is refused instead. `/health`, `/ready` and `/metrics` are not checked.

This protection does not replace authentication: see [Authentication](#authentication).

## Configuration

Configure DNS rebinding protection via environment variables in your `.env` file:

### Enable/Disable Protection

```bash
# Recommended: Keep enabled in production
MCP_ENABLE_DNS_REBINDING_PROTECTION=true

# Only disable for testing/debugging
# MCP_ENABLE_DNS_REBINDING_PROTECTION=false
```

### Allowed Hosts

**CRITICAL**: You must include **both** the hostname alone AND with the port number.

```bash
# Comma-separated list of allowed Host header values
MCP_ALLOWED_HOSTS=yourdomain.com,yourdomain.com:443,internal.local,internal.local:8080
```

**Why both variants?**
- Browsers and HTTP clients send different `Host` headers depending on the port
- Standard ports (80, 443): Usually sent without port → `Host: example.com`
- Non-standard ports: Sent with port → `Host: example.com:8085`

### Allowed Origins (CORS)

Only needed if browser-based clients will access the server. Browsers send an `Origin` header, and the default empty list refuses every request that carries one (`403`):

```bash
# For browser-based MCP clients
MCP_ALLOWED_ORIGINS=https://yourdomain.com,https://app.yourdomain.com
```

## Environment-Specific Examples

### Development (Local Machine)

```bash
MCP_ENABLE_DNS_REBINDING_PROTECTION=true
MCP_ALLOWED_HOSTS=localhost,localhost:8080,127.0.0.1,127.0.0.1:8080
MCP_ALLOWED_ORIGINS=
```

### Staging/Internal Network

```bash
MCP_ENABLE_DNS_REBINDING_PROTECTION=true
# Include internal hostname, internal IP, and any port variants
MCP_ALLOWED_HOSTS=staging.internal,staging.internal:8085,192.168.1.100,192.168.1.100:8085
MCP_ALLOWED_ORIGINS=
```

### Production (Docker/Kubernetes)

```bash
MCP_ENABLE_DNS_REBINDING_PROTECTION=true
# Public domain, internal service names, and localhost for health checks
MCP_ALLOWED_HOSTS=mcp.yourdomain.com,mcp.yourdomain.com:443,mcp-bunkerweb,mcp-bunkerweb:8080,localhost,127.0.0.1
MCP_ALLOWED_ORIGINS=https://yourdomain.com
```

### Production (Behind Reverse Proxy)

When behind nginx/Traefik/BunkerWeb:

```bash
MCP_ENABLE_DNS_REBINDING_PROTECTION=true
# Include the public domain AND any internal routing names
MCP_ALLOWED_HOSTS=mcp.example.com,mcp.example.com:443,mcp-service,mcp-service:8080
MCP_ALLOWED_ORIGINS=
```

**Important**: If your reverse proxy rewrites the `Host` header, configure it to preserve the original:
- Nginx: `proxy_set_header Host $host;`
- Traefik: Automatically preserves Host header
- BunkerWeb: Configure `REVERSE_PROXY_HOST` appropriately

## Testing Your Configuration

Use your deployment's HTTPS endpoint with a trusted certificate. To test MCP's Host validation
through a reverse proxy, the proxy must forward the supplied `Host` header to MCP.

### 1. Valid Request (Should Succeed)

```bash
curl -X POST https://yourdomain.com/mcp/ \
  -H "Authorization: Bearer <BUNKERWEB_WEBSOCKET_TOKEN>" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}'
```

Expected: `200 OK` with list of tools. Without the `Authorization` header the answer is `401`.

### 2. Invalid Host (Should Fail)

```bash
curl -X POST https://yourdomain.com/mcp/ \
  -H "Host: untrusted.com:8085" \
  -H "Authorization: Bearer <BUNKERWEB_WEBSOCKET_TOKEN>" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}'
```

Curl connects to `yourdomain.com` and verifies its certificate before sending the bearer token
over TLS. The forged `Host` header tests the server's allowlist. Expect `421 Misdirected Request`
with message "Invalid Host header". On `/mcp/` the token is checked before the Host, so send a
valid token to reach this answer.

### 3. Check Server Logs

The MCP server logs all security validations. Look for:

```json
{"level": "WARNING", "message": "Rejected request with invalid Host header: untrusted.com"}
```

## Troubleshooting

### Error: "Invalid Host header"

**Symptoms**: Client receives `421 Misdirected Request`

**Causes**:
1. Host not in `MCP_ALLOWED_HOSTS`
2. Forgot to include port number variant
3. Reverse proxy is rewriting `Host` header

**Solutions**:
1. Add the host to `MCP_ALLOWED_HOSTS`
2. Include both `hostname` and `hostname:port`
3. Configure reverse proxy to preserve `Host` header
4. Check actual `Host` header sent: `curl -v http://yourserver/mcp/`

### Error: 401 Unauthorized

**Symptoms**: Client receives `401` with `WWW-Authenticate: Bearer realm="bunkerweb-mcp"`

**Causes**:
1. The client sends no token, a wrong one, or a token where the endpoint does not read it (for
   example `x-mcp-token` on `/ws`, which only reads `Authorization: Bearer` and the deprecated `?token=`)
2. A reverse proxy strips the `Authorization` header
3. The token changed and the server was not restarted (it reads the token once at startup)
4. With OIDC: the token is expired, its issuer, audience or signature algorithm is not accepted,
   or it does not show that it is an access token ([what the server checks](#what-the-server-checks-in-a-token))

**Solutions**:
1. Send `Authorization: Bearer <BUNKERWEB_WEBSOCKET_TOKEN>`
2. Pass the `Authorization` header through the proxy
3. Restart the server after changing the token

### Server Refuses to Start

**Symptoms**: The process exits with `Refusing to start the HTTP server: write tools are enabled
and BUNKERWEB_WEBSOCKET_TOKEN is not set`

**Solutions**: See [Startup rules](#startup-rules-fail-closed). Set `BUNKERWEB_WEBSOCKET_TOKEN`,
`MCP_READ_TOKEN` or the [OIDC settings](#oidc-sign-in), or `MCP_READ_ONLY=true`, or accept the risk
with `MCP_ALLOW_UNAUTHENTICATED=true`.

### Error: 403 or 503 with OIDC

- `403` with `error="insufficient_scope"`: the token holds none of the read or write values. Check
  `MCP_OIDC_CLAIM`, the values, and what the provider puts in the access token.
- `503`: the server cannot reach the provider or does not accept its answer. Read the server log for
  the line `OIDC provider unavailable`.

### Claude Code Cannot Connect

**Symptoms**: Claude Code fails to connect to MCP server

**Solutions**:
1. Check `.mcp.json` URL matches an allowed host and carries the `Authorization: Bearer <token>`
   header
2. If using `http://192.168.1.100:8085/mcp`, add `192.168.1.100:8085` to allowed hosts
3. Try using hostname instead of IP: `http://apps:8085/mcp`
4. Verify server is accessible: `curl http://yourserver:8085/tools`

### Docker Networking Issues

**Symptoms**: Works with `localhost` but not with container name

**Solutions**:
1. Add Docker service name to `MCP_ALLOWED_HOSTS`: `mcp-bunkerweb,mcp-bunkerweb:8080`
2. Add Docker bridge network IPs if needed
3. Use Docker hostname resolver: `mcp-bunkerweb` instead of IP

## Security Best Practices

### Production Checklist

- ✅ Keep `MCP_ENABLE_DNS_REBINDING_PROTECTION=true`
- ✅ Only list hosts you control in `MCP_ALLOWED_HOSTS`
- ✅ Use HTTPS in production (configure reverse proxy)
- ✅ Set `BUNKERWEB_API_TOKEN` for API authentication
- ✅ Set a credential and send it as `Authorization: Bearer`; log tools require one
- ✅ Give read access (`MCP_READ_TOKEN` or an OIDC read value) to whoever does not need to write
- ✅ With OIDC, test that a read-only account cannot write, and use short access token lifetimes
- ✅ Leave `MCP_ALLOW_UNAUTHENTICATED` at `false`
- ✅ Move clients off the deprecated `x-mcp-token` header and `?token=` query parameter
- ✅ Mount BunkerWeb logs read-only and treat their contents as untrusted input
- ✅ Set `BUNKERWEB_REDACT_SECRETS=true` when an LLM client or MCP aggregator uses the server
- ✅ Use firewall rules to restrict access to MCP port
- ✅ Regularly audit `MCP_ALLOWED_HOSTS` list
- ✅ Monitor logs for rejected requests (potential attacks)

### When to Disable Protection

**NEVER disable in production** unless you have alternative protections (e.g., firewall rules, VPN-only access).

Only disable for:
- Local development testing
- Troubleshooting connectivity issues (temporarily)
- Internal networks with strict physical security

Even then, prefer adding hosts to the allowlist rather than disabling protection.

## Advanced Configuration

### Dynamic Host Lists

For complex deployments, generate `MCP_ALLOWED_HOSTS` dynamically:

```bash
# In Dockerfile or startup script
export MCP_ALLOWED_HOSTS="$(hostname),$(hostname):8080,localhost,127.0.0.1"
```

### Kubernetes Deployment

Deploy the server with the `bunkerweb-helm` chart (`mcp.enabled: true`); see
[Kubernetes in docs/integrations.md](integrations.md#kubernetes). Set `mcp.config.allowedHosts`
(the chart's value for `MCP_ALLOWED_HOSTS`) to the public host, the Service name and its
`<service>.<namespace>.svc.cluster.local` form, each with and without the port.

Keep these rules on a cluster:

- Keep `BUNKERWEB_API_TOKEN`, the Basic credentials, `BUNKERWEB_WEBSOCKET_TOKEN` and
  `MCP_READ_TOKEN` in a
  Kubernetes Secret, never in the values file or in git. See [Kubernetes](#kubernetes) above for
  the Secret keys.
- Add a NetworkPolicy that lets only the clients you trust reach the MCP port, and lets the pod
  reach the BunkerWeb API only (and your identity provider, with OIDC). There are no permissions per
  tool.

### Environment-Based Configuration

```bash
# .env.production
MCP_ALLOWED_HOSTS=prod.example.com,prod.example.com:443

# .env.staging
MCP_ALLOWED_HOSTS=staging.example.com,staging.example.com:8085,192.168.1.100,192.168.1.100:8085
```

## Secret Redaction

Tool results are returned as the BunkerWeb API serializes them. Reading a service or the
global configuration therefore exposes secrets in clear text (DNS provider credentials in
`LETS_ENCRYPT_DNS_CREDENTIAL_ITEM`, captcha secrets, Redis passwords, private keys...), and
they end up in the LLM context and in every MCP aggregator, proxy or log in between.
`SecretStr` only masks the server's own credentials, and only in logs.

Enable redaction when an LLM client or an aggregator sits in front of the server:

```bash
BUNKERWEB_REDACT_SECRETS=true
```

The option is off by default. When enabled, it applies to every tool call and resource read
that goes through the tool registry, whatever the transport (`/mcp`, `/rpc`, `/ws`, stdio).

The guarantee is narrow: values are masked **by setting name**, in tool results and
resources, and upstream error bodies are withheld. It is not a content scanner. Anything the
masking cannot recognise by name is returned as is; see [Known limitations](#known-limitations)
for the exceptions.

### Masked outputs

The value of every key matching the sensitive pattern is replaced by `***REDACTED***`.
Empty values are left untouched, so an agent can still tell whether a secret is configured.
With `methods=true`, only `value` and `default` are masked and the metadata stays visible:

```json
"LETS_ENCRYPT_DNS_CREDENTIAL_ITEM": {
  "value": "***REDACTED***", "global": false, "method": "ui", "default": "", "template": null
}
```

Keys suffixed for multiple settings (`AUTH_BASIC_PASSWORD_1`) and prefixed by a server name
in the multisite global view (`www.example.com_REDIS_PASSWORD`) are matched too. The Biscuit
token returned by the `create_api_token` tool is masked as well.

### Upstream errors

An error body returned by the BunkerWeb API can echo submitted or stored values, so with
redaction enabled a failed API call reaches the client with the HTTP status only:

```text
BunkerWeb API error (HTTP 422); details withheld because BUNKERWEB_REDACT_SECRETS is enabled
```

After a 502 with a partial result, `list_bans` still returns the status of each instance and the
bans of those that answered, without BunkerWeb's error text and with only the fields of a ban.

Any other unexpected failure is reported as `Unexpected tool execution error`. Errors the
server raises itself keep their message: a refused write, and a rejected path segment (see
[Path segments](#path-segments)).

### Path segments

Identifiers that the server places in a BunkerWeb API URL path are validated before the
request is sent: service, hostname, plugin id, job name, cache file name, and custom config
type and name. A value is rejected when it is empty, equals `.` or `..`, or contains `/`,
`\`, `%` or a control character:

```text
Invalid service: path separators, percent signs, control characters and '.'/'..' are not allowed
```

Accepted values are percent-encoded. The check runs whether or not redaction is enabled. It
stops a caller from steering a request to another API route, for example to a cache file that
the redaction policy refuses to return.

For the cache, the policy checks the file name BunkerWeb will actually look up. BunkerWeb
turns a `folder:` token into a path by dropping the prefix and replacing every `_` with `/`,
so `folder:a_b.key` is checked as `a/b.key`. Local log sources read by `list_logs` and
`read_log` are not API paths and are not affected.

### Credentials in log lines

`read_log` always masks these, with `BUNKERWEB_REDACT_SECRETS` on or off, so that reading a log
does not hand out the right to write:

- the values of `Authorization`, `Proxy-Authorization` and `x-mcp-token`, and a value of 8 characters
  or more after `Bearer`;
- `token` in a query string, percent-encoded forms included.

It knows the shapes of NGINX access and error lines and of the ModSecurity audit log (JSON and
native). The `query` filter sees the masked line. A line whose beginning lies outside the 1 MiB read
window is not returned at all. A credential under another name, in a cookie or in a request body is
not masked, and neither is a custom log format that writes a token without its name.

### Refused writes

The following calls fail with a validation error before anything is sent to the API:

- `create_service`, `update_service` or `update_global_config` setting a sensitive key;
- any tool call whose parameters contain `***REDACTED***`, including decoded
  `content_base64` uploads. The API would otherwise store the placeholder literally,
  overwriting the real secret.

Manage secrets through the BunkerWeb UI or API directly. Updates are merged by the API, so
leaving a sensitive key out of an `update_service` or `update_global_config` call keeps its
stored value.

### Job cache

`get_cache_file` is refused, and `list_cache_files` masks the `data` of matching entries, for:

- the `letsencrypt` and `acme` (certificate keys, ACME accounts, DNS credentials), `customcert`,
  `selfsigned`, `crowdsec` (bouncer API key) and `prometheus_exporter` (TLS key) plugins;
- the `jobs` plugin, whose failover backup archives the configuration and the whole job cache (its
  other files are refused with it);
- file names ending in `.key` or `key.pem`, BunkerNet's `instance.id`, `pair.pem`, and BunkerWeb's
  `secret` or `*.secret` names (with or without `.tgz`);
- a plugin or file name that is not plain ASCII or ends in white space, because a database collation
  may read it as one of the names above.

This covers the files BunkerWeb 1.6.20 keeps for administrators. The server calls the API as an
administrator, so BunkerWeb itself does not refuse them.

### Sensitive pattern

The built-in pattern is matched with `re.search` against setting names:

```text
PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|LICENSE_KEY|PRIVATE_KEY|_KEY_DATA|CREDENTIAL_ITEM|HEADER_VALUE|DATABASE_URI|WEBHOOK_URL
```

It covers every setting typed `password` in the BunkerWeb 1.6 core plugins, the private keys
(`CUSTOM_SSL_KEY_DATA`, `GRPC_SSL_KEY_DATA`, `REVERSE_PROXY_SSL_KEY_DATA`), webhook addresses
(`WEBHOOK_URL`, `DISCORD_WEBHOOK_URL`, `SLACK_WEBHOOK_URL`), `API_TOKEN` and `DATABASE_URI` (which
may embed a password). Look-alike flags such as
`LETS_ENCRYPT_DNS_CREDENTIAL_DECODE_BASE64` or `CORS_ALLOW_CREDENTIALS` are not matched and
remain writable.

`BUNKERWEB_REDACT_PATTERN` **replaces** the built-in pattern. To extend it, copy the pattern
above and append your own alternatives, for example `...|WEBHOOK_URL|MY_PLUGIN_SECRET`.
Matching is case-sensitive; prefix with `(?i)` to change that. An invalid expression makes
the server fail at startup.

### Known limitations

- Operator runbooks (`MCP_SKILLS_PATH`) are served as they are and are **not** redacted. See
  [Operator runbooks](#operator-runbooks).
- Custom configuration snippets (`get_config`, and `list_configs` with `with_data=true`) are
  free-form nginx or ModSecurity text and are **not** redacted. Do not store secrets in them.
- Log lines returned by `read_log` are free text. Apart from the
  [credentials for this server](#credentials-in-log-lines), they are **not** redacted: a line can
  contain a cookie, a password in a query string or any value a request carried. Leave
  `BUNKERWEB_LOGS_PATH` unset when clients must not see such content.
- Documentation search (`search_bunkerweb_docs`) is registered outside the tool registry and
  is outside the redaction boundary. It returns public documentation from a separate service,
  so no secret is expected in its results, and the placeholder check on tool parameters does
  not apply to it. If the service returns a malformed result, the
  resulting validation error is logged by the server without redaction.
- Cache files are protected by a [denylist](#job-cache) of plugins and file names.
  A plugin not on the list can store a secret under an ordinary file name, and that file is
  returned as is.
- Detection relies on setting names. A secret held by an external plugin setting that does
  not match the pattern, or embedded in a non-sensitive value (credentials inside a URL), is
  returned as is. Extend `BUNKERWEB_REDACT_PATTERN` for such plugins.
- `BUNKERWEB_REDACT_PATTERN` is compiled with Python's `re` and run with `re.search` against
  every key of every result. A pattern with nested quantifiers, such as `(a+)+$`, backtracks
  catastrophically on a crafted key and stalls the server. Keep custom patterns simple.
- The in-memory response cache keeps raw API responses; redaction applies on each read.

## References

- [OWASP: DNS Rebinding](https://owasp.org/www-community/attacks/DNS_Rebinding)
- [MCP authorization (2026-07-28)](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
- [MCP security best practices](https://modelcontextprotocol.io/docs/tutorials/security/security_best_practices)
- [MCP Protocol Security (2024-11-05)](https://spec.modelcontextprotocol.io/specification/2024-11-05/security/)
- [BunkerWeb Documentation](https://docs.bunkerweb.io)
