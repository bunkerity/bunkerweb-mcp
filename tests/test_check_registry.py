"""Tests for scripts/check_registry.py: what the MCP Registry would refuse, found before release.

Everything runs on fixtures: no network, no docker.
"""

from __future__ import annotations

import copy
import importlib
import io
import json
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
NAME = "io.github.bunkerity/bunkerweb-mcp"
DIGEST = "sha256:" + "ab" * 32
IMAGE = f"docker.io/bunkerity/bunkerweb-mcp@{DIGEST}"


def _load(name: str) -> ModuleType:
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module(name)


check_registry = _load("check_registry")


@pytest.fixture
def server() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    return data


def _package(server: dict[str, Any], kind: str) -> dict[str, Any]:
    package: dict[str, Any] = next(p for p in server["packages"] if p["registryType"] == kind)
    return package


# --- rule 1: server.json ------------------------------------------------------------------------


def test_the_repository_server_json_passes(server: dict[str, Any]) -> None:
    assert check_registry.check_server_json(server) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [("registryBaseUrl", "https://docker.io"), ("version", "0.8.0"), ("fileSha256", "ab" * 32)],
)
def test_an_oci_package_with_a_registry_field_is_refused(
    server: dict[str, Any], field: str, value: str
) -> None:
    _package(server, "oci")[field] = value
    problems = check_registry.check_server_json(server)
    assert len(problems) == 1
    assert field in problems[0]
    assert problems[0].startswith("oci package")


@pytest.mark.parametrize(
    "identifier",
    ["", "Docker.io/Bunkerity/Image:1", "docker.io/bunkerity/image:", "docker.io/x/y@sha256:abc"],
)
def test_an_oci_identifier_that_is_not_a_reference_is_refused(
    server: dict[str, Any], identifier: str
) -> None:
    _package(server, "oci")["identifier"] = identifier
    assert check_registry.check_server_json(server)


def test_an_oci_registry_outside_the_allowlist_is_refused(server: dict[str, Any]) -> None:
    _package(server, "oci")["identifier"] = "registry.example.com/bunkerity/bunkerweb-mcp:0.8.0"
    problems = check_registry.check_server_json(server)
    assert problems == [
        "oci package: registry 'registry.example.com' is not one the registry accepts"
    ]


@pytest.mark.parametrize(
    "identifier",
    [
        "bunkerity/bunkerweb-mcp:0.8.0",
        "ghcr.io/bunkerity/bunkerweb-mcp:0.8.0",
        "quay.io/bunkerity/bunkerweb-mcp",
        "europe-docker.pkg.dev/proj/repo/image:1",
        "example.azurecr.io/image:1",
        f"docker.io/bunkerity/bunkerweb-mcp:0.8.0@{DIGEST}",
        f"docker.io/bunkerity/bunkerweb-mcp@{DIGEST}",
    ],
)
def test_the_references_the_registry_accepts_pass(server: dict[str, Any], identifier: str) -> None:
    _package(server, "oci")["identifier"] = identifier
    assert check_registry.check_server_json(server) == []


def test_a_reference_without_a_host_is_docker_hub() -> None:
    assert check_registry.parse_oci_reference("bunkerity/image:1") == (
        "index.docker.io",
        "bunkerity/image",
    )
    assert check_registry.parse_oci_reference("localhost:5000/x") == ("localhost:5000", "x")


def test_a_pypi_package_without_a_version_is_refused(server: dict[str, Any]) -> None:
    del _package(server, "pypi")["version"]
    assert check_registry.check_server_json(server) == ["pypi package: version is required"]


def test_a_pypi_package_with_a_file_hash_is_refused(server: dict[str, Any]) -> None:
    _package(server, "pypi")["fileSha256"] = "ab" * 32
    problems = check_registry.check_server_json(server)
    assert len(problems) == 1
    assert "fileSha256" in problems[0]


@pytest.mark.parametrize("base", ["https://pypi.org/", "https://test.pypi.org", "http://pypi.org"])
def test_a_pypi_base_url_other_than_the_exact_one_is_refused(
    server: dict[str, Any], base: str
) -> None:
    _package(server, "pypi")["registryBaseUrl"] = base
    problems = check_registry.check_server_json(server)
    assert len(problems) == 1
    assert "registryBaseUrl" in problems[0]


def test_a_pypi_package_may_leave_the_base_url_out(server: dict[str, Any]) -> None:
    del _package(server, "pypi")["registryBaseUrl"]
    assert check_registry.check_server_json(server) == []


def test_a_package_type_with_no_mirrored_rules_fails_closed(server: dict[str, Any]) -> None:
    server["packages"].append({"registryType": "npm", "identifier": "x", "version": "1"})
    problems = check_registry.check_server_json(server)
    assert len(problems) == 1
    assert "'npm'" in problems[0]


def test_a_server_without_a_name_is_refused(server: dict[str, Any]) -> None:
    del server["name"]
    assert check_registry.check_server_json(server) == ["server.json has no name"]


# --- rule 2: image labels -----------------------------------------------------------------------


def _inspect(
    labels_by_platform: Mapping[str, Mapping[str, str] | None], returncode: int = 0
) -> Any:
    """A runner whose `imagetools inspect` prints `labels_by_platform` as `.Image`."""
    calls: list[list[str]] = []

    def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        image = {
            p: {"config": {} if labels is None else {"Labels": labels}}
            for p, labels in labels_by_platform.items()
        }
        return subprocess.CompletedProcess(
            cmd, returncode, json.dumps(image), "boom" if returncode else ""
        )

    run.calls = calls  # type: ignore[attr-defined]
    return run


GOOD: dict[str, dict[str, str]] = {
    "linux/amd64": {check_registry.LABEL: NAME},
    "linux/arm64": {check_registry.LABEL: NAME},
}


def test_every_platform_with_the_label_passes(server: dict[str, Any]) -> None:
    run = _inspect(GOOD)
    assert check_registry.check_image_labels(server, IMAGE, run) == []
    assert run.calls == [
        ["docker", "buildx", "imagetools", "inspect", IMAGE, "--format", "{{json .Image}}"]
    ]


def test_a_wrong_server_name_in_the_label_is_refused(server: dict[str, Any]) -> None:
    server["name"] = "io.github.bunkerity/other"
    problems = check_registry.check_image_labels(server, IMAGE, _inspect(GOOD))
    assert len(problems) == 2
    assert "linux/amd64" in problems[0]
    assert "'io.github.bunkerity/bunkerweb-mcp', want 'io.github.bunkerity/other'" in problems[0]


def test_one_platform_with_the_wrong_label_is_refused(server: dict[str, Any]) -> None:
    labels = {**GOOD, "linux/arm64": {check_registry.LABEL: "io.github.bunkerity/old"}}
    problems = check_registry.check_image_labels(server, IMAGE, _inspect(labels))
    assert len(problems) == 1
    assert "linux/arm64" in problems[0]


@pytest.mark.parametrize("labels", [None, {}, {"org.opencontainers.image.title": "x"}])
def test_a_platform_without_the_label_is_refused(
    server: dict[str, Any], labels: dict[str, str] | None
) -> None:
    problems = check_registry.check_image_labels(
        server, IMAGE, _inspect({**GOOD, "linux/arm64": labels})
    )
    assert len(problems) == 1
    assert "linux/arm64" in problems[0]
    assert "is missing" in problems[0]


def test_an_image_without_amd64_is_refused(server: dict[str, Any]) -> None:
    problems = check_registry.check_image_labels(
        server, IMAGE, _inspect({"linux/arm64": GOOD["linux/arm64"]})
    )
    assert len(problems) == 1
    assert "linux/amd64" in problems[0]


def test_a_single_platform_image_is_checked(server: dict[str, Any]) -> None:
    def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        one = {
            "os": "linux",
            "architecture": "amd64",
            "config": {"Labels": {check_registry.LABEL: "other"}},
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(one), "")

    problems = check_registry.check_image_labels(server, IMAGE, run)
    assert len(problems) == 1
    assert "linux/amd64" in problems[0]


def test_an_image_that_cannot_be_inspected_is_refused(server: dict[str, Any]) -> None:
    problems = check_registry.check_image_labels(server, IMAGE, _inspect(GOOD, returncode=1))
    assert problems == [f"cannot inspect {IMAGE}: boom"]


@pytest.mark.parametrize(
    "image",
    [
        "docker.io/bunkerity/bunkerweb-mcp:0.8.0",
        "docker.io/bunkerity/bunkerweb-mcp@sha256:abc",
        "docker.io/bunkerity/other@" + DIGEST,
    ],
)
def test_an_image_that_is_not_the_one_server_json_names_is_refused(
    server: dict[str, Any], image: str
) -> None:
    run = _inspect(GOOD)
    assert check_registry.check_image_labels(server, image, run)
    assert run.calls == []


def _with_oci(server: dict[str, Any], identifier: str) -> dict[str, Any]:
    _package(server, "oci")["identifier"] = identifier
    return server


@pytest.mark.parametrize(
    ("identifier", "image"),
    [
        ("ghcr.io/bunkerity/bunkerweb-mcp:0.8.0", IMAGE),
        ("docker.io/bunkerity/bunkerweb-mcp:0.8.0", f"ghcr.io/bunkerity/bunkerweb-mcp@{DIGEST}"),
        ("quay.io/bunkerity/bunkerweb-mcp", f"ghcr.io/bunkerity/bunkerweb-mcp@{DIGEST}"),
        ("ghcr.io/bunkerity/bunkerweb-mcp:0.8.0", f"bunkerity/bunkerweb-mcp@{DIGEST}"),
        ("docker.io/nginx:1", f"docker.io/bunkerity/nginx@{DIGEST}"),
    ],
)
def test_an_image_on_another_registry_than_server_json_names_is_refused(
    server: dict[str, Any], identifier: str, image: str
) -> None:
    run = _inspect(GOOD)
    problems = check_registry.check_image_labels(_with_oci(server, identifier), image, run)
    assert len(problems) == 1
    assert "is not the one server.json names" in problems[0]
    assert run.calls == []


@pytest.mark.parametrize(
    ("identifier", "image"),
    [
        ("bunkerity/bunkerweb-mcp:0.8.0", IMAGE),
        ("index.docker.io/bunkerity/bunkerweb-mcp:0.8.0", IMAGE),
        ("registry-1.docker.io/bunkerity/bunkerweb-mcp", IMAGE),
        ("docker.io/bunkerity/bunkerweb-mcp:0.8.0", f"bunkerity/bunkerweb-mcp@{DIGEST}"),
        (
            "docker.io/bunkerity/bunkerweb-mcp:0.8.0",
            f"index.docker.io/bunkerity/bunkerweb-mcp@{DIGEST}",
        ),
        ("docker.io/library/nginx:1", f"nginx@{DIGEST}"),
        ("nginx", f"docker.io/library/nginx@{DIGEST}"),
        ("ghcr.io/bunkerity/bunkerweb-mcp:0.8.0", f"ghcr.io/bunkerity/bunkerweb-mcp@{DIGEST}"),
        ("localhost:5000/x", f"localhost:5000/x@{DIGEST}"),
    ],
)
def test_the_same_image_under_any_docker_hub_alias_is_accepted(
    server: dict[str, Any], identifier: str, image: str
) -> None:
    run = _inspect(GOOD)
    assert check_registry.check_image_labels(_with_oci(server, identifier), image, run) == []
    assert len(run.calls) == 1


@pytest.mark.parametrize(
    ("second", "image"),
    [
        ("ghcr.io/bunkerity/bunkerweb-mcp:0.8.0", IMAGE),
        ("ghcr.io/bunkerity/bunkerweb-mcp:0.8.0", f"ghcr.io/bunkerity/bunkerweb-mcp@{DIGEST}"),
        ("docker.io/bunkerity/other:0.8.0", IMAGE),
    ],
)
def test_a_second_oci_image_the_check_does_not_cover_is_refused(
    server: dict[str, Any], second: str, image: str
) -> None:
    # `server.json` keeps one oci package (the Docker Hub one); the checked image is one of two.
    server["packages"].append({**_package(server, "oci"), "identifier": second})
    run = _inspect(GOOD)
    problems = check_registry.check_image_labels(server, image, run)
    assert len(problems) == 1
    assert "does not cover" in problems[0]
    assert run.calls == []


def test_two_spellings_of_one_oci_image_are_one_image(server: dict[str, Any]) -> None:
    server["packages"].append(
        {**_package(server, "oci"), "identifier": "index.docker.io/bunkerity/bunkerweb-mcp:0.8.0"}
    )
    run = _inspect(GOOD)
    assert check_registry.check_image_labels(server, IMAGE, run) == []
    assert len(run.calls) == 1


def test_main_refuses_an_image_on_another_registry(
    tmp_path: Path, server: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    _with_oci(server, "ghcr.io/bunkerity/bunkerweb-mcp:0.8.0")
    run = _inspect(GOOD)
    code = check_registry.main([str(_write_server(tmp_path, server)), "--image", IMAGE], run=run)
    assert code == 1
    assert "is not the one server.json names" in capsys.readouterr().err
    assert run.calls == []


# --- rule 3: mcp-name in the Python metadata ----------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [
        f"mcp-name: {NAME}",
        f"intro\nmcp-name: {NAME}\nmore",
        f"<!-- mcp-name: {NAME} -->",
        f"<!-- mcp-name: {NAME}-->",
        f"<!-- mcp-name: {NAME}--!>",
        f"<p>mcp-name: {NAME}</p>",
        f"mcp-name: {NAME}-pro and then\nmcp-name: {NAME}\n",
    ],
)
def test_a_complete_token_is_found(content: str) -> None:
    assert check_registry.contains_mcp_name_token(content, NAME)


@pytest.mark.parametrize(
    "content",
    [
        "",
        NAME,
        f"mcp-name:{NAME}",
        f"mcp-name: {NAME}-pro",
        f"mcp-name: {NAME}/sub",
        f"mcp-name: {NAME}.1",
        f"mcp-name: {NAME}x",
        "mcp-name: io.github.bunkerity/other",
    ],
)
def test_a_missing_or_prefix_token_is_not_found(content: str) -> None:
    assert not check_registry.contains_mcp_name_token(content, NAME)


VERSION = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))["version"]


def _metadata(body: str, *, header: str = "") -> bytes:
    head = f"Metadata-Version: 2.4\nName: bunkerweb-mcp\nVersion: {VERSION}\n{header}"
    return f"{head}Description-Content-Type: text/markdown\n\n{body}".encode()


def _dist(tmp_path: Path, wheel: bytes, sdist: bytes, *, wheels: int = 1, sdists: int = 1) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    for i in range(wheels):
        with zipfile.ZipFile(dist / f"bunkerweb_mcp-0.8.{i}-py3-none-any.whl", "w") as zf:
            zf.writestr("bunkerweb_mcp-0.8.0.dist-info/METADATA", wheel)
    for i in range(sdists):
        with tarfile.open(dist / f"bunkerweb_mcp-0.8.{i}.tar.gz", "w:gz") as tf:
            info = tarfile.TarInfo("bunkerweb_mcp-0.8.0/PKG-INFO")
            info.size = len(sdist)
            tf.addfile(info, io.BytesIO(sdist))
    return dist


GOOD_BODY = f"# Title\n\n<!-- mcp-name: {NAME} -->\n"


def test_a_wheel_and_sdist_with_the_token_pass(tmp_path: Path, server: dict[str, Any]) -> None:
    dist = _dist(tmp_path, _metadata(GOOD_BODY), _metadata(GOOD_BODY))
    assert check_registry.check_dist(server, dist) == []


def test_a_wheel_without_the_token_is_refused(tmp_path: Path, server: dict[str, Any]) -> None:
    dist = _dist(tmp_path, _metadata("# Title\n"), _metadata(GOOD_BODY))
    problems = check_registry.check_dist(server, dist)
    assert len(problems) == 1
    assert ".whl" in problems[0]
    assert "METADATA" in problems[0]


def test_an_sdist_without_the_token_is_refused(tmp_path: Path, server: dict[str, Any]) -> None:
    dist = _dist(tmp_path, _metadata(GOOD_BODY), _metadata("# Title\n"))
    problems = check_registry.check_dist(server, dist)
    assert len(problems) == 1
    assert ".tar.gz" in problems[0]
    assert "PKG-INFO" in problems[0]


def test_a_token_in_a_header_is_not_the_description(tmp_path: Path, server: dict[str, Any]) -> None:
    """PyPI serves the body as `info.description`: a header line does not count."""
    only_header = _metadata("# Title\n", header=f"Summary: mcp-name: {NAME}\n")
    dist = _dist(tmp_path, only_header, only_header)
    assert len(check_registry.check_dist(server, dist)) == 2


def test_the_wrong_server_name_is_refused(tmp_path: Path, server: dict[str, Any]) -> None:
    dist = _dist(tmp_path, _metadata(GOOD_BODY), _metadata(GOOD_BODY))
    assert (
        len(check_registry.check_dist({**server, "name": "io.github.bunkerity/other"}, dist)) == 2
    )


@pytest.mark.parametrize(("wheels", "sdists"), [(0, 1), (1, 0), (2, 1), (1, 2)])
def test_a_dist_directory_must_hold_one_wheel_and_one_sdist(
    tmp_path: Path, server: dict[str, Any], wheels: int, sdists: int
) -> None:
    dist = _dist(tmp_path, _metadata(GOOD_BODY), _metadata(GOOD_BODY), wheels=wheels, sdists=sdists)
    problems = check_registry.check_dist(server, dist)
    assert len(problems) == 1
    assert "one wheel and one sdist" in problems[0]


def test_an_unreadable_wheel_is_reported_not_raised(tmp_path: Path, server: dict[str, Any]) -> None:
    dist = _dist(tmp_path, _metadata(GOOD_BODY), _metadata(GOOD_BODY))
    next(dist.glob("*.whl")).write_bytes(b"not a zip")
    problems = check_registry.check_dist(server, dist)
    assert len(problems) == 1
    assert "cannot read" in problems[0]


# --- command line -------------------------------------------------------------------------------


def _write_server(tmp_path: Path, server: dict[str, Any]) -> Path:
    path = tmp_path / "server.json"
    path.write_text(json.dumps(server), encoding="utf-8")
    return path


def test_main_passes_when_every_check_passes(
    tmp_path: Path, server: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    dist = _dist(tmp_path, _metadata(GOOD_BODY), _metadata(GOOD_BODY))
    code = check_registry.main(
        [str(_write_server(tmp_path, server)), "--dist", str(dist), "--image", IMAGE],
        run=_inspect(GOOD),
    )
    out = capsys.readouterr()
    assert code == 0
    assert "image labels" in out.out
    assert "wheel and sdist description" in out.out
    assert out.err == ""


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("identifier", "other-project", "other-project"),
        ("version", "0.8.1", "0.8.1"),
        ("version", "not a version", "PEP 440"),
    ],
)
def test_main_refuses_a_pypi_package_that_is_not_the_dist(
    tmp_path: Path,
    server: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    field: str,
    value: str,
    fragment: str,
) -> None:
    _package(server, "pypi")[field] = value
    dist = _dist(tmp_path, _metadata(GOOD_BODY), _metadata(GOOD_BODY))
    code = check_registry.main([str(_write_server(tmp_path, server)), "--dist", str(dist)])
    err = capsys.readouterr().err
    assert code == 1
    assert fragment in err
    if fragment != "PEP 440":
        assert ".whl" in err
        assert ".tar.gz" in err


@pytest.mark.parametrize(
    ("identifier", "version", "metadata_version"),
    [
        ("Bunkerweb_MCP", "0.8.0", "0.8.0"),
        ("bunkerweb.mcp", "0.8", "0.8.0"),
        ("bunkerweb-mcp", "0.8.0", "0.8.0.0"),
        ("bunkerweb-mcp", "v1.0RC1", "1.0rc1"),
        ("bunkerweb-mcp", "1.0-alpha.2", "1.0a2"),
        ("bunkerweb-mcp", "1.0.post1", "1.0-1"),
        ("bunkerweb-mcp", "1!1.0+Ubuntu_1", "1!1.0+ubuntu.1"),
    ],
)
def test_main_accepts_the_names_and_versions_pep_503_and_440_call_equal(
    tmp_path: Path, server: dict[str, Any], identifier: str, version: str, metadata_version: str
) -> None:
    _package(server, "pypi").update(identifier=identifier, version=version)
    head = f"Metadata-Version: 2.4\nName: bunkerweb-mcp\nVersion: {metadata_version}\n"
    body = f"{head}\n{GOOD_BODY}".encode()
    dist = _dist(tmp_path, body, body)
    assert check_registry.main([str(_write_server(tmp_path, server)), "--dist", str(dist)]) == 0


def test_main_refuses_a_dist_with_no_pypi_package_to_compare(
    tmp_path: Path, server: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    server["packages"] = [p for p in server["packages"] if p["registryType"] != "pypi"]
    dist = _dist(tmp_path, _metadata(GOOD_BODY), _metadata(GOOD_BODY))
    assert check_registry.main([str(_write_server(tmp_path, server)), "--dist", str(dist)]) == 1
    assert "no pypi package" in capsys.readouterr().err


def test_main_reports_every_failure_at_once(
    tmp_path: Path, server: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    broken = copy.deepcopy(server)
    _package(broken, "oci")["registryBaseUrl"] = "https://docker.io"
    dist = _dist(tmp_path, _metadata("# Title\n"), _metadata(GOOD_BODY))
    labels = {"linux/amd64": {check_registry.LABEL: "other"}}
    code = check_registry.main(
        [str(_write_server(tmp_path, broken)), "--dist", str(dist), "--image", IMAGE],
        run=_inspect(labels),
    )
    err = capsys.readouterr().err
    assert code == 1
    assert "registryBaseUrl" in err
    assert "label" in err
    assert "METADATA" in err


def test_main_fails_on_an_unreadable_server_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check_registry.main([str(tmp_path / "missing.json")]) == 1
    assert "cannot read" in capsys.readouterr().err
