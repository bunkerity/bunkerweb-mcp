# 8. Standalone Linux packages, PyPI and the MCP Registry

Date: 2026-11-27

## Status

Accepted

## Context

BunkerWeb installs the same way on each platform it supports: Linux packages, Docker, Docker
autoconf and Kubernetes. The MCP server shipped only as a Docker image, two Compose files and raw
Kubernetes manifests. It was not on PyPI and not in the official MCP Registry, so Linux and stdio
users built it from source. An operator who runs BunkerWeb on Linux had no service to install.

The server has three properties that shape the choice:

- Its HTTP endpoints are protected by a shared token. Up to 0.7, `/mcp/` checked it only when logs
  were enabled, and `/rpc` and `/ws` had no Host or Origin check while it was empty (BW-2563). From
  0.8.0 the server refuses to start with writes on and no token, and every protected endpoint
  enforces the token whenever one is set.
- `list_logs` and `read_log` read local files, so on Linux the service user needs read access to
  `/var/log/bunkerweb` without gaining access to BunkerWeb's own credentials.
- It depends on wheels that need a recent glibc (`cryptography` needs `manylinux_2_28`, so RHEL 8 is
  the floor).

## Options Considered

- **A. MCP becomes a BunkerWeb component** (`SERVICE_MCP` in the all-in-one image, a unit in
  BunkerWeb's own packages)
  - Advantages: the same install paths as BunkerWeb.
  - Disadvantages: work in three repositories, MCP's dependencies enter BunkerWeb's packages, and the
    releases are coupled.
- **B. This repository builds its own deb and rpm with a systemd unit**
  - Advantages: an independent release cadence, and no change to the BunkerWeb repositories.
  - Disadvantages: users fetch a second package, and the per-distribution build matrix is
    duplicated here.
- **C. Documentation and a unit file only, no packages**
  - Advantages: the cheapest.
  - Disadvantages: Linux users still build a virtual environment by hand, which is not the BunkerWeb
    experience.

## Decision

**Option B.** A and C were rejected for the reasons above.

### Packages

- **Matrix.** The 11 distributions BunkerWeb packages for, each for amd64 and arm64, so 22 packages.
  Each uses the Python BunkerWeb uses there (`packaging/linux/distros.json` is the single source),
  and depends on that exact `python3.N` and on `acl`.
- **Build.** It mirrors BunkerWeb's fpm pattern in two stages. A pinned builder image per
  distribution installs the dependencies with that distribution's Python, from the hash-pinned
  `requirements.txt` with `--require-hashes --only-binary :all:` (no compilers). One digest-pinned fpm
  image, with a checksummed `Gemfile.lock`, turns each stage into a deb or rpm. A reusable workflow
  builds the matrix for pull requests and for the release.
- **Layout.** Code and dependencies under `/usr/share/bunkerweb-mcp/`, configuration in
  `/etc/bunkerweb-mcp/mcp.env` (mode 0640, `root:bunkerweb-mcp`), the unit `bunkerweb-mcp.service`,
  and the system user `bunkerweb-mcp`. The package `Suggests: bunkerweb` and never touches
  `/etc/bunkerweb/`.
- **`mcp.env` is created once, never a conffile.** Postinstall writes it only when it is missing, as
  BunkerWeb does for `api.env`. An upgrade never prompts an operator who added a token.
- **Safe defaults.**
  - The unit listens on `127.0.0.1:8080`, sets `MCP_READ_ONLY=true` and `SEARCH_MODE=disabled`, and
    lists the loopback Host values in `MCP_ALLOWED_HOSTS`. The SDK rejects a `Host` header that
    carries a port unless the list holds it, so `/mcp/` would answer 421 while `/health` stays 200.
  - The unit is installed but neither enabled nor started. An `ExecStartPre` check fails closed, with
    the setup steps, unless `mcp.env` exists, the API credential is complete and the client token is
    non-empty.
  - Postinstall writes a random `BUNKERWEB_WEBSOCKET_TOKEN`, so a package install is authenticated
    from the first start and never depends on the server's own fail-closed check.
  - systemd hardening applies, with options that systemd 239 (RHEL 8) knows.
- **Log access by ACL.** Postinstall grants `u:bunkerweb-mcp:rX` on `/var/log/bunkerweb` and a default
  ACL for new files; purge removes both. The service user is **never** added to the `nginx` group,
  because `/etc/bunkerweb/api.env` is writable by that group and holds BunkerWeb's API credentials.
- **Upgrade.** The package restarts a running service and leaves a stopped one stopped.
- **Supply chain.** Every package is attested (`actions/attest-build-provenance`) and listed in a
  `SHA256SUMS` file; the docs show `sha256sum -c` and `gh attestation verify`. GPG signing waits for a
  repository.

### PyPI and the MCP Registry

- **PyPI.** The workflow builds the wheel and sdist from the hash-pinned build lock and publishes them
  with Trusted Publishing: no stored token, `id-token: write` on that job only, a `pypi` environment.
  `uvx bunkerweb-mcp` and `pip install bunkerweb-mcp` then work for stdio clients. The wheel declares
  the `pyproject.toml` ranges, like every Python MCP server; the deb, rpm and image use only the lock.
- **Registry.** `server.json` lists `io.github.bunkerity/bunkerweb-mcp` with a `pypi` entry (stdio)
  and an `oci` entry (streamable HTTP at `http://localhost:8080/mcp/`, published on loopback only,
  with the client token and the allowed hosts as variables). There is no `remotes` entry: there is no
  public endpoint, and every deployment has its own API URL and token. A test keeps its version equal
  to `__version__`.

### Release ordering

Docker Hub, PyPI and the registry cannot publish atomically, so the release is built to be verified
first and resumable after:

1. Build every artifact (the 22 packages, the wheel and sdist, the image pushed by digest with no
   tag) and check that the Git tag, `__version__`, the wheel's metadata and `server.json` agree.
2. Create the GitHub Release as a draft with the packages, `SHA256SUMS` and the image digest.
3. Tag the retained image digest, upload to PyPI, check that PyPI serves exactly the retained files,
   then publish to the registry, each only after the step before it succeeded.
4. Undraft the Release only after `scripts/verify_release.py` passes: all 22 packages plus wheel,
   sdist and `SHA256SUMS`, the attestations, the image tag against its digest, PyPI and the registry.

One failed package job stops everything: no image tag, PyPI upload, registry entry or published
Release for a tag whose packages failed. A failed step is re-run on the same artifacts (the image is
re-tagged from the digest, never rebuilt; PyPI files that differ fail before the registry), never by
cutting a new tag.

## Consequences

### Positive

- Linux operators install and run the server like any BunkerWeb component, with safe defaults and no
  Python tooling.
- Stdio users get `uvx bunkerweb-mcp`, and registry clients can discover the server.
- No change to the `bunkerweb` or `bunkerweb-helm` release cadence (apart from the chart values
  below).
- Packages keep the distribution's Python, so CPython and OpenSSL fixes arrive through the
  distribution.

### Negative

- **No `apt upgrade` or `dnf upgrade` path.** Packages are Release assets, not a repository. Operators
  install new versions by hand. Mitigation: the upgrade over an existing install keeps `mcp.env` and
  restarts a running service, and the follow-up below adds a signed repository.
- The per-distribution build matrix is duplicated from BunkerWeb's and has to follow it when a
  distribution is added or dropped. A distribution that moves past Python 3.14 needs
  `tests/test_locks.py` extended first.
- Writing the build, the smoke test and the release verification is more CI than a docs-only option.
- Option B is unusual for an MCP server: no major peer ships deb or rpm.

### Neutral

- Kubernetes goes through the `bunkerweb-helm` chart only; `deploy/kubernetes/` is removed. Read-only
  mode and the log tools there need the chart's new `mcp.extraEnvs`, `mcp.volumes` and
  `mcp.volumeMounts`, which wait for a chart release.
- The registry is in preview; a registry failure holds the draft like any other publish step.

## Notes

- **Peer evidence (2026-11-27).** No major MCP server ships deb or rpm: github-mcp-server,
  mcp-grafana and kubernetes-mcp-server have none in their latest release assets. Small community
  servers do (opsmcp, linux-mcp-daemon), as release assets for amd64 and arm64 with the unit
  installed but not enabled. Every peer with a stdio mode ships on PyPI or npm, and the infrastructure
  peers list themselves in the MCP Registry. Python services packaged for Linux split into two
  approaches: Synapse (dh-virtualenv) and Odoo use the distribution Python, while Salt bundles its own
  interpreter. B keeps the distribution Python. CrowdSec, Synapse, Salt and Odoo all install from a
  signed repository.
- **Follow-ups (cards, not this change):** BW-2566 apt and dnf repository with GPG signing, one
  distribution-agnostic suite; BW-2567 Docker MCP Catalog submission; BW-2568 `.mcpb` bundle.
- Related: [ADR 0006](0006-tool-effects-and-read-only-mode.md) (read-only mode, the Linux default).
- User setup before the first tag: a PyPI trusted publisher for workflow `release.yml` and
  environment `pypi`, a `pypi` GitHub environment, and the registry's GitHub OIDC login for the
  `bunkerity` namespace. The manual fallback is in [AGENTS.md](../../AGENTS.md#releasing).
- See [docs/integrations.md](../integrations.md) for the install steps.
