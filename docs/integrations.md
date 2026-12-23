# Integrations

How to run the BunkerWeb MCP server next to each way of running BunkerWeb. The server holds no
BunkerWeb state: it calls the BunkerWeb API, so every integration needs a reachable API and its
credentials.

| Section | Use it when |
| --- | --- |
| [Stdio quick start](#stdio-quick-start) | An MCP client on your machine starts the server itself. |
| [Linux (deb and rpm)](#linux-deb-and-rpm) | BunkerWeb runs from Linux packages. |
| [Docker](#docker) | BunkerWeb runs with Docker Compose. |
| [Docker autoconf](#docker-autoconf) | BunkerWeb runs with Docker Compose and the autoconf controller. |
| [Kubernetes](#kubernetes) | BunkerWeb runs from the `bunkerweb-helm` chart. |
| [Your own runbooks](#your-own-runbooks) | The AI must follow your procedures. |
| [Connect a client](#connect-a-client) | The server runs; point Claude Code, Claude Desktop, Cursor or VS Code at it. |

> [!NOTE]
> Authentication behaviour in this page is that of **0.8.0 and later**. The Linux packages and the
> `Authorization: Bearer` header first ship in 0.8.0. Older images accept only `x-mcp-token`, and
> check it only when `BUNKERWEB_LOGS_PATH` is set.

## How clients authenticate (0.8.0 and later)

HTTP clients prove themselves with the shared token `BUNKERWEB_WEBSOCKET_TOKEN`. It is separate
from the credentials the server uses towards BunkerWeb (`BUNKERWEB_API_TOKEN` or the Basic pair).

| Rule | Behaviour |
| --- | --- |
| Where the token goes | `Authorization: Bearer <token>`, preferred. `x-mcp-token: <token>` still works but is deprecated. `/ws` takes the bearer header or the deprecated `?token=`. |
| Where it is checked | `/mcp/`, `/rpc` and `/ws` whenever a token is set, not only with logs. A missing or wrong token gets `401` with `WWW-Authenticate: Bearer realm="bunkerweb-mcp"` on `/mcp/` and `/rpc`; `/ws` refuses the upgrade with HTTP `403`. `/health`, `/ready` and `/metrics` stay open. |
| Start without a token | Refused when writes are on. Set the token, or set `MCP_READ_ONLY=true`, or set `MCP_ALLOW_UNAUTHENTICATED=true` to accept the risk. |
| Browser clients | A request that carries an `Origin` header gets `403` unless the origin is in `MCP_ALLOWED_ORIGINS`. Command-line and desktop clients send no `Origin`. |
| Host header | `MCP_ALLOWED_HOSTS` must hold each host a client uses, with and without the port, or `/rpc` and `/tools` answer `421`, `/ws` refuses the upgrade with HTTP `403`, and `/mcp/` answers `421` unless a configured token check rejects the request first with `401` (so with a token set, a missing or wrong token gets `401` even from a disallowed host). `/rpc`, `/tools` and `/ws` check the host first. `/health` still answers `200`. |
| Reload | The token is read once at startup. Restart the server after changing it. |
| Stdio | Unaffected. A stdio server has no HTTP listener. |

More in [security.md](security.md).

## Stdio quick start

The server runs as a subprocess of your MCP client and talks to the BunkerWeb API over HTTP.
Install it from PyPI with `uvx` (Python 3.11 or newer):

```bash
BUNKERWEB_BASE_URL=http://localhost:8888 BUNKERWEB_API_TOKEN=<api-token> SEARCH_MODE=disabled \
  uvx bunkerweb-mcp
```

(not run: the package is on PyPI once the first release that publishes it is tagged.)

Keep `SEARCH_MODE=disabled`. The default is `remote`, which expects a search service at
`http://localhost:8000` that does not exist on most hosts.

Register it in Claude Code:

```bash
claude mcp add bunkerweb \
  -e BUNKERWEB_BASE_URL=http://localhost:8888 \
  -e BUNKERWEB_API_TOKEN=<api-token> \
  -e SEARCH_MODE=disabled \
  -- uvx bunkerweb-mcp
```

(not run. The `-e` and `--` syntax comes from `claude mcp add --help`.)

The installed `bunkerweb-mcp` entry point started and listed its tools over stdio in a clean virtual
environment built from `requirements.txt` plus the wheel: `python scripts/smoke_stdio.py
<venv>/bin/bunkerweb-mcp` with `SEARCH_MODE=disabled` and a dummy token printed `tools: 36`.

## Linux (deb and rpm)

Each GitHub Release carries one package per distribution and architecture, installed as a systemd
service. It works on a host with BunkerWeb and on one without.

### Pick the package

| Distribution | Format | Python it needs |
| --- | --- | --- |
| Debian 12 (`debian-bookworm`) | deb | `python3.11` |
| Debian 13 (`debian-trixie`) | deb | `python3.13` |
| Ubuntu 22.04 (`ubuntu-jammy`) | deb | `python3.11` |
| Ubuntu 24.04 (`ubuntu-noble`) | deb | `python3.12` |
| Ubuntu 26.04 (`ubuntu-resolute`) | deb | `python3.14` |
| RHEL 8 and 9 (`rhel-8`, `rhel-9`) | rpm | `python3.11` |
| RHEL 10 (`rhel-10`) | rpm | `python3.12` |
| Fedora 43, 44, 45 (`fedora-43`, `fedora-44`, `fedora-45`) | rpm | `python3.12` |

These are the distributions BunkerWeb packages for, each with the Python BunkerWeb uses there. The
package depends on that exact `python3.N` and on `acl`. File names:

- deb: `bunkerweb-mcp_<version>-1_<distribution>_<amd64|arm64>.deb`
- rpm: `bunkerweb-mcp-<version>-1.<distribution>.<x86_64|aarch64>.rpm`

The package ships the code and its hash-pinned dependencies under `/usr/share/bunkerweb-mcp/`.
It never touches `/etc/bunkerweb/` and never adds its user to the `nginx` group.

### Download and verify

Download the package and `SHA256SUMS` from the
[Releases page](https://github.com/bunkerity/bunkerweb-mcp/releases), then:

```bash
sha256sum -c SHA256SUMS --ignore-missing
gh attestation verify <package-file> \
  --repo bunkerity/bunkerweb-mcp \
  --signer-workflow bunkerity/bunkerweb-mcp/.github/workflows/release.yml
```

`sha256sum -c ... --ignore-missing` was run on dummy files: it checks only the files you downloaded.
The `gh attestation verify` line is the one `scripts/verify_release.py` runs on every package; it
was not run against a published release (not run).

### Install

```bash
sudo apt install ./bunkerweb-mcp_<version>-1_<distribution>_<arch>.deb     # Debian, Ubuntu
sudo dnf install ./bunkerweb-mcp-<version>-1.<distribution>.<arch>.rpm     # RHEL, Fedora
```

(not run in a lane: the smoke test installs with `apt-get install <file>` and `dnf install <file>`,
and `dpkg -i` and `rpm -Uvh` for upgrades.)

The install creates:

| Path | Content |
| --- | --- |
| `/etc/bunkerweb-mcp/mcp.env` | Settings, mode `0640`, owner `root:bunkerweb-mcp`. Created only when missing. |
| `bunkerweb-mcp.service` | systemd unit, installed but **not enabled and not started**. |
| user `bunkerweb-mcp` | System user, no shell, no home. |

When it creates `mcp.env`, the installer writes a random `BUNKERWEB_WEBSOCKET_TOKEN`. If
`/var/log/bunkerweb` exists, it also writes `BUNKERWEB_LOGS_PATH=/var/log/bunkerweb` and grants the
service user read access with an ACL, for the files that exist and for files created later (log
rotation included). An existing `mcp.env` is never edited or replaced.

### Set the BunkerWeb API token

The service refuses to start (`ExecStartPre` fails) until `mcp.env` exists, holds a complete API
credential and a non-empty `BUNKERWEB_WEBSOCKET_TOKEN`. The installer prints these steps when it
creates `mcp.env`:

1. Set `API_TOKEN` in `/etc/bunkerweb/api.env`, then `sudo systemctl restart bunkerweb-api`.
2. Copy that token into `BUNKERWEB_API_TOKEN` in `/etc/bunkerweb-mcp/mcp.env`. Or set both
   `BUNKERWEB_BASIC_USERNAME` and `BUNKERWEB_BASIC_PASSWORD`; one of the two alone is refused.
3. Keep `BUNKERWEB_WEBSOCKET_TOKEN` non-empty.
4. Start the service:

   ```bash
   sudo systemctl enable --now bunkerweb-mcp
   ```

For a BunkerWeb API on another host, also set `BUNKERWEB_BASE_URL` in `mcp.env` and allow this
host in the API's IP allowlist.

Check it:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/health
```

Expect `200`. Then call `/mcp/` with the token from `mcp.env` (a `dummy` token was used for this
check against a locally started server):

```bash
curl -s -X POST http://127.0.0.1:8080/mcp/ \
  -H "Authorization: Bearer <BUNKERWEB_WEBSOCKET_TOKEN>" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

Without the header the answer is `401`.

### Defaults

The unit sets these; `mcp.env` overrides them.

| Setting | Default | Why |
| --- | --- | --- |
| `MCP_HOST`, `MCP_PORT` | `127.0.0.1`, `8080` | Loopback only. |
| `MCP_READ_ONLY` | `true` | Only read tools. Set `false` in `mcp.env` to allow writes. |
| `SEARCH_MODE` | `disabled` | No search service on the host. |
| `MCP_ALLOWED_HOSTS` | `localhost,localhost:8080,127.0.0.1,127.0.0.1:8080` | The Host values a loopback client sends. |

Writes are controlled only by `MCP_READ_ONLY`. The package requires the shared token (0.8.0 and
later) in both modes, so the server always checks it on `/mcp/`, `/rpc` and `/ws`; `/tools`,
`/health`, `/ready` and `/metrics` stay public.

### Logs, port and upgrades

- **Service logs:** `journalctl -u bunkerweb-mcp`.
- **BunkerWeb logs for `list_logs` and `read_log`:** set when `/var/log/bunkerweb` existed at install
  time. If BunkerWeb was installed afterwards, add `BUNKERWEB_LOGS_PATH=/var/log/bunkerweb` to
  `mcp.env`, reinstall the package once so postinstall grants the ACL, and restart (not run).
- **Change the port or bind address:** set `MCP_PORT` (or `MCP_HOST`) **and** `MCP_ALLOWED_HOSTS` in
  `mcp.env`, then `sudo systemctl restart bunkerweb-mcp`. With a new port and the old host list,
  `/rpc` and `/tools` answer `421` and `/ws` refuses the upgrade with HTTP `403`. `/mcp/` answers `421` only
  to a request with a valid token (it checks the token before the host, so a wrong token gets
  `401`). `/health` still answers `200`.
- **Upgrade:** download the newer package and install it over the old one (`apt install ./file` or
  `dnf install ./file`). `mcp.env` stays byte-identical, and no `.dpkg-*`, `.rpmnew` or `.rpmsave`
  file appears. The package restarts a running service; a stopped one stays stopped.
- **No `apt upgrade` or `dnf upgrade` path.** The packages are Release assets, not a repository, so
  the package manager does not find new versions. Watch the Releases page. A signed repository is a
  follow-up (see [ADR 0008](adr/0008-standalone-linux-packages.md)).
- **Remove:** `sudo apt remove bunkerweb-mcp` stops and disables the service and keeps
  `/etc/bunkerweb-mcp`. `sudo apt purge bunkerweb-mcp` (or `rpm -e` / `dnf remove`) also deletes
  `/etc/bunkerweb-mcp` (`mcp.env` is overwritten with `shred` first when it has a single name; if
  `shred` fails or is missing, or the purge cannot check the link count, it keeps `mcp.env` and the
  directory and prints a warning. Delete them later with
  `f=/etc/bunkerweb-mcp/mcp.env; [ -f "$f" ] && [ ! -L "$f" ] && [ "$(stat -c %h -- "$f")" = 1 ] && shred -u -z -n 3 -- "$f" && rm -r -- /etc/bunkerweb-mcp`,
  which re-checks first. If it does nothing, `mcp.env` is not a regular file with a single name:
  inspect it by hand before deleting anything) and removes the log ACL entries, then checks them. If one remains,
  the purge still succeeds, prints each leftover path as plain text, and gives one command that
  removes the entries from `/var/log/bunkerweb`. The service user stays, so a reused UID cannot
  inherit a leftover entry.

## Docker

Add the server to the Compose file that runs BunkerWeb. This service uses the published image, not
`build: .`:

```yaml
services:
  bw-mcp:
    image: bunkerity/bunkerweb-mcp:0.9.0
    container_name: bw-mcp
    environment:
      BUNKERWEB_BASE_URL: "http://bw-api:8888"
      BUNKERWEB_API_TOKEN: "${BUNKERWEB_API_TOKEN:?set BUNKERWEB_API_TOKEN}" # API_TOKEN of bw-api
      # Token MCP clients send. Required: the server refuses to start with writes on and no token.
      BUNKERWEB_WEBSOCKET_TOKEN: "${BUNKERWEB_WEBSOCKET_TOKEN:?set BUNKERWEB_WEBSOCKET_TOKEN}"
      # Add every Host a client uses, with and without the port.
      MCP_ALLOWED_HOSTS: "localhost,localhost:8080,127.0.0.1,127.0.0.1:8080,bw-mcp,bw-mcp:8080"
      SEARCH_MODE: "disabled"
      # Log tools: mount the volume below and uncomment
      # BUNKERWEB_LOGS_PATH: "/var/log/bunkerweb"
      # MCP_READ_ONLY: "true" # drop the write tools
    ports:
      - "127.0.0.1:8080:8080" # loopback only; put BunkerWeb or a reverse proxy in front for remote access
    # volumes:
    #   - bw-logs:/var/log/bunkerweb:ro
    networks:
      - bw-universe
    restart: unless-stopped
```

Notes:

- Create the two tokens before `docker compose up`, for example `echo
  "BUNKERWEB_WEBSOCKET_TOKEN=$(openssl rand -hex 32)" >> .env`. `BUNKERWEB_API_TOKEN` is the
  `API_TOKEN` you gave `bw-api`.
- `bw-api` reads its allowlist from `API_WHITELIST_IPS` (plural). The default covers the RFC1918
  ranges, so a stock Compose bridge network such as `bw-universe` already works; set it only if
  the MCP container joins a network outside those ranges. `API_WHITELIST_IP` (singular) is the
  `bunkerweb`/scheduler setting and does not apply to `bw-api`.
- `get_global_config` returns setting values as stored, including secrets such as the API token,
  unless `BUNKERWEB_REDACT_SECRETS=true` is set. See
  [Secret Redaction](security.md#secret-redaction).
- The image has its own Python `HEALTHCHECK`; it ships no `curl`, so do not add a `curl` check.
- `bw-mcp:8080` in `MCP_ALLOWED_HOSTS` is for clients on the same Compose network. Replace it with
  the name your clients use.
- Behind a reverse proxy, keep the proxy's `Host` header and add the public name to
  `MCP_ALLOWED_HOSTS`. Browser clients also need `MCP_ALLOWED_ORIGINS`.

The repository's [docker-compose.yml](../docker-compose.yml) (full demo stack) and
[docker-compose-mcp-only.yml](../docker-compose-mcp-only.yml) follow the same shape with `build: .`.
Both require `BUNKERWEB_WEBSOCKET_TOKEN` and publish on loopback.

### Log tools

`list_logs` and `read_log` read files, so the container needs the directory BunkerWeb writes to. The
BunkerWeb `bw-syslog` collector writes to the `bw-logs` volume (BunkerWeb's Docker installer adds
the collector with `--syslog`). Point the BunkerWeb services at it, as BunkerWeb's own Compose files
do:

```yaml
LOG_TYPES: "stderr syslog"
LOG_SYSLOG_ADDRESS: "udp://bw-syslog:514"
```

Then mount the same volume read-only into `bw-mcp` and set `BUNKERWEB_LOGS_PATH`, as in the commented
lines of the snippet above. Declare the volume (`volumes: { bw-logs: }`) if the Compose file does not
already. Log lines are free text and are never redacted; treat them as untrusted input.

## Docker autoconf

The autoconf controller watches Docker for containers with `bunkerweb.*` labels. The MCP server is
a plain Compose service with **no labels**: autoconf ignores it, and it is not exposed through
BunkerWeb.

Use the snippet from [Docker](#docker) in the autoconf stack unchanged:

- Put it on the network that reaches `bw-api` (`bw-universe`), next to `bw-ui`. `BUNKERWEB_BASE_URL`
  stays `http://bw-api:8888`.
- It does not need `bw-autoconf`, the Docker socket or the database network.
- Log tools use the same `bw-logs` volume as in [Log tools](#log-tools).

To reach it from outside the host, publish the port as shown or put a reverse proxy in front of it;
both are your choice, and the server has no per-client roles.

## Kubernetes

Use the `bunkerweb-helm` chart (`mcp.enabled: true`). The repository no longer ships raw manifests.

### What the stock chart does

Settings read from the chart's `mcp:` values and templates:

| Need | Value |
| --- | --- |
| Turn the server on | `mcp.enabled: true` |
| Pin the image | `mcp.tag`. Set it in every install; chart 1.6.1 defaults to `0.8.0`. |
| Credentials | `mcp.secrets.existingSecret`, a Secret with keys `api-token`, or `admin-username` and `admin-password`, and `websocket-token`. All keys are optional for Kubernetes, so a missing `websocket-token` crashes a 0.8.0 pod on start. |
| Allowed hosts | `mcp.config.allowedHosts` (becomes `MCP_ALLOWED_HOSTS`) and `mcp.config.enableDnsRebindingProtection` |
| Allowed origins | `mcp.config.allowedOrigins` |
| Routes | `mcp.ingress` or `mcp.httpRoutes`, both off by default |
| Extra settings and files | `mcp.extraEnvs`, `mcp.volumes` and `mcp.volumeMounts` (chart 1.5.0 or later) |

Example values:

```yaml
mcp:
  enabled: true
  tag: "0.9.0"
  secrets:
    existingSecret: mcp-creds
  config:
    enableDnsRebindingProtection: "true"
    allowedHosts: "mcp.example.com,mcp-bunkerweb,mcp-bunkerweb:8080"
```

`helm template` renders this with the image `docker.io/bunkerity/bunkerweb-mcp:0.9.0`, the four
`secretKeyRef` entries on `mcp-creds`, and `MCP_ALLOWED_HOSTS` and
`MCP_ENABLE_DNS_REBINDING_PROTECTION` in the ConfigMap. The Secret itself is yours:

```bash
kubectl create secret generic mcp-creds \
  --from-literal=api-token=<api-token> \
  --from-literal=websocket-token="$(openssl rand -hex 32)"
```

(not run.)

Points to know:

- **Allowed hosts.** The chart sets protection to `"false"` by default. With it on, the default host
  list holds the Service names without a port. A client that connects through the Service sends
  `Host: <name>:8080`, so add the port variants as above or the answer is `421`.
- **Set `websocket-token` in your Secret**, so the token stays out of the values file. With chart
  1.5.0 or later, the inline `mcp.secrets.websocketToken` value also reaches the pod, and the chart
  generates a token when you give neither a token nor `existingSecret`.
- **External routes.** Keep an Ingress or HTTPRoute behind an access restriction (the chart's
  whitelist annotations) even with the token set, and add a NetworkPolicy. The server has no
  per-client roles.

### Read-only mode and logs

These need chart 1.5.0 or later:

```yaml
mcp:
  extraEnvs:
    - name: MCP_READ_ONLY
      value: "true"
    - name: BUNKERWEB_LOGS_PATH
      value: /var/log/bunkerweb
  volumes:
    - name: bw-logs
      persistentVolumeClaim:
        claimName: bw-logs
  volumeMounts:
    - name: bw-logs
      mountPath: /var/log/bunkerweb
      readOnly: true
```

The claim must hold the logs BunkerWeb writes; how they reach it is up to your cluster.

## Your own runbooks

`MCP_SKILLS_PATH` (0.9.0 and later) names a folder with one sub-folder per runbook, each with a
`SKILL.md`. The format and the rules are in [Your own runbooks](../README.md#your-own-runbooks) in
the README. Read the [security notes](security.md#operator-runbooks) first: runbooks are not
redacted, and whoever can write to the folder can instruct the AI.

The server reads the folder once, at startup. Restart it after every change.

### Runbooks with Docker

Keep the folder next to your Compose file, for example `./runbooks/acme-unban/SKILL.md`. Add to the
`bw-mcp` service of [Docker](#docker), with the image at 0.9.0 or later:

```yaml
    environment:
      MCP_SKILLS_PATH: "/srv/bunkerweb-mcp/skills"
    volumes:
      - ./runbooks:/srv/bunkerweb-mcp/skills:ro
```

Keep the lines that the service already has under `environment` and `volumes`. Then run
`docker compose up -d bw-mcp`. After a change to a runbook, run `docker compose restart bw-mcp`.

### Runbooks on Kubernetes

This needs chart 1.5.0 or later and `mcp.tag` 0.9.0 or later. Use one ConfigMap per runbook, with
flat files only (`SKILL.md` and other files next to it):

```bash
kubectl create configmap runbook-acme-unban --from-file=runbooks/acme-unban/
```

Create it in the namespace of the release. Then mount each ConfigMap as one folder. The last part of
`mountPath` must be the name in `SKILL.md`:

```yaml
mcp:
  tag: "0.9.0"
  extraEnvs:
    - name: MCP_SKILLS_PATH
      value: /srv/bunkerweb-mcp/skills
  volumes:
    - name: runbook-acme-unban
      configMap:
        name: runbook-acme-unban
  volumeMounts:
    - name: runbook-acme-unban
      mountPath: /srv/bunkerweb-mcp/skills/acme-unban
      readOnly: true
```

If you also mount the logs, put both in the same `extraEnvs`, `volumes` and `volumeMounts` lists.

In this layout, with one ConfigMap per runbook, do not put sub-folders in the ConfigMap. An `items`
path such as `references/a.md` makes Kubernetes create `references` as a linked folder, and the
server refuses to start.

After you change a ConfigMap, restart the pod: `kubectl rollout restart deployment/mcp-<fullname>`,
where `<fullname>` is the chart's full release name. A ConfigMap that changes while the server
starts can fail the start, or load some runbooks from the old version and some from the new one.
A new restart fixes this.

### Runbooks with a Linux package

The service cannot read `/home` (`ProtectHome=yes`), so use a path such as
`/srv/bunkerweb-mcp/skills`. Do not use `/etc/bunkerweb-mcp`: a package purge can remove it. The
`bunkerweb-mcp` user must be able to read every file.

```bash
sudo install -d -m 0755 /srv/bunkerweb-mcp /srv/bunkerweb-mcp/skills /srv/bunkerweb-mcp/skills/acme-unban
sudo install -m 0644 runbooks/acme-unban/SKILL.md /srv/bunkerweb-mcp/skills/acme-unban/
```

Add `MCP_SKILLS_PATH=/srv/bunkerweb-mcp/skills` to `/etc/bunkerweb-mcp/mcp.env`, then run
`sudo systemctl restart bunkerweb-mcp`. If the service does not start, read
`journalctl -u bunkerweb-mcp`: the message starts with `MCP_SKILLS_PATH` and names the problem.

## Connect a client

Every example needs the URL with the trailing slash (`/mcp/`) and the token. Replace `<token>` with
`BUNKERWEB_WEBSOCKET_TOKEN`. On 0.7.x and older, send `x-mcp-token: <token>` instead of the
`Authorization` header.

### Claude Code

```bash
claude mcp add --transport http bunkerweb http://127.0.0.1:8080/mcp/ \
  --header "Authorization: Bearer <token>"
```

`--transport http` and `--header` are listed by `claude mcp add --help` (not run against this server).
Or put it in `.mcp.json`:

```json
{
  "mcpServers": {
    "bunkerweb": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp/",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

Keep the real token out of version control.

### Claude Desktop

`claude_desktop_config.json` starts local stdio servers. Use the [stdio entry](#stdio-quick-start):

```json
{
  "mcpServers": {
    "bunkerweb": {
      "command": "uvx",
      "args": ["bunkerweb-mcp"],
      "env": {
        "BUNKERWEB_BASE_URL": "http://localhost:8888",
        "BUNKERWEB_API_TOKEN": "<api-token>",
        "SEARCH_MODE": "disabled"
      }
    }
  }
}
```

(not run.) Stdio has no client token: it runs with your local permissions and the API credentials above.

### Cursor

`.cursor/mcp.json` in the project, or `~/.cursor/mcp.json` for every project:

```json
{
  "mcpServers": {
    "bunkerweb": {
      "url": "http://127.0.0.1:8080/mcp/",
      "headers": { "Authorization": "Bearer ${env:BUNKERWEB_MCP_TOKEN}" }
    }
  }
}
```

Cursor resolves `${env:NAME}` in `headers`, per its MCP documentation (not run).

### VS Code

`.vscode/mcp.json`; the `inputs` entry makes VS Code prompt for the token and keep it out of the file:

```json
{
  "inputs": [
    {
      "type": "promptString",
      "id": "bunkerweb-mcp-token",
      "description": "BunkerWeb MCP token",
      "password": true
    }
  ],
  "servers": {
    "bunkerweb": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp/",
      "headers": { "Authorization": "Bearer ${input:bunkerweb-mcp-token}" }
    }
  }
}
```

The format follows the VS Code MCP configuration reference (not run).

### Browsers and other HTTP clients

A client that sends an `Origin` header (a browser page) gets `403` unless the origin is listed in
`MCP_ALLOWED_ORIGINS`, for example `MCP_ALLOWED_ORIGINS=https://app.example.com`.
