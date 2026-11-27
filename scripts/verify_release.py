#!/usr/bin/env python3
"""Check a drafted Release end to end before it is made public.

    python scripts/verify_release.py <tag> <expected-image-digest> <draft-dir>
    python scripts/verify_release.py --inventory <version> <dir>

`<draft-dir>` holds the assets downloaded from the draft Release. Returns 0 only when every
check passes; each failure is printed, and the Release stays a draft. Needs `gh` and
`docker buildx` on PATH and `GH_TOKEN` set. Stdlib only.
"""

from __future__ import annotations

import glob
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import check_pypi_digests

ROOT = Path(__file__).resolve().parent.parent
REPO = "bunkerity/bunkerweb-mcp"
SIGNER_WORKFLOW = f"{REPO}/.github/workflows/release.yml"
IMAGE = "docker.io/bunkerity/bunkerweb-mcp"
REGISTRY_NAME = "io.github.bunkerity/bunkerweb-mcp"
REGISTRY_URL = (
    "https://registry.modelcontextprotocol.io/v0.1/servers/"
    "io.github.bunkerity%2Fbunkerweb-mcp/versions/{version}"
)
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
SUM_LINE_RE = re.compile(r"([0-9a-f]{64}) [ *](.+)")
EXTRA_ASSETS = ("SHA256SUMS", "image-digest.txt")
RPM_ARCH = {"amd64": "x86_64", "arm64": "aarch64"}

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def run_command(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Run `cmd` without a shell and capture its output."""
    return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=300)


def package_names(version: str, root: Path = ROOT) -> list[str]:
    """Return the file name of every deb and rpm a release holds (each distro, both arches)."""
    distros = json.loads((root / "packaging" / "linux" / "distros.json").read_text("utf-8"))
    names = []
    for distro in distros:
        for arch in ("amd64", "arm64"):
            if distro["format"] == "deb":
                names.append(f"bunkerweb-mcp_{version}-1_{distro['name']}_{arch}.deb")
            else:
                names.append(f"bunkerweb-mcp-{version}-1.{distro['name']}.{RPM_ARCH[arch]}.rpm")
    return names


def inventory(
    directory: Path, version: str, extra: tuple[str, ...] = ()
) -> tuple[list[Path], list[str]]:
    """Return the artifacts in `directory`, and what is missing or not allowed there.

    The allowed set is the 22 packages, one wheel and one sdist for `version`, plus the names
    in `extra`. Anything else in `directory` is a problem: it must never ship with the release.
    """
    packages = package_names(version)
    problems = [
        f"missing from the draft: {n}" for n in (*packages, *extra) if not (directory / n).is_file()
    ]
    found = [directory / n for n in packages if (directory / n).is_file()]
    esc = glob.escape(version)
    for kind, pattern in (
        ("wheel", f"bunkerweb_mcp-{esc}-*.whl"),
        ("sdist", f"bunkerweb_mcp-{esc}.tar.gz"),
    ):
        hits = sorted(directory.glob(pattern))
        if len(hits) != 1:
            problems.append(f"expected exactly one {kind} for {version}, found {len(hits)}")
        found += hits
    allowed = {p.name for p in found} | set(extra)
    problems += [
        f"unexpected in the draft: {p.name}"
        for p in sorted(directory.iterdir())
        if p.name not in allowed
    ]
    return found, problems


def check_sums(draft: Path, artifacts: list[Path]) -> list[str]:
    """Compare every artifact with its one record in SHA256SUMS.

    The published instruction is `sha256sum -c`, which checks every line, so a repeated name or a
    line that is not `<64 hex>  <name>` is a problem even when another record for the file is right.
    """
    problems: list[str] = []
    listed: dict[str, str] = {}
    for line in (draft / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        match = SUM_LINE_RE.fullmatch(line)
        if match is None:
            problems.append(f"SHA256SUMS has a malformed line: {line!r}")
            continue
        digest, name = match.groups()
        if name in listed:
            problems.append(f"SHA256SUMS lists {name} more than once")
        listed[name] = digest
    problems += [
        f"SHA256SUMS lists {name}, which is not a release artifact"
        for name in sorted(listed.keys() - {p.name for p in artifacts})
    ]
    for path in artifacts:
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if path.name not in listed:
            problems.append(f"SHA256SUMS does not list {path.name}")
        elif listed[path.name] != actual:
            problems.append(f"{path.name} does not match its SHA256SUMS line")
    return problems


def check_attestations(artifacts: list[Path], tag: str, run: Runner) -> list[str]:
    """Verify each artifact's attestation: signed by release.yml, from the run for `tag`."""
    problems = []
    for path in artifacts:
        done = run(
            [
                "gh",
                "attestation",
                "verify",
                str(path),
                "--repo",
                REPO,
                "--signer-workflow",
                SIGNER_WORKFLOW,
                "--source-ref",
                f"refs/tags/{tag}",
            ]
        )
        if done.returncode != 0:
            problems.append(f"attestation check failed for {path.name}: {done.stderr.strip()}")
    return problems


def check_image(version: str, expected: str, run: Runner) -> list[str]:
    """Check that the version tag on Docker Hub points at the image the release built."""
    done = run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            f"{IMAGE}:{version}",
            "--format",
            "{{.Manifest.Digest}}",
        ]
    )
    got = done.stdout.strip()
    if done.returncode != 0 or got != expected:
        return [f"{IMAGE}:{version} is {got or 'unreadable'}, expected {expected}"]
    return []


def check_registry(version: str, fetch: check_pypi_digests.Fetch) -> list[str]:
    """Check that the MCP registry lists the server at `version`."""
    try:
        server = fetch(REGISTRY_URL.format(version=version))["server"]
        listed = (server["name"], server["version"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"registry has no {REGISTRY_NAME} {version}: {exc}"]
    if listed != (REGISTRY_NAME, version):
        return [f"registry lists {listed}, expected {(REGISTRY_NAME, version)}"]
    return []


def main(
    argv: list[str],
    *,
    run: Runner = run_command,
    fetch: check_pypi_digests.Fetch = check_pypi_digests.fetch_json,
) -> int:
    """Verify the draft; argv is `[tag, expected_image_digest, draft_dir]`.

    `["--inventory", version, dir]` only checks that `dir` holds exactly the expected artifacts,
    before the checksums and the draft Release exist.
    """
    if argv[:1] == ["--inventory"]:
        if len(argv) != 3:
            print("usage: verify_release.py --inventory <version> <dir>", file=sys.stderr)
            return 2
        found, problems = inventory(Path(argv[2]), argv[1])
        if problems:
            print("\n".join(problems), file=sys.stderr)
            return 1
        print(f"{len(found)} artifacts, exactly the expected set")
        return 0
    if len(argv) != 3:
        print("usage: verify_release.py <tag> <image-digest> <draft-dir>", file=sys.stderr)
        return 2
    tag, expected, draft = argv[0], argv[1], Path(argv[2])
    version = tag.removeprefix("v")
    if not DIGEST_RE.fullmatch(expected):
        print(f"expected image digest is not sha256:<64 hex>: {expected!r}", file=sys.stderr)
        return 1

    artifacts, problems = inventory(draft, version, extra=EXTRA_ASSETS)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    if (draft / "image-digest.txt").read_text(encoding="utf-8").strip() != expected:
        problems.append("image-digest.txt differs from the expected digest")
    problems += check_sums(draft, artifacts)
    problems += check_attestations(artifacts, tag, run)
    problems += check_image(version, expected, run)
    if check_pypi_digests.main([version, str(draft)], fetch=fetch, attempts=1) != 0:
        problems.append("PyPI does not serve the draft's wheel and sdist")
    problems += check_registry(version, fetch)

    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    print(f"{tag}: {len(artifacts)} artifacts, image, PyPI and registry all verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
