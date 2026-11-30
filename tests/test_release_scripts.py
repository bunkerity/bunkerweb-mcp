"""Tests for the release scripts (scripts/check_*.py, scripts/verify_release.py).

Everything runs on fixtures: no network, no docker, no gh.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import subprocess
import sys
import urllib.error
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
VERSION = "0.7.0"
TAG = f"v{VERSION}"
DIGEST = "sha256:" + "ab" * 32
REGISTRY_NAME = "io.github.bunkerity/bunkerweb-mcp"


def _load(name: str) -> ModuleType:
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module(name)


check_release_version = _load("check_release_version")
check_pypi_digests = _load("check_pypi_digests")
verify_release = _load("verify_release")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- check_release_version ----------------------------------------------------------------------


def _write_repo(
    root: Path,
    *,
    code: str = VERSION,
    server: str = VERSION,
    package: str = VERSION,
    oci: str = VERSION,
) -> None:
    init = root / "src" / "bunkerweb_mcp" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text(f'"""Doc."""\n\n__all__ = ["__version__"]\n\n__version__ = "{code}"\n')
    (root / "server.json").write_text(
        json.dumps(
            {
                "name": REGISTRY_NAME,
                "version": server,
                "packages": [
                    {"registryType": "pypi", "identifier": "bunkerweb-mcp", "version": package},
                    {
                        "registryType": "oci",
                        "identifier": f"docker.io/bunkerity/bunkerweb-mcp:{oci}",
                    },
                ],
            }
        )
    )


def _write_wheel(dist: Path, version: str = VERSION) -> Path:
    dist.mkdir(parents=True, exist_ok=True)
    wheel = dist / f"bunkerweb_mcp-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr(
            f"bunkerweb_mcp-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.4\nName: bunkerweb-mcp\nVersion: {version}\n\nbody\n",
        )
    return wheel


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write_repo(root)
    _write_wheel(root / "dist")
    return root


def _version_check(root: Path, tag: str = TAG) -> int:
    return int(check_release_version.main([tag, str(root / "dist")], root=root))


def test_version_check_passes_when_everything_agrees(repo: Path) -> None:
    assert _version_check(repo) == 0


def test_version_check_fails_on_a_tag_that_differs(repo: Path) -> None:
    assert _version_check(repo, "v9.9.9") == 1


def test_version_check_fails_on_a_stale_wheel(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    root = tmp_path / "repo"
    _write_repo(root)
    _write_wheel(root / "dist", "0.6.0")
    assert _version_check(root) == 1
    assert "wheel METADATA" in capsys.readouterr().err


@pytest.mark.parametrize(
    "override",
    [{"code": "0.7.1"}, {"server": "0.7.1"}, {"package": "0.6.0"}, {"oci": "0.7.1"}],
)
def test_version_check_fails_when_one_source_is_off(tmp_path: Path, override: dict[str, str]):
    root = tmp_path / "repo"
    _write_repo(root, **override)
    _write_wheel(root / "dist")
    assert _version_check(root) == 1


def test_version_check_fails_on_an_untagged_oci_identifier(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write_repo(root)
    server = json.loads((root / "server.json").read_text())
    server["packages"][1]["identifier"] = "docker.io/bunkerity/bunkerweb-mcp"
    (root / "server.json").write_text(json.dumps(server))
    _write_wheel(root / "dist")
    assert _version_check(root) == 1


def test_version_check_fails_on_a_stale_first_oci_tag(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write_repo(root)
    server = json.loads((root / "server.json").read_text())
    stale = {**server["packages"][1], "identifier": "docker.io/bunkerity/bunkerweb-mcp:0.6.0"}
    server["packages"].insert(1, stale)
    (root / "server.json").write_text(json.dumps(server))
    _write_wheel(root / "dist")
    assert _version_check(root) == 1


def test_version_check_needs_exactly_one_wheel(repo: Path) -> None:
    _write_wheel(repo / "dist", "0.6.0")
    assert _version_check(repo) == 1
    for wheel in (repo / "dist").glob("*.whl"):
        wheel.unlink()
    assert _version_check(repo) == 1


def test_version_check_fails_on_a_wheel_without_metadata(repo: Path) -> None:
    wheel = next((repo / "dist").glob("*.whl"))
    with zipfile.ZipFile(wheel, "w") as zf:
        zf.writestr("bunkerweb_mcp/__init__.py", "")
    assert _version_check(repo) == 1


def test_version_check_fails_on_missing_inputs(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    (root / "dist").mkdir(parents=True)
    assert _version_check(root) == 1


def test_version_check_rejects_wrong_usage() -> None:
    assert check_release_version.main(["v0.7.0"]) == 2


# --- check_pypi_digests -------------------------------------------------------------------------


def _dist(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    dist = tmp_path / "dist"
    dist.mkdir()
    files = {
        f"bunkerweb_mcp-{VERSION}-py3-none-any.whl": b"wheel bytes",
        f"bunkerweb_mcp-{VERSION}.tar.gz": b"sdist bytes",
        "bunkerweb-mcp_0.7.0-1_ubuntu-noble_amd64.deb": b"not hashed against PyPI",
    }
    for name, data in files.items():
        (dist / name).write_bytes(data)
    return dist, {n: _sha(d) for n, d in files.items() if n.endswith((".whl", ".tar.gz"))}


def _pypi(files: dict[str, str]) -> Callable[[str], Any]:
    def fetch(url: str) -> Any:
        assert url == f"https://pypi.org/pypi/bunkerweb-mcp/{VERSION}/json"
        return {"urls": [{"filename": n, "digests": {"sha256": h}} for n, h in files.items()]}

    return fetch


def _digests(dist: Path, fetch: Callable[[str], Any], attempts: int = 3) -> int:
    return int(
        check_pypi_digests.main(
            [VERSION, str(dist)], fetch=fetch, sleep=lambda _: None, attempts=attempts
        )
    )


def test_pypi_digests_pass_when_sets_match(tmp_path: Path) -> None:
    dist, files = _dist(tmp_path)
    assert _digests(dist, _pypi(files)) == 0


def test_pypi_digests_fail_on_one_different_digest(tmp_path: Path) -> None:
    dist, files = _dist(tmp_path)
    wheel = f"bunkerweb_mcp-{VERSION}-py3-none-any.whl"
    assert _digests(dist, _pypi({**files, wheel: "0" * 64})) == 1


def test_pypi_digests_fail_on_a_file_missing_on_pypi(tmp_path: Path) -> None:
    dist, files = _dist(tmp_path)
    files.pop(f"bunkerweb_mcp-{VERSION}.tar.gz")
    assert _digests(dist, _pypi(files)) == 1


def test_pypi_digests_fail_on_an_extra_file_on_pypi(tmp_path: Path) -> None:
    dist, files = _dist(tmp_path)
    assert _digests(dist, _pypi({**files, "bunkerweb_mcp-0.7.0-py2-none-any.whl": "1" * 64})) == 1


def test_pypi_digests_retry_while_pypi_catches_up(tmp_path: Path) -> None:
    dist, files = _dist(tmp_path)
    calls = []

    def fetch(url: str) -> Any:
        calls.append(url)
        if len(calls) == 1:
            raise urllib.error.URLError("not yet")
        if len(calls) == 2:
            return _pypi({})(url)
        return _pypi(files)(url)

    assert _digests(dist, fetch) == 0
    assert len(calls) == 3


def test_pypi_digests_do_not_retry_a_wrong_digest(tmp_path: Path) -> None:
    dist, files = _dist(tmp_path)
    calls = []

    def fetch(url: str) -> Any:
        calls.append(url)
        return _pypi(dict.fromkeys(files, "0" * 64))(url)

    assert _digests(dist, fetch) == 1
    assert len(calls) == 1


def test_pypi_digests_fail_on_a_dist_without_python_files(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _digests(empty, _pypi({})) == 1


def test_pypi_digests_reject_wrong_usage() -> None:
    assert check_pypi_digests.main([VERSION]) == 2


def test_fetch_json_reads_json_and_refuses_other_schemes(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_urlopen(url: str, timeout: float) -> io.BytesIO:
        seen.append(url)
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(check_pypi_digests.urllib.request, "urlopen", fake_urlopen)
    assert check_pypi_digests.fetch_json("https://pypi.org/x") == {"ok": True}
    assert seen == ["https://pypi.org/x"]
    with pytest.raises(ValueError, match="https"):
        check_pypi_digests.fetch_json("file:///etc/passwd")


# --- verify_release -----------------------------------------------------------------------------


def _expected_names() -> list[str]:
    distros = json.loads((ROOT / "packaging" / "linux" / "distros.json").read_text())
    names = []
    for d in distros:
        for arch in ("amd64", "arm64"):
            if d["format"] == "deb":
                names.append(f"bunkerweb-mcp_{VERSION}-1_{d['name']}_{arch}.deb")
            else:
                rpm = {"amd64": "x86_64", "arm64": "aarch64"}[arch]
                names.append(f"bunkerweb-mcp-{VERSION}-1.{d['name']}.{rpm}.rpm")
    return names


WHEEL = f"bunkerweb_mcp-{VERSION}-py3-none-any.whl"
SDIST = f"bunkerweb_mcp-{VERSION}.tar.gz"


@pytest.fixture
def draft(tmp_path: Path) -> Path:
    out = tmp_path / "draft"
    out.mkdir()
    sums = []
    for name in [*_expected_names(), WHEEL, SDIST]:
        data = name.encode()
        (out / name).write_bytes(data)
        sums.append(f"{_sha(data)}  {name}")
    (out / "SHA256SUMS").write_text("\n".join(sums) + "\n")
    (out / "image-digest.txt").write_text(DIGEST + "\n")
    return out


class Env:
    """Fake gh, docker and network for verify_release."""

    def __init__(self, draft: Path) -> None:
        self.draft = draft
        self.commands: list[list[str]] = []
        self.failing_attestation: str | None = None
        self.attestation_ref = f"refs/tags/{TAG}"
        self.image_digest = DIGEST
        self.pypi_files = {n: _sha(n.encode()) for n in (WHEEL, SDIST)}
        self.registry: dict[str, Any] | None = {
            "server": {"name": REGISTRY_NAME, "version": VERSION}
        }

    def run(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.commands.append(cmd)
        if cmd[:3] == ["gh", "attestation", "verify"]:
            bad = self.failing_attestation is not None and cmd[3].endswith(self.failing_attestation)
            # Like gh: a ref is compared only when the caller asks for one.
            if "--source-ref" in cmd:
                bad = bad or cmd[cmd.index("--source-ref") + 1] != self.attestation_ref
            return subprocess.CompletedProcess(cmd, 1 if bad else 0, "", "no attestation" * bad)
        if cmd[:4] == ["docker", "buildx", "imagetools", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, self.image_digest, "")
        raise AssertionError(f"unexpected command {cmd}")

    def fetch(self, url: str) -> Any:
        if url.startswith("https://pypi.org/"):
            return _pypi(self.pypi_files)(url)
        assert url == (
            "https://registry.modelcontextprotocol.io/v0.1/servers/"
            f"io.github.bunkerity%2Fbunkerweb-mcp/versions/{VERSION}"
        )
        if self.registry is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)  # type: ignore[arg-type]
        return self.registry


def _verify(env: Env, digest: str = DIGEST, tag: str = TAG) -> int:
    return int(verify_release.main([tag, digest, str(env.draft)], run=env.run, fetch=env.fetch))


def test_verify_release_passes_when_everything_is_in_place(draft: Path) -> None:
    env = Env(draft)
    assert _verify(env) == 0
    attested = [c for c in env.commands if c[:3] == ["gh", "attestation", "verify"]]
    assert len(attested) == 24  # 22 packages, the wheel and the sdist
    for cmd in attested:
        assert cmd[4:] == [
            "--repo",
            "bunkerity/bunkerweb-mcp",
            "--signer-workflow",
            "bunkerity/bunkerweb-mcp/.github/workflows/release.yml",
            "--source-ref",
            f"refs/tags/{TAG}",
        ]
    inspect = [c for c in env.commands if c[2:4] == ["imagetools", "inspect"]]
    assert inspect == [
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            f"docker.io/bunkerity/bunkerweb-mcp:{VERSION}",
            "--format",
            "{{.Manifest.Digest}}",
        ]
    ]


def test_there_are_22_packages() -> None:
    assert len(_expected_names()) == 22


@pytest.mark.parametrize("missing", ["package", "wheel", "sdist", "SHA256SUMS", "image-digest.txt"])
def test_verify_release_fails_when_an_asset_is_missing(draft: Path, missing: str) -> None:
    target = {
        "package": _expected_names()[7],
        "wheel": WHEEL,
        "sdist": SDIST,
    }.get(missing, missing)
    (draft / target).unlink()
    assert _verify(Env(draft)) == 1


def test_verify_release_fails_on_two_wheels(draft: Path) -> None:
    (draft / f"bunkerweb_mcp-{VERSION}-py2-none-any.whl").write_bytes(b"x")
    assert _verify(Env(draft)) == 1


def test_verify_release_fails_when_the_image_digest_differs(draft: Path) -> None:
    env = Env(draft)
    env.image_digest = "sha256:" + "cd" * 32
    assert _verify(env) == 1


def test_verify_release_fails_on_a_malformed_expected_digest(draft: Path) -> None:
    assert _verify(Env(draft), digest="latest") == 1


def test_verify_release_fails_when_image_digest_file_disagrees(draft: Path) -> None:
    (draft / "image-digest.txt").write_text("sha256:" + "cd" * 32 + "\n")
    assert _verify(Env(draft)) == 1


def test_verify_release_fails_when_pypi_wheel_digest_differs(draft: Path) -> None:
    env = Env(draft)
    env.pypi_files[WHEEL] = "0" * 64
    assert _verify(env) == 1


def test_verify_release_fails_when_the_registry_lacks_the_version(draft: Path) -> None:
    env = Env(draft)
    env.registry = None
    assert _verify(env) == 1


def test_verify_release_fails_when_the_registry_lists_another_version(draft: Path) -> None:
    env = Env(draft)
    env.registry = {"server": {"name": REGISTRY_NAME, "version": "0.6.0"}}
    assert _verify(env) == 1


def test_verify_release_fails_when_an_attestation_is_missing(draft: Path) -> None:
    env = Env(draft)
    env.failing_attestation = _expected_names()[3]
    assert _verify(env) == 1


def test_verify_release_fails_when_a_package_differs_from_sha256sums(draft: Path) -> None:
    (draft / _expected_names()[0]).write_bytes(b"tampered")
    assert _verify(Env(draft)) == 1


def test_verify_release_fails_when_sha256sums_omits_a_file(draft: Path) -> None:
    lines = (draft / "SHA256SUMS").read_text().splitlines()
    (draft / "SHA256SUMS").write_text("\n".join(lines[1:]) + "\n")
    assert _verify(Env(draft)) == 1


@pytest.mark.parametrize("order", ["wrong-first", "right-first"])
def test_verify_release_fails_on_a_duplicate_sha256sums_record(
    draft: Path, capsys: pytest.CaptureFixture[str], order: str
) -> None:
    """`sha256sum -c` checks every line, so a wrong record next to a right one still fails."""
    name = _expected_names()[0]
    right = f"{_sha(name.encode())}  {name}"
    wrong = f"{'0' * 64}  {name}"
    sums = draft / "SHA256SUMS"
    extra = [wrong, right] if order == "wrong-first" else [right, wrong]
    sums.write_text("\n".join(extra) + "\n" + sums.read_text())
    assert _verify(Env(draft)) == 1
    assert f"SHA256SUMS lists {name} more than once" in capsys.readouterr().err


@pytest.mark.parametrize("line", ["notahash", f"{'a' * 64}", f"{'g' * 64}  x.bin", "abc  x.bin"])
def test_verify_release_fails_on_a_malformed_sha256sums_line(
    draft: Path, capsys: pytest.CaptureFixture[str], line: str
) -> None:
    sums = draft / "SHA256SUMS"
    sums.write_text(sums.read_text() + line + "\n")
    assert _verify(Env(draft)) == 1
    assert "SHA256SUMS has a malformed line" in capsys.readouterr().err


def test_verify_release_rejects_wrong_usage() -> None:
    assert verify_release.main([TAG]) == 2


def test_run_command_returns_the_completed_process() -> None:
    done = verify_release.run_command([sys.executable, "-c", "print('hi')"])
    assert (done.returncode, done.stdout.strip()) == (0, "hi")


def test_verify_release_fails_when_an_attestation_comes_from_another_tag(draft: Path) -> None:
    env = Env(draft)
    env.attestation_ref = "refs/tags/v0.6.0"
    assert _verify(env) == 1


def test_verify_release_fails_on_an_unexpected_asset(
    draft: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (draft / "bunkerweb-mcp_9.9.9-1_ubuntu-noble_amd64.deb").write_bytes(b"foreign")
    assert _verify(Env(draft)) == 1
    assert "unexpected in the draft: bunkerweb-mcp_9.9.9-1_ubuntu-noble_amd64.deb" in (
        capsys.readouterr().err
    )


def test_verify_release_fails_on_a_wheel_of_another_version(draft: Path) -> None:
    (draft / "bunkerweb_mcp-0.6.0-py3-none-any.whl").write_bytes(b"old")
    assert _verify(Env(draft)) == 1


def test_verify_release_fails_when_sha256sums_lists_a_foreign_file(
    draft: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sums = draft / "SHA256SUMS"
    sums.write_text(sums.read_text() + f"{_sha(b'x')}  evil.bin\n")
    assert _verify(Env(draft)) == 1
    assert "SHA256SUMS lists evil.bin" in capsys.readouterr().err


# --- inventory before the draft Release is created ----------------------------------------------


@pytest.fixture
def assets(draft: Path) -> Path:
    (draft / "SHA256SUMS").unlink()
    (draft / "image-digest.txt").unlink()
    return draft


def _inventory(directory: Path) -> int:
    return int(verify_release.main(["--inventory", VERSION, str(directory)]))


def test_inventory_passes_on_exactly_the_expected_set(assets: Path) -> None:
    assert _inventory(assets) == 0


def test_inventory_fails_on_a_stray_file(assets: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (assets / "notes.txt").write_text("x")
    assert _inventory(assets) == 1
    assert "unexpected in the draft: notes.txt" in capsys.readouterr().err


def test_inventory_fails_on_a_package_of_another_version(assets: Path) -> None:
    (assets / "bunkerweb-mcp_0.6.0-1_ubuntu-noble_amd64.deb").write_bytes(b"old")
    assert _inventory(assets) == 1


@pytest.mark.parametrize("missing", ["package", "wheel", "sdist"])
def test_inventory_fails_when_something_is_missing(assets: Path, missing: str) -> None:
    target = {"package": _expected_names()[0], "wheel": WHEEL, "sdist": SDIST}[missing]
    (assets / target).unlink()
    assert _inventory(assets) == 1


def test_inventory_fails_on_two_sdists(assets: Path) -> None:
    (assets / "bunkerweb_mcp-0.7.0.tar.gz.sig").write_bytes(b"x")
    assert _inventory(assets) == 1


def test_inventory_rejects_wrong_usage() -> None:
    assert verify_release.main(["--inventory", VERSION]) == 2


def test_pypi_digests_fail_without_an_sdist(tmp_path: Path) -> None:
    dist, files = _dist(tmp_path)
    (dist / f"bunkerweb_mcp-{VERSION}.tar.gz").unlink()
    files.pop(f"bunkerweb_mcp-{VERSION}.tar.gz")
    assert _digests(dist, _pypi(files)) == 1


def test_pypi_digests_fail_without_a_wheel(tmp_path: Path) -> None:
    dist, files = _dist(tmp_path)
    (dist / f"bunkerweb_mcp-{VERSION}-py3-none-any.whl").unlink()
    files.pop(f"bunkerweb_mcp-{VERSION}-py3-none-any.whl")
    assert _digests(dist, _pypi(files)) == 1


# --- image_tags: mutable Docker tags only move forward -------------------------------------------


def _image_tags() -> ModuleType:
    return _load("image_tags")


GIT_TAGS = ["v0.6.0", "v0.7.0", "v0.7.1", "v0.8.0", "v0.9.0", "v0.10.0", "v1.0.0-rc1", "other"]


@pytest.mark.parametrize(
    ("version", "git_tags", "expected"),
    [
        ("0.8.0", ["v0.7.0", "v0.8.0"], ["0.8.0", "0.8", "0", "latest"]),
        ("0.10.0", GIT_TAGS, ["0.10.0", "0.10", "0", "latest"]),
        ("0.9.0", GIT_TAGS, ["0.9.0", "0.9"]),
        ("0.7.1", GIT_TAGS, ["0.7.1", "0.7"]),
        ("0.7.0", GIT_TAGS, ["0.7.0"]),
        ("1.2.3", ["v1.2.3", "v2.0.0"], ["1.2.3", "1.2", "1"]),
        ("1.2.3", ["v1.2.3", "v1.2.4"], ["1.2.3"]),
        ("1.3.0", ["v1.2.3", "v1.3.0", "v2.0.0"], ["1.3.0", "1.3", "1"]),
        ("2.0.0", ["v2.0.0", "v1.9.9"], ["2.0.0", "2.0", "2", "latest"]),
    ],
)
def test_image_tags_move_only_forward(
    version: str, git_tags: list[str], expected: list[str]
) -> None:
    assert _image_tags().image_tags(version, git_tags) == expected


def test_image_tags_count_the_released_version_even_when_git_lacks_it() -> None:
    assert _image_tags().image_tags("0.8.0", []) == ["0.8.0", "0.8", "0", "latest"]


@pytest.mark.parametrize("version", ["1.0.0-rc1", "0.8.0-beta.2", "0.8.0+build", "weird"])
def test_image_tags_give_a_prerelease_only_its_own_tag(version: str) -> None:
    assert _image_tags().image_tags(version, ["v0.1.0"]) == [version]


def test_image_tags_ignore_prerelease_git_tags_when_ranking() -> None:
    assert _image_tags().image_tags("0.8.0", ["v0.8.0", "v0.9.0-rc1"])[-1] == "latest"


def test_image_tags_cli_prints_one_tag_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert _image_tags().main(["0.7.1"], list_tags=lambda: GIT_TAGS) == 0
    assert capsys.readouterr().out.split() == ["0.7.1", "0.7"]


def test_image_tags_cli_rejects_wrong_usage() -> None:
    assert _image_tags().main([], list_tags=lambda: []) == 2


def test_image_tags_list_tags_reads_git(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _image_tags()
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "v0.1.0\nv0.2.0\n", "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    assert mod.git_tags() == ["v0.1.0", "v0.2.0"]
    assert seen[0][:3] == ["git", "tag", "--list"]
