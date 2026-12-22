Name:           %{?app_name}%{!?app_name:lytrize}
Version:        %{?app_version}%{!?app_version:2.0.0}
Release:        1%{?dist}
Summary:        Offline desktop analytics — CSV and Excel to interactive dashboards
BuildArch:      x86_64
Obsoletes:      lytrize < 2.0.0

License:        LicenseRef-MITNC-1.0
URL:            https://github.com/Kazehaya395/lytrize_desktop

# ── QA overrides ─────────────────────────────────────────────────────────────
%global __brp_check_rpaths %{nil}
%global __requires_exclude_from ^/opt/lytrize/venv/.*$
%global __provides_exclude_from ^/opt/lytrize/venv/.*$

# ── Runtime dependencies ──────────────────────────────────────────────────────
Requires:       python3 >= %{?py_minor}%{!?py_minor:3.11}
%{?py_next:Requires:       python3 < %{py_next}}
Requires:       mesa-libGL
Requires:       mesa-libEGL
Requires:       glib2
Requires:       xcb-util-cursor
Requires:       dbus-libs
Requires:       nss
Requires:       nspr
Requires:       libxkbcommon
Requires:       libxkbcommon-x11
Requires:       alsa-lib
Requires:       libXcomposite
Requires:       libXdamage
Requires:       libXrandr
Requires:       libXtst
Requires:       fontconfig
Recommends:     google-noto-sans-fonts dejavu-fonts fira-code-fonts

%description
Lytrize is a local-first Linux desktop analytics app.

Analyse CSV and Excel files locally with interactive Apache ECharts charts,
saved dashboards, KPI cards, and export to PDF/image.

Offline-first — 100% local by default; optional Google Drive, OneDrive,
SharePoint, and satellite basemaps when explicitly enabled.

%install
cp -rp %{staging_dir}/. %{buildroot}/
find %{buildroot}/opt/lytrize/venv/bin -type f -exec chmod 755 {} \;
chmod 755 %{buildroot}/opt/lytrize/desktop/app.py
chmod 755 %{buildroot}/opt/lytrize/desktop/launcher.py
chmod 755 %{buildroot}/usr/local/bin/lytrize

%files
%defattr(-,root,root,-)
%attr(755,root,root) /usr/local/bin/lytrize
/usr/share/applications/lytrize.desktop
/usr/share/pixmaps/lytrize.png
/usr/share/icons/
%dir /opt/lytrize
/opt/lytrize/backend
/opt/lytrize/desktop
/opt/lytrize/plugins
/opt/lytrize/venv
%license /opt/lytrize/LICENSE

%post
VENV=/opt/lytrize/venv
ICON_SRC=/opt/lytrize/backend/assets/lytrize.png

# Clear stale bytecode
find /opt/lytrize/backend -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
find /opt/lytrize/backend -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete 2>/dev/null || true

# Re-link venv Python symlinks to this machine's python3
PYTHON_BIN="$(command -v python3 2>/dev/null || true)"
if [ -n "$PYTHON_BIN" ]; then
    echo "Linking Lytrize to system Python ($PYTHON_BIN)..."
    PYTHON_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
    PYTHON_DIR="$(dirname "$(readlink -f "$PYTHON_BIN")" 2>/dev/null || true)"

    ln -sf "$PYTHON_BIN" "$VENV/bin/python"              2>/dev/null || true
    ln -sf "$PYTHON_BIN" "$VENV/bin/python3"             2>/dev/null || true
    [ -n "$PYTHON_VER" ] && \
        ln -sf "$PYTHON_BIN" "$VENV/bin/python${PYTHON_VER}" 2>/dev/null || true

    if [ -f "$VENV/pyvenv.cfg" ] && [ -n "$PYTHON_DIR" ]; then
        FULL_VER="$(python3 --version 2>&1 | awk '{print $2}')"
        sed -i "s|^home = .*|home = $PYTHON_DIR|"     "$VENV/pyvenv.cfg" 2>/dev/null || true
        sed -i "s|^version = .*|version = $FULL_VER|" "$VENV/pyvenv.cfg" 2>/dev/null || true
    fi

    if [ -n "$PYTHON_VER" ]; then
        VENV_LIB="$VENV/lib"
        BUILD_PYVER="$(ls "$VENV_LIB" 2>/dev/null | grep -E '^python[0-9]+\.[0-9]+$' | head -1 | sed 's/^python//')"
        if [ -n "$BUILD_PYVER" ] && [ "$BUILD_PYVER" != "$PYTHON_VER" ]; then
            echo "WARNING: Lytrize venv was built with Python $BUILD_PYVER, but system python3 is $PYTHON_VER; binary extensions require matching minor version." >&2
        fi
    fi
fi

# Fix permissions — world-readable so non-root users can run the app
find /opt/lytrize -type d -exec chmod 755 {} \;      2>/dev/null || true
find /opt/lytrize -type f -exec chmod 644 {} \;      2>/dev/null || true
find "$VENV/bin" -type f -exec chmod 755 {} \;       2>/dev/null || true
chmod 755 /opt/lytrize/desktop/launcher.py           2>/dev/null || true
chmod 755 /opt/lytrize/desktop/app.py                2>/dev/null || true
find "$VENV" -type f \( -name 'QtWebEngineProcess' -o -path '*/Qt/libexec/*' -o -path '*/Qt/bin/*' \) -exec chmod 755 {} \; 2>/dev/null || true

# Per-user data directory
TARGET_USER="${SUDO_USER:-}"
if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != "root" ]; then
    USER_HOME="$(getent passwd "$TARGET_USER" 2>/dev/null | cut -d: -f6)"
    if [ -n "$USER_HOME" ] && [ -d "$USER_HOME" ] && [ ! -L "$USER_HOME/.local" ] && [ ! -L "$USER_HOME/.local/share" ] && [ ! -L "$USER_HOME/.local/share/lytrize" ]; then
        mkdir -p "$USER_HOME/.local/share/lytrize"
        chown "$TARGET_USER" "$USER_HOME/.local/share/lytrize" 2>/dev/null || true
    fi
fi

# Refresh icon, desktop, and system + user fontconfig caches
gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true
update-desktop-database /usr/share/applications      2>/dev/null || true
if command -v fc-cache >/dev/null 2>&1; then
    fc-cache -f >/dev/null 2>&1 || true
    if [ -n "${TARGET_USER:-}" ] && [ "$TARGET_USER" != "root" ]; then
        su - "$TARGET_USER" -c 'fc-cache -f' >/dev/null 2>&1 || true
    fi
fi

echo "Lytrize installed successfully."

%preun
if [ "$1" -eq 0 ]; then
    # ── 1. Terminate any active running instances to prevent file locks ──
    pkill -x "lytrize" 2>/dev/null || pkill -f "/opt/lytrize/desktop/launcher.py" 2>/dev/null || true

    # ── 2. Skip deleting per-user home files as root (symlink safety) ──
fi

%postun
if [ "$1" -eq 0 ]; then
    # ── 1. Clean residual system binaries, icon maps, and directory trees ──
    rm -rf /opt/lytrize 2>/dev/null || true
    for SIZE in 16 22 24 32 48 64 96 128 256 scalable; do
        rm -f "/usr/share/icons/hicolor/${SIZE}x${SIZE}/apps/lytrize.png" 2>/dev/null || true
        rm -f "/usr/share/icons/hicolor/${SIZE}/apps/lytrize.png"         2>/dev/null || true
    done
    rm -f /usr/share/icons/hicolor/scalable/apps/lytrize.png 2>/dev/null || true
    rm -f /usr/share/pixmaps/lytrize.png                     2>/dev/null || true

    # ── 2. Leave per-user data/cache untouched (symlink safety as root) ──
    # Users may safely remove ~/.cache/lytrize themselves if desired.

    # ── 3. Rebuild desktop application and icon system caches ────────────
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor 2>/dev/null || true
    update-desktop-database /usr/share/applications      2>/dev/null || true
    echo "Lytrize removed (user data preserved in ~/.local/share/lytrize)."
fi
