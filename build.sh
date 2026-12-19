#!/bin/sh
# スワップマネージャー (xyz.enoki.swapmanager): build a .deb package.
#
#   ./build.sh [VERSION] [OUTPUT_DIR]   # default output: dist/swap-manager.deb
#
# Installing the .deb (sudo apt install ./dist/swap-manager.deb):
#   - installs dependencies: python3, python3-pyqt6.qtwebengine, pkexec, util-linux
#   - installs the GUI as /usr/bin/swap-manager
#   - installs the privileged helper as /usr/lib/swap-manager/swap-helper
#     (run through pkexec; see the polkit policy below)
#   - registers the desktop entry xyz.enoki.swapmanager and the polkit
#     action xyz.enoki.swapmanager.apply
# It does not change any swap settings at install time.
set -eu

SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
VERSION=${1:-$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$SRC/swap_manager.py")}
OUTDIR=${2:-"$SRC/dist"}
DEPENDS=${SWAP_MANAGER_DEPENDS:-"python3 (>= 3.9), python3-pyqt6.qtwebengine, pkexec | policykit-1, util-linux"}
MAINTAINER=${SWAP_MANAGER_MAINTAINER:-"ときえのき <enoki@enoki.xyz>"}

command -v dpkg-deb >/dev/null 2>&1 || {
  echo "dpkg-deb not found: sudo apt install dpkg-dev" >&2; exit 1; }

STAGE=$(mktemp -d)
chmod 0755 "$STAGE"
trap 'rm -rf "$STAGE"' EXIT INT TERM

# --- payload -------------------------------------------------------------
install -d -m 0755 \
  "$STAGE/DEBIAN" \
  "$STAGE/usr/lib/swap-manager" \
  "$STAGE/usr/share/swap-manager/web" \
  "$STAGE/usr/bin" \
  "$STAGE/usr/share/applications" \
  "$STAGE/usr/share/polkit-1/actions" \
  "$STAGE/usr/share/metainfo" \
  "$STAGE/usr/share/icons/hicolor/scalable/apps" \
  "$STAGE/usr/share/doc/swap-manager"

install -m 0644 "$SRC/swap_manager.py" "$SRC/swap_common.py" \
  "$STAGE/usr/lib/swap-manager/"
install -m 0644 "$SRC"/web/* "$STAGE/usr/share/swap-manager/web/"
# The helper must be executable: pkexec runs it directly, and the polkit
# policy annotates this exact path.
install -m 0755 "$SRC/swap_helper.py" "$STAGE/usr/lib/swap-manager/swap-helper"
install -m 0644 "$SRC/packaging/xyz.enoki.swapmanager.desktop" \
  "$STAGE/usr/share/applications/"
install -m 0644 "$SRC/packaging/xyz.enoki.swapmanager.policy" \
  "$STAGE/usr/share/polkit-1/actions/"
install -m 0644 "$SRC/packaging/xyz.enoki.swapmanager.metainfo.xml" \
  "$STAGE/usr/share/metainfo/"
install -m 0644 "$SRC/packaging/xyz.enoki.swapmanager.svg" \
  "$STAGE/usr/share/icons/hicolor/scalable/apps/xyz.enoki.swapmanager.svg"
install -m 0644 "$SRC/README.md" "$STAGE/usr/share/doc/swap-manager/README.md"

printf '#!/bin/sh\nexec python3 /usr/lib/swap-manager/swap_manager.py "$@"\n' \
  > "$STAGE/usr/bin/swap-manager"
chmod 0755 "$STAGE/usr/bin/swap-manager"

# --- control -------------------------------------------------------------
cat > "$STAGE/DEBIAN/control" <<EOF
Package: swap-manager
Version: $VERSION
Section: admin
Priority: optional
Architecture: all
Depends: $DEPENDS
Maintainer: $MAINTAINER
Homepage: https://enoki.xyz
Description: Swap Manager - change the swap file size from a GUI (xyz.enoki.swapmanager)
 Swap Manager shows the current swap (size, usage, and kind:
 swapfile / partition / zram) and recreates /swapfile at 500MB, 1GB,
 2GB or 4GB chosen in the GUI, or turns it off entirely (swapoff,
 remove the fstab line, delete the file). The change is performed by a small
 privileged helper through pkexec (polkit action
 xyz.enoki.swapmanager.apply), which rebuilds the swapfile safely
 (build new file, swapoff, replace, swapon) and ensures the
 /swapfile line in /etc/fstab. Partition/zram swap is never resized
 or disabled. The user interface is a local web page shown in its own
 window (Qt WebEngine) with light and dark themes.
EOF

mkdir -p "$OUTDIR"
DEB="$OUTDIR/swap-manager.deb"
dpkg-deb --root-owner-group --build "$STAGE" "$DEB" >/dev/null
echo "Built: $DEB"
echo "Install: sudo apt install $DEB"
