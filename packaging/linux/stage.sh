#!/bin/sh
# Usage: stage.sh <distro-name> <arch>   (arch: amd64 or arm64)
#
# Runs in a stage builder image (Dockerfile-<distro>) with the repository mounted at /src and
# the project wheel already built into /src/dist/. Installs the hashed dependencies, then the
# wheel, with the distribution's own Python into
#   /src/dist/stage/<distro>-<arch>/usr/share/bunkerweb-mcp/lib
set -eu
umask 022

die() {
    echo "stage.sh: $1" >&2
    exit 1
}

[ $# -eq 2 ] || die "usage: stage.sh <distro-name> <arch>"
name=$1
arch=$2
case "$arch" in
amd64) machine=x86_64 ;;
arm64) machine=aarch64 ;;
*) die "unknown arch '$arch' (amd64 or arm64)" ;;
esac
[ "$(uname -m)" = "$machine" ] || die "this container is $(uname -m), not $arch"

src=${SRC_DIR:-/src}
python=${STAGE_PYTHON:?STAGE_PYTHON is not set; run this in a stage builder image}

# The image must be the one the matrix lists for this distribution.
listed=$("$python" -I -c 'import json, sys; print({e["name"]: e["python"] for e in json.load(open(sys.argv[1]))}.get(sys.argv[2], ""))' "$src/packaging/linux/distros.json" "$name")
[ "$listed" = "$python" ] || die "distros.json lists '$listed' for $name, this image has $python"

set -- "$src"/dist/bunkerweb_mcp-*.whl
[ $# -eq 1 ] && [ -f "$1" ] || die "expected exactly one wheel in $src/dist (uv build --wheel)"
wheel=$1

out=$src/dist/stage/$name-$arch
lib=$out/usr/share/bunkerweb-mcp/lib
rm -rf "$out"
mkdir -p "$lib"

# Wheels only, every hash checked: no compiler and no sdist build runs.
"$python" -m pip install --no-cache-dir --only-binary :all: --require-hashes --no-deps \
    --target "$lib" -r "$src/requirements.txt"
rm -rf "${lib:?}/bin"
# The project wheel is the code that was built from this checkout; nothing is fetched for it.
"$python" -m pip install --no-cache-dir --no-deps --no-index --target "$lib" "$wheel"

# Console scripts from the --target install carry the build host's interpreter path and the
# unit runs "python -m uvicorn", so they are not shipped.
rm -rf "${lib:?}/bin"

echo "stage.sh: staged $name $arch into $out"
