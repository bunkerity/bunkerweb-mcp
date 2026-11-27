#!/bin/sh
# Runs before the files are removed: deb "remove" or "deconfigure", rpm $1 = 0 (last version
# going away). An upgrade ("upgrade", rpm $1 = 1) leaves the service as it is.
set -eu

case "${1:-}" in
remove | deconfigure | 0)
    if [ -d /run/systemd/system ]; then
        systemctl stop bunkerweb-mcp || true
        systemctl disable bunkerweb-mcp || true
    fi
    ;;
esac
exit 0
