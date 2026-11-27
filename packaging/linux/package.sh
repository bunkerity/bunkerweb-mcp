#!/bin/sh
# Usage: package.sh <distro-name> <arch> <version>   (arch: amd64 or arm64)
#
# Runs in the fpm image (Dockerfile-fpm) with the repository mounted at /src, after stage.sh
# staged the same <distro-name> <arch>. Writes exactly one file into /src/dist/linux/:
#   deb: bunkerweb-mcp_<version>-1_<distro>_<amd64|arm64>.deb
#   rpm: bunkerweb-mcp-<version>-1.<distro>.<x86_64|aarch64>.rpm
# <version> goes into the package metadata only; the code is the staged wheel.
set -eu
umask 022

die() {
    echo "package.sh: $1" >&2
    exit 1
}

[ $# -eq 3 ] || die "usage: package.sh <distro-name> <arch> <version>"
name=$1
arch=$2
version=$3
case "$arch" in
amd64)
    deb_arch=amd64
    rpm_arch=x86_64
    ;;
arm64)
    deb_arch=arm64
    rpm_arch=aarch64
    ;;
*) die "unknown arch '$arch' (amd64 or arm64)" ;;
esac
case "$version" in
'' | *[!0-9A-Za-z.+~]*) die "invalid version '$version'" ;;
esac

src=${SRC_DIR:-/src}
pkg=$src/packaging/linux
stage=$src/dist/stage/$name-$arch
[ -d "$stage/usr/share/bunkerweb-mcp/lib" ] || die "nothing staged for $name $arch: run stage.sh first"

entry=$(ruby -rjson -e 'e = JSON.parse(File.read(ARGV[0])).find { |d| d["name"] == ARGV[1] }; exit 1 unless e; puts "#{e["format"]} #{e["python"]}"' "$pkg/distros.json" "$name") ||
    die "unknown distribution '$name'"
format=${entry% *}
python=${entry#* }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
root=$work/root
mkdir -p "$root"
cp -a "$stage/." "$root/"

app=$root/usr/share/bunkerweb-mcp
install -D -m 0755 "$pkg/bunkerweb-mcp-check" "$app/bin/bunkerweb-mcp-check"
install -D -m 0644 "$pkg/mcp.env.template" "$app/mcp.env.template"
sed "s#@PYTHON@#/usr/bin/$python#g" "$pkg/bunkerweb-mcp.service.in" >"$work/bunkerweb-mcp.service"
if grep -q '@PYTHON@' "$work/bunkerweb-mcp.service"; then
    die "unit still holds an unreplaced @PYTHON@"
fi
install -D -m 0644 "$work/bunkerweb-mcp.service" "$root/usr/lib/systemd/system/bunkerweb-mcp.service"

# Nothing group- or world-writable ships, and no .env can sit in the working directory.
chmod -R go-w "$root"
if [ -n "$(find "$root" -name '.env*' -print -quit)" ]; then
    die "a .env file is in the staged tree"
fi

mkdir -p "$src/dist/linux"
if [ "$format" = deb ]; then
    out=$src/dist/linux/bunkerweb-mcp_${version}-1_${name}_${deb_arch}.deb
    target_arch=$deb_arch
else
    out=$src/dist/linux/bunkerweb-mcp-${version}-1.${name}.${rpm_arch}.rpm
    target_arch=$rpm_arch
fi
rm -f "$out"

set -- -s dir -t "$format" -n bunkerweb-mcp -v "$version" --iteration 1 -a "$target_arch" \
    -p "$out" -C "$root" \
    --description "MCP server for the BunkerWeb API" \
    --url "https://github.com/bunkerity/bunkerweb-mcp" \
    --category admin --license MIT --vendor Bunkerity --maintainer "Bunkerity <contact@bunkerity.com>" \
    --depends "$python" --depends acl \
    --before-install "$pkg/scripts/preinstall.sh" \
    --after-install "$pkg/scripts/postinstall.sh" \
    --before-remove "$pkg/scripts/preremove.sh" \
    --after-remove "$pkg/scripts/postremove.sh"
if [ "$format" = deb ]; then
    set -- "$@" --deb-suggests bunkerweb --deb-no-default-config-files --deb-user root --deb-group root
else
    # --directories makes the rpm own the app tree, so an erase removes it instead of leaving
    # the (empty) directories behind; a deb always owns the directories it ships.
    set -- "$@" --rpm-tag "Suggests: bunkerweb" --rpm-digest sha256 --rpm-user root --rpm-group root \
        --directories /usr/share/bunkerweb-mcp
fi
bundle exec fpm "$@" usr

[ -f "$out" ] || die "fpm did not write $out"
echo "package.sh: wrote $out"
