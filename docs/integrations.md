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
| [Sign in with OIDC](#sign-in-with-oidc) | People must sign in with your identity provider. |
| [Connect a client](#connect-a-client) | The server runs; point Claude Code, Claude Desktop, Cursor or VS Code at it. |

> [!NOTE]
> Authentication behaviour in this page is that of **0.8.0 and later**. The Linux packages and the
> `Authorization: Bearer` header first ship in 0.8.0. Older images accept only `x-mcp-token`, and
> check it only when `BUNKERWEB_LOGS_PATH` is set. The read token and OIDC sign-in need **0.9.0 or
> later**.

## How clients authenticate (0.8.0 and later)

HTTP clients prove themselves with a token. It is separate from the credentials the server uses
towards BunkerWeb (`BUNKERWEB_API_TOKEN` or the Basic pair). From 0.9.0 there are three kinds, and
you can use them together:

- `BUNKERWEB_WEBSOCKET_TOKEN`: the full token, read and write.
- `MCP_READ_TOKEN`: a second token that can only read. It must differ from the full token.
- An access token from your identity provider: see [Sign in with OIDC](#sign-in-with-oidc).

In the examples below, `<token>` can be either static token.

| Rule | Behaviour |
| --- | --- |
| Where the token goes | `Authorization: Bearer <token>`, preferred. `x-mcp-token: <token>` still works but is deprecated. `/ws` takes the bearer header or the deprecated `?token=`. |
| Where it is checked | `/mcp/`, `/rpc` and `/ws` whenever a token or OIDC is configured, not only with logs. A missing or wrong token gets `401` with `WWW-Authenticate: Bearer realm="bunkerweb-mcp"` on `/mcp/` and `/rpc`; `/ws` refuses the upgrade with HTTP `403`. `/health`, `/ready` and `/metrics` stay open. |
| Start without a credential | Refused when writes are on. Set a token or OIDC, or set `MCP_READ_ONLY=true`, or set `MCP_ALLOW_UNAUTHENTICATED=true` to accept the risk. |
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
credential and a client credential: a non-empty `BUNKERWEB_WEBSOCKET_TOKEN`, `MCP_READ_TOKEN` or
`MCP_OIDC_ISSUER` (before 0.9.0, the full token). The installer prints these steps when it creates
`mcp.env`:

1. Set `API_TOKEN` in `/etc/bunkerweb/api.env`, then `sudo systemctl restart bunkerweb-api`.
2. Copy that token into `BUNKERWEB_API_TOKEN` in `/etc/bunkerweb-mcp/mcp.env`. Or set both
   `BUNKERWEB_BASIC_USERNAME` and `BUNKERWEB_BASIC_PASSWORD`; one of the two alone is refused.
3. Keep `BUNKERWEB_WEBSOCKET_TOKEN` non-empty, or set `MCP_READ_TOKEN` or the OIDC settings
   instead.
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

`MCP_READ_ONLY=true` stops all writes. With `false`, the full token and OIDC writers can write; the
read token and OIDC readers cannot. The package requires a client credential in both modes, so the
server always checks it on `/mcp/`, `/rpc` and `/ws`; `/tools`, `/health`, `/ready` and `/metrics`
stay public.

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
      # Full token that MCP clients send. With writes on, the server refuses to start without a
      # client credential: this token, MCP_READ_TOKEN or MCP_OIDC_ISSUER.
      BUNKERWEB_WEBSOCKET_TOKEN: "${BUNKERWEB_WEBSOCKET_TOKEN:?set BUNKERWEB_WEBSOCKET_TOKEN}"
      # Add every Host a client uses, with and without the port.
      MCP_ALLOWED_HOSTS: "localhost,localhost:8080,127.0.0.1,127.0.0.1:8080,bw-mcp,bw-mcp:8080"
      SEARCH_MODE: "disabled"
      # MCP_READ_TOKEN: "${MCP_READ_TOKEN:-}" # second token that can only read (0.9.0 or later)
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
Both publish on loopback and pass the read token and the OIDC settings through. The demo stack
requires `BUNKERWEB_WEBSOCKET_TOKEN`. The MCP-only file leaves the check to the server, which needs
one client credential.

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
both are your choice. A caller reads, or reads and writes; there are no permissions per tool.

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
- **Read token and OIDC.** Pass `MCP_READ_TOKEN` (with `valueFrom.secretKeyRef`) and the `MCP_OIDC_*`
  and `MCP_PUBLIC_URL` settings through `mcp.extraEnvs` (chart 1.5.0 or later).
- **External routes.** Keep an Ingress or HTTPRoute behind an access restriction (the chart's
  whitelist annotations) even with the token set, and add a NetworkPolicy. There are no permissions
  per tool.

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

## Sign in with OIDC

With OIDC (0.9.0 or later), each person signs in with their own account. The MCP client opens the
browser, gets an access token from your provider and sends it to the server. Read
[who gets write access](security.md#who-gets-write-access) before you start.

You need:

- a public URL for the MCP endpoint, with HTTPS. Plain `http://` is accepted for `localhost` only;
- an issuer URL that the server itself can reach over HTTPS;
- a public client (no client secret) at your provider, with PKCE and the redirect URI
  `http://localhost:<port>/callback`. Pick any free port and use it again when you connect the client.

Behind a reverse proxy, add the public host name to `MCP_ALLOWED_HOSTS`, and forward
`/.well-known/oauth-protected-resource` and the paths below it. See
[Behind a reverse proxy](security.md#behind-a-reverse-proxy).

Write `MCP_PUBLIC_URL` without a final slash, for example `https://mcp.example.com/mcp`, and give the
client the same address.

### Keycloak

A reader can only read, a writer can read and write, and anyone else is refused. This guide was
written from a run against **Keycloak 26.5.2** (`start-dev`, plain HTTP on
localhost) and **Claude Code 2.1.357**. A production Keycloak behind HTTPS, and other MCP clients,
were not run.

Replace `https://sso.example.com`, `https://mcp.example.com` and the realm name `bunkerweb` with yours.
The MCP server must be able to reach Keycloak at the same issuer URL that people use in the browser.

#### 1. Realm and roles

1. **Manage realms** → **Create realm**. **Realm name**: `bunkerweb`. **Create**. Skip this if you
   already have a realm; stay in that realm for every step below.
2. **Realm roles** → **Create role**. **Role name**: `bunkerweb-reader`. **Save**.
3. Do the same for `bunkerweb-writer`.

#### 2. Client for the MCP client

1. **Clients** → **Create client**. **Client type**: `OpenID Connect`. **Client ID**: `bunkerweb-mcp`.
   **Next**.
2. **Client authentication**: Off (a public client). **Authentication flow**: **Standard flow** only.
   **PKCE Method**: `S256`. **Next**.
3. **Valid redirect URIs**: `http://localhost:8765/callback`. This is Claude Code with
   `--callback-port 8765`. **Save**.

#### 3. Audience

Without this step every token is refused with `401`.

1. **Clients** → `bunkerweb-mcp` → **Client scopes** → `bunkerweb-mcp-dedicated`.
2. **Configure a new mapper** → **Audience**.
3. **Name**: `bunkerweb-mcp-audience`. **Included Custom Audience**: `https://mcp.example.com/mcp`.
   **Add to access token**: On. **Add to ID token**: Off. **Save**.

Put the mapper on the dedicated scope, not on a shared one: tokens of other clients of the realm then
do not carry the audience and are refused.

#### 4. Say who may write

Pick one of the two.

##### A. Roles in the token (fewer steps)

Nothing more to create in Keycloak. Realm roles are already in the access token, in
`realm_access.roles`, and a client cannot ask for a role it does not have. Keep **Full scope allowed**
of the client at its default (On). Server settings:

```bash
MCP_OIDC_ISSUER=https://sso.example.com/realms/bunkerweb
MCP_OIDC_AUDIENCE=https://mcp.example.com/mcp
MCP_PUBLIC_URL=https://mcp.example.com/mcp
MCP_OIDC_CLAIM=realm_access.roles
MCP_OIDC_READ_VALUES=bunkerweb-reader
MCP_OIDC_WRITE_VALUES=bunkerweb-writer
MCP_OIDC_SCOPES=openid
BUNKERWEB_REDACT_SECRETS=true
```

##### B. Scopes, each tied to a role

> [!WARNING]
> A scope is something the client asks for. A Keycloak client scope with no role on its **Scope** tab
> is given to **anyone who signs in and asks**. In the run, with the role removed from
> `bunkerweb:write`, a reader and a person with no role at all asked for it, got it, and banned an IP.
> Do step 3 below, and check it.

1. **Client scopes** → **Create client scope**. **Name**: `bunkerweb:read`. **Type**: `None`.
   **Include in token scope**: On. **Save**.
2. Do the same for `bunkerweb:write`.
3. Open `bunkerweb:read` → **Scope** → **Assign role** → **Realm roles** → tick `bunkerweb-reader` →
   **Assign**. Open `bunkerweb:write` and assign `bunkerweb-writer` the same way. Keycloak states the
   rule on that tab: "If there are role scope mappings defined, the user must be a member of at least
   one of the roles."
4. **Clients** → `bunkerweb-mcp` → **Client scopes** → **Add client scope** → tick `bunkerweb:read`
   and `bunkerweb:write` → **Add** → **Optional**.

Server settings (the claim `scope` and the two values are the defaults):

```bash
MCP_OIDC_ISSUER=https://sso.example.com/realms/bunkerweb
MCP_OIDC_AUDIENCE=https://mcp.example.com/mcp
MCP_PUBLIC_URL=https://mcp.example.com/mcp
BUNKERWEB_REDACT_SECRETS=true
```

A client asks for both scopes. Keycloak silently leaves out the one the person has no role for: a
writer's token holds `bunkerweb:write` only, and that is enough to read too.

#### 5. People

For each person:

1. **Users** → **Add user**. Fill **Username**, **Email**, **First name** and **Last name**.
   **Create**.
2. **Credentials** → **Set password**. **Temporary**: Off (or On, to make them choose one; not run).
   **Save**, then **Save password**.
3. **Role mapping** → **Assign role** → **Realm roles** → tick `bunkerweb-reader` or
   `bunkerweb-writer` → **Assign**. A person with neither role gets `403`.

#### 6. Server

Set the variables of step 4, and list the public host name in `MCP_ALLOWED_HOSTS`. Restart the server.

The run did not check `BUNKERWEB_REDACT_SECRETS=true`. Without it a reader can read passwords,
private keys and BunkerWeb's API token, and some of those allow writes by another way. With it, a
writer cannot change a sensitive setting. It does not cover everything: read
[what a read token exposes](security.md#what-a-read-token-exposes) before you add readers.

#### 7. Claude Code

```bash
claude mcp add --transport http --scope user \
  --client-id bunkerweb-mcp --callback-port 8765 \
  bunkerweb https://mcp.example.com/mcp
claude mcp login --no-browser bunkerweb
```

Open the printed address, sign in, and paste the address you are sent to if Claude Code still waits
for it. (`login` without `--no-browser` opens the browser itself; not run.)

The client ID must be given: Keycloak refuses anonymous client registration by default
(`403`, policy `Trusted Hosts`).

#### 8. Check it

```bash
curl -si -X POST https://mcp.example.com/mcp/ | grep -i -E '^(HTTP|www-authenticate)'
curl -s https://mcp.example.com/.well-known/oauth-protected-resource/mcp
claude mcp get bunkerweb
```

(The two `curl` lines were not run as written; the run sent the same requests from a script.)

Expect `401` with `resource_metadata="..."`, then a document whose `resource` is your
`MCP_PUBLIC_URL` and whose `authorization_servers` holds your issuer, then `✔ Connected`. Then sign in
once as a reader and once as a writer: the reader's tool list has no write tool (15 tools against 36
with the default settings and `SEARCH_MODE=disabled`).

#### Tokens, sessions and keys

| Subject | What happens |
| --- | --- |
| Access token lifetime | 5 minutes by default (**Realm settings** → **Tokens** → **Access Token Lifespan**, or **Clients** → `bunkerweb-mcp` → **Advanced**). The server accepts a token 30 seconds past its end, and closes a `/ws` connection then. |
| Removing a role | Counts at the next token refresh. The token in hand keeps its rights until it ends. |
| Claude Code sessions | Claude Code also asks for `offline_access`, and Keycloak gives it a refresh token with no expiry claim. Signing the user out of their sessions does not end it. |
| Cutting someone off | **Users** → the user → **Consents** → row `bunkerweb-mcp` → **⋮** → **Revoke** → **Revoke** ends the offline session. Switching the user's **Enabled** off refuses every refresh. Both leave the current access token valid until it ends. |
| New signing key | **Realm settings** → **Keys** → **Add provider** → **rsa-generated**, with a higher **Priority**. Old tokens keep working. For up to 30 seconds the server may answer `401` to tokens signed with the new key. |
| Removed or leaked key | The server trusts a key it has cached for up to 5 minutes after Keycloak stops publishing it. The cache is in memory: restart the MCP server to drop it. |
| Keycloak down | Tokens keep working while the cached keys last (up to 5 minutes). After that, or after a server restart, the answer is `503` with `Retry-After: 10` (`/ws` refuses the upgrade with `403`). Static tokens keep working. |

Send the token in `Authorization: Bearer` only. A token put in `?token=` is refused. The server keeps
it out of its own log, but a proxy in front may record it.

#### When it fails

| Symptom | Cause |
| --- | --- |
| Claude Code says "Authenticated", then `! Needs authentication` | The person has neither role: the server answers `403`. |
| `401` with `error="invalid_token"` for every person | The audience mapper (step 3) is missing or differs from `MCP_OIDC_AUDIENCE`, or `MCP_OIDC_ISSUER` is not the `iss` of the token. |
| `503` | The server cannot reach Keycloak. Its log has `OIDC provider unavailable: ...`. |

### Authentik

A reader can only read, a writer can read and write, and anyone else is refused. This guide was
written from a run against **Authentik 2026.11.1** (Docker, plain HTTP on localhost) and **Claude
Code 2.1.358**. A production Authentik behind HTTPS, other Authentik versions and other MCP clients
were not run.

Replace `https://authentik.example.com` and `https://mcp.example.com` with yours. Authentik builds
the issuer from the host name of the request, so the MCP server must reach Authentik under the same
name that people use in the browser.

The guide uses a `groups` claim, because a person cannot choose their own groups. In the run, the
user settings page had no group field, and a reader's API calls to join the writers got `403`.

> [!WARNING]
> Do not give permissions with scopes on Authentik. In the run, two scope mappings `bunkerweb:read`
> and `bunkerweb:write` were added to the provider, with the default `MCP_OIDC_CLAIM=scope`. A
> person in **neither** group asked for both, got both, and banned an IP.

#### 1. Groups

1. **Directory** > **Groups** > **New Group**. **Group Name**: `bunkerweb-readers`. Leave
   **Superuser Privileges** off. **Create Group**.
2. Do the same for `bunkerweb-writers`.
3. Open each group, tab **Users** > **Add Existing User**, pick the people, **Confirm**, **Assign**.

Add each person to one of the two groups **directly**. A person who is only in a child group of
`bunkerweb-writers` gets `403`: the claim holds the name of the child group only.

#### 2. Provider

**Applications** > **Providers** > **New Provider** > **OAuth2/OpenID Provider** > **Next**.

| Field | Value |
| --- | --- |
| **Provider Name** | `bunkerweb-mcp` |
| **Authorization Flow** | Your usual authorization flow. The run used `default-provider-authorization-explicit-consent`, which shows people a consent page. |
| **Client Type** | **Public** (the default is **Confidential**) |
| **Client ID** | Keep the generated value and copy it |
| **Grant Types** | Keep only **Authorization Code** and **Refresh token**. A new provider has every box ticked except **Token exchange**, so untick the others. |
| **Redirect URIs/Origins (RegEx)** | **Add entry**: **Strict**, **Authorization**, `http://localhost:8765/callback`. Do not leave it empty: the form says that Authentik then saves the first address that is used. |
| **Signing Key** | Already `authentik Self-signed Certificate`. Keep a certificate: without one Authentik signs with `HS256`, which the server refuses. |

#### 3. Advanced protocol settings

Same form, further down.

| Field | Value |
| --- | --- |
| **Access Token Validity** | Keep it short. The default is `minutes=5`; the run used `minutes=10`. |
| **Refresh Token Validity** | The default is `days=30` |
| **Scopes** | **Selected Scopes** holds the `openid`, `email` and `profile` mappings. Add `authentik default OAuth Mapping: OpenID 'offline_access'` from **Available Scopes**. |
| **Encryption Key** | Leave empty. The server cannot read encrypted tokens. |
| **Include claims in id_token** | On (the default). Off also removes `groups` from the access token. |
| **Issuer mode** | Keep **Each provider has a different issuer, based on the application slug** |

Then **Create**.

The defaults above are those of the console form. A provider created through the API starts with
others, for example `hours=1` for the access token and a new refresh token at every refresh
(read in the Authentik source, not run). Set each field yourself there.

#### 4. Application

**Applications** > **Applications** > the arrow next to **New Application** > **with Existing
Provider...**. **Application Name** and **Slug**: `bunkerweb-mcp`. **Provider**: `bunkerweb-mcp`.
**Create Application**. (The plain **New Application** button starts a wizard that also creates a
provider.)

#### 5. Server

```bash
MCP_OIDC_ISSUER=https://authentik.example.com/application/o/bunkerweb-mcp/
MCP_OIDC_AUDIENCE=<client-id>
MCP_PUBLIC_URL=https://mcp.example.com/mcp
MCP_OIDC_CLAIM=groups
MCP_OIDC_READ_VALUES=bunkerweb-readers
MCP_OIDC_WRITE_VALUES=bunkerweb-writers
MCP_OIDC_SCOPES=openid,profile,offline_access
BUNKERWEB_REDACT_SECRETS=true
```

Keep the final slash of the issuer. `profile` brings the `groups` claim. `offline_access` lets the
client renew the access token without a new sign-in. List the public host name in
`MCP_ALLOWED_HOSTS`, and restart the server.

`BUNKERWEB_REDACT_SECRETS=true` was not set in the run. Without it a reader can read passwords,
private keys and BunkerWeb's API token, and some of those allow writes by another way. With it, a
writer cannot change a sensitive setting. It does not cover everything: read
[what a read token exposes](security.md#what-a-read-token-exposes) before you add readers.

#### 6. Claude Code

```bash
claude mcp add --transport http --scope user \
  --client-id <client-id> --callback-port 8765 \
  bunkerweb https://mcp.example.com/mcp
claude mcp login --no-browser bunkerweb
```

Open the printed address, sign in, and paste the address you are sent to if Claude Code still waits
for it. (`login` without `--no-browser` was not run.)

#### 7. Check it

```bash
curl -si -X POST https://mcp.example.com/mcp/ | grep -i -E '^(HTTP|www-authenticate)'
curl -s https://mcp.example.com/.well-known/oauth-protected-resource/mcp
claude mcp get bunkerweb
```

(The two `curl` lines were not run as written; the run sent the same requests from a script.)

Expect `401` with `resource_metadata="..."`, then a document whose `resource` is your
`MCP_PUBLIC_URL` and whose `authorization_servers` holds your issuer, then `✔ Connected`. Then sign in
once as a reader and once as a writer: the reader's tool list has no write tool (15 tools against 36
with the default settings and `SEARCH_MODE=disabled`). The server writes one
[`tool_call` log line](OBSERVABILITY.md#tool-call-log) per call, with the user name and
`"source": "oidc"`.

#### Tokens, sessions and keys with Authentik

| Subject | What happens |
| --- | --- |
| Access token lifetime | **Access Token Validity** of the provider. The server accepts a token 30 seconds past its end, and closes a `/ws` connection then. |
| Removing someone from a group | Counts at the next token refresh. The token in hand keeps its rights until it ends. |
| Claude Code sessions | Claude Code asks for `offline_access` and gets a refresh token. A refresh returned no new refresh token in the run: the console sets **Refresh Token Threshold** to `hours=1`, so Authentik replaces the token only in its last hour. |
| Sign-out, consent | Deleting all of the person's sessions did **not** end the refresh token. Deleting their consent did not either. |
| Cutting someone off | **Directory** > **Users** > the person > **Deactivate** > **Deactivate User** refuses the next refresh, and activating them again does not bring the old token back. To end one session only: tab **Credentials / Tokens** > **OAuth Refresh Tokens**, select the token, **Delete**. Both leave the current access token valid until it ends. |
| Authentik down | Tokens keep working while the cached keys last (up to 5 minutes). After a server restart the answer is `503` with `Retry-After: 10` (`/ws` refuses the upgrade with `403`). Static tokens keep working. The same token works again when Authentik is back. |

A change or removal of the signing key was not run with Authentik; see
[Signing keys](security.md#signing-keys).

#### When it fails with Authentik

| Symptom | Cause |
| --- | --- |
| Claude Code says "Authenticated", then `! Needs authentication` | The person is directly in neither group: the server answers `403`. |
| `403` with `insufficient_scope` | The person is directly in neither group, `profile` is not requested, or **Include claims in id_token** is off. |
| `401` with `invalid_token` | The issuer or the audience differs from the settings, or the client sent an ID token or a refresh token. |
| Server log warns that a token is signed with `HS256` | No **Signing Key** on the provider. |
| `503` | The server cannot reach the issuer URL, or does not trust its certificate. See [When the provider is down](security.md#when-the-provider-is-down). |

### Entra ID

Entra ID has not been tested.

### Connect Claude Code with OIDC

```bash
claude mcp add --transport http --client-id <client-id> --callback-port <port> \
  bunkerweb https://mcp.example.com/mcp
```

`<port>` is the port of the redirect URI `http://localhost:<port>/callback`. Give no
`--header "Authorization: ..."`. Then run `claude mcp login bunkerweb`, or run `/mcp` in Claude Code,
select `bunkerweb` and sign in in the browser.

Sign-in was run with Claude Code 2.1.357 against Keycloak 26.5.2, and with Claude Code 2.1.358
against Authentik 2026.11.1, both with `claude mcp login --no-browser`. The `/mcp` menu and `login`
without `--no-browser` were not run. Entra ID is untested.

## Connect a client

Every example needs the URL with the trailing slash (`/mcp/`) and a token. Replace `<token>` with
`BUNKERWEB_WEBSOCKET_TOKEN`, or with `MCP_READ_TOKEN` for read-only access. To sign in instead, see
[Sign in with OIDC](#sign-in-with-oidc). On 0.7.x and older, send `x-mcp-token: <token>` instead of the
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
