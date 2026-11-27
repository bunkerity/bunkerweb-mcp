#!/bin/sh
# Runs after the files are unpacked: deb "configure" (fresh or upgrade), rpm $1 = 1 or 2.
# Never enables or starts the unit: the operator sets the API token first. On an upgrade it
# restarts the unit only when it is already active (try-restart).
set -eu

SERVICE_USER=bunkerweb-mcp
CONF_DIR=/etc/bunkerweb-mcp
ENV_FILE=$CONF_DIR/mcp.env
APP_DIR=/usr/share/bunkerweb-mcp
LOG_DIR=/var/log/bunkerweb

if ! getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
    shell=/usr/sbin/nologin
    [ -x "$shell" ] || shell=/sbin/nologin
    [ -x "$shell" ] || shell=/bin/false
    useradd --system --user-group --no-create-home --home-dir /nonexistent \
        --shell "$shell" "$SERVICE_USER"
fi

mkdir -p "$CONF_DIR"
chown "root:$SERVICE_USER" "$CONF_DIR"
chmod 0750 "$CONF_DIR"

# Create mcp.env only when it is missing; an existing file is never edited or replaced.
if [ ! -e "$ENV_FILE" ] && [ ! -L "$ENV_FILE" ]; then
    token=$(head -c 32 /dev/urandom | base64 | tr -d '/+=')
    if [ -z "$token" ]; then
        echo "bunkerweb-mcp: could not generate BUNKERWEB_WEBSOCKET_TOKEN" >&2
        exit 1
    fi
    umask 077
    tmp=$(mktemp "$CONF_DIR/.mcp.env.XXXXXX")
    {
        cat "$APP_DIR/mcp.env.template"
        printf '\n# Generated at install.\nBUNKERWEB_WEBSOCKET_TOKEN=%s\n' "$token"
        if [ -d "$LOG_DIR" ]; then
            printf 'BUNKERWEB_LOGS_PATH=%s\n' "$LOG_DIR"
        fi
    } >"$tmp"
    chown "root:$SERVICE_USER" "$tmp"
    chmod 0640 "$tmp"
    # A hard link fails when the file appeared meanwhile, so nothing is ever overwritten.
    ln "$tmp" "$ENV_FILE" 2>/dev/null || true
    rm -f "$tmp"
    if [ ! -f "$ENV_FILE" ]; then
        echo "bunkerweb-mcp: could not create $ENV_FILE" >&2
        exit 1
    fi
    created=1
fi

# Read access to BunkerWeb's logs through ACLs, for what exists now and for new files.
if [ -d "$LOG_DIR" ]; then
    if setfacl -R -m "u:$SERVICE_USER:rX" "$LOG_DIR" &&
        setfacl -R -d -m "u:$SERVICE_USER:rX" "$LOG_DIR"; then
        :
    else
        echo "bunkerweb-mcp: could not set ACLs on $LOG_DIR; the log tools will not be readable" >&2
    fi
fi

if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || true
fi

# An upgrade replaces the code under a running service, so restart it onto the new code.
# try-restart only touches an active unit: a stopped or disabled service stays that way, and
# a fresh install never starts one. deb passes "configure <previous-version>", rpm passes 2.
upgrade=0
case "${1:-}" in
configure) [ -n "${2:-}" ] && upgrade=1 ;;
2) upgrade=1 ;;
esac
if [ "$upgrade" = 1 ] && [ -d /run/systemd/system ]; then
    systemctl try-restart bunkerweb-mcp.service ||
        echo "bunkerweb-mcp: could not restart bunkerweb-mcp.service; check its status and restart it by hand" >&2
fi

if [ "${created:-0}" = 1 ]; then
    "$APP_DIR/bin/bunkerweb-mcp-check" --steps
fi
exit 0
