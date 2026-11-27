#!/usr/bin/env python3
"""Fail unless PyPI serves exactly the wheel and sdist in a directory, byte for byte.

    python scripts/check_pypi_digests.py <version> <dist-dir>

`<dist-dir>` must hold both a wheel and an sdist; a directory with only one of them fails.

`pypa/gh-action-pypi-publish` runs with `skip-existing`, so a re-run after a partial publish
skips files that are already on PyPI. If those differ from the retained build, the registry
must not be published: this compares the (filename, sha256) sets. Stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

PYPI_URL = "https://pypi.org/pypi/bunkerweb-mcp/{version}/json"
MAX_BYTES = 8 * 1024 * 1024

Fetch = Callable[[str], Any]


def fetch_json(url: str) -> Any:
    """Return the parsed JSON body of an https URL.

    Raises:
        ValueError: The URL is not https, or the body is not JSON.
        OSError: The request failed (`urllib.error.URLError` and `HTTPError` are OSErrors).
    """
    if not url.startswith("https://"):
        raise ValueError(f"only https URLs are fetched, got {url!r}")
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read(MAX_BYTES))


def local_digests(dist: Path) -> dict[str, str]:
    """Map filename to sha256 for the wheels and sdists in `dist`."""
    files = sorted(p for p in dist.iterdir() if p.name.endswith((".whl", ".tar.gz")))
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def main(
    argv: list[str],
    *,
    fetch: Fetch = fetch_json,
    sleep: Callable[[float], None] = time.sleep,
    attempts: int = 6,
    delay: float = 10.0,
) -> int:
    """Compare PyPI with `dist`; argv is `[version, dist_dir]`. Returns 0 only on equality.

    A file PyPI does not list yet, or a failed request, is retried (PyPI's JSON lags a fresh
    upload). A wrong digest or an unexpected file fails at once.
    """
    if len(argv) != 2:
        print("usage: check_pypi_digests.py <version> <dist-dir>", file=sys.stderr)
        return 2
    version, dist = argv[0], Path(argv[1])
    local = local_digests(dist)
    if not any(n.endswith(".whl") for n in local) or not any(n.endswith(".tar.gz") for n in local):
        print(f"{dist} must hold a wheel and an sdist, found {sorted(local)}", file=sys.stderr)
        return 1

    for attempt in range(attempts):
        try:
            data = fetch(PYPI_URL.format(version=version))
            remote = {u["filename"]: u["digests"]["sha256"] for u in data["urls"]}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"PyPI lookup failed: {exc}", file=sys.stderr)
            remote = {}
        wrong = [
            f"{n}: PyPI {remote[n]}, build {h}" for n, h in local.items() if remote.get(n, h) != h
        ]
        wrong += [f"unexpected on PyPI: {n}" for n in remote if n not in local]
        if wrong:
            print("\n".join(wrong), file=sys.stderr)
            return 1
        missing = [n for n in local if n not in remote]
        if not missing:
            print(f"PyPI serves exactly the {len(local)} files built for {version}")
            return 0
        print(f"not on PyPI yet: {', '.join(missing)}", file=sys.stderr)
        if attempt + 1 < attempts:
            sleep(delay)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
