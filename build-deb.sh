#!/bin/bash
# build-deb.sh – Builds cubbit-sync_1.0.0_amd64.deb
set -euo pipefail

NAME="cubbit-sync"
VERSION="1.1.0"
ARCH="amd64"
PKG="${NAME}_${VERSION}_${ARCH}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BUILD_DIR="${SCRIPT_DIR}/build/${PKG}"

echo "==> Cleaning build directory"
rm -rf "${BUILD_DIR}"

# ── Directory tree ──────────────────────────────────────────────────────────
mkdir -p "${BUILD_DIR}/DEBIAN"
mkdir -p "${BUILD_DIR}/usr/bin"
mkdir -p "${BUILD_DIR}/usr/share/${NAME}"
mkdir -p "${BUILD_DIR}/usr/share/applications"
mkdir -p "${BUILD_DIR}/usr/share/icons/hicolor/scalable/apps"
mkdir -p "${BUILD_DIR}/usr/share/icons/hicolor/48x48/apps"

# ── Python application ──────────────────────────────────────────────────────
echo "==> Copying application files"
cp "${SCRIPT_DIR}/cubbit_sync.py" "${BUILD_DIR}/usr/share/${NAME}/"
chmod 644 "${BUILD_DIR}/usr/share/${NAME}/cubbit_sync.py"

# ── Launcher wrapper ─────────────────────────────────────────────────────────
cat > "${BUILD_DIR}/usr/bin/${NAME}" << 'EOF'
#!/bin/bash
exec python3 /usr/share/cubbit-sync/cubbit_sync.py "$@"
EOF
chmod 755 "${BUILD_DIR}/usr/bin/${NAME}"

# ── Desktop entry ────────────────────────────────────────────────────────────
cp "${SCRIPT_DIR}/cubbit-sync.desktop" \
   "${BUILD_DIR}/usr/share/applications/"
chmod 644 "${BUILD_DIR}/usr/share/applications/cubbit-sync.desktop"

# ── Icon (SVG scalable) ──────────────────────────────────────────────────────
cp "${SCRIPT_DIR}/cubbit-sync.svg" \
   "${BUILD_DIR}/usr/share/icons/hicolor/scalable/apps/"

# ── Icon (PNG 48×48, generated with rsvg-convert or inkscape if available) ──
if command -v rsvg-convert &>/dev/null; then
    rsvg-convert -w 48 -h 48 "${SCRIPT_DIR}/cubbit-sync.svg" \
        -o "${BUILD_DIR}/usr/share/icons/hicolor/48x48/apps/cubbit-sync.png"
    echo "    icon: converted via rsvg-convert"
elif command -v inkscape &>/dev/null; then
    inkscape --export-type=png --export-width=48 \
        --export-filename="${BUILD_DIR}/usr/share/icons/hicolor/48x48/apps/cubbit-sync.png" \
        "${SCRIPT_DIR}/cubbit-sync.svg" 2>/dev/null
    echo "    icon: converted via inkscape"
else
    # fall back: copy SVG as placeholder (desktop will still show it via scalable)
    rm -rf "${BUILD_DIR}/usr/share/icons/hicolor/48x48"
    echo "    icon: no converter found, using scalable only"
fi

# ── DEBIAN/control ───────────────────────────────────────────────────────────
cat > "${BUILD_DIR}/DEBIAN/control" << EOF
Package: ${NAME}
Version: ${VERSION}
Section: net
Priority: optional
Architecture: ${ARCH}
Depends: python3 (>= 3.8), python3-pyqt5, rclone, inotify-tools
Maintainer: acme <acme@localhost>
Description: Dropbox-like automatic sync for Cubbit/rclone storage
 CubbitSync watches a local directory with inotify and uploads only
 when local files change. It polls the remote with rclone lsjson and
 downloads only when the remote snapshot has actually changed. Both
 directions are idle when no changes are detected. Includes a Changes
 tab and tray menu entry showing all recent local and remote changes.
EOF

# ── DEBIAN/postinst ──────────────────────────────────────────────────────────
cat > "${BUILD_DIR}/DEBIAN/postinst" << 'EOF'
#!/bin/bash
set -e
# Refresh icon cache
if command -v gtk-update-icon-cache &>/dev/null; then
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true
fi
# Refresh desktop database
if command -v update-desktop-database &>/dev/null; then
    update-desktop-database /usr/share/applications 2>/dev/null || true
fi
exit 0
EOF
chmod 755 "${BUILD_DIR}/DEBIAN/postinst"

# ── DEBIAN/prerm ─────────────────────────────────────────────────────────────
cat > "${BUILD_DIR}/DEBIAN/prerm" << 'EOF'
#!/bin/bash
# Stop any running instance gracefully
pkill -f "cubbit_sync.py" 2>/dev/null || true
exit 0
EOF
chmod 755 "${BUILD_DIR}/DEBIAN/prerm"

# ── DEBIAN/postrm ────────────────────────────────────────────────────────────
cat > "${BUILD_DIR}/DEBIAN/postrm" << 'EOF'
#!/bin/bash
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    if command -v gtk-update-icon-cache &>/dev/null; then
        gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true
    fi
fi
exit 0
EOF
chmod 755 "${BUILD_DIR}/DEBIAN/postrm"

# ── DEBIAN/copyright ─────────────────────────────────────────────────────────
cat > "${BUILD_DIR}/DEBIAN/copyright" << EOF
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: cubbit-sync
Files: *
Copyright: $(date +%Y) acme
License: MIT
EOF

# ── Build the .deb ───────────────────────────────────────────────────────────
echo "==> Building .deb package"
cd "${SCRIPT_DIR}/build"
dpkg-deb --build --root-owner-group "${PKG}"

DEB="${SCRIPT_DIR}/build/${PKG}.deb"
SIZE=$(du -sh "${DEB}" | cut -f1)

echo ""
echo "✓  Package built: ${DEB}  (${SIZE})"
echo ""
echo "Install with:"
echo "  sudo apt install --fix-broken ${DEB}"
echo "  # or:"
echo "  sudo dpkg -i ${DEB} && sudo apt-get install -f"
echo ""
echo "Then launch:"
echo "  cubbit-sync &"
