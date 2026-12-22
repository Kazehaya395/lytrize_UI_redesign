"""Runtime location of the bundled asset tree.

Every asset lookup in the backend used to compute its path from
``__file__`` (``Path(__file__).resolve().parents[N] / "assets"``), assuming
the source-tree layout. Inside a PyInstaller bundle that assumption breaks:
modules are resolved from the embedded PYZ archive, so ``__file__`` no
longer matches the on-disk tree the assets were extracted to. A top-level
``font_bundle`` import resolves its assets relative to the bundle root
itself, which is why the frozen app registered 0 bundled fonts and inlined
map GeoJSON lookups would fail the same way.

One helper, one answer:

* frozen (PyInstaller): ``<bundle>/backend/assets`` — where the build
  unpacks ``backend\\assets`` (see ``build_exe.ps1``);
* source tree: ``<repo>/backend/assets``.
"""
from __future__ import annotations

import getpass
import os
import re
import sys
import tempfile
from pathlib import Path


def assets_root() -> Path:
    """Return the directory holding the bundled runtime assets."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass) / "backend" / "assets"
    # This file is <repo>/backend/modules/runtime_paths.py.
    return Path(__file__).resolve().parents[1] / "assets"



def _temp_user_tag() -> str:
    """Return a sanitized per-user suffix for temp fallback dirs on POSIX and Windows."""
    if hasattr(os, "getuid"):
        return f"_{os.getuid()}"
    try:
        user = re.sub(r"[^A-Za-z0-9_.-]+", "_", getpass.getuser() or "").strip("_")
        return f"_{user}" if user else ""
    except Exception:
        return ""


def app_data_dir() -> Path:
    """Return Lytrize's persistent user data directory with owner-only POSIX perms.

    Honors ``LYTRIZE_DB_PATH`` parent when set. On Windows, uses
    ``%LOCALAPPDATA%\\Lytrize`` unless a legacy ``~/.local/share/lytrize/lytrize.db``
    already exists (preserving backward compatibility for existing installs).
    """
    env_db = os.environ.get("LYTRIZE_DB_PATH")
    if env_db:
        base = Path(env_db).expanduser().resolve().parent
    elif sys.platform == "win32":
        legacy = Path.home() / ".local" / "share" / "lytrize"
        if (legacy / "lytrize.db").exists():
            base = legacy
        else:
            local_app = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
            base = (
                Path(local_app) / "Lytrize"
                if local_app
                else Path.home() / "AppData" / "Local" / "Lytrize"
            )
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) / "lytrize" if xdg else Path.home() / ".local" / "share" / "lytrize"
    try:
        base.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(base, 0o700)
            except OSError:
                pass
        return base
    except OSError:
        uid_tag = _temp_user_tag()
        fallback = Path(tempfile.gettempdir()) / f"lytrize{uid_tag}"
        fallback.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(fallback, 0o700)
            except OSError:
                pass
        return fallback


def app_cache_dir() -> Path:
    """Return Lytrize's per-user cache/logs directory with owner-only POSIX perms."""
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        base = (
            Path(local_app) / "Lytrize" / "cache"
            if local_app
            else Path.home() / "AppData" / "Local" / "Lytrize" / "cache"
        )
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        base = Path(xdg) / "lytrize" if xdg else Path.home() / ".cache" / "lytrize"
    try:
        base.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(base, 0o700)
            except OSError:
                pass
        return base
    except OSError:
        uid_tag = _temp_user_tag()
        fallback = Path(tempfile.gettempdir()) / f"lytrize_cache{uid_tag}"
        fallback.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(fallback, 0o700)
            except OSError:
                pass
        return fallback
