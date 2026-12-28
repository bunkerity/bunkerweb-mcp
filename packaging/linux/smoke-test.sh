#!/bin/bash
# Usage: smoke-test.sh <package-A> <package-B> [--systemd]
#
# Installs, runs, upgrades and purges a bunkerweb-mcp deb or rpm on THIS machine and stops at
# the first broken assertion. A and B are the same tree built as two versions (0.0.1, 0.0.2).
# It changes the host (packages, /etc/bunkerweb-mcp, /var/log/bunkerweb, port 8080): run it in
# a throwaway container or CI runner, as root.
#
#   Without --systemd (a container): the service starts the way the unit does, as the
#   bunkerweb-mcp user through setpriv, with the unit's Environment= lines and mcp.env.
#   With --systemd: a real systemd runs the unit, so its hardening is exercised, and the
#   upgrade must restart the running service (new PID) while it stays disabled.
set -euo pipefail

APP=/usr/share/bunkerweb-mcp
CONF_DIR=/etc/bunkerweb-mcp
ENV_FILE=$CONF_DIR/mcp.env
LOG_DIR=/var/log/bunkerweb
UNIT=/usr/lib/systemd/system/bunkerweb-mcp.service
SERVICE=bunkerweb-mcp
SVC_USER=bunkerweb-mcp

systemd=0
pkgs=()
for arg in "$@"; do
    case "$arg" in
    --systemd) systemd=1 ;;
    -*) echo "smoke-test: unknown option $arg" >&2; exit 2 ;;
    *) pkgs+=("$arg") ;;
    esac
done
[ "${#pkgs[@]}" -eq 2 ] || { echo "usage: smoke-test.sh <package-A> <package-B> [--systemd]" >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || { echo "smoke-test: run as root" >&2; exit 2; }
pkg_a=$(realpath "${pkgs[0]}")
pkg_b=$(realpath "${pkgs[1]}")
[ -f "$pkg_a" ] && [ -f "$pkg_b" ] || { echo "smoke-test: package file missing" >&2; exit 2; }
case "$pkg_a" in
*.deb) format=deb ;;
*.rpm) format=rpm ;;
*) echo "smoke-test: $pkg_a is neither a .deb nor an .rpm" >&2; exit 2 ;;
esac

work=$(mktemp -d)
svc_pid=
cleanup() {
    [ -n "$svc_pid" ] && kill "$svc_pid" 2>/dev/null || true
    rm -rf "$work"
}
trap cleanup EXIT

step() { printf '\n== %s\n' "$*"; }
ok() { printf 'ok   %s\n' "$*"; }
fail() {
    printf 'FAIL %s\n' "$*" >&2
    if [ -f "$work/service.log" ]; then
        echo "--- service log (tail)" >&2
        tail -n 40 "$work/service.log" >&2 || true
    fi
    if [ "$systemd" = 1 ]; then
        journalctl -u "$SERVICE" --no-pager -n 40 >&2 2>/dev/null || true
    fi
    exit 1
}
assert_eq() { # <what> <got> <want>
    [ "$2" = "$3" ] || fail "$1: got '$2', want '$3'"
    ok "$1 = $3"
}
assert() { # <what> <command...>
    local what=$1 out
    shift
    out=$("$@" 2>&1) || fail "$what ($(printf '%s' "$out" | tail -n 1))"
    ok "$what"
}
assert_not() { # <what> <command...>
    local what=$1
    shift
    if "$@" >/dev/null 2>&1; then fail "$what"; fi
    ok "$what"
}

# --- package manager -------------------------------------------------------------------------

installed() {
    if [ "$format" = deb ]; then
        dpkg-query -W -f='${Status}' bunkerweb-mcp 2>/dev/null | grep -q 'ok installed'
    else
        rpm -q bunkerweb-mcp >/dev/null 2>&1
    fi
}
installed_version() {
    if [ "$format" = deb ]; then
        dpkg-query -W -f='${Version}' bunkerweb-mcp
    else
        rpm -q --qf '%{VERSION}-%{RELEASE}' bunkerweb-mcp
    fi
}
package_version() { # <file>
    if [ "$format" = deb ]; then
        dpkg-deb -f "$1" Version
    else
        rpm -qp --qf '%{VERSION}-%{RELEASE}' "$1" 2>/dev/null
    fi
}
fresh_install() { # the package manager resolves the dependencies (python, acl)
    if [ "$format" = deb ]; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq
        apt-get install -y --no-install-recommends "$1"
    else
        dnf install -y --setopt=install_weak_deps=False "$1"
    fi
}
upgrade_install() { # the low-level tool, as an operator upgrading a downloaded file would
    if [ "$format" = deb ]; then
        DEBIAN_FRONTEND=noninteractive dpkg -i "$1"
    else
        rpm -Uvh "$1"
    fi
}
purge() {
    if [ "$format" = deb ]; then
        dpkg --purge bunkerweb-mcp
    else
        rpm -e bunkerweb-mcp
    fi
}

# --- service ---------------------------------------------------------------------------------

as_service() { setpriv --reuid="$SVC_USER" --regid="$SVC_USER" --clear-groups --no-new-privs "$@"; }
token() { sed -n 's/^BUNKERWEB_WEBSOCKET_TOKEN=//p' "$ENV_FILE" | head -n 1; }
unit_python() { sed -n 's/^ExecStart=\([^ ]*\) .*/\1/p' "$UNIT"; }

# Starts the unit's ExecStartPre and ExecStart without systemd, as the service user, with the
# unit's Environment= lines and mcp.env: the same inputs systemd would give them.
start_unmanaged() {
    local exec_line
    exec_line=$(sed -n 's/^ExecStart=//p' "$UNIT")
    (
        set -a
        while IFS= read -r kv; do export "${kv?}"; done < <(sed -n 's/^Environment=//p' "$UNIT")
        # shellcheck disable=SC1090
        . "$ENV_FILE"
        set +a
        cd "$APP"
        as_service "$APP/bin/bunkerweb-mcp-check"
        # shellcheck disable=SC2086,SC2294
        eval "exec setpriv --reuid=$SVC_USER --regid=$SVC_USER --clear-groups --no-new-privs $exec_line"
    ) >"$work/service.log" 2>&1 &
    svc_pid=$!
}
service_start() {
    if [ "$systemd" = 1 ]; then
        systemctl start "$SERVICE"
    else
        start_unmanaged
    fi
}
service_stop() {
    if [ "$systemd" = 1 ]; then
        systemctl stop "$SERVICE"
    elif [ -n "$svc_pid" ]; then
        kill "$svc_pid" 2>/dev/null || true
        wait "$svc_pid" 2>/dev/null || true
        svc_pid=
    fi
}
service_pid() {
    if [ "$systemd" = 1 ]; then
        systemctl show -p MainPID --value "$SERVICE"
    else
        echo "$svc_pid"
    fi
}

# --- HTTP probe, in the package's own Python (a container may have no curl) -------------------

cat >"$work/probe.py" <<'PY'
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8080"
# A tool that changes BunkerWeb state; the service runs with MCP_READ_ONLY=true.
WRITE_TOOL = re.compile(
    r"^(create|delete|update|add|remove|set|stop|start|restart|reload|install|uninstall|ban|unban"
    r"|upload|run|trigger|flush|clear|purge|apply|enable|disable)_"
)


def post(payload, credentials, protocol=None):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **credentials,
    }
    if protocol:
        headers["MCP-Protocol-Version"] = protocol
    request = urllib.request.Request(
        BASE + "/mcp/", data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        body = response.read().decode()
        kind = response.headers.get("Content-Type", "")
    if not body.strip():
        return None
    if "text/event-stream" in kind:
        events = [ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:")]
        body = events[-1]
    return json.loads(body)


def health():
    with urllib.request.urlopen(BASE + "/health", timeout=5) as response:
        assert response.status == 200, response.status
        assert json.loads(response.read())["status"] == "healthy"


def tools():
    token = os.environ["SMOKE_MCP_TOKEN"]
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "smoke-test", "version": "0"},
        },
    }
    try:
        post(initialize, {})
    except urllib.error.HTTPError as exc:
        assert exc.code == 401, f"missing token returned HTTP {exc.code}, expected 401"
        challenge = exc.headers.get("WWW-Authenticate", "").lower()
        assert challenge.split()[:1] == ["bearer"], "missing Bearer challenge"
        print("missing token returned HTTP 401 with Bearer challenge")
    else:
        raise AssertionError("MCP initialize accepted a missing token")

    legacy = post(initialize, {"x-mcp-token": token})
    assert legacy["result"]["protocolVersion"], "legacy x-mcp-token initialize failed"
    bearer = {"Authorization": f"Bearer {token}"}
    init = post(initialize, bearer)
    protocol = init["result"]["protocolVersion"]
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, bearer, protocol)
    listing = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, bearer, protocol)
    found = listing["result"]["tools"]
    assert found, "tools/list returned no tools"
    for tool in found:
        name = tool["name"]
        assert not WRITE_TOOL.match(name), f"write tool {name} is exposed"
        hint = (tool.get("annotations") or {}).get("readOnlyHint")
        assert hint is not False, f"{name} is annotated as a write tool"
    print(f"Bearer tools/list returned {len(found)} read-only tools")


if __name__ == "__main__":
    command = sys.argv[1]
    deadline = time.monotonic() + (int(sys.argv[2]) if len(sys.argv) > 2 else 0)
    while True:
        try:
            {"health": health, "tools": tools}[command]()
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
PY
probe() { # <health|tools> [wait-seconds]
    SMOKE_MCP_TOKEN=$(token) "$(unit_python)" -I "$work/probe.py" "$@"
}

# --- checks shared by the scenarios ---------------------------------------------------------

stray_files() {
    find "$CONF_DIR" "$APP" /usr/lib/systemd/system -path '*bunkerweb-mcp*' \
        \( -name '*.dpkg-*' -o -name '*.rpmnew' -o -name '*.rpmsave' -o -name '*.rpmorig' \) \
        -print 2>/dev/null
}
acl_entries() { # bunkerweb-mcp ACL entries left under the log directory
    getfacl -R -p "$LOG_DIR" 2>/dev/null | grep -c "$SVC_USER" || true
}
default_acl_entries() { # default (inherited) entries only: they decide who reads future files
    getfacl -R -p "$LOG_DIR" 2>/dev/null | grep -c "^default:user:$SVC_USER:" || true
}
state_of() { # <enabled|active>
    if [ "$1" = enabled ]; then systemctl is-enabled "$SERVICE" 2>/dev/null || true
    else systemctl is-active "$SERVICE" 2>/dev/null || true; fi
}

# --- preconditions: refuse to run on a machine that already has any of this ------------------

step "preconditions"
assert_not "no bunkerweb-mcp package installed" installed
assert_not "$CONF_DIR does not exist" test -e "$CONF_DIR"
assert_not "$LOG_DIR does not exist" test -e "$LOG_DIR"
[ "$systemd" = 1 ] || assert "setpriv is available" command -v setpriv
had_bunkerweb_etc=0
[ -e /etc/bunkerweb ] && had_bunkerweb_etc=1
ver_a=$(package_version "$pkg_a")
ver_b=$(package_version "$pkg_b")
[ "$ver_a" != "$ver_b" ] || fail "A and B carry the same version ($ver_a)"
ok "A is $ver_a and B is $ver_b"

# --- scenario 2 first: a host with BunkerWeb logs; ACLs, rotation, purge ----------------------

step "logs: install on a host with /var/log/bunkerweb"
mkdir -p "$LOG_DIR/nested"
chmod 0750 "$LOG_DIR" "$LOG_DIR/nested"
echo "before" >"$LOG_DIR/existing.log"
echo "nested" >"$LOG_DIR/nested/old.log"
chmod 0640 "$LOG_DIR/existing.log" "$LOG_DIR/nested/old.log"
fresh_install "$pkg_a"
assert_eq "installed version" "$(installed_version)" "$ver_a"
assert "mcp.env sets BUNKERWEB_LOGS_PATH" grep -Fxq "BUNKERWEB_LOGS_PATH=$LOG_DIR" "$ENV_FILE"
assert "the service user reads the existing 0640 log" as_service cat "$LOG_DIR/existing.log"
assert "the service user reads a nested log" as_service cat "$LOG_DIR/nested/old.log"
# A rotation creates a new root-owned 0640 file the way logrotate does: create, then chmod.
# Not "install -m 640 /dev/null": install copies the source's ACL and drops the inherited one.
(umask 077 && echo "rotated" >"$LOG_DIR/new.log")
chmod 0640 "$LOG_DIR/new.log"
assert "the service user reads a file created after install" as_service cat "$LOG_DIR/new.log"
assert_eq "the service user cannot write the logs" \
    "$(as_service sh -c "echo x >> '$LOG_DIR/existing.log'" >/dev/null 2>&1 && echo writable || echo read-only)" read-only
assert_eq "the log files keep mode 640" "$(stat -c %a "$LOG_DIR/existing.log")" 640

step "logs: purge removes every ACL entry"
purge
assert_not "package gone after purge" installed
assert_eq "bunkerweb-mcp ACL entries left" "$(acl_entries)" 0
assert_eq "bunkerweb-mcp default ACL entries left" "$(default_acl_entries)" 0
assert_not "mcp.env is gone after purge" test -e "$ENV_FILE"
assert_not "$CONF_DIR is gone after purge" test -e "$CONF_DIR"
assert "the service user is kept" getent passwd "$SVC_USER"
assert_not "the service user no longer reads the log" as_service cat "$LOG_DIR/existing.log"
assert "the log files are still there" test -f "$LOG_DIR/existing.log"
rm -rf "$LOG_DIR" # created by this script

# --- scenario 1: no BunkerWeb on the host; install, run, upgrade over an edited mcp.env ------

step "install A on a host without BunkerWeb"
fresh_install "$pkg_a"
assert_eq "installed version" "$(installed_version)" "$ver_a"
assert "mcp.env exists" test -f "$ENV_FILE"
assert_eq "mcp.env mode and owner" "$(stat -c '%a %U:%G' "$ENV_FILE")" "640 root:$SVC_USER"
assert_eq "config directory mode and owner" "$(stat -c '%a %U:%G' "$CONF_DIR")" "750 root:$SVC_USER"
assert "mcp.env holds a non-empty BUNKERWEB_WEBSOCKET_TOKEN" grep -Eq '^BUNKERWEB_WEBSOCKET_TOKEN=.+' "$ENV_FILE"
assert_not "BUNKERWEB_LOGS_PATH is unset without $LOG_DIR" grep -Eq '^[[:space:]]*BUNKERWEB_LOGS_PATH=' "$ENV_FILE"
assert_not "$LOG_DIR was not created" test -e "$LOG_DIR"
assert "the unit is installed" test -f "$UNIT"
assert "the service user has no login shell" sh -c "getent passwd $SVC_USER | cut -d: -f7 | grep -Eq 'nologin|false'"
if [ "$had_bunkerweb_etc" = 0 ]; then
    assert_not "/etc/bunkerweb was not created" test -e /etc/bunkerweb
fi
if [ "$systemd" = 1 ]; then
    assert_eq "unit is-enabled" "$(state_of enabled)" disabled
    assert_eq "unit is-active" "$(state_of active)" inactive
fi

step "the check script refuses before the API token is set"
check_status=0
(
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
    "$APP/bin/bunkerweb-mcp-check"
) >/dev/null 2>&1 || check_status=$?
assert_eq "bunkerweb-mcp-check exit status" "$check_status" 1

step "the check script accepts each client credential alone and refuses none"
check_with() { # <assignment...>; prints the exit status of the check script
    local status=0
    env -i MCP_ENV_FILE="$ENV_FILE" BUNKERWEB_API_TOKEN=dummy "$@" \
        "$APP/bin/bunkerweb-mcp-check" >/dev/null 2>&1 || status=$?
    echo "$status"
}
assert_eq "check with BUNKERWEB_WEBSOCKET_TOKEN alone" "$(check_with BUNKERWEB_WEBSOCKET_TOKEN=x)" 0
assert_eq "check with MCP_READ_TOKEN alone" "$(check_with MCP_READ_TOKEN=x)" 0
assert_eq "check with MCP_OIDC_ISSUER alone" "$(check_with MCP_OIDC_ISSUER=https://id.example.com)" 0
assert_eq "check with no client credential" "$(check_with)" 1

step "set BUNKERWEB_API_TOKEN and start the service"
printf 'BUNKERWEB_API_TOKEN=dummy\n' >>"$ENV_FILE"
service_start
probe health 60 || fail "GET /health did not answer 200"
ok "GET /health answers 200"
tools_out=$(probe tools 30) || fail "MCP initialize + tools/list failed"
ok "MCP auth and tools/list: $tools_out"
assert_eq "the service runs as $SVC_USER" "$(stat -c %U "/proc/$(service_pid)")" "$SVC_USER"
pid_a=$(service_pid)

step "upgrade to B over an edited mcp.env"
printf '# edited by the operator\n' >>"$ENV_FILE"
cp -p "$ENV_FILE" "$work/mcp.env.before"
stat -c '%a %U:%G' "$ENV_FILE" >"$work/mcp.env.mode"
upgrade_install "$pkg_b"
assert_eq "installed version" "$(installed_version)" "$ver_b"
assert_eq "mcp.env checksum (byte-identical)" "$(sha256sum <"$ENV_FILE")" "$(sha256sum <"$work/mcp.env.before")"
assert_eq "mcp.env mode and owner unchanged" "$(stat -c '%a %U:%G' "$ENV_FILE")" "$(cat "$work/mcp.env.mode")"
assert_eq "stray .dpkg-*, .rpmnew and .rpmsave files" "$(stray_files | wc -l | tr -d ' ')" 0
if [ "$systemd" = 1 ]; then
    probe health 60 || fail "GET /health did not answer after the upgrade"
    pid_b=$(service_pid)
    [ -n "$pid_b" ] && [ "$pid_b" != 0 ] && [ "$pid_b" != "$pid_a" ] || fail "service PID did not change on upgrade ($pid_a -> $pid_b)"
    ok "the running service restarted on upgrade (PID $pid_a -> $pid_b)"
    assert_eq "unit is-active after upgrade" "$(state_of active)" active
    assert_eq "unit is-enabled after upgrade" "$(state_of enabled)" disabled
else
    service_stop
    service_start
fi
probe health 60 || fail "GET /health did not answer on B"
ok "GET /health answers 200 on B"
tools_out=$(probe tools 30) || fail "MCP tools/list failed on B"
ok "MCP tools/list on B: $tools_out"

step "purge"
service_stop
purge
assert_not "package gone after purge" installed
assert_not "$APP is gone" test -e "$APP"
assert_not "$CONF_DIR is gone" test -e "$CONF_DIR"
assert_not "mcp.env is gone" test -e "$ENV_FILE"
assert "the service user is kept" getent passwd "$SVC_USER"
assert_not "the unit file is gone" test -e "$UNIT"

printf '\nsmoke-test: all assertions passed (%s, %s)\n' "$format" "$([ "$systemd" = 1 ] && echo systemd || echo no-systemd)"
