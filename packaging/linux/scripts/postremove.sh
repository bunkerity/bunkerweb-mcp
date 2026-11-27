#!/bin/sh
# Runs after the files are removed. Only a purge (deb "purge", rpm $1 = 0) deletes the config
# and the log ACLs. It always exits 0: a failing postrm leaves dpkg or rpm half-removed, so a
# problem becomes a warning on stderr that names the command to run.
set -eu

SERVICE_USER=bunkerweb-mcp
CONF_DIR=/etc/bunkerweb-mcp
ENV_FILE=$CONF_DIR/mcp.env
LOG_DIR=/var/log/bunkerweb

# The service account stays on purge, as the Fedora packaging guidelines require: a freed UID
# could be reused by another account, which would then inherit any numeric ACL entry left behind.

# One fixed command with no file name in it: a leftover path could hold a quote, so it is only
# ever printed as text, never inside a command meant to be pasted.
print_acl_fix() {
    echo "  setfacl -R -x u:$SERVICE_USER $LOG_DIR && setfacl -R -d -x u:$SERVICE_USER $LOG_DIR" >&2
}

# Removes the access and the default ACL entries postinstall granted, then checks they are gone.
purge_log_acls() {
    [ -d "$LOG_DIR" ] || return 0
    setfacl -R -x "u:$SERVICE_USER" "$LOG_DIR" || true
    setfacl -R -d -x "u:$SERVICE_USER" "$LOG_DIR" || true
    if ! left=$(getfacl -R -p "$LOG_DIR" 2>/dev/null); then
        echo "bunkerweb-mcp: could not check the ACLs on $LOG_DIR; make sure $SERVICE_USER can no longer read them:" >&2
        print_acl_fix
        return 0
    fi
    # One "kind path" line per file or directory that still carries an entry.
    left=$(printf '%s\n' "$left" | awk -v u="$SERVICE_USER" '
        /^# file: / { path = substr($0, 9) }
        index($0, "user:" u ":") == 1 { print "access " path }
        index($0, "default:user:" u ":") == 1 { print "default " path }')
    [ -n "$left" ] || return 0
    printf '%s\n' "$left" | while IFS= read -r line; do
        kind=${line%% *}
        path=${line#* }
        if [ "$kind" = default ]; then
            echo "bunkerweb-mcp: $path still has a default ACL entry for $SERVICE_USER" >&2
        else
            echo "bunkerweb-mcp: $path still has an ACL entry for $SERVICE_USER" >&2
        fi
    done
    echo "bunkerweb-mcp: remove every leftover entry with:" >&2
    print_acl_fix
}

# mcp.env holds credentials: overwrite it before unlinking, but only when this is its sole name.
# shred changes the inode, so a file with another hard link would be zeroed under that link too.
# Returns 1, with KEEP_REASON set, when the file must stay: shred was due and failed (unlinking
# would leave the credentials readable on disk), or the link count could not be trusted (shred
# might zero another name, rm might leave the data). Only a missing file, a symlink or a file with
# another name is unlinked without shred.
remove_env_file() {
    if [ -L "$ENV_FILE" ]; then
        rm -f -- "$ENV_FILE" || true
        return 0
    fi
    [ -e "$ENV_FILE" ] || return 0
    if [ ! -f "$ENV_FILE" ]; then
        KEEP_REASON="it is not a regular file"
        return 1
    fi
    links=$(stat -c %h -- "$ENV_FILE" 2>/dev/null) || links=
    case $links in
    '' | *[!0-9]*)
        KEEP_REASON="could not check its link count"
        return 1
        ;;
    1)
        if ! shred -u -z -n 3 -- "$ENV_FILE" 2>/dev/null; then
            KEEP_REASON="could not shred it"
            return 1
        fi
        ;;
    *) rm -f -- "$ENV_FILE" || true ;;
    esac
    return 0
}

if [ -d /run/systemd/system ]; then
    systemctl daemon-reload || true
fi

case "${1:-}" in
purge | 0)
    purge_log_acls
    if remove_env_file; then
        rm -rf -- "$CONF_DIR"
    else
        echo "bunkerweb-mcp: $KEEP_REASON, so $ENV_FILE was kept, and so was $CONF_DIR." >&2
        echo "  Once it is safe, delete both with this one command (it re-checks first):" >&2
        echo "  f=$ENV_FILE; [ -f \"\$f\" ] && [ ! -L \"\$f\" ] && [ \"\$(stat -c %h -- \"\$f\")\" = 1 ] && shred -u -z -n 3 -- \"\$f\" && rm -r -- $CONF_DIR" >&2
        echo "  If it does nothing, $ENV_FILE is not a regular file with a single name: inspect it by hand before deleting anything." >&2
    fi
    ;;
esac
exit 0
