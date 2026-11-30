#!/usr/bin/env python3
"""Fail before anything is published when the MCP Registry would refuse the release.

    python scripts/check_registry.py <server.json> [--dist DIR] [--image REF]

The registry runs its package rules only when `mcp-publisher publish` reaches it, and
`mcp-publisher validate` does not run them. This mirrors the ones that need no network access
of the registry's own, so a release fails before the image is tagged, PyPI is uploaded or the
registry is called. Source: `internal/validators/registries/{oci,pypi,mcpname}.go` of
github.com/modelcontextprotocol/registry at the tag `release.yml` pins for `mcp-publisher`.

1. `server.json` package fields, per package type (`oci.go` `ValidateOCI`, `pypi.go`
   `ValidatePyPI`).
2. With `--image <repo>@sha256:<digest>`: its registry and repository equal those of every `oci`
   package, so a `server.json` naming a second image on another registry fails (Docker Hub aliases and the implicit `library/` namespace count as equal; tag and digest
   are not compared), and every platform image of that digest carries the label
   `io.modelcontextprotocol.server.name` equal to the `server.json` name (`oci.go`). The registry
   reads it from linux/amd64 only; every platform is checked here, and linux/amd64 must exist.
   Needs `docker buildx` on PATH and a public image.
3. With `--dist <dir>`: the wheel's `METADATA` and the sdist's `PKG-INFO` carry the `Name` and
   `Version` of the `pypi` package (PEP 503 and PEP 440 normalization) and hold the token
   `mcp-name: <name>` in their description, the text PyPI serves as `info.description`
   (`pypi.go`, `mcpname.go`).

Every failure is printed; the exit code is 0 only when all requested checks pass. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Callable
from email.message import Message
from email.parser import Parser
from pathlib import Path
from typing import Any

LABEL = "io.modelcontextprotocol.server.name"
# The default platform the registry resolves for the label check (go-containerregistry).
REGISTRY_PLATFORM = "linux/amd64"
PYPI_URL = "https://pypi.org"  # model.RegistryURLPyPI, pkg/model/constants.go
# allowedOCIRegistries, plus the *.pkg.dev and *.azurecr.io suffixes of isAllowedRegistry.
OCI_HOSTS = frozenset(
    {
        "docker.io",
        "registry-1.docker.io",
        "index.docker.io",
        "ghcr.io",
        "quay.io",
        "mcr.microsoft.com",
    }
)
OCI_HOST_SUFFIXES = (".pkg.dev", ".azurecr.io")
DEFAULT_HOST = "index.docker.io"  # what go-containerregistry names a reference without a host
DOCKER_HUB_HOSTS = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})
TAG_RE = re.compile(r"[\w][\w.-]{0,127}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}|sha384:[0-9a-f]{96}|sha512:[0-9a-f]{128}")
REPO_RE = re.compile(r"[a-z0-9_./-]+")
HOST_RE = re.compile(r"[A-Za-z0-9.:-]+")
MAX_BYTES = 8 * 1024 * 1024
# PEP 440 appendix B, case-insensitive.
VERSION_RE = re.compile(
    r"v?(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?P<pre>[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]+)?)?"
    r"(?P<post>(?:-(?P<post_n1>[0-9]+))|(?:[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?))?"
    r"(?P<dev>[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>[0-9]+)?)?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?",
    re.IGNORECASE,
)
PRE_SPELLING = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def run_command(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Run `cmd` without a shell and capture its output."""
    return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=300)


# --- rule 1: server.json ------------------------------------------------------------------------


def parse_oci_reference(identifier: str) -> tuple[str, str]:
    """Return `(registry host, repository)` of an image reference, as `name.ParseReference` does.

    Raises:
        ValueError: The reference is not one `go-containerregistry` accepts.
    """
    ref, at, digest = identifier.partition("@")
    if at and not DIGEST_RE.fullmatch(digest):
        raise ValueError(f"bad digest {digest!r}")
    base, _, last = ref.rpartition("/")
    name, colon, tag = last.partition(":")
    if colon and not TAG_RE.fullmatch(tag):
        raise ValueError(f"bad tag {tag!r}")
    repo = f"{base}/{name}" if base else name
    first, slash, rest = repo.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        host, repo = first, rest
        if not HOST_RE.fullmatch(host):
            raise ValueError(f"bad registry {host!r}")
    else:
        host = DEFAULT_HOST
    if not repo or len(repo) > 255 or not REPO_RE.fullmatch(repo):
        raise ValueError(f"bad repository {repo!r}")
    return host, repo


def canonical_oci(identifier: str) -> tuple[str, str]:
    """Return the registry and repository `identifier` names, Docker Hub spellings folded together.

    Tag and digest are ignored. Docker Hub is `docker.io` whatever alias or absent host names it,
    and a one-segment Docker Hub repository lives in the `library/` namespace.
    """
    host, repo = parse_oci_reference(identifier)
    if host in DOCKER_HUB_HOSTS:
        return "docker.io", repo if "/" in repo else f"library/{repo}"
    return host, repo


def host_allowed(host: str) -> bool:
    """Return whether the registry accepts images hosted on `host` (`isAllowedRegistry`)."""
    return host in OCI_HOSTS or host.endswith(OCI_HOST_SUFFIXES)


def check_oci_package(pkg: dict[str, Any]) -> list[str]:
    """Return the `ValidateOCI` failures that need no network access."""
    identifier = pkg.get("identifier") or ""
    if not identifier:
        return ["oci package: identifier is required"]
    problems = [
        f"oci package: must not have {field!r}, put it in the identifier"
        for field in ("registryBaseUrl", "version")
        if pkg.get(field)
    ]
    if pkg.get("fileSha256"):
        problems.append("oci package: must not have 'fileSha256'")
    try:
        host, _ = parse_oci_reference(identifier)
    except ValueError as exc:
        return [*problems, f"oci package: identifier {identifier!r} is not an OCI reference: {exc}"]
    if not host_allowed(host):
        problems.append(f"oci package: registry {host!r} is not one the registry accepts")
    return problems


def check_pypi_package(pkg: dict[str, Any]) -> list[str]:
    """Return the `ValidatePyPI` failures that need no network access."""
    problems = []
    if not pkg.get("identifier"):
        problems.append("pypi package: identifier is required")
    if not pkg.get("version"):
        problems.append("pypi package: version is required")
    if pkg.get("fileSha256"):
        problems.append("pypi package: must not have 'fileSha256'")
    base = pkg.get("registryBaseUrl") or PYPI_URL
    if base != PYPI_URL:
        problems.append(
            f"pypi package: registryBaseUrl must be empty or {PYPI_URL!r}, got {base!r}"
        )
    return problems


def check_server_json(server: dict[str, Any]) -> list[str]:
    """Return every package rule `server` breaks."""
    if not server.get("name"):
        return ["server.json has no name"]
    problems: list[str] = []
    for index, pkg in enumerate(server.get("packages", [])):
        kind = pkg.get("registryType")
        if kind == "oci":
            problems += check_oci_package(pkg)
        elif kind == "pypi":
            problems += check_pypi_package(pkg)
        else:
            problems.append(f"packages[{index}]: no registry rules are mirrored for {kind!r}")
    return problems


# --- rule 2: image labels -----------------------------------------------------------------------


def check_image_labels(server: dict[str, Any], image: str, run: Runner = run_command) -> list[str]:
    """Return the platforms of `image` whose server-name label is not `server["name"]`.

    `image` is `<repository>@sha256:<digest>`; its registry and repository must be the ones every
    `oci` package of `server` names (exactly one pair), so the image checked is the image the
    registry would be pointed at and no other image of `server` goes unchecked.
    """
    name = server["name"]
    repo, at, digest = image.partition("@")
    if not at or not DIGEST_RE.fullmatch(digest):
        return [f"image {image!r} is not <repository>@sha256:<digest>"]
    try:
        want = {
            canonical_oci(p["identifier"]) for p in server["packages"] if p["registryType"] == "oci"
        }
        got = canonical_oci(repo)
    except (ValueError, KeyError) as exc:
        return [f"cannot read the image repository: {exc!r}"]
    if want != {got}:
        shown = sorted(f"{host}/{path}" for host, path in want)
        if got in want:
            extra = sorted(f"{host}/{path}" for host, path in want - {got})
            return [
                f"server.json names oci images the checked image does not cover: {extra}; "
                f"only {got[0]}/{got[1]} was given with --image ({shown})"
            ]
        return [f"image {got[0]}/{got[1]} is not the one server.json names ({shown})"]

    done = run(["docker", "buildx", "imagetools", "inspect", image, "--format", "{{json .Image}}"])
    if done.returncode != 0:
        return [f"cannot inspect {image}: {done.stderr.strip() or 'no output'}"]
    try:
        images = json.loads(done.stdout)
    except ValueError:
        return [f"cannot parse the inspection of {image}"]
    if "config" in images:  # a single-platform image is not keyed by platform
        images = {f"{images.get('os')}/{images.get('architecture')}": images}
    if REGISTRY_PLATFORM not in images:
        return [f"{image} has no {REGISTRY_PLATFORM} image, found {sorted(images)}"]
    problems = []
    for platform, config in sorted(images.items()):
        labels = (config.get("config") or {}).get("Labels") or {}
        if LABEL not in labels:
            problems.append(f"{image} {platform}: label {LABEL} is missing, want {name!r}")
        elif labels[LABEL] != name:
            problems.append(
                f"{image} {platform}: label {LABEL} is {labels[LABEL]!r}, want {name!r}"
            )
    return problems


# --- rule 3: mcp-name in the Python metadata ----------------------------------------------------


def _is_name_char(char: str) -> bool:
    return char.isascii() and (char.isalnum() or char in "._-/")


def contains_mcp_name_token(content: str, name: str) -> bool:
    """Port of `containsMCPNameToken`: `mcp-name: <name>` ending at a boundary.

    The name must not be the prefix of a longer one: the next character may not be a server
    name character, except that `-->` and `--!>` (a closing HTML comment) end the token.
    """
    token = f"mcp-name: {name}"
    start = content.find(token)
    while start >= 0:
        rest = content[start + len(token) :]
        if not rest or not _is_name_char(rest[0]) or rest.startswith(("-->", "--!>")):
            return True
        start = content.find(token, start + 1)
    return False


def _parse(metadata: bytes) -> Message:
    """Parse a `METADATA` or `PKG-INFO` file: headers, then the long description as payload."""
    return Parser().parsestr(metadata.decode("utf-8"))


def normalize_name(name: str) -> str:
    """Return `name` as PEP 503 normalizes it."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def normalize_version(version: str) -> tuple[Any, ...] | None:
    """Return a key equal for two spellings of one PEP 440 version, or None if it is not one."""
    match = VERSION_RE.fullmatch(version.strip())
    if not match:
        return None
    release = [int(part) for part in match["release"].split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()  # 1.0 and 1.0.0 are the same release

    def letter(group: str | None, number: str | None) -> tuple[str, int] | None:
        return None if group is None else (group.lower(), int(number or 0))

    pre = letter(match["pre_l"], match["pre_n"])
    if pre:
        pre = (PRE_SPELLING.get(pre[0], pre[0]), pre[1])
    post = match["post_n1"] if match["post"] and match["post_n1"] else match["post_n2"]
    local = tuple(
        int(seg) if seg.isdigit() else seg.lower()
        for seg in re.split(r"[-_.]", match["local"] or "")
        if seg
    )
    return (
        int(match["epoch"] or 0),
        tuple(release),
        pre,
        int(post or 0) if match["post"] else None,
        int(match["dev_n"] or 0) if match["dev"] else None,
        local,
    )


def _read_wheel(path: Path) -> bytes:
    with zipfile.ZipFile(path) as zf:
        names = [
            n for n in zf.namelist() if n.count("/") == 1 and n.endswith(".dist-info/METADATA")
        ]
        if len(names) != 1:
            raise ValueError(f"{path.name} holds {len(names)} METADATA files")
        return zf.read(names[0])


def _read_sdist(path: Path) -> bytes:
    with tarfile.open(path, "r:gz") as tf:
        members = [
            m
            for m in tf.getmembers()
            if m.isfile() and m.name.count("/") == 1 and m.name.endswith("/PKG-INFO")
        ]
        if len(members) != 1:
            raise ValueError(f"{path.name} holds {len(members)} top-level PKG-INFO files")
        handle = tf.extractfile(members[0])
        if handle is None:
            raise ValueError(f"{path.name}: PKG-INFO is unreadable")
        return handle.read(MAX_BYTES)


def _identity_problems(headers: Message, pkg: dict[str, Any], file: str, source: str) -> list[str]:
    """Return how the `Name` and `Version` of one metadata file differ from the pypi package."""
    problems = []
    name, version = headers.get("Name") or "", headers.get("Version") or ""
    if normalize_name(name) != normalize_name(pkg.get("identifier") or ""):
        problems.append(
            f"{file}: the {source} Name is {name!r}, not the pypi package {pkg.get('identifier')!r}"
        )
    want = normalize_version(pkg.get("version") or "")
    if want is not None and normalize_version(version) != want:
        problems.append(
            f"{file}: the {source} Version is {version!r}, not the pypi package {pkg.get('version')!r}"
        )
    return problems


def check_dist(server: dict[str, Any], dist: Path) -> list[str]:
    """Return what in `dist` is not the pypi package of `server` or lacks `mcp-name: <name>`."""
    name = server["name"]
    pypi = [p for p in server.get("packages", []) if p.get("registryType") == "pypi"]
    if not pypi:
        return ["server.json has no pypi package for the wheel and sdist to be checked against"]
    wheels = sorted(dist.glob("*.whl"))
    sdists = sorted(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        return [f"{dist} must hold one wheel and one sdist, found {len(wheels)} and {len(sdists)}"]
    problems = [
        f"pypi package: version {pkg.get('version')!r} is not a PEP 440 version"
        for pkg in pypi
        if normalize_version(pkg.get("version") or "") is None
    ]
    for path, read, source in (
        (wheels[0], _read_wheel, "METADATA"),
        (sdists[0], _read_sdist, "PKG-INFO"),
    ):
        try:
            message = _parse(read(path))
        except (OSError, ValueError, KeyError, tarfile.TarError, zipfile.BadZipFile) as exc:
            problems.append(f"cannot read the {source} of {path.name}: {exc!r}")
            continue
        for pkg in pypi:
            problems += _identity_problems(message, pkg, path.name, source)
        body = message.get_payload()
        if not contains_mcp_name_token(body if isinstance(body, str) else "", name):
            problems.append(
                f"{path.name}: the {source} description lacks 'mcp-name: {name}' "
                "followed by a space, a newline, a tag or '-->'"
            )
    return problems


# --- command line -------------------------------------------------------------------------------


def main(argv: list[str], *, run: Runner = run_command) -> int:
    """Run the requested checks; return 0 only when none fails."""
    parser = argparse.ArgumentParser(description="Check what the MCP Registry would refuse.")
    parser.add_argument("server_json", type=Path)
    parser.add_argument("--dist", type=Path, help="directory holding the wheel and the sdist")
    parser.add_argument("--image", help="<repository>@sha256:<digest> of the retained image")
    args = parser.parse_args(argv)
    try:
        server = json.loads(args.server_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"cannot read {args.server_json}: {exc!r}", file=sys.stderr)
        return 1

    problems = check_server_json(server)
    checks = ["server.json packages"]
    if "name" in server:
        if args.image:
            problems += check_image_labels(server, args.image, run)
            checks.append("image labels")
        if args.dist:
            problems += check_dist(server, args.dist)
            checks.append("wheel and sdist description")
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print(f"the registry would accept {server['name']}: {', '.join(checks)} checked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
