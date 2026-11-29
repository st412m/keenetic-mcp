#!/bin/sh
#
# keenetic-mcp installer bootstrap (Entware on a Keenetic router).
#
#   sh install.sh [--version vX.Y.Z | --from-dir PATH] [--yes]
#   sh install.sh --uninstall | --show-url | --publish [--yes]
#
# Install or update: fetches a release (the latest one, or --version), or
# copies a local directory (--from-dir), into /opt/<name>.new and hands over
# to installer.py from it. --uninstall, --show-url and --publish run the
# installer.py of the installed copy.
#
# Environment: KM_NAME (default keenetic-mcp) and KM_PORT (default 9584) give
# the directory /opt/<KM_NAME>, the init script /opt/etc/init.d/S99<KM_NAME>
# and the KeenDNS name. KM_DEBUG=1 shows Python tracebacks.

REPO="st412m/keenetic-mcp"
ENTWARE_DOC="https://github.com/$REPO#step-1--install-entware"

NAME="${KM_NAME:-keenetic-mcp}"
PORT="${KM_PORT:-9584}"
TARGET="/opt/$NAME"
STAGED="$TARGET.new"
TARBALL="/tmp/$NAME-release.tar.gz"
GIT_MSG="This is a git install. Update it with: cd $TARGET && git pull --ff-only && /opt/etc/init.d/S99$NAME restart. To switch to the installer, see https://github.com/$REPO/blob/main/docs/installation.md#switching-from-git"

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

usage() {
    sed -n '3,15s/^# \{0,1\}//p' "$0"
}

MODE="install"
VERSION=""
FROM_DIR=""
YES=""
while [ $# -gt 0 ]; do
    case "$1" in
        --version)
            [ $# -ge 2 ] || die "--version needs a tag, e.g. --version v2.10.0"
            VERSION="$2"
            shift 2
            ;;
        --from-dir)
            [ $# -ge 2 ] || die "--from-dir needs a directory"
            FROM_DIR="$2"
            shift 2
            ;;
        --yes|-y) YES="--yes"; shift ;;
        --uninstall) MODE="uninstall"; shift ;;
        --show-url) MODE="show-url"; shift ;;
        --publish) MODE="publish"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option '$1', see: sh $0 --help" ;;
    esac
done

case "$NAME" in
    ""|-*|*[!a-z0-9-]*) die "KM_NAME may contain only a-z, 0-9 and '-': '$NAME'" ;;
esac
case "$PORT" in
    ""|*[!0-9]*) die "KM_PORT must be a number: '$PORT'" ;;
esac
[ -n "$VERSION" ] && [ -n "$FROM_DIR" ] && die "use either --version or --from-dir, not both"

if [ -n "$FROM_DIR" ]; then
    [ -d "$FROM_DIR" ] || die "--from-dir: '$FROM_DIR' is not a directory"
    CR=$(printf '\r')
    for f in install.sh init.d/S99keenetic-mcp; do
        [ -f "$FROM_DIR/$f" ] || die "--from-dir: '$FROM_DIR' has no $f, it is not a keenetic-mcp directory"
        if grep -q "$CR" "$FROM_DIR/$f"; then
            die "--from-dir: $FROM_DIR/$f has Windows line endings (CR): check it out with LF line endings, or run: sed -i 's/\\r\$//' '$FROM_DIR/$f'"
        fi
    done
fi

[ -x /opt/bin/opkg ] || die "Install Entware first: $ENTWARE_DOC"

# Before anything is downloaded or created.
[ -d "$TARGET/.git" ] && die "$GIT_MSG"
if [ -e "$STAGED" ]; then
    rm -rf "$STAGED" || die "cannot remove $STAGED left by an earlier run: remove it by hand"
fi

if [ "$MODE" != "install" ]; then
    [ -f "$TARGET/installer.py" ] || die "$NAME is not installed in $TARGET (KM_NAME selects another copy)"
    command -v python3 >/dev/null 2>&1 || die "python3 is missing: opkg install python3"
    exec python3 "$TARGET/installer.py" --mode "$MODE" --target "$TARGET" \
        --name "$NAME" --port "$PORT" ${YES:+"$YES"}
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "Installing python3..."
    opkg install python3 || die "opkg could not install python3: run 'opkg update', then this script again"
fi

cleanup() {
    rm -rf "$STAGED" "$TARBALL"
}
trap cleanup EXIT
trap 'exit 1' INT TERM HUP

LOCAL=""
if [ -n "$FROM_DIR" ]; then
    echo "Copying $FROM_DIR to $STAGED"
    python3 - "$FROM_DIR" "$STAGED" <<'EOF' || die "could not copy '$FROM_DIR' to $STAGED"
import shutil
import sys

shutil.copytree(sys.argv[1], sys.argv[2],
                ignore=shutil.ignore_patterns(".git", ".env", "__pycache__", "CLAUDE.md",
                                              ".claude", ".ruff_cache", ".pytest_cache",
                                              ".venv"))
EOF
    LOCAL="--local"
else
    command -v curl >/dev/null 2>&1 || die "curl is missing: opkg install curl"
    if [ -z "$VERSION" ]; then
        echo "Looking up the latest release..."
        VERSION=$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" |
            python3 -c 'import json, sys; print(json.load(sys.stdin)["tag_name"])') ||
            die "could not read the latest release from GitHub: check the internet connection, or pass --version vX.Y.Z"
    fi
    case "$VERSION" in
        v[0-9]*) ;;
        *) die "'$VERSION' is not a release tag, e.g. v2.10.0" ;;
    esac
    echo "Downloading $VERSION..."
    curl -fL -sS -o "$TARBALL" "https://github.com/$REPO/archive/refs/tags/$VERSION.tar.gz" ||
        die "could not download $VERSION: check the tag and the internet connection"
    python3 - "$TARBALL" "$STAGED" <<'EOF' || die "could not unpack $VERSION"
import os
import sys
import tarfile

src, dst = sys.argv[1], sys.argv[2]
with tarfile.open(src) as tar:
    members = []
    for m in tar.getmembers():
        # Drop the top-level directory (keenetic-mcp-<version>/).
        rest = m.name.split("/", 1)[1] if "/" in m.name else ""
        if not rest:
            continue
        m.name = rest
        members.append(m)
    os.makedirs(dst)
    tar.extractall(dst, members=members, filter="data")
EOF
    rm -f "$TARBALL"
    [ -f "$STAGED/installer.py" ] || die "$VERSION has no installer; use v2.10.0 or later"
fi

trap - EXIT INT TERM HUP
exec python3 "$STAGED/installer.py" --mode install --target "$TARGET" \
    --staged "$STAGED" --name "$NAME" --port "$PORT" ${YES:+"$YES"} ${LOCAL:+"$LOCAL"}
