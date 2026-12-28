# Repository Guidelines

This is the only agent guide for the repository. `CLAUDE.md` imports it; edit this file, not
`CLAUDE.md`. It is for people and agents who change this code. To operate a BunkerWeb
deployment through the server, read the bundled `bunkerweb` skill
(`skill://bunkerweb/bunkerweb/SKILL.md`) instead.

## What this repository is

An MCP server that wraps the BunkerWeb API. It runs as a FastAPI app with a streamable HTTP
MCP endpoint, or as a stdio server (`bunkerweb-mcp` console script). It holds no BunkerWeb
state: a tool call becomes a REST call to the API at `BUNKERWEB_BASE_URL` (default
`http://localhost:8888`), and BunkerWeb applies the change itself. The client retries
transient errors with backoff for `GET` and `POST /auth`; any other request is retried only when
it never reached BunkerWeb (`_is_retryable`), so a write is not sent twice. A 5xx or a transport
error reaches the handlers as `BunkerWebError` (`status`, or `unanswered`), and a failed write tool
clears the cache. Three exceptions:

- Reads of services, instances, global config and bans come from an in-memory cache
  (`cache.py`, TTL 30 s to 10 min) while `CACHE_ENABLED` is true, its default.
- `list_logs` and `read_log` read local files under `BUNKERWEB_LOGS_PATH`
  (`tools/log_handlers.py`) and make no API call.
- `search_bunkerweb_docs` calls the separate search service (`search_client.py`).

## Project Structure & Module Organization

Application code uses a `src/` layout under `src/bunkerweb_mcp/`:

- `main.py` builds the FastAPI app: MCP at `/mcp`, plus `/tools`, `/rpc`, `/ws`, `/metrics`,
  `/health` and `/ready`. `cli.py` is the stdio entry point.
- `mcp_adapter.py` registers tools, prompts and resources on the MCP server.
- `client.py` is the async HTTPX client for the BunkerWeb API.
- `auth.py` turns request headers into a `Caller` (static tokens, then OIDC), or refuses.
  `oidc.py` checks the provider's access tokens. `confirm.py` builds the questions of the
  confirmations.
- `tools/` holds the handlers (`*_handlers.py`), the Pydantic parameter models (`params.py`),
  the registry (`registry.py`, where `TOOL_DESCRIPTIONS` and `TOOL_EFFECTS` list every tool) and
  the list-tool pages (`paging.py`).
- `config.py` holds the `Settings` class; `.env.example` documents each variable.
- `skill_catalog.py` reads and checks the bundled skills and the operator's runbooks.
- `search_client.py`, `prompt_catalog.py`, `cache.py`, `rate_limiter.py`,
  `metrics.py` and `tracing.py` support the above.
- `data/tool_prompts.json` holds the per-tool prompts; `data/skills/` holds the vendored skills.

Tests live in `tests/` as `test_*.py` modules. Docs and ADRs are in `docs/`; deployment assets
are in `deploy/` and the root Compose files; n8n examples are in `n8n-workflows/`.

## What the server exposes

- **Tools** (36 by default, from `TOOL_DESCRIPTIONS`; 37 with `search_bunkerweb_docs`): core
  (`create_api_token`, `ping_api`, `diagnose_bunkerweb`), instances, bans, services, global config,
  custom configs, plugins, cache and jobs. All names follow `verb_noun` (ADR 0007). `list_logs` and
  `read_log` register only when `BUNKERWEB_LOGS_PATH` is set. `search_bunkerweb_docs`
  registers only when `SEARCH_MODE=remote`.
- **Paged lists**: `list_services`, `list_bans`, `list_jobs` and `list_cache_files` return one page
  (`tools/paging.py`). `limit` (1 to 1000; default 100, `list_jobs` 20, `list_cache_files` with
  `with_data` 10) and `offset` go in; `total`, `returned`, `next_offset` (null on the last page)
  and `note` come out. Pages are cut after the cache. The `bans://active` and `logs://jobs`
  resources wrap their call in `unbounded()` and stay complete. Every transport (`/rpc`, `/ws`,
  `/tools`) shares the same params models.
- **Tool meta**: each tool has a `title`, annotations and `_meta` from its `ToolEffect`
  (`registry.py`): `needs_approval` sets `anthropic/requiresUserInteraction` on eight write tools,
  `max_result_chars` sets `anthropic/maxResultSizeChars` (100,000 on `get_global_config` and
  `get_service`), `idempotent` and `open_world` feed the annotations. Both `anthropic/*` keys are
  client hints. A tool failure gets one static `Hint:` sentence from its HTTP status
  (`_steering_hint` in `mcp_adapter.py`), which survives redaction.
- **Per caller**: `_CallerMiddleware` in `mcp_adapter.py` removes write tools from `tools/list` for
  a reader. It only hides; `guard_writes` refuses.
- **Confirmations**: with `MCP_CONFIRM_DESTRUCTIVE=true` (default `false`), `delete_service`,
  `delete_instances`, `delete_configs`, `uninstall_plugin`, `stop_instances` and
  `delete_cache_files` ask a person first, only on protocol 2026-07-28 or later with form
  support. An accepted answer works once per process (`_SingleUseCodec`). `confirm.py` compares
  names as the BunkerWeb API does: change it together with a delete handler or an upstream rule.
  Several workers need `MCP_STATE_KEY` (ADR 0014). It is not a security control.
- **Server instructions**: `_build_instructions` in `mcp_adapter.py` builds a routing guide of at
  most 4,096 characters (tool groups, paging rule, write or read-only paragraph, skills entry
  point). Tests pin its content; the list methods carry a 5-minute private cache hint.
- **Resources**: `config://global`, `logs://jobs`, `bans://active`, `instances://status`
  (JSON), and `skill://bunkerweb/<skill>/<path>` for the vendored skills when
  `MCP_ENABLE_SKILLS=true`.
- **Skills extension**: with the same switch, `mcp_adapter.py` passes the SDK's
  `mcp.extensions.skills` `Skills(list_skills=..., get_skill=...)` to `MCPServer`, which advertises
  `io.modelcontextprotocol/skills` on every protocol version (ADR 0010). It serves the same files as
  the resources and owns no file reading or hashing: digests come from `skill_catalog`. The wire
  tests in `tests/test_skills_extension.py` guard SDK bumps.
- **Operator runbooks**: `MCP_SKILLS_PATH` adds a folder of operator skills, served as
  `skill://<name>/` next to the bundled ones, unredacted, read once at startup. A bad folder or a
  bundled name stops the start; `MCP_ENABLE_SKILLS=false` turns them off (ADR 0011).
- **Prompts**: one per tool that has text in `data/tool_prompts.json`; override the file with
  `BUNKERWEB_PROMPT_CATALOG`.
- **Search**: `search_bunkerweb_docs` calls an external search service at `SEARCH_API_URL`
  (see `docs/adr/0002-externalize-search-service.md`). The server holds no index or model.

New tool: add the handler and `Params` model under `tools/`, register it in `registry.py`
(entry in `_registry`, `TOOL_DESCRIPTIONS` and `TOOL_EFFECTS`; a tool missing from `TOOL_EFFECTS`
counts as a destructive write, so readers cannot call it), and cover it in `tests/`.

Metrics and log: `record_tool_call` (`metrics.py`) is the only place that counts and logs a
finished call: one `mcp_tool_calls_total` count and one `tool_call` log line, with the outcome
`success`, `validation_error`, `execution_error`, `forbidden` or `declined`.
`count_tool_calls` wraps every registry handler and the search tool and calls it, with
`guard_writes` inside, so that a refusal is counted. The places that refuse arguments before the
handler (`Tools.get_tool`, `tool_callable`, the SDK tool branch of `/rpc`) call it with
`validation_error`, and `_CallerMiddleware.on_call_tool` does so for the calls that the SDK's own
schema check refuses. Add no other tool counter, and no caller label.

## Authentication & Configuration

Settings come from environment variables or `.env` (`config.py`; copy `.env.example`).
Secrets are `SecretStr` and masked in logs; read them through the `get_*` accessors and never
log the result. Beware two defaults: `config.py` defaults `SEARCH_MODE` to `remote`
(`SEARCH_API_URL=http://localhost:8000`), the Dockerfile sets the same, and `.env.example` and
the Compose files set `disabled`.

The HTTP server fails closed (ADR 0009, ADR 0012). A **credential** is the full token
(`BUNKERWEB_WEBSOCKET_TOKEN`), the read token (`MCP_READ_TOKEN`) or OIDC (`MCP_OIDC_ISSUER`).
`create_app` refuses to start when writes are enabled and there is no credential, unless
`MCP_READ_ONLY=true` or `MCP_ALLOW_UNAUTHENTICATED=true` (both start with a warning).
`BUNKERWEB_LOGS_PATH` always needs a credential. A configured credential is always enforced.
`main.py` builds `app = create_app()` at import, so `tests/conftest.py` sets the override while it
imports the module; a test that builds an app with no credential and writes on needs
`MCP_ALLOW_UNAUTHENTICATED=true` too. Stdio (`cli.py`) is unaffected.

| Endpoint | Credential (when configured) | Host/Origin | Refusal |
| --- | --- | --- | --- |
| `/mcp/` | `Authorization: Bearer`; `x-mcp-token` deprecated, static only | SDK check | `401` (with OIDC also `403`, `503`), then `421`/`403` |
| `/rpc` | `Authorization: Bearer`; `x-mcp-token` deprecated, static only | yes | `421`/`403`, `401` (with OIDC also `403`, `503`), `415` unless `application/json`; `403` for a write by a reader |
| `/ws` | `Authorization: Bearer`; `?token=` deprecated, static only; no `x-mcp-token` | yes | `ws.close(1008)` before `accept`; clients see HTTP `403`. A reader's write gets the code `forbidden`. Closes when the OIDC token expires |
| `/tools` | none | yes | `421`/`403` |
| `/.well-known/oauth-protected-resource` | none; exists with OIDC only | no | `404` |
| `/health`, `/ready`, `/metrics` | none | no | none |

With `RATE_LIMIT_ENABLED=true`, `/mcp/` and `/rpc` count a request after the credential check (on
`/rpc` after Host/Origin too), refused and accepted requests apart, so strangers cannot lock out a
caller with a credential; a full counter answers `429` instead.

`Authenticator` (`auth.py`) compares every presented value with every static token (constant time,
bytes) and tries OIDC last, for `Authorization: Bearer` only. Static tokens are read once at
startup. Each endpoint sets the caller with `as_caller`; `guard_writes` (`tools/registry.py`) reads
it. In the HTTP server a missing caller cannot write (`Tools(require_caller=True)`). `_build_oidc`
in `main.py` refuses a half-finished OIDC configuration at startup and publishes `resource` without
a final slash (ADR 0013).

One `TransportSecuritySettings` feeds the SDK `/mcp` app and a `TransportSecurityMiddleware` reused
for `/rpc`, `/ws` and `/tools`; `MCP_ENABLE_DNS_REBINDING_PROTECTION=false` turns both checks off.
`BUNKERWEB_API_TOKEN` or Basic credentials authenticate the server to BunkerWeb, not clients to the
server; a bearer token wins over Basic. No user token is passed on to BunkerWeb. Permissions are
read, or read and write. `MCP_READ_ONLY` (default `false`) keeps only read tools on every transport
and wins over every caller; it also removes `create_api_token`, which returns a credential. With
writes enabled, several tools change or delete BunkerWeb state (`delete_service`, `stop_instances`,
`install_plugins`, `unban_ips`, ...). Keep that in mind when adding tools or changing
authentication. `anthropic/requiresUserInteraction` on eight write tools and the confirmations are
not server controls.

`BUNKERWEB_REDACT_SECRETS` masks by setting name in registry tool results and withholds upstream error details; logs, custom config text, operator runbooks and docs search are outside it (`docs/security.md`, "Secret Redaction"). Build any API path from `client._segment`, never a raw f-string.

`read_log` masks the credentials for this server whatever that setting says (`_mask_credentials`, `tools/log_handlers.py`).
Below `DEBUG`, `configure_logging` holds `httpx` and `mcp.server.mcpserver.server` at `WARNING`, and `hpack` stays at `INFO` or above at every level: keep it so, their lines hold arguments or the API token.

## Build, Test, and Development Commands

Use Python 3.11 or newer:

```bash
python -m venv .venv
source .venv/bin/activate
pip install --require-hashes --no-deps -r requirements-build.txt
pip install --require-hashes --no-deps -r requirements-dev.txt
pip install --no-deps --no-build-isolation -e .
```

Run `pytest` for the full suite and coverage. Use `ruff check src/ tests/ scripts/` to lint,
`ruff format --check src/ tests/ scripts/` to verify formatting, and `mypy src/ --strict` for
type checking. Start locally with
`uvicorn bunkerweb_mcp.main:app --reload --port 8080`, or run the container stack with
`docker compose up --build`. `scripts/check-all.sh` only checks and never reformats or fixes
source files: it runs `pytest tests/`, `ruff format --check src/bunkerweb_mcp/`,
`ruff check src/bunkerweb_mcp/` and `mypy src/ --strict`, and stops at the first failure
(`set -e`). It does not lint `tests/` or `scripts/`; run the `ruff` commands above for those.

### Refreshing the lock files

Each lock has a source file with exact pins: `requirements-build.in` -> `requirements-build.txt`,
`requirements.in` -> `requirements.txt` and `requirements-dev.in` (which starts with
`-r requirements.in`) -> `requirements-dev.txt`. The locks are hash-pinned and generated with
uv. Edit the `.in` file (and keep the `pyproject.toml` ranges compatible), then re-run the three
commands; never hand-edit a `.txt` lock:

```bash
uv pip compile --universal --python-version=3.11 --generate-hashes requirements-build.in --output-file=requirements-build.txt
uv pip compile --universal --python-version=3.11 --generate-hashes requirements.in --output-file=requirements.txt
uv pip compile --universal --python-version=3.11 --generate-hashes --constraint=requirements.txt requirements-dev.in --output-file=requirements-dev.txt
```

A package that is both a dev pin and a runtime lock entry is pinned once, in `requirements.in`
(today `asgiref`: transitive at runtime, imported by `tests/asgi.py`). Renovate regenerates the
locks one package file at a time (`requirements.in` first, then `requirements-dev.in`, then
`requirements-build.in`) and compiles the dev lock against whatever `requirements.txt` holds at
that moment. A second exact pin of the same package in `requirements-dev.in` cannot resolve
against the runtime lock after any bump or lock maintenance. `tests/test_locks.py` checks the dev
extra of `pyproject.toml` against both `.in` files for that reason.

Bump one package with `--upgrade-package <name>` on each command that locks it. Run them with the
uv pinned in `requirements-build.in` (`uvx uv@<version> pip compile ...` works), seeded from the
current locks: without an upgrade flag only the header changes.

The Renovate GitHub app opens the dependency PRs (`renovate.json`, on top of the org preset
`github>bunkerity/renovate-config`). Its `pip-compile` manager regenerates the locks itself by
re-running the command in each lock's header, so the header keeps the `=` forms above: Renovate
rejects an option whose argument follows a space, and rejects `-o`. `constraints.uv` in
`renovate.json` is the uv Renovate runs and must equal the `uv` pin in `requirements-build.in`
(`tests/test_locks.py` fails otherwise). A `customManagers` regex entry tracks `constraints.uv` as
PyPI `uv`, and a package rule groups both `uv` updates as `renovate/uv`, out of the `python` group,
so one PR bumps the two pins and the lock together. A PR that touches `requirements*.txt` must
show only pin and hash changes, never a changed header or a dropped `pip` or `setuptools` pin. CI (`tests/test_locks.py` on 3.11–3.14, plus the arm64 image build) is
the backstop.

`mcp` is the one package that `pyproject.toml` pins exactly (`mcp==2.4.1`), and Renovate does not
manage that file, so `renovate.json` keeps `mcp` out of the weekly `python` group and holds its PR
until someone approves it on the Renovate dashboard. When a maintainer approves an `mcp` PR, they
bump `mcp==` in `pyproject.toml` on that branch, fix whatever the wire tests in
`tests/test_skills_extension.py` report, and merge it only once `tests/test_locks.py` passes.

## Coding Style & Naming Conventions

Use four-space indentation, Python 3.11 type syntax, and explicit return types. Ruff
enforces 100-character formatting, import order, naming, pyupgrade, and bugbear rules.
Use `snake_case` for modules, functions, and variables; `PascalCase` for classes and
Pydantic models; and `UPPER_SNAKE_CASE` for constants and environment variables. New
tool handlers need Google-style docstrings and should reuse shared parameter and
schema helpers.

## Testing Guidelines

Pytest runs with asyncio support and an 80% coverage floor. Name tests
`test_<behavior>` and mark async tests appropriately. Mock BunkerWeb and network calls;
cover success, validation, authentication, and upstream-failure paths for changed
handlers. Run a focused test first, for example `pytest tests/test_client.py -q`, then
the full suite. `tests/test_n8n_workflows.py` runs the Code nodes of the n8n workflows under
`node` (skipped when `node` is not on `PATH`).

## Commit & Pull Request Guidelines

Recent history uses short, imperative subjects, usually with a Conventional Commits prefix
(`fix:`, `feat:`, `ci:`, `chore:`, `build(deps):`); the prefix is not enforced. Keep each
commit scoped. PRs should explain behavior and risk, link the issue when applicable, list
verification commands, and note configuration or ADR changes. Include screenshots only when
dashboards or n8n workflows change. `pre-commit run --all-files` checks YAML/TOML, file
hygiene, and Ruff.

### Releasing

A release is a version bump, green CI on that commit (`release.yml` runs no tests), a full manual
run of the package matrix on it, then an annotated tag `v<version>`. The tag push runs
`.github/workflows/release.yml`.

1. **Bump the version in two files.** `__version__` in `src/bunkerweb_mcp/__init__.py`, and in
   `server.json` the top-level `version`, each `packages[].version` and the tag of the `oci`
   `identifier`. `scripts/check_release_version.py` fails the run before anything is published
   unless the tag, `__version__`, the built wheel's `METADATA` and every `server.json` field agree.
2. **Run the full package matrix by hand on the bump commit, before tagging.** CI builds only
   ubuntu-noble and rhel-8 on amd64, so push the commit and run
   `gh workflow run packages.yml -f version=<version>` (it has a `workflow_dispatch` trigger with
   the same `version` and `targets` inputs as the `workflow_call` one; empty `targets` is all 22).
   Tag only once all 22 targets build and upload their `pkg-<distro>-<arch>-<version>` artifacts.
3. **The workflow builds and retains everything first.** `python-dist` (wheel and sdist),
   `packages.yml` (the 22 deb and rpm files), and `image-build` (the multi-arch image, pushed by
   digest with no tag). `attest` signs the packages and Python files, and `draft-release` first
   checks that its assets are exactly the 22 packages, one wheel and one sdist (anything else
   fails the job), then creates a **draft** Release holding them, `SHA256SUMS` and
   `image-digest.txt`. `registry-precheck` (read-only, no secrets, runs beside `draft-release`)
   calls `scripts/check_registry.py` on `server.json`, the retained wheel and sdist and the
   retained image digest, and fails the run before anything is published when the MCP Registry
   would refuse them. The registry applies its package rules only at publish time and
   `mcp-publisher validate` skips them, so the script mirrors the rules that need no call to the
   registry, from `oci.go`, `pypi.go` and `mcpname.go` at the pinned `mcp-publisher` tag. When the
   registry changes a rule, update the script, `tests/test_check_registry.py` and the pinned
   `mcp-publisher` together. By hand against a published release:
   `python scripts/check_registry.py server.json --dist <dir> --image <repo>@sha256:<digest>`.
4. **Then it publishes, each step after the one before:** `image-publish`, which waits for
   `registry-precheck`, tags the retained digest. It runs one at a time (`concurrency`, no cancel),
   and `scripts/image_tags.py` decides the tags from the repository's git tags: `<version>`
   always, `<major>.<minor>` only when this is the highest stable `vX.Y.Z` in its minor, `<major>`
   only when it is the highest in its major, `latest` only when it is the highest overall, so
   re-running an old release never moves them back. A pre-release gets only its own tag. Then
   `pypi` uploads with `skip-existing`, `pypi-verify` checks PyPI serves exactly the retained wheel
   and sdist, `registry` publishes `server.json` with a pinned `mcp-publisher`.
5. **`finalize` undrafts last.** It downloads the draft's assets and runs
   `scripts/verify_release.py`: the draft holds exactly the 22 packages, wheel, sdist,
   `SHA256SUMS` and `image-digest.txt`, and `SHA256SUMS` lists exactly the 22 packages, wheel and
   sdist; every attestation comes from `release.yml` on `refs/tags/<tag>`; the image tag matches
   `image-digest.txt`; PyPI and the registry serve this version. A failed check leaves the Release
   a draft.

A failed job is re-run from the Actions page ("Re-run failed jobs"), never fixed by cutting a new
tag: the image is re-tagged from the retained digest and never rebuilt, and PyPI files that differ
from the retained build fail `pypi-verify` before the registry. Cut a patch tag only when an
artifact itself is wrong.

If the `registry` job cannot log in with GitHub OIDC for the `bunkerity` namespace, publish by hand
and resume. On a workstation, run `mcp-publisher login github --token <TOKEN>` with an
organisation owner's personal access token (classic `read:org`, or fine-grained `Members: read` on
`bunkerity`), then `mcp-publisher publish` from the repository root. Keep the token on the
workstation. A bare `mcp-publisher login github` grants only the personal namespace. Then run the
Release workflow by hand (Actions, "Run workflow", input `tag`, for example `v0.8.0`): on that
event only `finalize` runs, verifies the draft, and undrafts it.

PyPI needs a trusted publisher for workflow `release.yml` and environment `pypi`; the repository
needs a `pypi` environment.

## Security & Configuration

Copy `.env.example` to `.env`; never commit tokens, passwords, or real endpoint
credentials. Preserve validation and authentication boundaries when adding tools.
Record architectural changes in `docs/adr/`. HTTP deployment guidance is in
`docs/security.md`; metrics, tracing and dashboards are in `docs/OBSERVABILITY.md`.

## Vendored Skills

`src/bunkerweb_mcp/data/skills/` is a byte-for-byte copy of the `skills/` tree of
`bunkerity/bunkerweb-skills`, pinned by the commit in `SKILLS_REF`. Never edit it by hand;
formatters skip it. To bump: `python scripts/sync_skills.py --ref <40-hex sha>`. CI runs
`python scripts/sync_skills.py --check` and fails on any drift. The same catalog feeds the
`skill://` resources, the skills extension and the server instructions, so a bump needs no
other change; the tests compare every manifest digest and size with the bytes `resources/read`
returns.

The `bunkerweb` skill is the operator guide for BunkerWeb itself (configuration, ModSecurity
and CRS, antibot, bans, jobs, troubleshooting, migration); the server's `instructions` point
clients to it. Do not duplicate that guidance in this file.
