#!/usr/bin/env python3
"""Fail unless the tag, the code, the built wheel and `server.json` all name one version.

    python scripts/check_release_version.py <tag> <dist-dir>

Run before anything is published. Reads `__version__` as text, so the package need not be
installed. Stdlib only.
"""

from __future__ import annotations

import json
import re
import sys
import zipfile
from email.parser import Parser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.MULTILINE)


def wheel_version(dist: Path) -> str:
    """Return the `Version:` in the METADATA of the single wheel in `dist`."""
    wheels = sorted(dist.glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError(f"expected exactly one wheel in {dist}, found {len(wheels)}")
    with zipfile.ZipFile(wheels[0]) as zf:
        names = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ValueError(f"{wheels[0].name} holds {len(names)} METADATA files")
        version = Parser().parsestr(zf.read(names[0]).decode("utf-8"))["Version"]
    if not version:
        raise ValueError(f"{wheels[0].name} METADATA has no Version")
    return str(version)


def collect_versions(root: Path, dist: Path) -> dict[str, str]:
    """Return every place the version is written, keyed by a description of that place."""
    found: dict[str, str] = {}
    init = (root / "src" / "bunkerweb_mcp" / "__init__.py").read_text(encoding="utf-8")
    match = VERSION_RE.search(init)
    if match is None:
        raise ValueError("no __version__ in src/bunkerweb_mcp/__init__.py")
    found["bunkerweb_mcp.__version__"] = match.group(1)
    found["wheel METADATA"] = wheel_version(dist)
    server = json.loads((root / "server.json").read_text(encoding="utf-8"))
    found["server.json version"] = server["version"]
    for index, pkg in enumerate(server["packages"]):
        label = f"server.json packages[{index}] {pkg['registryType']} package"
        if "version" in pkg:
            found[f"{label} version"] = pkg["version"]
        if pkg["registryType"] == "oci":
            found[f"{label} image tag"] = pkg["identifier"].rsplit("/", 1)[-1].partition(":")[2]
    return found


def main(argv: list[str], *, root: Path = ROOT) -> int:
    """Check `[tag, dist_dir]`; return 0 only when every version equals the tag without `v`."""
    if len(argv) != 2:
        print("usage: check_release_version.py <tag> <dist-dir>", file=sys.stderr)
        return 2
    tag, dist = argv[0], Path(argv[1])
    want = tag.removeprefix("v")
    try:
        found = collect_versions(root, dist)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        print(f"cannot read the release versions: {exc!r}", file=sys.stderr)
        return 1
    bad = {where: got for where, got in found.items() if got != want}
    for where, got in bad.items():
        print(f"{where} is {got!r}, the tag {tag} needs {want!r}", file=sys.stderr)
    if bad:
        return 1
    print(f"{tag}: all {len(found)} version fields agree")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
