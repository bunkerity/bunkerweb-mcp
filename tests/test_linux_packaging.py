"""Static and script-level checks on the Linux packaging tree (``packaging/linux``).

Nothing here needs Docker: the shell scripts run against stubs and temporary directories.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "packaging" / "linux"
SCRIPTS = PKG / "scripts"
CHECK = PKG / "bunkerweb-mcp-check"
SHELL_FILES = [
    CHECK,
    PKG / "stage.sh",
    PKG / "package.sh",
    *(SCRIPTS / f"{name}.sh" for name in ("preinstall", "postinstall", "preremove", "postremove")),
]
EXPECTED_PYTHON = {
    "debian-bookworm": "python3.11",
    "ubuntu-jammy": "python3.11",
    "rhel-8": "python3.11",
    "rhel-9": "python3.11",
    "ubuntu-noble": "python3.12",
    "fedora-43": "python3.12",
    "fedora-44": "python3.12",
    "fedora-45": "python3.12",
    "rhel-10": "python3.12",
    "debian-trixie": "python3.13",
    "ubuntu-resolute": "python3.14",
}
SHA256 = r"[0-9a-f]{64}"
SETUP_STEPS_PATH = "/etc/bunkerweb-mcp/mcp.env"


def _distros() -> list[dict[str, str]]:
    data: list[dict[str, str]] = json.loads((PKG / "distros.json").read_text(encoding="utf-8"))
    return data


def _dockerfiles() -> list[Path]:
    return sorted(PKG.glob("Dockerfile-*"))


def test_distros_matrix() -> None:
    entries = _distros()
    assert {e["name"]: e["python"] for e in entries} == EXPECTED_PYTHON
    assert len(entries) == 11
    for entry in entries:
        assert entry["format"] == (
            "deb" if entry["name"].startswith(("debian", "ubuntu")) else "rpm"
        )
        assert (PKG / entry["dockerfile"]).is_file(), entry["dockerfile"]
        text = (PKG / entry["dockerfile"]).read_text(encoding="utf-8")
        assert re.search(rf"^ENV STAGE_PYTHON={re.escape(entry['python'])}( \\)?$", text, re.M)
        # The image build proves the distro Python can run pip.
        assert text.rstrip().endswith(f"RUN {entry['python']} -m pip --version")


def test_every_base_image_is_digest_pinned() -> None:
    files = _dockerfiles()
    assert len(files) == 12  # 11 stage builders plus the fpm image
    for path in files:
        aliases: set[str] = set()
        froms = re.findall(r"^FROM\s+(\S+)(?:\s+AS\s+(\S+))?", path.read_text(), re.M | re.I)
        assert froms, path.name
        for image, alias in froms:
            assert re.search(rf"@sha256:{SHA256}$", image) or image in aliases, (path.name, image)
            if alias:
                aliases.add(alias)


def test_fpm_image_pins_bundler_and_fpm() -> None:
    text = (PKG / "Dockerfile-fpm").read_text(encoding="utf-8")
    assert re.search(r"^ARG BUNDLER_VERSION=\d+\.\d+\.\d+$", text, re.M)
    assert re.search(rf"^ARG BUNDLER_SHA256={SHA256}$", text, re.M)
    assert "sha256sum -c" in text
    assert "gem install --local" in text
    assert "bundle install" in text
    assert text.rstrip().endswith("RUN bundle exec fpm --version")

    gemfile = (PKG / "fpm" / "Gemfile").read_text(encoding="utf-8")
    pinned = re.search(r'gem "fpm", "= ([\d.]+)"', gemfile)
    assert pinned, "Gemfile must pin fpm to an exact version"

    lock = (PKG / "fpm" / "Gemfile.lock").read_text(encoding="utf-8")
    assert re.search(rf"^    fpm \({re.escape(pinned.group(1))}\)$", lock, re.M)
    checksums = lock.split("CHECKSUMS\n", 1)[1].split("\n\n", 1)[0]
    assert re.search(rf"^  fpm \({re.escape(pinned.group(1))}\) sha256={SHA256}$", checksums, re.M)
    # Every locked gem carries a checksum.
    specs = lock.split("  specs:\n", 1)[1].split("\n\n", 1)[0]
    locked = re.findall(r"^    (\S+) \(", specs, re.M)
    assert locked
    for gem in locked:
        assert re.search(rf"^  {re.escape(gem)} \(.*\) sha256={SHA256}$", checksums, re.M), gem


def _rendered_unit(python: str = "/usr/bin/python3.11") -> str:
    return (
        (PKG / "bunkerweb-mcp.service.in").read_text(encoding="utf-8").replace("@PYTHON@", python)
    )


def test_unit_defaults() -> None:
    unit = _rendered_unit()
    lines = unit.splitlines()
    for expected in (
        "Environment=MCP_READ_ONLY=true",
        "Environment=SEARCH_MODE=disabled",
        "Environment=MCP_ALLOWED_HOSTS=localhost,localhost:8080,127.0.0.1,127.0.0.1:8080",
        "Environment=MCP_HOST=127.0.0.1",
        "Environment=MCP_PORT=8080",
        "Environment=PYTHONPATH=/usr/share/bunkerweb-mcp/lib",
        "EnvironmentFile=-/etc/bunkerweb-mcp/mcp.env",
        "ExecStartPre=/usr/share/bunkerweb-mcp/bin/bunkerweb-mcp-check",
        "User=bunkerweb-mcp",
        "WorkingDirectory=/usr/share/bunkerweb-mcp",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ExecStart=/usr/bin/python3.11 -m uvicorn bunkerweb_mcp.main:app "
        "--host ${MCP_HOST} --port ${MCP_PORT}",
    ):
        assert expected in lines, expected
    assert "nginx" not in unit
    assert "@" not in unit


def test_unit_is_enableable_by_the_operator() -> None:
    """`systemctl enable --now` is the operator's step, so the unit needs an [Install] target."""
    assert "\n[Install]\nWantedBy=multi-user.target" in _rendered_unit()


def _run_check(
    tmp_path: Path, env: dict[str, str], *, create_file: bool = True, args: list[str] | None = None
) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / "mcp.env"
    if create_file:
        env_file.write_text("# values arrive through systemd's environment\n", encoding="utf-8")
    pairs = [f"{k}={v}" for k, v in env.items()]
    return subprocess.run(
        ["env", "-i", f"MCP_ENV_FILE={env_file}", *pairs, "/bin/sh", str(CHECK), *(args or [])],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("env", "create_file", "exit_code"),
    [
        ({}, False, 1),
        ({"BUNKERWEB_API_TOKEN": "x", "BUNKERWEB_WEBSOCKET_TOKEN": "y"}, True, 0),
        (
            {
                "BUNKERWEB_BASIC_USERNAME": "u",
                "BUNKERWEB_BASIC_PASSWORD": "p",
                "BUNKERWEB_WEBSOCKET_TOKEN": "y",
            },
            True,
            0,
        ),
        ({"BUNKERWEB_BASIC_USERNAME": "u", "BUNKERWEB_WEBSOCKET_TOKEN": "y"}, True, 1),
        ({"BUNKERWEB_BASIC_PASSWORD": "p", "BUNKERWEB_WEBSOCKET_TOKEN": "y"}, True, 1),
        ({"BUNKERWEB_API_TOKEN": "x", "BUNKERWEB_WEBSOCKET_TOKEN": ""}, True, 1),
        ({"BUNKERWEB_API_TOKEN": "x"}, True, 1),
        ({"BUNKERWEB_API_TOKEN": "", "BUNKERWEB_WEBSOCKET_TOKEN": "y"}, True, 1),
        ({"BUNKERWEB_WEBSOCKET_TOKEN": "y"}, True, 1),
        ({"BUNKERWEB_API_TOKEN": "x", "MCP_READ_TOKEN": "y"}, True, 0),
        ({"BUNKERWEB_API_TOKEN": "x", "MCP_OIDC_ISSUER": "https://id.example.com"}, True, 0),
        ({"BUNKERWEB_API_TOKEN": "x", "MCP_READ_TOKEN": "", "MCP_OIDC_ISSUER": ""}, True, 1),
    ],
)
def test_check_script(
    tmp_path: Path, env: dict[str, str], create_file: bool, exit_code: int
) -> None:
    result = _run_check(tmp_path, env, create_file=create_file)
    assert result.returncode == exit_code, result.stderr
    if exit_code == 0:
        assert result.stderr == ""
        return
    # Every refusal prints the setup steps, which name the real config file.
    assert SETUP_STEPS_PATH in result.stderr
    assert "API_TOKEN" in result.stderr
    assert "systemctl enable --now bunkerweb-mcp" in result.stderr
    if not create_file:
        assert "missing" in result.stderr


def test_check_script_names_every_client_credential(tmp_path: Path) -> None:
    result = _run_check(tmp_path, {"BUNKERWEB_API_TOKEN": "x"})
    refusal = result.stderr.splitlines()[0]
    for name in ("BUNKERWEB_WEBSOCKET_TOKEN", "MCP_READ_TOKEN", "MCP_OIDC_ISSUER"):
        assert name in refusal


CLIENT_CREDENTIALS = ("BUNKERWEB_WEBSOCKET_TOKEN", "MCP_READ_TOKEN", "MCP_OIDC_ISSUER")
# Everything the server's str.strip() removes; NUL cannot be in the environment.
WHITE_SPACE = [chr(code) for code in range(1, sys.maxunicode + 1) if chr(code).isspace()]


@pytest.mark.parametrize("name", CLIENT_CREDENTIALS)
@pytest.mark.parametrize(
    "blank",
    [" ", "\t", "\n", "\r\n", " \t\x0b\x0c\r\n ", "\u00a0", " \u2028\u3000\t"],
    ids=ascii,
)
def test_check_script_counts_a_blank_credential_as_missing(
    tmp_path: Path, name: str, blank: str
) -> None:
    result = _run_check(tmp_path, {"BUNKERWEB_API_TOKEN": "x", name: blank})
    assert result.returncode == 1, result.stderr
    assert name in result.stderr.splitlines()[0]
    assert "systemctl enable --now bunkerweb-mcp" in result.stderr


@pytest.mark.parametrize("name", CLIENT_CREDENTIALS)
def test_check_script_refuses_a_blank_credential_next_to_a_good_one(
    tmp_path: Path, name: str
) -> None:
    good = {other: "y" for other in CLIENT_CREDENTIALS if other != name}
    result = _run_check(tmp_path, {"BUNKERWEB_API_TOKEN": "x", **good, name: " "})
    assert result.returncode == 1, result.stderr
    assert f"{name} holds only white space" in result.stderr.splitlines()[0]


@pytest.mark.parametrize("space", WHITE_SPACE, ids=ascii)
def test_check_script_knows_the_white_space_of_the_server(tmp_path: Path, space: str) -> None:
    result = _run_check(
        tmp_path, {"BUNKERWEB_API_TOKEN": "x", "BUNKERWEB_WEBSOCKET_TOKEN": space * 2}
    )
    assert result.returncode == 1, result.stderr


@pytest.mark.parametrize(
    "value",
    [
        " y ",
        "y\n",
        "\u00a0y",
        "p\u00e4ss",
        "\u00e0",  # ends in the byte of a no-break space
        "\u00a1\u1681\u200b\u2010\u2027\u3001",  # neighbours of white space
    ],
    ids=ascii,
)
def test_check_script_accepts_a_token_that_is_not_blank(tmp_path: Path, value: str) -> None:
    result = _run_check(tmp_path, {"BUNKERWEB_API_TOKEN": "x", "BUNKERWEB_WEBSOCKET_TOKEN": value})
    assert result.returncode == 0, result.stderr


def test_check_script_never_prints_secret_values(tmp_path: Path) -> None:
    result = _run_check(
        tmp_path, {"BUNKERWEB_API_TOKEN": "dummy-secret", "BUNKERWEB_WEBSOCKET_TOKEN": ""}
    )
    assert result.returncode == 1
    assert "dummy-secret" not in result.stdout + result.stderr


def test_check_script_prints_steps_on_request(tmp_path: Path) -> None:
    result = _run_check(tmp_path, {}, args=["--steps"])
    assert result.returncode == 0
    assert "/etc/bunkerweb/api.env" in result.stdout
    assert SETUP_STEPS_PATH in result.stdout
    assert "systemctl enable --now bunkerweb-mcp" in result.stdout


def test_env_template() -> None:
    text = (PKG / "mcp.env.template").read_text(encoding="utf-8")
    active = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
    for line in active:
        key, _, value = line.partition("=")
        assert not re.search(r"TOKEN|PASSWORD|SECRET", key) or value == "", line
    for name in (
        "BUNKERWEB_API_TOKEN",
        "BUNKERWEB_BASIC_USERNAME",
        "BUNKERWEB_BASIC_PASSWORD",
        "BUNKERWEB_BASE_URL",
        "BUNKERWEB_WEBSOCKET_TOKEN",
        "BUNKERWEB_LOGS_PATH",
        "MCP_READ_ONLY",
        "MCP_ALLOWED_HOSTS",
        "MCP_READ_TOKEN",
        "MCP_OIDC_ISSUER",
        "MCP_OIDC_AUDIENCE",
        "MCP_PUBLIC_URL",
        "MCP_OIDC_CLAIM",
        "MCP_OIDC_READ_VALUES",
        "MCP_OIDC_WRITE_VALUES",
        "MCP_OIDC_SCOPES",
    ):
        assert name in text, name
    comments = " ".join(line.lstrip("# ") for line in text.splitlines() if line.startswith("#"))
    # A configured credential is enforced on every endpoint, with or without a logs path.
    assert "Authorization: Bearer" in comments
    assert "every local process" not in comments
    assert re.search(r"MCP_PORT.*MCP_ALLOWED_HOSTS|MCP_ALLOWED_HOSTS.*MCP_PORT", comments)


# --- maintainer scripts, run against stubs -------------------------------------------------


class Sandbox:
    """A temporary root for one maintainer-script run, with every privileged tool stubbed."""

    def __init__(self, tmp_path: Path) -> None:
        self.etc = tmp_path / "etc" / "bunkerweb-mcp"
        self.logs = tmp_path / "var" / "log" / "bunkerweb"
        self.app = tmp_path / "usr" / "share" / "bunkerweb-mcp"
        self.calls = tmp_path / "calls.log"
        self.bin = tmp_path / "stubs"
        self.bin.mkdir()
        # The scripts only call systemctl when systemd runs; the sandbox always "runs" it.
        self.systemd_run = tmp_path / "run" / "systemd" / "system"
        self.systemd_run.mkdir(parents=True)
        (self.app / "bin").mkdir(parents=True)
        shutil.copy(PKG / "mcp.env.template", self.app / "mcp.env.template")
        shutil.copy(CHECK, self.app / "bin" / "bunkerweb-mcp-check")
        for tool in ("useradd", "userdel", "deluser", "groupdel", "chown", "setfacl", "systemctl"):
            self._stub(tool, 'echo "$(basename "$0") $*" >> "$CALLS"\n')
        # getfacl prints what a test put in GETFACL_OUT: leftover ACL entries, or nothing.
        self.getfacl_out = tmp_path / "getfacl.out"
        self._stub(
            "getfacl",
            'echo "getfacl $*" >> "$CALLS"\n[ ! -f "$GETFACL_OUT" ] || cat "$GETFACL_OUT"\n',
        )
        # shred overwrites nothing here; it records the call and unlinks, as shred -u does.
        self._stub(
            "shred",
            'echo "shred $*" >> "$CALLS"\nfor last; do :; done\nrm -f -- "$last"\n',
        )
        # getent: the service user does not exist yet.
        self._stub("getent", 'echo "getent $*" >> "$CALLS"\nexit 2\n')
        self.tmp_path = tmp_path

    def _stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def run(self, script: str, *args: str) -> subprocess.CompletedProcess[str]:
        text = (SCRIPTS / script).read_text(encoding="utf-8")
        text = (
            text.replace("/etc/bunkerweb-mcp", str(self.etc))
            .replace("/var/log/bunkerweb", str(self.logs))
            .replace("/usr/share/bunkerweb-mcp", str(self.app))
            .replace("/run/systemd/system", str(self.systemd_run))
        )
        copy = self.tmp_path / script
        copy.write_text(text, encoding="utf-8")
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "CALLS": str(self.calls),
            "GETFACL_OUT": str(self.getfacl_out),
        }
        return subprocess.run(
            ["/bin/sh", str(copy), *args], env=env, capture_output=True, text=True, check=False
        )

    def calls_text(self) -> str:
        return self.calls.read_text(encoding="utf-8") if self.calls.exists() else ""

    @property
    def env_file(self) -> Path:
        return self.etc / "mcp.env"


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


def _token(env_file: Path) -> str:
    match = re.search(r"^BUNKERWEB_WEBSOCKET_TOKEN=(\S+)$", env_file.read_text(), re.M)
    assert match, "mcp.env has no generated BUNKERWEB_WEBSOCKET_TOKEN"
    return match.group(1)


def test_postinstall_creates_env_with_random_token(sandbox: Sandbox) -> None:
    result = sandbox.run("postinstall.sh", "configure")
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(sandbox.env_file.stat().st_mode) == 0o640
    token = _token(sandbox.env_file)
    assert re.fullmatch(r"[A-Za-z0-9]{32,}", token)
    text = sandbox.env_file.read_text()
    assert "BUNKERWEB_LOGS_PATH" not in "\n".join(
        line for line in text.splitlines() if not line.startswith("#")
    )
    assert token not in result.stdout + result.stderr
    calls = sandbox.calls_text()
    assert "useradd" in calls
    assert "chown root:bunkerweb-mcp" in calls
    assert "setfacl" not in calls, "no ACL without /var/log/bunkerweb"
    # The operator is told what to do next.
    assert "systemctl enable --now bunkerweb-mcp" in result.stdout + result.stderr


def test_postinstall_token_differs_per_install(tmp_path: Path) -> None:
    tokens = set()
    for index in range(2):
        (tmp_path / str(index)).mkdir()
        box = Sandbox(tmp_path / str(index))
        assert box.run("postinstall.sh", "configure").returncode == 0
        tokens.add(_token(box.env_file))
    assert len(tokens) == 2


def test_postinstall_keeps_existing_env_byte_identical(sandbox: Sandbox) -> None:
    sandbox.etc.mkdir(parents=True)
    original = b"# operator edited\nBUNKERWEB_API_TOKEN=dummy\nBUNKERWEB_WEBSOCKET_TOKEN=keep\n"
    sandbox.env_file.write_bytes(original)
    sandbox.env_file.chmod(0o600)
    for args in (("configure", "0.6.0"), ("2",)):
        result = sandbox.run("postinstall.sh", *args)
        assert result.returncode == 0, result.stderr
        assert sandbox.env_file.read_bytes() == original
        assert stat.S_IMODE(sandbox.env_file.stat().st_mode) == 0o600
    assert sorted(p.name for p in sandbox.etc.iterdir()) == ["mcp.env"], "no stray temp file"


def test_postinstall_grants_log_access_with_acls_only(sandbox: Sandbox) -> None:
    sandbox.logs.mkdir(parents=True)
    result = sandbox.run("postinstall.sh", "configure")
    assert result.returncode == 0, result.stderr
    calls = sandbox.calls_text()
    assert f"setfacl -R -m u:bunkerweb-mcp:rX {sandbox.logs}" in calls
    assert "-d" in calls
    assert re.search(r"setfacl .*-R .*-d .*-m u:bunkerweb-mcp:rX", calls)
    assert re.search(
        rf"^BUNKERWEB_LOGS_PATH={re.escape(str(sandbox.logs))}$", sandbox.env_file.read_text(), re.M
    )
    for forbidden in ("usermod", "gpasswd", "adduser", "nginx"):
        assert forbidden not in calls


def test_postinstall_never_enables_or_starts_the_unit(sandbox: Sandbox) -> None:
    for args in (("configure",), ("1",)):
        assert sandbox.run("postinstall.sh", *args).returncode == 0
    systemctl = [x for x in sandbox.calls_text().splitlines() if x.startswith("systemctl")]
    assert systemctl == ["systemctl daemon-reload"] * 2, "a fresh install only reloads systemd"


@pytest.mark.parametrize("args", [("configure", "0.6.0"), ("2",)])
def test_postinstall_try_restarts_the_unit_on_upgrade(
    sandbox: Sandbox, args: tuple[str, ...]
) -> None:
    """The new code replaces the old under a running service; only an active unit restarts."""
    result = sandbox.run("postinstall.sh", *args)
    assert result.returncode == 0, result.stderr
    systemctl = [x for x in sandbox.calls_text().splitlines() if x.startswith("systemctl")]
    assert systemctl == [
        "systemctl daemon-reload",
        "systemctl try-restart bunkerweb-mcp.service",
    ], "the new unit file is loaded before the restart"


@pytest.mark.parametrize(
    "args", [("configure",), ("configure", ""), ("1",), ("abort-upgrade", "1")]
)
def test_postinstall_never_restarts_on_a_fresh_install(
    sandbox: Sandbox, args: tuple[str, ...]
) -> None:
    assert sandbox.run("postinstall.sh", *args).returncode == 0
    assert "try-restart" not in sandbox.calls_text()


def test_postinstall_survives_a_failed_restart(sandbox: Sandbox) -> None:
    """A unit that does not come back must not fail the package upgrade."""
    sandbox._stub(
        "systemctl",
        'echo "$(basename "$0") $*" >> "$CALLS"\ncase "$1" in try-restart) exit 1 ;; esac\n',
    )
    result = sandbox.run("postinstall.sh", "configure", "0.6.0")
    assert result.returncode == 0
    assert "could not restart bunkerweb-mcp.service" in result.stderr


def test_postinstall_skips_systemctl_without_systemd(sandbox: Sandbox) -> None:
    sandbox.systemd_run.rmdir()
    assert sandbox.run("postinstall.sh", "configure", "0.6.0").returncode == 0
    assert "systemctl" not in sandbox.calls_text()


def test_postinstall_fails_when_no_random_source(sandbox: Sandbox) -> None:
    """An empty token would leave /rpc and /ws open, so the install must stop."""
    sandbox._stub("head", "exit 0\n")
    result = sandbox.run("postinstall.sh", "configure")
    assert result.returncode != 0
    assert not sandbox.env_file.exists()


@pytest.mark.parametrize("arg", ["purge", "0"])
def test_postremove_purge_removes_acls_and_config(sandbox: Sandbox, arg: str) -> None:
    sandbox.logs.mkdir(parents=True)
    sandbox.etc.mkdir(parents=True)
    sandbox.env_file.write_text("BUNKERWEB_WEBSOCKET_TOKEN=x\n")
    result = sandbox.run("postremove.sh", arg)
    assert result.returncode == 0, result.stderr
    calls = sandbox.calls_text()
    assert f"setfacl -R -x u:bunkerweb-mcp {sandbox.logs}" in calls
    assert re.search(rf"setfacl -R -d -x u:bunkerweb-mcp {re.escape(str(sandbox.logs))}", calls)
    assert not sandbox.etc.exists()
    assert sandbox.logs.exists(), "the log directory belongs to BunkerWeb"


def _leftover_acls(logs: Path) -> str:
    """getfacl -R -p output in which two paths still carry an entry for the service user."""
    return (
        f"# file: {logs}\n# owner: root\n# group: root\nuser::rwx\n"
        "user:bunkerweb-mcp:r-x\ngroup::r-x\nmask::r-x\nother::---\n"
        "default:user::rwx\ndefault:user:bunkerweb-mcp:r-x\ndefault:mask::r-x\n\n"
        f"# file: {logs}/nested dir/old.log\n# owner: root\n# group: root\nuser::rw-\n"
        "user:bunkerweb-mcp:r--\t#effective:r--\ngroup::r--\nmask::r--\nother::---\n\n"
        f"# file: {logs}/clean.log\n# owner: root\n# group: root\nuser::rw-\ngroup::r--\n"
        "other::---\n"
    )


@pytest.mark.parametrize("arg", ["purge", "0"])
def test_postremove_checks_that_every_acl_entry_is_gone(sandbox: Sandbox, arg: str) -> None:
    sandbox.logs.mkdir(parents=True)
    result = sandbox.run("postremove.sh", arg)
    assert result.returncode == 0, result.stderr
    assert re.search(r"getfacl -R -p \S*bunkerweb\b", sandbox.calls_text()), "no verification"
    assert result.stderr == "", "a clean purge says nothing"


def test_postremove_warns_for_each_leftover_acl_and_still_exits_zero(sandbox: Sandbox) -> None:
    sandbox.logs.mkdir(parents=True)
    sandbox.getfacl_out.write_text(_leftover_acls(sandbox.logs), encoding="utf-8")
    result = sandbox.run("postremove.sh", "purge")
    assert result.returncode == 0, "a failing postrm leaves the package half-removed"
    err = result.stderr
    log_dir, nested = sandbox.logs, sandbox.logs / "nested dir" / "old.log"
    assert f"{log_dir} still has an ACL entry" in err
    assert f"{log_dir} still has a default ACL entry" in err
    assert f"{nested} still has an ACL entry" in err
    assert f"{nested} still has a default ACL entry" not in err, "the file has no default entry"
    assert "clean.log" not in err
    assert not sandbox.etc.exists(), "the config is still removed"


def test_postremove_suggests_one_command_that_holds_no_file_name(sandbox: Sandbox) -> None:
    """A leftover path may hold a quote; pasting it into a shell line would run part of it."""
    sandbox.logs.mkdir(parents=True)
    hostile = sandbox.logs / "it's; touch pwned.log"
    out = _leftover_acls(sandbox.logs).replace("nested dir/old.log", "it's; touch pwned.log")
    sandbox.getfacl_out.write_text(out, encoding="utf-8")
    result = sandbox.run("postremove.sh", "purge")
    assert result.returncode == 0, result.stderr
    assert f"{hostile} still has an ACL entry" in result.stderr, "the path stays as diagnostic text"
    commands = [x.strip() for x in result.stderr.splitlines() if x.lstrip().startswith("setfacl")]
    assert commands == [
        f"setfacl -R -x u:bunkerweb-mcp {sandbox.logs} && "
        f"setfacl -R -d -x u:bunkerweb-mcp {sandbox.logs}"
    ]


def test_postremove_warns_when_the_acls_cannot_be_checked(sandbox: Sandbox) -> None:
    sandbox.logs.mkdir(parents=True)
    sandbox._stub("getfacl", "exit 1\n")
    result = sandbox.run("postremove.sh", "purge")
    assert result.returncode == 0
    assert f"setfacl -R -x u:bunkerweb-mcp {sandbox.logs}" in result.stderr
    assert f"setfacl -R -d -x u:bunkerweb-mcp {sandbox.logs}" in result.stderr


def test_postremove_keeps_the_service_user(sandbox: Sandbox) -> None:
    sandbox.logs.mkdir(parents=True)
    assert sandbox.run("postremove.sh", "purge").returncode == 0
    assert not re.search(r"userdel|deluser|groupdel", sandbox.calls_text())
    text = (SCRIPTS / "postremove.sh").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(userdel|deluser|groupdel)\b", text, re.M)
    assert re.search(r"UID\s+#\s*could be reused", text), "say why the account stays"


def test_postremove_shreds_a_single_link_env_file(sandbox: Sandbox) -> None:
    sandbox.etc.mkdir(parents=True)
    sandbox.env_file.write_text("BUNKERWEB_API_TOKEN=dummy\n")
    assert sandbox.run("postremove.sh", "purge").returncode == 0
    assert f"shred -u -z -n 3 -- {sandbox.env_file}" in sandbox.calls_text()
    assert not sandbox.etc.exists()


def test_postremove_never_shreds_a_file_with_another_hard_link(sandbox: Sandbox) -> None:
    """shred zeroes the inode, so a second name would lose its data too."""
    sandbox.etc.mkdir(parents=True)
    sandbox.env_file.write_text("BUNKERWEB_API_TOKEN=dummy\n")
    other = sandbox.tmp_path / "other-name"
    os.link(sandbox.env_file, other)
    assert sandbox.run("postremove.sh", "purge").returncode == 0
    assert "shred" not in sandbox.calls_text()
    assert other.read_text() == "BUNKERWEB_API_TOKEN=dummy\n", "the other link keeps its data"
    assert not sandbox.etc.exists()


def test_postremove_unlinks_a_symlinked_env_file_without_shredding(sandbox: Sandbox) -> None:
    sandbox.etc.mkdir(parents=True)
    target = sandbox.tmp_path / "elsewhere"
    target.write_text("keep\n")
    sandbox.env_file.symlink_to(target)
    assert sandbox.run("postremove.sh", "purge").returncode == 0
    assert "shred" not in sandbox.calls_text()
    assert target.read_text() == "keep\n"
    assert not sandbox.etc.exists()


@pytest.mark.parametrize("code", [1, 127], ids=["shred-fails", "shred-missing"])
def test_postremove_keeps_the_env_file_when_shred_fails(sandbox: Sandbox, code: int) -> None:
    """A plain unlink would leave the credentials on disk, so keep the file and say how to go on."""
    sandbox.etc.mkdir(parents=True)
    sandbox.env_file.write_text("BUNKERWEB_API_TOKEN=dummy\n")
    sandbox._stub("shred", f"exit {code}\n")
    result = sandbox.run("postremove.sh", "purge")
    assert result.returncode == 0, result.stderr
    assert sandbox.env_file.read_text() == "BUNKERWEB_API_TOKEN=dummy\n"
    assert sandbox.etc.is_dir(), "the directory holds the kept file"
    assert "could not shred" in result.stderr
    assert "kept" in result.stderr
    assert f"f={sandbox.env_file};" in result.stderr, "the retry command names the file once"
    assert f"rm -r -- {sandbox.etc}" in result.stderr


@pytest.mark.parametrize(
    "stat_body",
    ["exit 1\n", "exit 0\n", "echo many\n", "echo ''\necho 1\n", "echo '1 2'\n"],
    ids=["stat-fails", "stat-silent", "stat-not-integer", "stat-two-lines", "stat-two-fields"],
)
def test_postremove_keeps_the_env_file_when_the_link_count_is_unknown(
    sandbox: Sandbox, stat_body: str
) -> None:
    """Without a trusted link count shred could zero another name, and rm would leave the data."""
    sandbox.etc.mkdir(parents=True)
    sandbox.env_file.write_text("BUNKERWEB_API_TOKEN=dummy\n")
    sandbox._stub("stat", stat_body)
    result = sandbox.run("postremove.sh", "purge")
    assert result.returncode == 0, result.stderr
    assert "shred" not in sandbox.calls_text()
    assert sandbox.env_file.read_text() == "BUNKERWEB_API_TOKEN=dummy\n"
    assert sandbox.etc.is_dir()
    assert "link count" in result.stderr
    assert "kept" in result.stderr


def test_postremove_keeps_an_env_path_that_is_neither_file_nor_symlink(sandbox: Sandbox) -> None:
    sandbox.env_file.mkdir(parents=True)
    (sandbox.env_file / "inner").write_text("dummy\n")
    result = sandbox.run("postremove.sh", "purge")
    assert result.returncode == 0, result.stderr
    assert (sandbox.env_file / "inner").exists()
    assert "kept" in result.stderr


def test_postremove_retry_command_rechecks_the_link_count_before_shredding(
    sandbox: Sandbox,
) -> None:
    """The printed command is pasted later: it re-checks, and rm -r only follows a good shred."""
    sandbox.etc.mkdir(parents=True)
    sandbox.env_file.write_text("BUNKERWEB_API_TOKEN=dummy\n")
    sandbox._stub("shred", "exit 1\n")
    result = sandbox.run("postremove.sh", "purge")
    assert result.returncode == 0, result.stderr
    lines = [x.strip() for x in result.stderr.splitlines() if "shred -u -z -n 3" in x]
    assert len(lines) == 1, result.stderr
    cmd = lines[0]
    parts = [x.strip() for x in cmd.split("&&")]
    assert any("stat -c %h" in x for x in parts[:-2]), cmd
    assert parts[-2].startswith("shred -u -z -n 3 --"), cmd
    assert parts[-1].startswith("rm -r --"), cmd
    assert str(sandbox.etc) in cmd


@pytest.mark.parametrize("case", ["shred-fails", "link-count-unknown", "not-a-regular-file"])
def test_postremove_warning_never_suggests_rm_of_the_env_file(sandbox: Sandbox, case: str) -> None:
    """A failed stat or shred on a one-name file also stalls the retry: rm would expose the data."""
    if case == "not-a-regular-file":
        sandbox.env_file.mkdir(parents=True)
    else:
        sandbox.etc.mkdir(parents=True)
        sandbox.env_file.write_text("BUNKERWEB_API_TOKEN=dummy\n")
    if case == "shred-fails":
        sandbox._stub("shred", "exit 1\n")
    elif case == "link-count-unknown":
        sandbox._stub("stat", "exit 1\n")
    result = sandbox.run("postremove.sh", "purge")
    assert result.returncode == 0, result.stderr
    env = re.escape(str(sandbox.env_file))
    assert not re.search(rf"\brm\s+(?:-\S+\s+)*{env}(?:\s|$)", result.stderr), result.stderr
    assert not re.search(r"\brm\s+(?:-\S+\s+)*\S*mcp\.env(?:\s|$)", result.stderr), result.stderr
    assert "other names" not in result.stderr, result.stderr
    assert f"stat -c %h -- {sandbox.env_file}" not in result.stderr, result.stderr
    assert "inspect it by hand" in result.stderr, "tell the operator to look first"
    assert f"f={sandbox.env_file};" in result.stderr, "the retry command stays"
    assert f"rm -r -- {sandbox.etc}" in result.stderr


@pytest.mark.parametrize("arg", ["remove", "upgrade", "failed-upgrade", "1", "2"])
def test_postremove_without_purge_keeps_everything(sandbox: Sandbox, arg: str) -> None:
    sandbox.logs.mkdir(parents=True)
    sandbox.etc.mkdir(parents=True)
    sandbox.env_file.write_text("BUNKERWEB_WEBSOCKET_TOKEN=x\n")
    assert sandbox.run("postremove.sh", arg).returncode == 0
    assert "setfacl" not in sandbox.calls_text()
    assert sandbox.env_file.exists()


def test_postremove_purge_without_bunkerweb_logs(sandbox: Sandbox) -> None:
    sandbox.etc.mkdir(parents=True)
    assert sandbox.run("postremove.sh", "purge").returncode == 0
    assert "setfacl" not in sandbox.calls_text()
    assert not sandbox.etc.exists()


@pytest.mark.parametrize(
    ("arg", "stops"), [("remove", True), ("0", True), ("upgrade", False), ("1", False)]
)
def test_preremove_stops_only_on_removal(sandbox: Sandbox, arg: str, stops: bool) -> None:
    assert sandbox.run("preremove.sh", arg).returncode == 0
    calls = sandbox.calls_text()
    assert ("systemctl stop bunkerweb-mcp" in calls) is stops
    assert ("systemctl disable bunkerweb-mcp" in calls) is stops


def test_preinstall_is_harmless(sandbox: Sandbox) -> None:
    assert sandbox.run("preinstall.sh", "install").returncode == 0
    assert sandbox.calls_text() == ""


# --- static properties of the scripts and the build -------------------------------------------


@pytest.mark.parametrize("path", SHELL_FILES, ids=lambda p: p.name)
def test_shell_syntax(path: Path) -> None:
    assert path.read_text(encoding="utf-8").startswith("#!/bin/sh\n")
    assert subprocess.run(["/bin/sh", "-n", str(path)], check=False).returncode == 0


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_shellcheck_clean() -> None:
    result = subprocess.run(
        ["shellcheck", "--shell=sh", *map(str, SHELL_FILES)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout


def test_scripts_never_enable_start_or_use_the_nginx_group() -> None:
    for path in SCRIPTS.glob("*.sh"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"systemctl\s+(enable|start|restart|reload)", text), path
        assert "nginx" not in text, path
        assert "/etc/bunkerweb/" not in text, path  # BunkerWeb's own config is never touched


def test_only_postinstall_restarts_and_only_with_try_restart() -> None:
    for path in SCRIPTS.glob("*.sh"):
        text = path.read_text(encoding="utf-8")
        expected = 1 if path.name == "postinstall.sh" else 0
        assert len(re.findall(r"systemctl\s+try-restart", text)) == expected, path


def test_package_script_flags() -> None:
    text = (PKG / "package.sh").read_text(encoding="utf-8")
    assert "--config-files" not in text
    assert "--deb-no-default-config-files" in text
    assert "--depends acl" in text or '--depends "acl"' in text
    assert "--deb-suggests bunkerweb" in text
    # Without it an rpm erase leaves the empty app directory tree behind.
    assert "--directories /usr/share/bunkerweb-mcp" in text
    for hook in ("preinstall", "postinstall", "preremove", "postremove"):
        assert f"scripts/{hook}.sh" in text
    assert "/etc/bunkerweb" not in text.replace("/etc/bunkerweb-mcp", "")


def test_stage_script_uses_hashed_binary_only_installs() -> None:
    text = (PKG / "stage.sh").read_text(encoding="utf-8")
    assert "--only-binary :all:" in text
    assert "--require-hashes" in text
    assert "--no-deps" in text
    assert "--no-index" in text
    assert "requirements.txt" in text
    assert "usr/share/bunkerweb-mcp/lib" in text


def test_nothing_ships_an_env_file_or_world_writable_mode() -> None:
    assert not list(PKG.rglob(".env*"))
    for path in PKG.rglob("*"):
        if path.is_file():
            assert not path.stat().st_mode & stat.S_IWOTH, path
    assert os.access(CHECK, os.R_OK)


def test_matrix_file_has_no_stray_keys() -> None:
    allowed = {"name", "format", "python", "dockerfile"}
    data: Any = _distros()
    for entry in data:
        assert set(entry) == allowed


# --- smoke test script and the workflows that run it ---------------------------------------------

SMOKE = PKG / "smoke-test.sh"
WORKFLOWS = ROOT / ".github" / "workflows"


def _workflow(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return data


def test_smoke_test_is_executable_bash() -> None:
    assert os.access(SMOKE, os.X_OK)
    assert SMOKE.read_text(encoding="utf-8").startswith("#!/bin/bash\n")
    assert subprocess.run(["bash", "-n", str(SMOKE)], check=False).returncode == 0


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_smoke_test_shellcheck_clean() -> None:
    result = subprocess.run(
        ["shellcheck", "--shell=bash", str(SMOKE)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout


def test_smoke_test_covers_the_release_risks() -> None:
    text = SMOKE.read_text(encoding="utf-8")
    for needle in (
        "post(initialize, {})",  # same valid request without credentials
        "exc.code == 401",
        'exc.headers.get("WWW-Authenticate", "")',
        'challenge.split()[:1] == ["bearer"]',
        'raise AssertionError("MCP initialize accepted a missing token")',
        '{"Authorization": f"Bearer {token}"}',
        'post(initialize, {"x-mcp-token": token})',  # deprecated alias still works
        "--systemd",
        "MainPID",  # the running service restarts on upgrade
        ".rpmnew",  # no config backup files after an upgrade
        "getfacl",  # purge leaves no ACL entry behind
        "rpm -Uvh",
        "dpkg -i",
        "check_with BUNKERWEB_WEBSOCKET_TOKEN=",  # each client credential alone, and none
        "check_with MCP_READ_TOKEN=",
        "check_with MCP_OIDC_ISSUER=",
        'assert_eq "check with no client credential" "$(check_with)" 1',
    ):
        assert needle in text, needle
    # An unmanaged start never gets more privilege than the unit grants.
    assert "--no-new-privs" in text


def test_packages_workflow_is_reusable_and_read_only() -> None:
    workflow = _workflow("packages.yml")
    # PyYAML reads the "on" key as the boolean True.
    inputs = workflow[True]["workflow_call"]["inputs"]
    assert {"version", "targets"} <= set(inputs)
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        assert job["permissions"] == {"contents": "read"}, name
    text = (WORKFLOWS / "packages.yml").read_text(encoding="utf-8")
    assert "pkg-${{ matrix.distro }}-${{ matrix.arch }}-${{ inputs.version }}" in text
    assert "wheel-${{ inputs.version }}" in text  # two calls in one run never collide
    assert "ubuntu-24.04-arm" in text
    assert "id-token" not in text


def test_workflow_actions_are_pinned_to_a_commit() -> None:
    for name in ("packages.yml", "ci.yml"):
        for use in re.findall(r"^\s*(?:-\s+)?uses:\s*(\S+)", (WORKFLOWS / name).read_text(), re.M):
            if use.startswith("./"):
                continue
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", use), f"{name}: {use}"


def test_ci_builds_two_versions_and_smoke_tests_the_upgrade() -> None:
    jobs = _workflow("ci.yml")["jobs"]
    packages = jobs["packages"]
    assert packages["uses"] == "./.github/workflows/packages.yml"
    assert packages["strategy"]["matrix"]["version"] == ["0.0.1", "0.0.2"]
    assert json.loads(packages["with"]["targets"]) == [
        {"distro": "ubuntu-noble", "arch": "amd64"},
        {"distro": "rhel-8", "arch": "amd64"},
    ]
    assert packages["permissions"] == {"contents": "read"}
    smoke = jobs["package-smoke"]
    assert smoke["needs"] == "packages"
    assert smoke["permissions"] == {"contents": "read"}
    names = [
        step["with"]["name"]
        for step in smoke["steps"]
        if "download-artifact" in step.get("uses", "")
    ]
    assert names == [
        "pkg-${{ matrix.distro }}-amd64-0.0.1",
        "pkg-${{ matrix.distro }}-amd64-0.0.2",
    ]
    assert {(m["distro"], m["mode"]) for m in smoke["strategy"]["matrix"]["include"]} == {
        ("ubuntu-noble", "systemd"),
        ("rhel-8", "container"),
    }


def test_ci_image_jobs_send_the_client_token() -> None:
    jobs = _workflow("ci.yml")["jobs"]
    for name in ("container-arm64", "docker"):
        runs = [s["run"] for s in jobs[name]["steps"] if "run" in s]
        starts = [r for r in runs if "docker run --detach" in r]
        assert len(starts) == 1, name
        assert "--env BUNKERWEB_WEBSOCKET_TOKEN=ci-dummy" in starts[0], name
        for run in runs:
            if "/mcp" in run:
                assert "x-mcp-token: ci-dummy" in run, name
