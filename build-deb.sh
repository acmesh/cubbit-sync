#!/bin/bash
# build-deb.sh – builds the CubbitSync .deb package
set -euo pipefail

NAME="cubbit-sync"
VERSION="2.0.0"
ARCH="all"
PKG="${NAME}_${VERSION}_${ARCH}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BUILD_DIR="${SCRIPT_DIR}/build/${PKG}"

echo "==> Running the test suite"
if ! (cd "${SCRIPT_DIR}" && python3 -m unittest discover -s tests -t . -q); then
    echo "!!  Tests failed — refusing to build a package." >&2
    exit 1
fi

echo "==> Cleaning build directory"
rm -rf "${BUILD_DIR}"

mkdir -p "${BUILD_DIR}/DEBIAN"
mkdir -p "${BUILD_DIR}/usr/bin"
mkdir -p "${BUILD_DIR}/usr/share/${NAME}/cubbitsync"
mkdir -p "${BUILD_DIR}/usr/share/applications"
mkdir -p "${BUILD_DIR}/usr/share/doc/${NAME}"
mkdir -p "${BUILD_DIR}/usr/share/icons/hicolor/scalable/apps"
mkdir -p "${BUILD_DIR}/usr/share/icons/hicolor/48x48/apps"

# ── Application ─────────────────────────────────────────────────────────────
echo "==> Copying application files"
install -m 644 "${SCRIPT_DIR}/cubbit_sync.py" "${BUILD_DIR}/usr/share/${NAME}/"
for module in "${SCRIPT_DIR}"/cubbitsync/*.py; do
    install -m 644 "${module}" "${BUILD_DIR}/usr/share/${NAME}/cubbitsync/"
done

install -m 644 "${SCRIPT_DIR}/README.md"  "${BUILD_DIR}/usr/share/doc/${NAME}/"
install -m 644 "${SCRIPT_DIR}/LICENSE"    "${BUILD_DIR}/usr/share/doc/${NAME}/"

# ── Launcher ────────────────────────────────────────────────────────────────
cat > "${BUILD_DIR}/usr/bin/${NAME}" << 'EOF'
#!/bin/sh
exec python3 /usr/share/cubbit-sync/cubbit_sync.py "$@"
EOF
chmod 755 "${BUILD_DIR}/usr/bin/${NAME}"

# ── Desktop entry ───────────────────────────────────────────────────────────
install -m 644 "${SCRIPT_DIR}/cubbit-sync.desktop" \
    "${BUILD_DIR}/usr/share/applications/"

# ── Icons ───────────────────────────────────────────────────────────────────
install -m 644 "${SCRIPT_DIR}/cubbit-sync.svg" \
    "${BUILD_DIR}/usr/share/icons/hicolor/scalable/apps/"

if command -v rsvg-convert >/dev/null 2>&1; then
    rsvg-convert -w 48 -h 48 "${SCRIPT_DIR}/cubbit-sync.svg" \
        -o "${BUILD_DIR}/usr/share/icons/hicolor/48x48/apps/cubbit-sync.png"
    echo "    icon: rasterised with rsvg-convert"
elif command -v inkscape >/dev/null 2>&1; then
    inkscape --export-type=png --export-width=48 \
        --export-filename="${BUILD_DIR}/usr/share/icons/hicolor/48x48/apps/cubbit-sync.png" \
        "${SCRIPT_DIR}/cubbit-sync.svg" >/dev/null 2>&1
    echo "    icon: rasterised with inkscape"
else
    rm -rf "${BUILD_DIR}/usr/share/icons/hicolor/48x48"
    echo "    icon: no rasteriser found, shipping the scalable SVG only"
fi

INSTALLED_SIZE=$(du -sk "${BUILD_DIR}" | cut -f1)

# ── DEBIAN/control ──────────────────────────────────────────────────────────
cat > "${BUILD_DIR}/DEBIAN/control" << EOF
Package: ${NAME}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: ${ARCH}
Depends: python3 (>= 3.9), python3-pyqt5, rclone (>= 1.50)
Recommends: inotify-tools
Suggests: librsvg2-bin
Installed-Size: ${INSTALLED_SIZE}
Maintainer: acme <acme@dyne.org>
Homepage: https://cubbit.io
Description: Bidirectional file sync for Cubbit DS3 and other rclone remotes
 CubbitSync keeps a local directory and an object-storage bucket in step in
 both directions. It records a baseline of how the two sides last agreed, so
 each cycle can tell a deletion apart from a creation instead of guessing —
 the ambiguity that makes naive two-way copying leave duplicate files behind.
 .
 Edits, deletions and renames each propagate exactly once, in either
 direction, across any number of machines sharing one bucket. Renames become
 server-side moves rather than a fresh upload. Deleted objects go to a
 timestamped trash prefix with configurable retention. Files edited on two
 machines at once are resolved by policy, keeping the losing version rather
 than discarding it.
 .
 Local changes are picked up through inotify and the remote is polled on a
 timer. Safety limits refuse mass deletions and refuse to run at all when the
 local directory has gone missing. Every cycle can be previewed before it
 runs, and the app can also be driven headlessly from a terminal or cron.
EOF

# ── Maintainer scripts ──────────────────────────────────────────────────────
cat > "${BUILD_DIR}/DEBIAN/postinst" << 'EOF'
#!/bin/sh
set -e
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
exit 0
EOF

cat > "${BUILD_DIR}/DEBIAN/prerm" << 'EOF'
#!/bin/sh
# Stop any running instance so an upgrade does not leave a stale process
# holding the sync lock.
pkill -f "/usr/share/cubbit-sync/cubbit_sync.py" 2>/dev/null || true
exit 0
EOF

cat > "${BUILD_DIR}/DEBIAN/postrm" << 'EOF'
#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
    fi
fi
# Per-user configuration and sync state live under $HOME and are deliberately
# left in place, so reinstalling does not force a fresh reconciliation.
exit 0
EOF

chmod 755 "${BUILD_DIR}/DEBIAN/postinst" \
          "${BUILD_DIR}/DEBIAN/prerm" \
          "${BUILD_DIR}/DEBIAN/postrm"

# ── Copyright ───────────────────────────────────────────────────────────────
cat > "${BUILD_DIR}/DEBIAN/copyright" << 'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: cubbit-sync

Files: *
Copyright: 2026 acme <acme@dyne.org>, Rome
License: AGPL-3.0+
 This program is free software: you can redistribute it and/or modify it
 under the terms of the GNU Affero General Public License as published by
 the Free Software Foundation, either version 3 of the License, or (at your
 option) any later version.
 .
 This program is distributed in the hope that it will be useful, but WITHOUT
 ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
 FITNESS FOR A PARTICULAR PURPOSE.  See the GNU Affero General Public
 License for more details.
 .
 On Debian systems the full text of the GNU Affero General Public License
 version 3 can be found in /usr/share/common-licenses/AGPL-3.
EOF

# ── Build ───────────────────────────────────────────────────────────────────
echo "==> Building the .deb"
cd "${SCRIPT_DIR}/build"
dpkg-deb --build --root-owner-group "${PKG}" >/dev/null

DEB="${SCRIPT_DIR}/build/${PKG}.deb"
echo ""
echo "✓  Package built: ${DEB}  ($(du -h "${DEB}" | cut -f1))"
echo ""
echo "Install with:"
echo "  sudo apt install ./build/${PKG}.deb"
echo ""
echo "Then launch:"
echo "  cubbit-sync &"
echo "  cubbit-sync --cli --dry-run     # headless preview"
