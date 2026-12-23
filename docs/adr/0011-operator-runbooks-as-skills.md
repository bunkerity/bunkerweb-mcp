# 11. Operator runbooks as skills

Date: 2026-12-23

## Status

Accepted

## Context

Operators have their own procedures: how to unban a client, who approves a change, which services
must stay in detect mode. The server already serves the 13 bundled skills, and the SDK now answers
the skills protocol (ADR 0010). The same channel can carry the operator's runbooks. Those files come
from outside the package, so the loader must refuse what it cannot serve safely.

## Options Considered

- **The SDK's skill catalog reads the folders**
  - Advantages: deletes more of our code.
  - Disadvantages: loses checks. Above 512 files or 16 MiB it only warns, it accepts binary files, it
    serves nested skills, and it silently skips a folder without `SKILL.md`. Adding those checks back
    costs what the deletion saves.
- **Skip the invalid runbooks and serve the rest**
  - Advantages: one bad file does not stop the server.
  - Disadvantages: the operator believes the AI follows a runbook that it never got.
- **Keep our loader and stop the start on any invalid runbook** (chosen)
  - Advantages: a broken folder is seen at once; the bundled and operator skills share one loader,
    with the same digests and limits.
  - Disadvantages: one mistake in one runbook keeps the whole server down.

## Decision

`MCP_SKILLS_PATH` names a folder with one sub-folder per skill, each with a `SKILL.md`. Each skill is
served as `skill://<name>/`, through the same resources and skills extension as the bundled ones.
Unset or empty changes nothing. `MCP_ENABLE_SKILLS=false` turns runbooks off too, and then the folder
is not read. `skill_catalog.load_operator_skills` reads it, so `skill_catalog` stays the only code
that reads and hashes skill files.

### Refusal rules

The server does not start, and the message begins with `MCP_SKILLS_PATH`, when:

- the folder is missing, is not a folder, or holds no skill folder;
- a skill folder has no `SKILL.md`;
- a `SKILL.md` has no valid frontmatter, a name that is invalid or differs from its folder, or a
  description outside 1 to 1,024 characters;
- a skill uses the name of a bundled skill;
- a skill holds more than 512 files or more than 16 MiB;
- a file is not UTF-8 text, or a file name is not UTF-8;
- a file or sub-folder cannot be read, is a broken link or is not a regular file;
- a link leaves the folder;
- a skill holds a linked folder.

Names that start with a dot are ignored, and so are plain files next to the skill folders.

Links are accepted while they resolve inside the folder, because Kubernetes ConfigMap mounts are made
of such links. The bundled tree still refuses every link. Each path is resolved, checked and read in
one walk, from the resolved path, so the server never serves a file that it did not check.

## Consequences

### Positive

- Operators give the AI their own procedures with a folder and one setting.
- The server instructions say that these runbooks come first when they cover the task.

### Negative

- Runbooks are read once. Every change needs a restart.
- A ConfigMap that changes during startup can fail the start, or load some skills from the old
  version and some from the new one. Each digest still matches the bytes served, and a restart fixes
  the mix.
- Runbooks are not redacted, and whoever can write to the folder can instruct the AI. See
  [docs/security.md](../security.md#operator-runbooks).

### Neutral

- With one ConfigMap per skill, files stay flat: an `items` path with a sub-folder becomes a linked
  folder, which is refused. With one ConfigMap as the whole folder, `items` paths such as
  `acme-unban/references/a.md` work, because only the top-level names are links.

## Notes

- Related: ADR 0010 (skills extension), ADR 0005 (secret redaction).
- Installation steps: [docs/integrations.md](../integrations.md#your-own-runbooks).
