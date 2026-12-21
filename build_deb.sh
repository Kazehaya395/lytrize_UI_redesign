#!/bin/bash
# build_deb.sh — Build Lytrize Qt .deb package
# Usage: bash build_deb.sh
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

APP=lytrize
PKG_NAME="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["name"])')"
DEB_PKG_NAME="$(python3 -c 'import tomllib, re; n=tomllib.load(open("pyproject.toml", "rb"))["project"]["name"]; print(re.sub(r"[^a-z0-9+.-]+", "-", n.lower()).strip("-"))')"
VERSION="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
if [ -z "$PKG_NAME" ] || [ -z "$VERSION" ]; then
    echo "ERROR: Could not read name/version from pyproject.toml" >&2
    exit 1
fi
ARCH=amd64
PKG_DIR=packaging/deb
OUT_DEB="build/${DEB_PKG_NAME}_${VERSION}_${ARCH}.deb"
VENV_TARGET=/opt/$APP/venv

# Stage on a POSIX filesystem (/tmp) so chmod (DEBIAN 0755, QtWebEngineProcess)
# works even when the repo lives on an NTFS/exFAT mount (e.g. ntfs-3g dmask=0000).
STAGE_ROOT="$(mktemp -d /tmp/lytrize-deb-XXXXXX)"
trap 'rm -rf "$STAGE_ROOT"' EXIT
BUILD="$STAGE_ROOT/${PKG_NAME}_${VERSION}_${ARCH}"
VENV_BUILD="$BUILD$VENV_TARGET"

echo "======================================"
echo "  ${PKG_NAME} .deb builder  v${VERSION}"
echo "  Output: $SCRIPT_DIR/$OUT_DEB"
echo "======================================"
echo ""

# ── Verify build tools ────────────────────────────────────────────────────────
for tool in python3 dpkg-deb; do
    if ! command -v "$tool" &>/dev/null; then
        echo "ERROR: '$tool' not found. Install with: sudo apt install $tool"
        exit 1
    fi
done

# ── [1/7] Clean ───────────────────────────────────────────────────────────────
echo "[1/7] Cleaning old build..."
mkdir -p build "$BUILD/opt/$APP"
rm -f "$OUT_DEB"

# ── [2/7] Copy Qt app files ───────────────────────────────────────────────────
echo "[2/7] Copying Qt app files..."
cp -r backend  "$BUILD/opt/$APP/"
cp -r desktop  "$BUILD/opt/$APP/"
if [ -d plugins ]; then
    cp -r plugins "$BUILD/opt/$APP/"
else
    mkdir -p "$BUILD/opt/$APP/plugins"
fi
[ -f LICENSE ] && cp LICENSE "$BUILD/opt/$APP/LICENSE"
# Note: No systemd service needed for Qt desktop app

find "$BUILD/opt/$APP" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
find "$BUILD/opt/$APP" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete 2>/dev/null || true
find "$BUILD/opt/$APP" -name "* (copy*).py" -delete 2>/dev/null || true
find "$BUILD/opt/$APP" -name "* (Copy*).py" -delete 2>/dev/null || true
find "$BUILD/opt/$APP" -type f \( -name '*.tmp' -o -name '*.bak' -o -name '*.orig' -o -name '*.swp' \) -delete 2>/dev/null || true

# ── [3/7] Create virtual environment ─────────────────────────────────────────
echo "[3/7] Creating virtual environment..."
python3 -m venv "$VENV_BUILD"

# ── [4/7] Install Qt dependencies ────────────────────────────────────────────
echo "[4/7] Installing Qt dependencies..."
"$VENV_BUILD/bin/pip" install --upgrade pip setuptools wheel --quiet
"$VENV_BUILD/bin/pip" install --timeout 60 --only-binary=pyarrow,polars,duckdb,fastexcel -r "$SCRIPT_DIR/requirements.txt" --quiet

# ── [5/7] Patch venv shebangs ─────────────────────────────────────────────────
echo "[5/7] Patching venv shebangs..."
VENV_BUILD_ABS="$(realpath "$VENV_BUILD")"
find "$VENV_BUILD/bin" -maxdepth 1 -type f | while read -r f; do
    if head -c 2 "$f" 2>/dev/null | grep -q '#!'; then
        sed -i "1s|#!${VENV_BUILD_ABS}/bin/python[0-9.]*|#!/opt/lytrize/venv/bin/python3|g" "$f"
    fi
done
PYDIR="$(dirname "$(readlink -f "$(which python3)")")"
sed -i "s|^home = .*|home = $PYDIR|" "$VENV_BUILD/pyvenv.cfg" 2>/dev/null || true

# ── [6/7] Slim venv ───────────────────────────────────────────────────────────
echo "[6/7] Slimming venv..."
find "$VENV_BUILD" -type d \( -name '__pycache__' -o -name 'tests' -o -name 'test' -o -name 'docs' \) \
    -exec rm -rf {} + 2>/dev/null || true
find "$VENV_BUILD" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete 2>/dev/null || true
find "$VENV_BUILD" -type l ! -exec test -e {} \; -delete 2>/dev/null || true

# ── [7/7] Assemble and build .deb ─────────────────────────────────────────────
echo "[7/7] Building .deb package..."

cp -r "$PKG_DIR/DEBIAN" "$BUILD/"
PY_MINOR="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PY_NEXT="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor + 1}")')"
sed -i "s/^Package:.*/Package: ${DEB_PKG_NAME}/" "$BUILD/DEBIAN/control"
sed -i "s/^Version:.*/Version: ${VERSION}/" "$BUILD/DEBIAN/control"
sed -i "s/python3 (>= 3\.11)/python3 (>= ${PY_MINOR}), python3 (<< ${PY_NEXT})/" "$BUILD/DEBIAN/control"
cp -r "$PKG_DIR/usr"    "$BUILD/"

ICON_SRC="backend/assets/lytrize.png"
if [ -f "$ICON_SRC" ]; then
    echo "      Packaging icons..."
    for SIZE in 16 22 24 32 48 64 96 128 256; do
        IDIR="$BUILD/usr/share/icons/hicolor/${SIZE}x${SIZE}/apps"
        mkdir -p "$IDIR"
        cp "$ICON_SRC" "$IDIR/lytrize.png"
    done
    mkdir -p "$BUILD/usr/share/icons/hicolor/scalable/apps" "$BUILD/usr/share/pixmaps"
    cp "$ICON_SRC" "$BUILD/usr/share/icons/hicolor/scalable/apps/lytrize.png"
    cp "$ICON_SRC" "$BUILD/usr/share/pixmaps/lytrize.png"
else
    echo "      WARNING: backend/assets/lytrize.png not found"
fi

find "$BUILD" -type d -exec chmod 755 {} \;
find "$BUILD" -type f -exec chmod 644 {} \;
chmod 755 "$BUILD/usr/local/bin/lytrize"
chmod 755 "$BUILD/DEBIAN/postinst"
chmod 755 "$BUILD/DEBIAN/postrm"
chmod 755 "$BUILD/opt/$APP/desktop/app.py"
chmod 755 "$BUILD/opt/$APP/desktop/launcher.py"
find "$VENV_BUILD/bin" -type f -exec chmod 755 {} \;
# Preserve executable bit on QtWebEngineProcess and bundled Qt helper binaries
find "$VENV_BUILD" -type f \( -name 'QtWebEngineProcess' -o -path '*/Qt/libexec/*' -o -path '*/Qt/bin/*' \) -exec chmod 755 {} \; 2>/dev/null || true

dpkg-deb --build --root-owner-group "$BUILD" "$SCRIPT_DIR/$OUT_DEB"

echo ""
echo "======================================"
echo "  Build complete!"
echo "  Package : $SCRIPT_DIR/$OUT_DEB"
echo "  Size    : $(du -sh "$OUT_DEB" | cut -f1)"
echo ""
echo "  Install : sudo dpkg -i $OUT_DEB"
echo "            sudo apt-get install -f"
echo "  Launch  : lytrize"
echo "======================================"
