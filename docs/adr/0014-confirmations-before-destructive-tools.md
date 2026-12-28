# 14. Confirmations before destructive tools

Date: 2026-12-23

## Status

Accepted

## Context

A destructive call can hit the wrong target. The hint `anthropic/requiresUserInteraction` makes some
clients ask first, but their question does not say what will be lost. MCP protocol 2026-07-28 lets
the server ask the person a question in a form.

## Options Considered

- **The server asks, off by default** (chosen)
  - Advantages: the question shows a preview. Nothing changes for operators who do not turn it on.
  - Disadvantages: operators have to know about it.
- **The server asks, on by default**
  - Advantages: protection without a setting.
  - Disadvantages: Claude Code already asks before five of these tools, so a person would answer
    twice, and an unattended client that declares forms could stop at the question.
- **Refuse clients that cannot answer**
  - Advantages: no destructive call without a question.
  - Disadvantages: it breaks older clients, `/rpc` and `/ws`, and still trusts the client's answer.

## Decision

`MCP_CONFIRM_DESTRUCTIVE`, default `false`. When it is on, `delete_service`, `delete_instances`,
`delete_configs`, `uninstall_plugin`, `stop_instances` and `delete_cache_files` ask first.

- The question names the target and what goes with it, for example "Delete service a.example? It has
  42 settings and 3 custom configs." If the preview cannot be read, it names the target only.
- The question never denies what the call then does. Names are compared as the BunkerWeb API
  compares them, and a stored name that the database or an older version may also match is named.
  Hidden characters are marked, a single target is shown up to 255 characters, and in a list the
  names that will be acted on come first.
- The server asks only when the connection speaks protocol 2026-07-28 or later and the client
  declared form support. Every other client runs the tool as before. Over stdio the same rule
  applies.
- The permission check comes first. A reader is refused and never sees a preview.
- An answer is bound to the tool, its arguments and the caller, for 10 minutes. If the preview
  changes before the answer arrives, the person is asked again.
- A server process accepts one answer to a question. A second use, or a use after a refused attempt,
  is rejected and runs nothing. The process keeps each used question for 10 minutes.
- A question is not a finished call: no log line and no count. Declining or cancelling changes
  nothing and counts once as `declined`.
- The server protects the pending question with `MCP_STATE_KEY`, or with a random key made at
  start-up. Several workers or replicas need the same `MCP_STATE_KEY`, at least 32 bytes. With
  confirmations on, `WORKERS` above 1 and no key, the server does not start.

## Consequences

### Positive

- A person sees what a delete or a stop will take with it.

### Negative

- It prevents mistakes. It is **not a security control**: a client can say that it has no forms, and
  `/rpc` and `/ws` never ask. Rights come from the caller check
  ([ADR 0012](0012-callers-and-read-token.md)) and `MCP_READ_ONLY`.
- The server cannot count replicas. Set `MCP_STATE_KEY` yourself when you run more than one.
- Used questions are remembered per process: with several workers or replicas, one accepted answer
  can still reach another process within 10 minutes.
- A client that retries after a lost response is refused and has to call the tool again.
- The questions copy BunkerWeb's name rules, which can change between versions.

### Neutral

- The approval hint of ADR 0006 stays.

## Notes

- Code: `confirm.py`.
- Operator guide: [docs/security.md](../security.md#confirmations).
