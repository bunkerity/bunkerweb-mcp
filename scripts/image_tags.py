#!/usr/bin/env python3
"""Print the Docker tags a release may set, one per line.

    python scripts/image_tags.py <version>

The version tag is always set. `<major>.<minor>`, `<major>` and `latest` move only when this
version is the highest stable `vX.Y.Z` git tag in its minor, in its major and overall, so
re-running an old release never moves them backwards. A pre-release gets only its own tag.
Versions compare as numbers (0.10.0 is higher than 0.9.0). Stdlib only.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable, Iterable

STABLE_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

Version = tuple[int, int, int]


def _parse(tag: str) -> Version | None:
    match = STABLE_RE.fullmatch(tag)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def image_tags(version: str, git_tags: Iterable[str]) -> list[str]:
    """Return the Docker tags to set for `version`, given every git tag of the repository."""
    current = _parse(version)
    if current is None:
        return [version]
    stable = {v for t in git_tags if (v := _parse(t))} | {current}
    major, minor, _ = current
    tags = [version]
    if current >= max(v for v in stable if v[:2] == (major, minor)):
        tags.append(f"{major}.{minor}")
    if current >= max(v for v in stable if v[0] == major):
        tags.append(str(major))
    if current >= max(stable):
        tags.append("latest")
    return tags


def git_tags() -> list[str]:
    """Return every `v*` tag of the checkout (needs a full fetch, `fetch-depth: 0`)."""
    done = subprocess.run(
        ["git", "tag", "--list", "v*"], capture_output=True, text=True, check=True, timeout=60
    )
    return done.stdout.split()


def main(argv: list[str], *, list_tags: Callable[[], list[str]] = git_tags) -> int:
    """Print the tags for `argv[0]`, one per line."""
    if len(argv) != 1:
        print("usage: image_tags.py <version>", file=sys.stderr)
        return 2
    print("\n".join(image_tags(argv[0], list_tags())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
