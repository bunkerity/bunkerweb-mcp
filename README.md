<p align="center">
  <a href="https://www.bunkerweb.io">
    <img alt="BunkerWeb logo" src="https://github.com/bunkerity/bunkerweb/raw/v1.6.17-rc1/misc/logo.png" width="350" />
  </a>
</p>

<h1 align="center">BunkerWeb MCP Server</h1>

<!-- mcp-name: io.github.bunkerity/bunkerweb-mcp -->

<p align="center">
  Expose the BunkerWeb API to MCP clients through tools, read-only resources, and tool guidance prompts.
</p>

<p align="center">
  <img alt="36 API tools, 13 Agent Skills, streamable HTTP and stdio transports." src="https://raw.githubusercontent.com/bunkerity/bunkerweb-mcp/main/docs/assets/stats.svg" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/bunkerity/bunkerweb-mcp/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/bunkerity/bunkerweb-mcp/actions/workflows/ci.yml/badge.svg" /></a>
  <a href="https://score.getplumber.io/github.com/bunkerity/bunkerweb-mcp"><img alt="Plumber CI/CD security score" src="https://score.getplumber.io/github.com/bunkerity/bunkerweb-mcp.svg" /></a>
  <a href="https://securityscorecards.dev/viewer/?uri=github.com/bunkerity/bunkerweb-mcp"><img alt="OpenSSF Scorecard" src="https://api.securityscorecards.dev/projects/github.com/bunkerity/bunkerweb-mcp/badge" /></a>
  <a href="https://glama.ai/mcp/servers/bunkerity/bunkerweb-mcp"><img alt="Glama MCP server score" src="https://glama.ai/mcp/servers/bunkerity/bunkerweb-mcp/badges/score.svg" /></a>
  <a href="https://hub.docker.com/r/bunkerity/bunkerweb-mcp"><img alt="Docker pulls" src="https://img.shields.io/docker/pulls/bunkerity/bunkerweb-mcp" /></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-blue.svg" /></a>
</p>

<p align="center">
  <a href="https://www.bunkerweb.io">Website</a> &#124;
  <a href="https://docs.bunkerweb.io">BunkerWeb documentation</a> &#124;
  <a href="#quick-start">Quick start</a> &#124;
  <a href="#connect-an-mcp-client">Client setup</a>
</p>

Manage services, instances, bans, configuration snippets, plugins, and scheduler jobs.
Connect through streamable HTTP or a local stdio subprocess. Legacy JSON-RPC HTTP
and WebSocket endpoints remain available for existing integrations.

> [!NOTE]
> You need a reachable BunkerWeb API and its credentials when authentication is enabled.
> See the [BunkerWeb documentation](https://docs.bunkerweb.io) for API setup.

## How it fits together

The server holds no BunkerWeb state. It turns each tool call into a request to the BunkerWeb API.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/bunkerity/bunkerweb-mcp/main/docs/assets/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/bunkerity/bunkerweb-mcp/main/docs/assets/architecture-light.svg">
    <img alt="Architecture: an MCP client talks to the BunkerWeb MCP server over streamable HTTP or stdio. The server calls the BunkerWeb API over REST. It also reads local logs and calls an optional search service." src="https://raw.githubusercontent.com/bunkerity/bunkerweb-mcp/main/docs/assets/architecture-light.svg" width="100%">
  </picture>
</p>

<table>
  <tr>
    <td width="33%" valign="top"><b><a href="#quick-start">Run it</a></b><br>Docker Compose against your own API, or the bundled demo stack.</td>
    <td width="33%" valign="top"><b><a href="#connect-an-mcp-client">Connect a client</a></b><br>Streamable HTTP at <code>/mcp/</code>, or stdio for Claude Code and Claude Desktop.</td>
    <td width="33%" valign="top"><b><a href="#tools-and-resources">36 API tools</a></b><br>Services, instances, bans, configuration snippets, plugins, and scheduler jobs.</td>
  </tr>
  <tr>
    <td valign="top"><b><a href="#agent-skills">13 Agent Skills</a></b><br>Served as <code>skill://bunkerweb/</code> resources.</td>
    <td valign="top"><b><a href="#security">Security</a></b><br>Tokens or OIDC sign-in, read-only access, secret redaction.</td>
    <td valign="top"><b><a href="#observability">Observability</a></b><br>Prometheus <code>/metrics</code>, <code>/health</code>, <code>/ready</code>, opt-in tracing.</td>
  </tr>
</table>

## Upgrading to 0.9.0

No setting, tool name or tool parameter is renamed or removed. New in this release:
[your own runbooks](#your-own-runbooks), a [read-only token and OIDC sign-in](#who-can-call-the-server),
and an optional [confirmation before destructive tools](#confirmations).
Check these changes before you upgrade.

**HTTP checks**

- Spaces and line ends around `BUNKERWEB_WEBSOCKET_TOKEN` are removed. A token made only of
  white space stops the start, whatever the other settings are; an empty value counts as unset.
- With `RATE_LIMIT_ENABLED=true`, `/mcp/` now has a limit: `RATE_LIMIT_MCP`, `120/minute` per
  client address by default. Raise it if your clients call more often. On `/mcp/` and `/rpc`,
  refused and accepted requests are counted apart.
- A repeated `Host` or `Origin` header, or a port that is not valid, is refused on every endpoint
  that checks these headers. Fix any proxy that adds a second header.
- The `Host` and `Origin` checks ignore letter case.
- `GET /mcp/` answers `405` instead of holding a stream open. `DELETE /mcp/` still answers `405`,
  with a shorter message. Both now send `Allow: POST`.

**Secrets and logs**

- `read_log` now masks the credentials that clients send to this server, with masking on or off,
  and `query` searches the masked lines. A line cut at its beginning is no longer returned.
  See [Credentials in log lines](docs/security.md#credentials-in-log-lines).
- `list_logs` and `read_log` now work when the server cannot list the `letsencrypt/` subfolder.
- With `BUNKERWEB_REDACT_SECRETS=true`, webhook addresses (`WEBHOOK_URL`) are now masked, and
  writes to them are refused. A custom `BUNKERWEB_REDACT_PATTERN` replaces the built-in one, so add
  `WEBHOOK_URL` to it yourself.
- With the same setting, more cache files are refused or masked: those of the `jobs`, `acme` and
  `prometheus_exporter` plugins, `pair.pem`, `secret` and `*.secret` files, and names that are not
  plain ASCII or end in white space. See [Job cache](docs/security.md#job-cache).
- At the default log level, the MCP SDK and `httpx` lines that held tool arguments or request URLs
  are gone, and a tool crash logs the exception types and code lines without the messages. Request
  lines of the web server no longer show a query string, at any level. Update log searches that
  relied on these. See [Log levels](docs/OBSERVABILITY.md#log-levels).

**Calls to BunkerWeb**

- A write is no longer sent again after a 5xx or a lost answer: read the state before a new try.
- A 5xx answer or an unreachable BunkerWeb now gives a readable error, which names the status
  when there is one.

**Monitoring**

- Each finished tool call writes one `tool_call` log line, on every endpoint and on stdio. `/rpc`
  had such a line with less detail. See [Tool call log](docs/OBSERVABILITY.md#tool-call-log).
- `mcp_tool_calls_total{status="validation_error"}` now also counts arguments that the MCP SDK
  refuses on `/mcp/` and stdio.
- `HighToolErrorRate` leaves out the new `forbidden` and `declined` outcomes. Copy the updated
  [alerts.yml](deploy/prometheus/alerts.yml).
- The tool, API, cache and search metrics now hold real data, so alerts that never fired can fire.
  The most likely are `LowCacheHitRate` (info), when reads are rarely repeated, and
  `HighToolErrorRate` (warning).
- `BunkerWebAPIUnreachable` has a new rule. Copy the updated
  [alerts.yml](deploy/prometheus/alerts.yml).
- `mcp_cache_size_bytes`, `mcp_resource_calls_total` and `mcp_resource_duration_seconds` are
  removed. They were always empty.

**Protocol**

- On protocol 2025-11-25 and older, `initialize` now advertises the
  [skills extension](#skills-extension).
- On 2026-07-28, errors from a request handler use HTTP `200` instead of `400`, with the same body.
- An unknown prompt returns `-32602` (it was `0` or `-32603`).
- On 2026-07-28, very deeply nested JSON returns `-32700`.
- On 2025-11-25, malformed JSON answers a plain `Parse error`, without the detail from the parser.
- `/rpc` answers `400` when `search_bunkerweb_docs` gets a missing or unknown argument.
- `skills/get` with a malformed address keeps its error code and has a different message.
- The cache hint of `skills/list` and `skills/get` is now `private`.

**Output**

- Tool results are compact JSON.
- Input schemas no longer carry generated titles for tools and their arguments. Nested object types
  keep their names.
- Argument errors no longer repeat the value you sent. On `/rpc` and `/ws` they now name the field
  and the reason.

## Upgrading to 0.8.0

> [!WARNING]
> **The HTTP server now fails closed.** It refuses to start when write tools are enabled and
> `BUNKERWEB_WEBSOCKET_TOKEN` is not set. Before 0.8.0 it started and left `/mcp/` open.

Pick one way out:

- **Set the token.** `export BUNKERWEB_WEBSOCKET_TOKEN=$(openssl rand -hex 32)`. Clients send
  `Authorization: Bearer <token>`. Recommended.
- **Serve read tools only.** `MCP_READ_ONLY=true` starts without a token, with a warning, and
  `/mcp/` stays open. A configured token is still enforced.
- **Accept the risk.** `MCP_ALLOW_UNAUTHENTICATED=true` starts with writes and no token. Anyone who
  can reach the port can then delete services, install plugins and mint API tokens. Use it only
  behind a trusted network boundary.

Also changed:

- The token is checked on `/mcp/` and `/rpc` whenever it is set, not only with `BUNKERWEB_LOGS_PATH`.
  `x-mcp-token` and `?token=` are **deprecated** aliases: `x-mcp-token` on `/mcp/` and `/rpc`,
  `?token=` on `/ws`. Move clients to `Authorization: Bearer`.
- `/rpc`, `/ws` and `/tools` now apply the Host check that `/mcp/` already had. Add every name a
  client uses to `MCP_ALLOWED_HOSTS`, with and without the port. A request that carries an `Origin`
  header gets `403` unless the origin is in `MCP_ALLOWED_ORIGINS`.
- `/rpc` answers `415` unless `Content-Type` is `application/json`.
- `list_services`, `list_bans`, `list_jobs` and `list_cache_files` return one page. Pass `limit` and
  `offset`; read `next_offset` until it is `null`. [n8n workflows](n8n-workflows/) that listed
  everything now page.
- Stdio is unaffected: it has no HTTP listener and no client token.

Details: [Security](#security), [docs/security.md](docs/security.md) and
[ADR 0009](docs/adr/0009-fail-closed-http-auth.md).

## Quick start

### Connect to an existing BunkerWeb API

1. Clone this repository and open its directory.
2. Copy [.env.example](.env.example) to `.env`. Set `BUNKERWEB_BASE_URL` to an API
   address reachable **from the container**, and supply its bearer token or Basic
   credentials. A container's `localhost` refers to itself. Set
   `BUNKERWEB_WEBSOCKET_TOKEN` to a random value (`openssl rand -hex 32`): the server
   refuses to start without a client credential.
3. Set `MCP_ALLOWED_HOSTS=localhost,localhost:8080,127.0.0.1,127.0.0.1:8080` for
   local HTTP clients. Keep `SEARCH_MODE=disabled` unless you have a search service.
4. Run `docker compose -f docker-compose-mcp-only.yml up --build -d`.
5. Check liveness with `curl http://127.0.0.1:8080/health`; expect `"status":"healthy"`.
6. Connect your client to `http://127.0.0.1:8080/mcp/` with the header
   `Authorization: Bearer <BUNKERWEB_WEBSOCKET_TOKEN>`.

The [MCP-only Compose file](docker-compose-mcp-only.yml) loads `.env`, builds the
server, and publishes port 8080. For the published image instead, run
`docker run --rm -p 127.0.0.1:8080:8080 --env-file .env bunkerity/bunkerweb-mcp:latest`.
Use a release tag for a fixed version; the [release workflow](.github/workflows/release.yml)
builds images for AMD64 and ARM64.

### Try the bundled demo stack

Run `docker compose up --build -d` from the repository directory. The default
[docker-compose.yml](docker-compose.yml) starts BunkerWeb 1.6.13, its scheduler and
API, MariaDB, Redis, and this server. It publishes BunkerWeb on ports 80/443 and
MCP on 8080. The included [.mcp.json](.mcp.json) points Claude Code at this server and sends
`Authorization: Bearer ${BUNKERWEB_WEBSOCKET_TOKEN}`: export `BUNKERWEB_WEBSOCKET_TOKEN` with the
same value before starting Claude Code, or the server answers `401`.

> [!WARNING]
> The demo publishes MCP on `127.0.0.1:8080` and requires `BUNKERWEB_WEBSOCKET_TOKEN`
> (export it or put it in `.env`); clients send it as `Authorization: Bearer <token>`.
>
> This file sets the API URL and demo credentials in its service definitions;
> editing `.env` does not replace those values. It also disables search. Use it on a
> trusted development machine; review credentials, port exposure, and host validation
> before exposing it to a network.

## Install

Pick the way BunkerWeb runs on your side. [docs/integrations.md](docs/integrations.md) has the
steps for each.

| Platform | How | Details |
| --- | --- | --- |
| Any, stdio client | `uvx bunkerweb-mcp` from PyPI | [Stdio quick start](docs/integrations.md#stdio-quick-start) |
| Linux (Debian, Ubuntu, RHEL, Fedora) | deb or rpm from the GitHub Release, run as a systemd service | [Linux (deb and rpm)](docs/integrations.md#linux-deb-and-rpm) |
| Docker | `bunkerity/bunkerweb-mcp` image in your Compose file | [Docker](docs/integrations.md#docker) |
| Docker autoconf | The same service, without labels | [Docker autoconf](docs/integrations.md#docker-autoconf) |
| Kubernetes | `bunkerweb-helm` chart with `mcp.enabled: true` | [Kubernetes](docs/integrations.md#kubernetes) |
| MCP client setup | Claude Code, Claude Desktop, Cursor, VS Code | [Connect a client](docs/integrations.md#connect-a-client) |

## Connect an MCP client

### Streamable HTTP

Use `/mcp/`, including the trailing slash. The repository's Claude Code config uses:

```json
{
  "mcpServers": {
    "bunkerweb": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp/",
      "headers": { "Authorization": "Bearer <BUNKERWEB_WEBSOCKET_TOKEN>" }
    }
  }
}
```

For a remote server, change the URL to your HTTPS endpoint. Keep the real token out of version
control. A server started with `MCP_READ_ONLY=true` or `MCP_ALLOW_UNAUTHENTICATED=true` and no token
needs no header. Read the authentication rules in [Security](#security) before exposing HTTP.

For read-only access, give the client `MCP_READ_TOKEN` instead. To sign people in with your identity
provider, see [Who can call the server](#who-can-call-the-server).

### Stdio: Claude Code or Claude Desktop

From the repository directory, install with Python 3.11 or newer using the
hash-pinned build and runtime dependencies:

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes --no-deps -r requirements-build.txt -r requirements.txt
.venv/bin/pip install --no-deps --no-build-isolation .
```

This creates `.venv/bin/bunkerweb-mcp` in your checkout. Use its absolute path in
the client JSON below, replacing `/absolute/path/to` with your repository directory.
It runs a stdio subprocess without an HTTP listener.

For Claude Code, replace the HTTP entry in `.mcp.json` with this configuration.
For Claude Desktop, put it in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "bunkerweb": {
      "command": "/absolute/path/to/.venv/bin/bunkerweb-mcp",
      "env": {
        "BUNKERWEB_BASE_URL": "http://api.example.com:8888",
        "BUNKERWEB_API_TOKEN": "<api-token>",
        "SEARCH_MODE": "disabled"
      }
    }
  }
}
```

Replace the executable path and API address with your own. Keep real credentials
out of version control. Stdio uses your local process permissions and API credentials.

## Tools and resources

Read `GET /tools` for the running server's tool names, descriptions, and input
schemas. The [registry](src/bunkerweb_mcp/tools/registry.py) defines 36 API tools, all named `verb_noun` ([ADR 0007](docs/adr/0007-verb-noun-tool-names.md)):

| Group | Tools |
| --- | --- |
| Authentication and probes | `create_api_token`, `ping_api`, `diagnose_bunkerweb` |
| Instances | `list_instances`, `get_instance`, `create_instance`, `update_instance`, `delete_instances`, `ping_instances`, `stop_instances`, `reload_instances` |
| Bans | `list_bans`, `ban_ips`, `unban_ips` |
| Services | `list_services`, `get_service`, `create_service`, `update_service`, `delete_service` |
| Global configuration | `get_global_config`, `update_global_config` |
| Custom configuration | `list_configs`, `get_config`, `create_config`, `create_configs_from_files`, `update_config`, `update_config_from_file`, `delete_configs` |
| Plugins | `list_plugins`, `install_plugins`, `uninstall_plugin` |
| Job cache files | `list_cache_files`, `get_cache_file`, `delete_cache_files` |
| Scheduler jobs | `list_jobs`, `run_jobs` |

Optional tools:

- `list_logs`, `read_log`: register when `BUNKERWEB_LOGS_PATH` points to a runtime
  log directory. Mount it read-only; HTTP mode also requires the shared secret.
  Reads scan up to 1 MiB and return at most 500 lines or 64 KiB of content, with
  cursors for older history. Compressed `.gz` rotations are excluded. Treat log
  content as untrusted data. `read_log` always masks `Authorization`, `x-mcp-token` and query
  `token` values.
- `search_bunkerweb_docs`: registers in remote search mode.

### Tool behavior

Use `diagnose_bunkerweb` to check the connected API's host, reachability, authentication, version,
`MULTISITE`, and instance counts. Pass `service` to inspect its existence, draft state,
and setting-owner counts. An unknown version appears as
`unknown (strictest rules applied)`.

`update_service` validates, writes, then reads back:

- It checks setting names and ownership before sending changes. It refuses
  the request if validation reads fail or `MULTISITE` is not `yes`. It skips invalid or
  externally owned keys and unsupported renames; if nothing remains, it sends no write.
- After an accepted write, it reads the service back without the result cache. The result
  adds `summary` as its first field and a `receipt` with `db` (`verified`, `partial`, or
  `unverified`), plus `issues` and `hints` when needed. These report names and reasons,
  without setting values.
- A complete match reads `DB VERIFIED (2/2 MATCH). LIVE UNVERIFIED.`
  A failed read-back reads `WRITE ACCEPTED. DB UNVERIFIED. LIVE UNVERIFIED.`
  Only a read-back that confirms a draft adds `DRAFT: NOT PUBLISHED.`
  A failed read-back omits the draft marker.
- The summary always ends `LIVE UNVERIFIED.` BunkerWeb 1.6 offers no live-state signal;
  the receipt does not prove that instances use the saved configuration.

`stop_instances` and `reload_instances` need exactly one of `hostname` or `all=true`; any other
combination fails validation and sends nothing to BunkerWeb. `delete_instances`,
`delete_configs` and `delete_cache_files` take a list and always call the bulk endpoint.
`update_service` with `is_draft` toggles a service between draft and online.

`list_services`, `list_bans`, `list_jobs` and `list_cache_files` return one page of items.
They take `limit` (1 to 1000; default 100, 20 for `list_jobs`, 10 for `list_cache_files` with
`with_data`) and `offset`, and add `total`, `returned` and `next_offset` (`null` on the last
page) to the result. The `logs://jobs` and `bans://active` resources stay complete.

Tool metadata identifies reads and destructive writes. Eight write tools also carry the hint
`anthropic/requiresUserInteraction` so hosts that honour it ask a person first; it is a client
hint, not a server control (see [docs/security.md](docs/security.md#approval-hint)). `MCP_READ_ONLY=true` removes
write tools and their prompts on every transport, including `create_api_token`, which
returns a credential. See [ADR 0006](docs/adr/0006-tool-effects-and-read-only-mode.md)
for the version rules and enforcement boundary.

### Resources

The [MCP adapter](src/bunkerweb_mcp/mcp_adapter.py) also exposes read-only resources:

| URI | Contents |
| --- | --- |
| `config://global` | Global configuration; an empty upstream result includes guidance to use `get_service` with `full=true`. |
| `logs://jobs` | Scheduler jobs and execution history, separate from runtime log files. |
| `bans://active` | Active IP bans. |
| `instances://status` | Registered instances and their status. |
| `skill://bunkerweb/<skill>/<path>` | Bundled Agent Skills and reference files as text; see [Agent Skills](#agent-skills). |
| `skill://<skill>/<path>` | Your own runbooks, when `MCP_SKILLS_PATH` is set; see [Your own runbooks](#your-own-runbooks). |

The first four resources return JSON. Skill resources register when `MCP_ENABLE_SKILLS=true`.

### Prompts

Tool guidance comes from the bundled [prompt catalog](src/bunkerweb_mcp/data/tool_prompts.json).
The server exposes matching MCP prompts when catalog text exists. Override the
catalog with `BUNKERWEB_PROMPT_CATALOG`.

Examples and legacy workflow integrations live in [n8n-workflows](n8n-workflows/).

## Agent Skills

The server bundles 13 BunkerWeb Agent Skills (59 files), available through MCP
`resources/list` and `resources/read`. Start with `skill://bunkerweb/bunkerweb/SKILL.md`;
the server's initialization instructions point there too. This entrypoint links
to the other 12 skills on GitHub and to its bundled `references/` files.

Read bundled files at `skill://bunkerweb/<skill>/<path>`, for example
`skill://bunkerweb/bunkerweb/references/docker.md`. Files are served verbatim,
with `text/markdown` for `.md` files. Set `MCP_ENABLE_SKILLS=false` to omit skill
resources and the skills sentences from the server instructions.

### Your own runbooks

The server can serve your own runbooks to the AI next to the bundled skills. Make one folder with
one sub-folder per runbook, and put a `SKILL.md` in each:

```text
/srv/bunkerweb-mcp/skills/
└── acme-unban/
    └── SKILL.md      ->  skill://acme-unban/SKILL.md
```

`SKILL.md` starts with its name and a description. The name must be the folder name: lowercase
letters, digits and hyphens, 64 characters at most. The description has 1,024 characters at most.

```markdown
---
name: acme-unban
description: Use when an Acme client says they are banned. Checks and lifts the ban.
---

1. Ask for the client IP.
2. Check `list_bans` before you unban it.
```

Set `MCP_SKILLS_PATH=/srv/bunkerweb-mcp/skills` and restart the server. This works over HTTP and
stdio. [Docker, Kubernetes and Linux package steps](docs/integrations.md#your-own-runbooks) are in
the integrations guide.

- The folder is read once, at startup. Restart the server after you change a runbook.
- Names that start with a dot are ignored, and so are plain files next to the runbook folders.
- A runbook cannot use the name of a bundled skill.
- A broken folder stops the start, and the message names the problem. See
  [ADR 0011](docs/adr/0011-operator-runbooks-as-skills.md) for every case.
- Runbooks are sent to the AI as they are. Keep secrets out of them and read
  [the security notes](docs/security.md#operator-runbooks).
- `MCP_ENABLE_SKILLS=false` turns runbooks off too.

### Skills extension

The server also advertises the MCP skills extension, `io.modelcontextprotocol/skills` (SEP-2640),
with two methods: `skills/list` returns each skill's `uri`, `frontmatter` and files (`uri`,
`digest`, `size`), and `skills/get` returns one entry by its `SKILL.md` URI. Digests and sizes are
those of the bytes `resources/read` returns. It serves the same files as the `skill://` resources,
your runbooks included, and shares the `MCP_ENABLE_SKILLS` switch. On `/mcp/` it needs the same `Authorization: Bearer`
header as every other call.

The two methods are tested with the SDK client and raw HTTP. In a run with Claude Code 2.1.357, the
bundled skills and an operator's runbook could be read as MCP resources, but its `/skills` list did
not show them: ask Claude to read the skill from this server. The extension is advertised on every
protocol version, 2025-11-25 and older included. See
[ADR 0010](docs/adr/0010-skills-extension-before-the-sdk-release.md).

Skills come from [bunkerity/bunkerweb-skills](https://github.com/bunkerity/bunkerweb-skills), pinned by [SKILLS_REF](SKILLS_REF).
Refresh with [scripts/sync_skills.py](scripts/sync_skills.py) `--ref <sha>`; CI runs the script with `--check` to detect drift.

## Configuration

[config.py](src/bunkerweb_mcp/config.py) reads environment variables and `.env`.
Defaults below come from that settings model; Compose service values and container
environment variables can override them. `unset` denotes an absent value or an empty string.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `BUNKERWEB_BASE_URL` | `http://localhost:8888` | Base URL for the BunkerWeb control-plane API. |
| `BUNKERWEB_API_TOKEN` | `unset` | Static API token used for Authorization bearer header (masked in logs). |
| `BUNKERWEB_BASIC_USERNAME` | `unset` | Username for HTTP Basic authentication. |
| `BUNKERWEB_BASIC_PASSWORD` | `unset` | Password for HTTP Basic authentication (masked in logs). |
| `BUNKERWEB_REQUEST_TIMEOUT_SECONDS` | `30.0` | HTTP request timeout in seconds. |
| `BUNKERWEB_MAX_RETRIES` | `3` | Attempts per request on transient errors, the first included. A write is sent again only if it never reached BunkerWeb. |
| `BUNKERWEB_RETRY_BACKOFF_INITIAL` | `0.5` | Initial backoff delay in seconds. |
| `BUNKERWEB_RETRY_BACKOFF_MAX` | `5.0` | Maximum backoff delay in seconds. |
| `BUNKERWEB_WEBSOCKET_TOKEN` | `unset` | Full token (read and write) for `/mcp/`, `/rpc` and `/ws`, sent as `Authorization: Bearer <token>`. With writes enabled, the HTTP server refuses to start without this token, `MCP_READ_TOKEN` or `MCP_OIDC_ISSUER`, unless `MCP_READ_ONLY` or `MCP_ALLOW_UNAUTHENTICATED` is true. `BUNKERWEB_LOGS_PATH` always needs one of the three. See Security. |
| `MCP_READ_TOKEN` | `unset` | Second token that can only read. Must differ from `BUNKERWEB_WEBSOCKET_TOKEN`. |
| `MCP_OIDC_ISSUER` | `unset` | Issuer URL of your identity provider. Setting it turns OIDC sign-in on. HTTPS, except for localhost. |
| `MCP_OIDC_AUDIENCE` | `unset` | Accepted `aud` values of an access token, comma-separated. Required with OIDC. |
| `MCP_PUBLIC_URL` | `unset` | Public URL of the MCP endpoint, for example `https://mcp.example.com/mcp`. Required with OIDC. |
| `MCP_OIDC_CLAIM` | `scope` | Claim of the access token that carries the permission. A dotted path such as `realm_access.roles` works. |
| `MCP_OIDC_READ_VALUES` | `bunkerweb:read` | Claim values that allow reading, comma-separated. |
| `MCP_OIDC_WRITE_VALUES` | `bunkerweb:write` | Claim values that allow writing, and so reading, comma-separated. |
| `MCP_OIDC_SCOPES` | `unset` | Scopes that clients are told to request. Unset means the read and write values when the claim is `scope`. Required for any other claim. |
| `MCP_ALLOW_UNAUTHENTICATED` | `false` | Start the HTTP server with writes enabled and no token. Anyone who can reach the port can then change BunkerWeb. A configured credential is still enforced. |
| `MCP_CONFIRM_DESTRUCTIVE` | `false` | Ask the person before six destructive tools. See [Confirmations](#confirmations). |
| `MCP_STATE_KEY` | `unset` | Key that protects pending confirmations, at least 32 bytes. Required for confirmations with `WORKERS` above 1; also set it for several replicas. Unset means a random key at start-up. |
| `BUNKERWEB_LOG_LEVEL` | `INFO` | Application log level. |
| `BUNKERWEB_LOGS_PATH` | `unset` | Runtime log directory; unset disables log tools. Mount read-only. |
| `BUNKERWEB_PROMPT_CATALOG` | `unset` | Custom tool-prompt JSON path; unset uses the bundled catalog. |
| `BUNKERWEB_REDACT_SECRETS` | `false` | Mask the values of settings whose names match a sensitive pattern in tool and resource outputs, withhold upstream error details and refuse writes to sensitive settings. See Security. |
| `BUNKERWEB_REDACT_PATTERN` | `unset` | Regular expression that replaces the built-in sensitive setting name pattern; unset keeps the built-in one. Avoid nested quantifiers such as `(a+)+$`. |
| `SEARCH_MODE` | `remote` | `remote` enables documentation search; `disabled` omits the tool. Compose and `.env.example` use `disabled`. |
| `SEARCH_API_URL` | `http://localhost:8000` | URL of the remote search service API. |
| `SEARCH_TIMEOUT` | `10.0` | Search API request timeout in seconds. |
| `MCP_ENABLE_DNS_REBINDING_PROTECTION` | `true` | Enable DNS rebinding protection for MCP endpoints (recommended for production). |
| `MCP_ALLOWED_HOSTS` | `localhost,127.0.0.1` | Comma-separated MCP Host allowlist. Include the port variants clients send. |
| `MCP_ALLOWED_ORIGINS` | `unset` | Comma-separated MCP Origin allowlist for browser clients. |
| `MCP_ENABLE_SKILLS` | `true` | Serve bundled Agent Skills as `skill://bunkerweb/` resources and through the skills extension. Set `false` to omit both, and your runbooks. |
| `MCP_SKILLS_PATH` | `unset` | Folder of your own runbooks, one sub-folder per skill with a `SKILL.md`. Served unredacted as `skill://<name>/`. Read once at startup. See [Your own runbooks](#your-own-runbooks). |
| `MCP_READ_ONLY` | `false` | Register only read-only tools; write tools are not available on any transport. |
| `RATE_LIMIT_ENABLED` | `false` | Enable rate limiting on endpoints. |
| `RATE_LIMIT_TOOLS` | `30/minute` | Requests to `/tools` per client IP, when rate limiting is enabled. |
| `RATE_LIMIT_RPC` | `100/minute` | Requests to `/rpc` per client IP, when rate limiting is enabled. |
| `RATE_LIMIT_WS` | `500/minute` | Messages per WebSocket connection, when rate limiting is enabled. |
| `RATE_LIMIT_MCP` | `120/minute` | Requests to `/mcp/` per client IP, when rate limiting is enabled. Refused and accepted requests are counted apart, also on `/rpc`. |
| `CACHE_ENABLED` | `true` | Cache selected read operations in process memory. |

`WORKERS` is a Docker entrypoint setting, default `1`, rather than a Pydantic
setting. Caches and rate-limit state live in each worker process.

### Documentation search

Search needs a separate service: set `SEARCH_MODE=remote` and `SEARCH_API_URL`
to its URL. This repository does not bundle that service. Without it, disable search;
otherwise the server registers `search_bunkerweb_docs` and readiness checks the service.

## Who can call the server

Each HTTP caller may only read, or read and write. There are three ways to identify a caller, and
you can use them together:

| Caller | Setting | May write |
| --- | --- | --- |
| Full token | `BUNKERWEB_WEBSOCKET_TOKEN` | Yes |
| Read token | `MCP_READ_TOKEN` | No |
| A person signed in with OIDC | `MCP_OIDC_ISSUER` and its settings | Only with a write value in the token |

`MCP_READ_ONLY=true` removes all write tools, for every caller. Stdio has no caller check.

**Read token.** Set `MCP_READ_TOKEN` to a second random value (`openssl rand -hex 32`). Its holder
does not see the write tools and cannot run them. It can read everything that the read tools return,
secrets included, unless `BUNKERWEB_REDACT_SECRETS=true`. With masking off, that means passwords and
private keys, some of which can change BunkerWeb by another way. Read
[what a read token exposes](docs/security.md#what-a-read-token-exposes).

**OIDC sign-in.** The person signs in at your identity provider in their browser. The server checks
the access token. Set at least:

```bash
MCP_OIDC_ISSUER=https://id.example.com/realms/main
MCP_OIDC_AUDIENCE=bunkerweb-mcp
MCP_PUBLIC_URL=https://mcp.example.com/mcp
```

> [!WARNING]
> With the default `scope` claim, the client chooses which scopes it asks for. Make sure your
> provider gives `bunkerweb:write` only to the right people, or use a groups or roles claim. Read
> [who gets write access](docs/security.md#who-gets-write-access) before you turn OIDC on.

Set up steps for Keycloak and Authentik, and the Claude Code commands, are in
[Sign in with OIDC](docs/integrations.md#sign-in-with-oidc). Authentik and Entra ID are untested.

### Confirmations

Set `MCP_CONFIRM_DESTRUCTIVE=true` and the server asks the person before `delete_service`,
`delete_instances`, `delete_configs`, `uninstall_plugin`, `stop_instances` and
`delete_cache_files`. The question names the target and what goes with it.

- Asked: clients on MCP 2026-07-28 or later that declare form support, over `/mcp/` or stdio.
- Not asked: every other client, `/rpc` and `/ws`. The tool runs as it does with the setting off.
- Decline, cancel or an unticked box changes nothing. The result is
  `{"status": "declined", "message": "Nothing was changed."}`.
- An accepted answer works once in each server process. With several workers or replicas, the same
  answer can still reach another process within 10 minutes.

It prevents mistakes and is **not** a security control. Details:
[docs/security.md](docs/security.md#confirmations).

## Security

> [!WARNING]
> Tools can change configuration, stop instances, delete services, and install plugins.
> Grant access only to clients you trust with the configured BunkerWeb API credentials.
> Set `MCP_READ_ONLY=true` to serve only read tools on every transport. Permissions are read, or
> read and write; there are no permissions per tool.

When a token or OIDC is configured, the HTTP application enforces it on `/mcp/`, `/rpc` and
`/ws`. It never relaxes a configured credential, whatever `MCP_READ_ONLY` or
`MCP_ALLOW_UNAUTHENTICATED` say.

| Endpoint | Credential accepted | Host and Origin check | Refusal |
| --- | --- | --- | --- |
| `/mcp/` | `Authorization: Bearer <token>`; `x-mcp-token` is deprecated | Yes | `401` with `WWW-Authenticate: Bearer realm="bunkerweb-mcp"`; with OIDC also `403` and `503`; `421` or `403` for Host and Origin |
| `/rpc` | `Authorization: Bearer <token>`; `x-mcp-token` is deprecated | Yes | `421`, `403`, `401` with the same challenge, with OIDC also `503`, `415` unless `Content-Type: application/json`; `403` for a write by a reader |
| `/ws` | `Authorization: Bearer <token>`; `?token=` is deprecated | Yes | Handshake refused: `ws.close(1008)` before `accept`; under Uvicorn clients see an HTTP `403` handshake response, not a `1008` close frame |
| `/tools` | None (tool descriptors only) | Yes | `421` or `403` |
| `/health`, `/ready`, `/metrics` | None | No | None |

The deprecated `x-mcp-token` header and `?token=` parameter take the static tokens only, never an
OIDC token. With OIDC on, `/.well-known/oauth-protected-resource` is public too.

HTTP startup fails when `BUNKERWEB_LOGS_PATH` is set without a token or OIDC, and when writes are
enabled without either unless `MCP_READ_ONLY=true` or `MCP_ALLOW_UNAUTHENTICATED=true`. See
[Upgrading to 0.8.0](#upgrading-to-080). `BUNKERWEB_API_TOKEN` and Basic credentials
authenticate the server to BunkerWeb; they do not authenticate MCP clients. The API client
prefers a bearer token over Basic auth. Stdio has no HTTP listener and no client token.

Keep HTTP on a trusted network or behind an authenticated reverse proxy. Use TLS
for remote connections, restrict the exposed endpoints, and configure
`MCP_ALLOWED_HOSTS` and `MCP_ALLOWED_ORIGINS` for your clients. DNS rebinding
protection does not replace authentication. See [docs/security.md](docs/security.md) and
the MCP [authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
and [security best practices](https://modelcontextprotocol.io/docs/tutorials/security/security_best_practices)
guides.

### Secret redaction

Set `BUNKERWEB_REDACT_SECRETS=true` to mask the values of sensitive settings (matched by
name) in tool and resource outputs before they reach the client. Upstream API error
details are withheld and only the HTTP status is returned. It is not a content scanner:
custom config snippets, log lines (beyond the credentials for this server), documentation search results, cache files outside the
denylist and secrets embedded in other values are not masked. See
[docs/security.md](docs/security.md#secret-redaction).

## Observability

The HTTP server exposes Prometheus metrics at `/metrics`, liveness at `/health`,
and dependency readiness at `/ready`. Readiness probes BunkerWeb's `/ping` without
API credentials and, in remote search mode, the search service's `/health`; a
protected API can therefore fail readiness even when authenticated tools work.

See [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md) for metrics, tracing, and dashboard
reference. Grafana dashboards: [BunkerWeb MCP](deploy/grafana/dashboards/bunkerweb-mcp.json)
and [MCP BunkerWeb](deploy/grafana/dashboards/mcp-bunkerweb.json).
Tracing is opt-in; this repository does not include a monitoring Compose stack.

## Development

Use the hash-pinned build and development dependencies before installing this
package from source. [AGENTS.md](AGENTS.md) contains installation, lint, formatting,
strict type-checking, and test commands. Tests mock upstream HTTP calls and enforce
an 80% coverage floor.

[.pre-commit-config.yaml](.pre-commit-config.yaml) checks YAML/TOML, file hygiene,
and Python lint/formatting. Run `pre-commit install` to install the local hooks.
The [architecture decisions](docs/adr/README.md) record design context.
[docs/tdqs.md](docs/tdqs.md) explains the Glama quality score and how to run the same
scorer locally with `scripts/tdqs.py` before changing tool descriptions.

## Supply chain

- Build, runtime, and development dependencies use hash-pinned
  `requirements-build.txt`, `requirements.txt`, and `requirements-dev.txt` locks.
  Edit their `.in` sources and regenerate with the uv commands in [AGENTS.md](AGENTS.md);
  do not hand-edit generated locks.
- [CI](.github/workflows/ci.yml) runs quality checks, tests on Python 3.11–3.14,
  CodeQL, and container checks. [Plumber](.github/plumber/README.md) checks CI/CD
  security; [OpenSSF Scorecard](.github/workflows/scorecards-analysis.yml) analyzes
  repository security practices. Badges link to published results.
- The [release workflow](.github/workflows/release.yml) requests build provenance
  and an SBOM for Docker images.
- Follow [.github/SECURITY.md](.github/SECURITY.md) to report vulnerabilities.

## License

MIT. See [LICENSE](LICENSE).
