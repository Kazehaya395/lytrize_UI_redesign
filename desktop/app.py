"""desktop/app.py -- Lytrize native desktop application entry point.

This is the primary runtime for the native desktop app.  It replaces the
Streamlit launcher (desktop/gui.py) as the main application surface.

Run with::

    python desktop/app.py
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

# Ensure backend/ is on the import path so `modules.*` and `services.*`
# resolve correctly regardless of how the app is launched.
BASE = Path(__file__).resolve().parent.parent
BACKEND = BASE / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

log = logging.getLogger(__name__)
_FAULT_LOG_FH = None


def _find_icon() -> str:
    """Return the path to the app icon, or an empty string."""
    assets = BACKEND / "assets"
    for name in ("lytrize.png", "Lytrize.png", "lytrize.ico", "Lytrize.ico"):
        candidate = assets / name
        if candidate.exists():
            return str(candidate)
    return ""


#: Font FILES that crash the Qt 6 FreeType backend. The ``.woff2`` icon fonts
#: shipped under /usr/share/fonts (Material Symbols) declare an EMPTY family
#: name, so fontconfig mis-binds them to ordinary families -- ``fc-match
#: Inter`` returns material-symbols-outlined.woff2 -- and drops an icon font
#: into the middle of every fallback chain. Qt then segfaults inside
#: ``FcCharSetHasChar`` while probing it (via QPushButton::sizeHint ->
#: QFontMetrics::boundingRect -> QTextEngine::shapeText), killing the process
#: before its first frame.
#:
#: NOTE: the colour emoji font is deliberately NOT rejected. NotoColorEmoji is
#: the ONLY font on this system carrying glyphs like U+1F5D1 (trash) and
#: U+1F441 (eye); no monochrome fallback is installed. Rejecting it as well
#: stops the crash but renders every one of those glyphs as an empty tofu box.
#: Rejecting the woff2 icon fonts alone fixes the crash AND keeps the emoji
#: drawing correctly.
_CRASHER_FONT_GLOBS = ("*.woff2", "*.woff")


def _guard_crasher_emoji_fonts() -> bool:
    """Keep Qt from picking up icon fonts it segfaults on.

    Installs a private fontconfig config that rejects those files, so text
    shaping falls back to a font Qt can handle safely.

    Must run BEFORE QApplication is constructed -- fontconfig initialises its
    font set on first use, so setting the env var later has no effect.

    Returns True if the guard was installed. An existing FONTCONFIG_FILE set
    by the user is respected and never overwritten.
    """
    if not sys.platform.startswith("linux"):
        return False
    if os.environ.get("LYTRIZE_SKIP_FONT_GUARD"):
        return False
    if os.environ.get("FONTCONFIG_FILE"):
        # The user is driving font resolution explicitly; do not interfere.
        return False

    rejects = "".join(f"<glob>{g}</glob>" for g in _CRASHER_FONT_GLOBS)
    conf = (
        '<?xml version="1.0"?>\n'
        '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
        "<fontconfig>\n"
        '  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>\n'
        "  <selectfont><rejectfont>"
        f"{rejects}"
        "</rejectfont></selectfont>\n"
        "</fontconfig>\n"
    )

    try:
        conf_dir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        conf_dir = conf_dir / "lytrize"
        conf_dir.mkdir(parents=True, exist_ok=True)
        conf_path = conf_dir / "fonts.conf"
        # Rewrite only when changed: fontconfig caches on mtime and a fresh
        # write on every launch would force a full font re-scan each start.
        if not conf_path.exists() or conf_path.read_text(encoding="utf-8") != conf:
            conf_path.write_text(conf, encoding="utf-8")
        os.environ["FONTCONFIG_FILE"] = str(conf_path)
        return True
    except OSError as exc:
        # Non-fatal: the guard is a crash workaround, not a feature.
        log.warning("Could not install the emoji font guard: %s", exc)
        return False


def _redact_crash_text(text: str) -> str:
    """Redact common token/credential patterns before writing crash logs."""
    import re
    return re.sub(
        r"(?i)((?:access_token|refresh_token|client_secret|password|authorization|api[_-]?key|bearer)\s*[:=]\s*['\"]?)([^\s'\",;}]+)",
        r"\1<REDACTED>",
        str(text or ""),
    )


def _install_crash_hooks() -> None:
    """Install faulthandler and rotating, redacted uncaught exception hooks."""
    import faulthandler
    import threading
    import traceback
    from logging.handlers import RotatingFileHandler

    try:
        from modules.runtime_paths import app_cache_dir
        crash_dir = app_cache_dir()
    except Exception:
        crash_dir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "lytrize"
    crash_log = crash_dir / "crash.log"
    try:
        crash_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(crash_dir, 0o700)
        rot = RotatingFileHandler(
            crash_log, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        rot.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        crash_logger = logging.getLogger("lytrize.crash")
        crash_logger.setLevel(logging.ERROR)
        crash_logger.propagate = False
        if not crash_logger.handlers:
            crash_logger.addHandler(rot)
        if os.name == "posix" and crash_log.exists():
            os.chmod(crash_log, 0o600)
        # Bind faulthandler to a dedicated module-retained descriptor so GC never closes it
        # and RotatingFileHandler owns crash.log exclusively.
        global _FAULT_LOG_FH
        fault_log = crash_dir / "fault.log"
        if fault_log.exists() and fault_log.stat().st_size > 2 * 1024 * 1024:
            fault_log.write_text("", encoding="utf-8")
        if _FAULT_LOG_FH is not None:
            try:
                _FAULT_LOG_FH.close()
            except OSError:
                pass
        _FAULT_LOG_FH = open(fault_log, "a", encoding="utf-8")
        faulthandler.enable(file=_FAULT_LOG_FH, all_threads=True)
        if os.name == "posix":
            os.chmod(fault_log, 0o600)
    except OSError:
        crash_logger = log
        try:
            faulthandler.enable(all_threads=True)
        except Exception:
            pass

    def _log_exc(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        tb_txt = _redact_crash_text("".join(traceback.format_exception(exc_type, exc_value, exc_tb)))
        crash_logger.critical("Unhandled exception:\n%s", tb_txt)
        log.critical("Unhandled exception:\n%s", tb_txt)

    sys.excepthook = _log_exc
    if hasattr(threading, "excepthook"):
        threading.excepthook = lambda args: _log_exc(args.exc_type, args.exc_value, args.exc_traceback)


def _acquire_single_instance(app):
    """Acquire a per-user QLocalServer single-instance lock; return server or None if already running."""
    try:
        from PySide6.QtNetwork import QLocalServer, QLocalSocket
        if hasattr(os, "getuid"):
            user_tag = str(os.getuid())
        else:
            import getpass
            import re as _re
            user_tag = _re.sub(r"[^A-Za-z0-9_-]", "_", getpass.getuser() or "user")
        server_name = f"lytrize_desktop_instance_{user_tag}"
        probe = QLocalSocket()
        probe.connectToServer(server_name)
        if probe.waitForConnected(200):
            probe.write(b"RAISE")
            probe.flush()
            probe.waitForBytesWritten(200)
            probe.disconnectFromServer()
            return None
        QLocalServer.removeServer(server_name)
        server = QLocalServer(app)
        try:
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        except Exception:
            pass
        if server.listen(server_name):
            return server
    except Exception as exc:
        log.debug("Single-instance guard unavailable: %s", exc)
    return True


def main() -> int:
    """Run the Lytrize desktop application."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    _install_crash_hooks()

    # Must run before QApplication and before any QtWebEngine import:
    # fontconfig locks in its font set on first use, and Qt/Chromium read
    # RHI/GPU environment flags during module/QApplication initialization.
    _guard_crasher_emoji_fonts()

    from desktop.gpu_bootstrap import configure_gpu_environment, mark_boot_healthy
    configure_gpu_environment()

    # Set explicit Windows taskbar AppUserModelID so the app icon groups cleanly
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "Lytrize.Analytics.Desktop.2"
            )
        except Exception:
            pass

    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from desktop import theme
    from desktop.main_window import MainWindow
    from desktop.session_bridge import SessionBridge

    QApplication.setApplicationName("Lytrize")
    QApplication.setApplicationVersion("2.0.0")
    QApplication.setOrganizationName("Lytrize")
    QApplication.setApplicationDisplayName("Lytrize")
    QApplication.setDesktopFileName("lytrize")

    app = QApplication(sys.argv)
    _instance_server = _acquire_single_instance(app)
    if _instance_server is None:
        log.info("Another Lytrize instance is already running; focusing existing window.")
        return 0
    app.setQuitOnLastWindowClosed(True)
    # Eliminate first-open QComboBox / QMenu popup animation stutter under Fusion + QSS
    try:
        app.setEffectEnabled(Qt.UIEffect.UI_AnimateCombo, False)
        app.setEffectEnabled(Qt.UIEffect.UI_FadeMenu, False)
    except Exception:
        pass

    # Register the fonts the app ships (backend/assets/fonts) with Qt. This must be
    # AFTER the QApplication exists -- QFontDatabase needs one -- unlike the
    # fontconfig guard above, which has to run before it. Without this the
    # settings panel's font preview and the combo boxes cannot see the bundled
    # families at all. Idempotent, and a no-op if the directory is missing.
    try:
        from font_bundle import register_qt_fonts
        register_qt_fonts()
    except Exception as exc:
        log.debug("bundled font registration skipped: %s", exc)

    icon_path = _find_icon()
    if icon_path:
        app.setWindowIcon(QIcon(icon_path))

    # Apply the saved (or default) theme (dark/light) BEFORE the window
    # is created so the whole UI starts in the right palette.
    theme.apply_theme(app, theme.load_saved_mode())

    # Create the session bridge (headless SessionManager + Qt signals)
    bridge = SessionBridge()
    # Mirror the current theme into session state so any page/widget that
    # wants to react (e.g. re-theme an embedded Plotly chart) can read it.
    bridge.set("theme_mode", theme.current_mode())

    # Create and show the main window
    window = MainWindow(bridge)
    if hasattr(_instance_server, "newConnection"):
        def _on_second_instance():
            sock = _instance_server.nextPendingConnection()
            if sock is not None:
                sock.close()
                sock.deleteLater()
            if window.isMinimized():
                window.showNormal()
            window.raise_()
            window.activateWindow()
        _instance_server.newConnection.connect(_on_second_instance)
    window.show()

    def _register_user_fonts_deferred() -> None:
        """Discover user fonts and warm fontconfig off the Qt main thread, then register in small batches."""
        import threading as _threading

        def _bg_discover() -> None:
            try:
                from font_bundle import user_font_files
                import chart_display as _cd

                paths = list(user_font_files())
                _cd.invalidate_font_cache()
                _cd.installed_font_families()

                def _register_chunk(idx: int = 0) -> None:
                    try:
                        from font_bundle import register_user_installed_fonts
                        from PySide6.QtGui import QFontDatabase
                        # Register in bounded chunks to avoid stalling the UI event loop.
                        batch = paths[idx : idx + 25]
                        for fp in batch:
                            try:
                                QFontDatabase.addApplicationFont(str(fp))
                            except Exception:
                                pass
                        if idx + 25 < len(paths):
                            QTimer.singleShot(10, lambda: _register_chunk(idx + 25))
                        else:
                            register_user_installed_fonts()
                    except Exception as exc:
                        log.debug("deferred user font batch skipped: %s", exc)

                QTimer.singleShot(0, window, lambda: _register_chunk(0))
            except Exception as exc:
                log.debug("deferred user font discovery skipped: %s", exc)

        _threading.Thread(target=_bg_discover, name="lytrize-font-scan", daemon=True).start()

    QTimer.singleShot(0, _register_user_fonts_deferred)

    # Mark initial paint done shortly after show so clean rapid closes do not
    # trigger GPU crash-loop auto-demotion, while keeping the 5s health timer.
    def _mark_initial_paint_done() -> None:
        window._lytrize_initial_paint_done = True

    QTimer.singleShot(500, _mark_initial_paint_done)
    QTimer.singleShot(5000, mark_boot_healthy)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
