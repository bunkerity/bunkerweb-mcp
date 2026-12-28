# 10. Skills extension before the SDK release

Date: 2026-11-27

## Status

Accepted

## Outcome (2026-12-23)

The swap is done, with `mcp` 2.4.1. The SDK ships the extension as `mcp.extensions.skills`, not
`mcp.server.skills`. `skills_extension.py` is deleted and `mcp_adapter.py` passes the SDK's `Skills`
handlers that answer from `skill_catalog`. The tripwire test stayed silent because it looked for the
module name `mcp.server.skills`, which the release does not have. Both tripwire tests are removed;
the wire tests in `tests/test_skills_extension.py` guard SDK bumps now.

Two behaviours differ from the text below: the extension is now advertised on 2025-11-25 and older
too, and the cache scope is `private`, because the list can hold an operator's runbooks
([ADR 0011](0011-operator-runbooks-as-skills.md)). `resources/directory/read` stays off.

The rest of this record is kept as written.

## Context

The server already serves its 13 vendored skills (`skill_catalog.py`) as `skill://bunkerweb/...`
resources. SEP-2640 adds the discovery layer hosts use: the `io.modelcontextprotocol/skills` extension, with two
methods, `skills/list` and `skills/get`, that return a manifest (`uri`, `frontmatter`, and per file `uri`,
`digest`, `size`). Claude Code 2.1.332 loads skills from MCP servers through those two methods. Plain resources
are not enough for it.

The Python SDK pinned here, `mcp` 2.3.0, has no `mcp.server.skills` and no `mcp.shared.skills`. SDK `main` has
both (`Skills` extension class plus wire models). A feasibility probe on 2026-11-27 showed that 2.3.0's public
`Extension` and `MethodBinding` API (`mcp/server/extension.py`) is enough to serve the SEP shape: a prototype
passed 97 mechanical SEP checks, and every digest and size matched the bytes read back through `resources/read`
(59 files, 0 mismatches). The earlier decision to wait for the SDK release (BW-284) was superseded the same day.

## Options Considered

- **Wait for the SDK release** (the earlier decision)
  - Advantages: no own code, no swap.
  - Disadvantages: no release date; Claude Code cannot load the skills until then.
- **Pin SDK `main`**
  - Advantages: the real implementation today.
  - Disadvantages: an unreleased commit under a hash-locked, reproducible build; `main` moves (the SDK itself
    carries `TODO(L54)` and `TODO(L56)` notes on this surface); it would drag unrelated unreleased changes into
    a release.
- **Rewrite the server in Rust or TypeScript** to use an SDK that already ships Skills
  - Advantages: none that the SDK release will not give for free.
  - Disadvantages: discards a working, tested server and its packaging for one missing extension.
- **Ship our own extension module on 2.3.0, shaped like SDK `main`** (chosen)
  - Advantages: small (one module), public API only, reuses `skill_catalog` for hashing and reading, swappable.
  - Disadvantages: a temporary copy of SDK code to retire, and a dependency on 2.3.0 extension internals.

## Decision

Ship `src/bunkerweb_mcp/skills_extension.py`: `BunkerWebSkills(Extension)` with
`identifier = "io.modelcontextprotocol/skills"`, empty `settings()`, and `skills/list` and `skills/get` bound
with `MethodBinding` on every wire version, as SDK `main` does. Wire details:

- `ttlMs` (default 300 000), `cacheScope: "public"` and `resultType` are sent on 2026-07-28 and later only. On
  a legacy wire they are stripped, because the runner does not sieve extension results.
- An unknown or malformed URI, or a missing `uri`, answers `-32602`.
- `resources/directory/read` and the `directoryRead` setting are not served (optional in the SEP).
- The module adds no hashing or file reading; digests and sizes come from `skill_catalog.load_skills()`.

`mcp_adapter.py` wires it in as `MCPServer(extensions=[BunkerWebSkills(skills)])` when `MCP_ENABLE_SKILLS` is
true; `tests/test_skills_wiring.py` covers the wiring.

### Swap plan

At the next SDK release that ships `mcp.server.skills`:

1. Delete `skills_extension.py` and its tests. Build `Skills(list_skills=..., get_skill=...)` in `mcp_adapter.py`
   from the same catalog, with handlers that return the SDK's `ListSkillsResult` and `GetSkillResult`.
2. Keep the wire-level tests that compare manifests with `resources/read` bytes; they test behaviour, not our module.
3. Re-run the probe checks (shape, legacy strip, `-32602`). Decide then whether to serve `directoryRead`.

Two tripwire tests make the swap hard to miss. One fails when `mcp.server.skills` becomes importable, with the
message "SDK ships Skills: replace skills_extension, BW-284". The other fails when the 2.3.0 `Extension` or
`MethodBinding` signatures this module relies on change.

## Consequences

### Positive

- Claude Code loads the bundled skills through its native mechanism: the module is wired in and
  advertised whenever `MCP_ENABLE_SKILLS` is true.
- The legacy `skill://` resources stay untouched, so handshake-era clients keep working.
- Retiring the module is a deletion plus one SDK constructor call.

### Negative

- Own copies of the wire models (`Skill`, `SkillResource`, list and get params and results) until the swap.
  Mitigation: the tripwires and the shape checks in the tests.
- A later 2.3.x could start rejecting extension results when the client did not declare the extension in
  `_meta.clientCapabilities.extensions` (`TODO(L56)` in the SDK runner). The probe sent empty
  `clientCapabilities` and was served. Mitigation: the signature tripwire and the wire tests run on every SDK bump.

### Neutral

- The skills are discoverable only on protocol 2026-07-28 and later. The 2025-11-25 `initialize` result has no
  `capabilities.extensions` field, so a handshake-only client cannot see the extension, though it can still call
  the methods. This matches the SEP.

## Notes

### Claude Code host requirements

- The host must speak 2026-07-28 to the server (`server/discover`), call `skills/list` and `skills/get`, and read
  the files through `resources/read`. Claude Code 2.1.332 is the version this was built against.
- What Claude Code declares in `clientCapabilities.extensions` has not been observed.

### Not verified

Native skill discovery in Claude Code, on a Team login or any other, was not verified. The probe covered the
wire only (raw HTTP and the SDK client over stdio). One live run of Claude Code against the server remains to do.

Update, 2026-12-23: one live run with Claude Code 2.1.357 against 0.9.0. It read a bundled skill and an
operator's runbook as MCP resources. Its `/skills` list did not show the server's skills, so native discovery,
listed above as a positive consequence, was not seen to work.

### References

- SEP-2640: https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2640
- SDK `main`: `src/mcp/server/skills.py`, `src/mcp/shared/skills.py`
- Kaneo BW-284 (SDK swap)
- Related: ADR 0001 (FastMCP SDK), ADR 0007 (verb_noun tool names)
