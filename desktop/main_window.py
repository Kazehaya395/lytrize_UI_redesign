"""desktop/main_window.py -- Lytrize native desktop main window.

A QMainWindow-based shell with:
  - Left sidebar navigation (Home, Upload, Analysis, Dashboard, Profile)
  - QStackedWidget for pages
  - Toolbar, status bar
  - SessionBridge injected into all pages

The Streamlit launcher (desktop/gui.py) stays in place during migration but
is NOT used by this shell.  This is the primary runtime for the native app.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path

from PySide6.QtCore import Qt, QSize, QTimer
from PySide6.QtGui import QActionGroup, QIcon, QPixmap, QPainter, QPen, QColor, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QStackedWidget, QFrame, QListWidget,
    QListWidgetItem, QStatusBar, QToolButton, QMenu,
    QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox, QComboBox,
)

from desktop.session_bridge import SessionBridge
from desktop.widgets.icon_registry import get_icon
from desktop.widgets.wheel_navigator import attach_wheel_step_navigation
from desktop.pages.home_page import HomePage
from desktop.pages.upload_page import UploadPage
from desktop.pages.analysis_page import AnalysisPage
from desktop.pages.dashboard_page import DashboardPage
from desktop.pages.profile_page import ProfilePage
from services.database_service import init_db, get_or_create_guest_user

log = logging.getLogger(__name__)


def _read_app_version() -> str:
    """Read application version from pyproject.toml with safe fallback."""
    try:
        from pathlib import Path
        import re as _re
        pp = Path(__file__).resolve().parents[1] / "pyproject.toml"
        if pp.exists():
            m = _re.search(r'^version\s*=\s*"([^"]+)"', pp.read_text(encoding="utf-8"), _re.M)
            if m:
                return f"v{m.group(1)}"
    except Exception:
        pass
    return "v2.0.0"


class MainWindow(QMainWindow):
    """Main application window."""

    def __init__(self, bridge: SessionBridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge

        self.setWindowTitle("Lytrize")
        self.setMinimumSize(1024, 700)
        self.resize(1280, 800)

        # QMainWindow ships with an empty menu bar; without a visible menu it
        # can still reserve a strip at the very top (the white band reported
        # above the pages). Hide it -- navigation lives in the sidebar.
        self.menuBar().setVisible(False)

        self._theme_icon_cache: dict[str, QIcon] = {}
        self._build_ui()
        self._build_statusbar()
        self._build_nav()
        self._build_top_rail()
        self._connect_signals()

        # Initialise the user session
        self._init_session()

        # Auto-save draft timer (every 2 minutes)
        self._auto_save_timer = QTimer(self)
        self._auto_save_timer.timeout.connect(self._auto_save_draft)
        self._auto_save_timer.start(2 * 60 * 1000)  # 2 minutes

        # Restore the last auto-saved draft. Deferred to the event loop so the
        # window is already up: restoring rebuilds the analysis tabs, and doing
        # that during __init__ meant painting them into a not-yet-shown window.
        QTimer.singleShot(0, self._restore_draft_if_any)

    # -- UI construction ----------------------------------------------------

    def _load_logo(self) -> "QPixmap | None":
        """Return a scaled ``QPixmap`` of the app logo for the sidebar brand,
        or ``None`` if the asset is missing."""
        try:
            from modules.runtime_paths import assets_root
            assets = assets_root()
        except Exception:  # backend not importable yet: source-tree answer
            assets = Path(__file__).resolve().parent.parent / "backend" / "assets"
        pixmap = QPixmap()
        for name in ("lytrize.png", "Lytrize.png", "lytrize.ico", "Lytrize.ico"):
            candidate = assets / name
            if candidate.exists() and pixmap.load(str(candidate)):
                return pixmap.scaled(
                    36, 36,
                    Qt.KeepAspectRatio,
                    Qt.SmoothTransformation,
                )
        return None

    def _build_ui(self) -> None:
        """Build ui."""
        central = QWidget()
        self.setCentralWidget(central)

        # Outer vertical stack: persistent top rail (hamburger + theme, always
        # visible even when the sidebar is hidden) above the body (sidebar +
        # page stack). The rail spans the full window width so the ☰ button
        # survives a sidebar toggle and the theme icon sits at the corner.
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # -- Top rail (compact, functional, never an empty band) --
        self.top_rail = QFrame()
        self.top_rail.setObjectName("top_rail")
        self.top_rail.setFixedHeight(38)
        rail_layout = QHBoxLayout(self.top_rail)
        rail_layout.setContentsMargins(8, 0, 8, 0)
        rail_layout.setSpacing(4)

        # Hamburger: toggles ONLY the sidebar, so this button is always
        # available to bring the sidebar back.
        self.btn_sidebar_top = QToolButton()
        self.btn_sidebar_top.setObjectName("topbar_btn")
        self.btn_sidebar_top.setText("☰")
        self.btn_sidebar_top.setToolTip("Toggle sidebar")
        self.btn_sidebar_top.setIconSize(QSize(20, 20))
        self.btn_sidebar_top.clicked.connect(self._toggle_sidebar)
        rail_layout.addWidget(self.btn_sidebar_top)

        rail_layout.addStretch()

        # Hardware Acceleration button: interactive chip icon pinned next to
        # the theme toggle; clicking opens a concise Auto / GPU / CPU menu,
        # hovering shows helper text and live GPU diagnostics.
        self.btn_gpu_mode = QToolButton()
        self.btn_gpu_mode.setObjectName("topbar_btn")
        self.btn_gpu_mode.setIconSize(QSize(20, 20))
        _gpu_ico = get_icon("hardware.acceleration")
        if _gpu_ico is not None and not _gpu_ico.isNull():
            self.btn_gpu_mode.setIcon(_gpu_ico)
        self.btn_gpu_mode.setPopupMode(QToolButton.InstantPopup)
        self.btn_gpu_mode.setStyleSheet("QToolButton::menu-indicator { image: none; width: 0px; }")
        self._gpu_menu = QMenu(self.btn_gpu_mode)
        self._gpu_action_group = QActionGroup(self._gpu_menu)
        self._gpu_action_group.setExclusive(True)
        self._gpu_actions = {}
        for _label, _mode in (("Auto", "auto"), ("GPU", "force_gpu"), ("CPU", "software")):
            _act = self._gpu_menu.addAction(_label)
            _act.setCheckable(True)
            _act.setData(_mode)
            _act.triggered.connect(lambda checked=False, m=_mode: self._on_gpu_mode_selected(m))
            self._gpu_action_group.addAction(_act)
            self._gpu_actions[_mode] = _act
        self.btn_gpu_mode.setMenu(self._gpu_menu)
        rail_layout.addWidget(self.btn_gpu_mode)
        self._refresh_gpu_controls()

        # Theme toggle: pinned to the extreme top-right corner, one global
        # instance, always visible regardless of page or sidebar state.
        self.theme_btn = QToolButton()
        self.theme_btn.setObjectName("topbar_btn")
        self.theme_btn.setToolTip("Toggle dark / light theme")
        self.theme_btn.setIconSize(QSize(20, 20))
        self.theme_btn.clicked.connect(self.toggle_theme)
        rail_layout.addWidget(self.theme_btn)
        outer.addWidget(self.top_rail)

        # -- Body: sidebar (left) + page stack (right) --
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        # -- Sidebar (left) --
        self.sidebar = QFrame()
        self.sidebar.setObjectName("sidebar")
        self.sidebar.setFixedWidth(220)
        side_layout = QVBoxLayout(self.sidebar)
        side_layout.setContentsMargins(12, 16, 12, 16)
        side_layout.setSpacing(4)

        # Logo / brand -- icon and name sit together on one row, vertically centered.
        # A QWidget container (rather than a bare sub-layout) centers reliably
        # when added to the sidebar's vertical layout via AlignHCenter.
        brand_container = QWidget()
        brand_wrap = QHBoxLayout(brand_container)
        brand_wrap.setContentsMargins(0, 0, 0, 0)
        brand_wrap.setSpacing(10)
        logo_pm = self._load_logo()
        if logo_pm is not None and not logo_pm.isNull():
            logo_lbl = QLabel()
            logo_lbl.setPixmap(logo_pm)
            logo_lbl.setFixedSize(36, 36)
            logo_lbl.setScaledContents(True)
            brand_wrap.addWidget(logo_lbl, 0, Qt.AlignVCenter)
        brand = QLabel("Lytrize")
        brand.setObjectName("brand")
        brand_wrap.addWidget(brand, Qt.AlignVCenter)
        side_layout.addWidget(brand_container, 0, Qt.AlignHCenter)

        # Subtitle -- bolder and its left edge flush with the logo above so it
        # reads as perfectly parallel under the logo + name row.
        brand_sub = QLabel("Analytics Desktop")
        brand_sub.setObjectName("brand_sub")
        side_layout.addWidget(brand_sub, 0, Qt.AlignHCenter)

        # Navigation list
        self.nav_list = QListWidget()
        self.nav_list.setObjectName("nav_list")
        self.nav_list.setIconSize(QSize(26, 26))
        self.nav_items = [
            ("home",      "Lytrize Hub",  "nav.home"),
            ("upload",    "Data Studio",  "nav.upload"),
            ("analysis",  "Visual Lab",   "nav.analysis"),
            ("dashboard", "Board Canvas", "nav.dashboard"),
            ("profile",   "Vault & Sync", "nav.profile"),
        ]
        for key, label, icon_key in self.nav_items:
            item = QListWidgetItem(label)
            ico = get_icon(icon_key)
            if not ico.isNull():
                item.setIcon(ico)
            item.setData(Qt.UserRole, key)
            self.nav_list.addItem(item)
        if attach_wheel_step_navigation is not None:
            attach_wheel_step_navigation(self.nav_list)
        side_layout.addWidget(self.nav_list, stretch=1)

        body.addWidget(self.sidebar)

        # Sidebar toggle state
        self._sidebar_visible = True

        # -- Main content area --
        self.stack = QStackedWidget()
        self.stack.setObjectName("stack")
        body.addWidget(self.stack, stretch=1)

        outer.addLayout(body)

        # Add pages
        self.pages = {}

        # Home page
        self.home_page = HomePage(self.bridge)
        self.home_page.navigate_requested.connect(self.navigate_to)
        self.stack.addWidget(self.home_page)
        self.pages["home"] = self.home_page

        # Upload page
        self.upload_page = UploadPage(self.bridge)
        self.upload_page.navigate_requested.connect(self.navigate_to)
        self.stack.addWidget(self.upload_page)
        self.pages["upload"] = self.upload_page

        # Analysis page
        self.analysis_page = AnalysisPage(self.bridge)
        self.analysis_page.navigate_requested.connect(self.navigate_to)
        self.stack.addWidget(self.analysis_page)
        self.pages["analysis"] = self.analysis_page

        # Dashboard page
        self.dashboard_page = DashboardPage(self.bridge)
        self.dashboard_page.navigate_requested.connect(self.navigate_to)
        # Non-modal notices from the dashboard (e.g. an image dropped from an
        # export). Shown in the status bar, with a longer timeout than the 2s
        # default because it names a file the user may want to look at.
        self.dashboard_page.status_message.connect(
            lambda msg: self.status.showMessage(str(msg), 12000))
        self.stack.addWidget(self.dashboard_page)
        self.pages["dashboard"] = self.dashboard_page

        # Profile page
        self.profile_page = ProfilePage(self.bridge)
        self.profile_page.navigate_requested.connect(self.navigate_to)
        self.stack.addWidget(self.profile_page)
        self.pages["profile"] = self.profile_page

    def _build_nav(self) -> None:
        """Build nav."""
        self.nav_list.currentRowChanged.connect(self._on_nav_changed)
        self.nav_list.setCurrentRow(0)

    def _build_top_rail(self) -> None:
        # The rail itself (☰ + theme icon) is created in _build_ui. This hook
        # just syncs the theme glyph + tooltip from the saved mode and wires
        # the app-wide Ctrl+T shortcut. Called once from __init__.
        """Build top rail."""
        from desktop import theme as _theme_mod
        self.theme_btn.setIcon(self._icon_for_current())
        self.theme_btn.setToolTip(
            "Switch to light mode (Ctrl+T)" if _theme_mod.current_mode() == "dark"
            else "Switch to dark mode (Ctrl+T)"
        )
        # Ctrl+T toggles the theme app-wide.
        self._theme_shortcut = QShortcut(QKeySequence("Ctrl+T"), self)
        self._theme_shortcut.activated.connect(self.toggle_theme)

        # App-wide Undo / Redo shortcuts (delegating to focused text inputs first).
        self._undo_shortcut = QShortcut(QKeySequence("Ctrl+Z"), self)
        self._undo_shortcut.setContext(Qt.ApplicationShortcut)
        self._undo_shortcut.activated.connect(self._on_global_undo)

        self._redo_shortcut = QShortcut(QKeySequence("Ctrl+Y"), self)
        self._redo_shortcut.setContext(Qt.ApplicationShortcut)
        self._redo_shortcut.activated.connect(self._on_global_redo)

        self._redo_shift_shortcut = QShortcut(QKeySequence("Ctrl+Shift+Z"), self)
        self._redo_shift_shortcut.setContext(Qt.ApplicationShortcut)
        self._redo_shift_shortcut.activated.connect(self._on_global_redo)

    def _theme_icon(self, target_mode: str) -> QIcon:
        """Paint the glyph for the mode we'd switch TO: a crescent moon
        when the target is dark, an amber sun when the target is light.
        (Convention: the button shows the action, not the current state.)
        Painted at the button's 32px icon size -- vector shapes, so it
        stays crisp at HiDPI scales too."""
        size = 32
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)

        if target_mode == "dark":
            # Slate crescent moon (offers dark mode)
            painter.setBrush(QColor("#94a3b8"))
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(5, 5, 22, 22)
            painter.setCompositionMode(QPainter.CompositionMode_Clear)
            painter.drawEllipse(11, 3, 19, 22)
        else:
            # Amber sun: disc + rays (offers light mode)
            painter.setBrush(QColor("#f59e0b"))
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(6, 6, 19, 19)
            painter.setPen(QPen(QColor("#fbbf24"), 2.5))
            for angle in range(0, 360, 45):
                rad = math.radians(angle)
                x1 = int(16 + 11 * math.cos(rad))
                y1 = int(16 + 11 * math.sin(rad))
                x2 = int(16 + 15 * math.cos(rad))
                y2 = int(16 + 15 * math.sin(rad))
                painter.drawLine(x1, y1, x2, y2)

        painter.end()
        return QIcon(pixmap)

    def _get_theme_icon(self, mode: str) -> QIcon:
        """Return a cached sun/moon icon for *mode* (built once per mode)."""
        if mode not in self._theme_icon_cache:
            self._theme_icon_cache[mode] = self._theme_icon(mode)
        return self._theme_icon_cache[mode]

    def _icon_for_current(self) -> QIcon:
        """Icon showing the mode we'd switch to from the CURRENT theme."""
        from desktop import theme as theme_mod
        cur = theme_mod.current_mode()
        return self._get_theme_icon("light" if cur == "dark" else "dark")

    def toggle_theme(self) -> None:
        """Switch the whole app between dark and light and persist the choice.

        The heavy work (repolishing the full widget tree) is deferred to the
        next event-loop iteration so the button icon + status message update
        within one frame -- the UI never appears frozen even on large tables.
        """
        from PySide6.QtWidgets import QApplication
        from desktop import theme as theme_mod
        from PySide6.QtCore import QTimer

        next_mode = "light" if theme_mod.current_mode() == "dark" else "dark"

        # Instant feedback: swap glyph + status now (one frame, no repolish).
        # The glyph always shows the mode we'd switch to FROM the resulting
        # state, so it stays consistent with the actual theme afterwards.
        self.theme_btn.setIcon(
            self._get_theme_icon("dark" if next_mode == "light" else "light")
        )
        self.theme_btn.setToolTip(
            "Switch to light mode (Ctrl+T)" if next_mode == "dark"
            else "Switch to dark mode (Ctrl+T)"
        )
        self.status.showMessage(f"Theme: {next_mode.title()}", 2000)

        # Defer the expensive repolish so the icon swap paints first.
        def _apply():
            app = QApplication.instance()
            if app is None:
                return
            # Suspend repaints/layout across the whole tree during the switch
            # so Qt resolves the new stylesheet once, not per-widget.
            self.setUpdatesEnabled(False)
            try:
                theme_mod.apply_theme(app, next_mode)
                theme_mod.save_mode(next_mode)
                self.bridge.set("theme_mode", next_mode)
                self.bridge.theme_changed.emit(next_mode)
            finally:
                self.setUpdatesEnabled(True)

        QTimer.singleShot(0, _apply)

    def _build_gpu_tooltip(self, diag: dict | None = None) -> str:
        """Build hover tooltip combining helper text and live GPU diagnostics."""
        lines = [
            "Hardware Acceleration",
            "Choose how Lytrize renders charts and the Board Canvas.",
            "Auto GPU detects NVIDIA, AMD, and Intel graphics automatically and "
            "falls back to Software Safe Mode after consecutive GPU crashes. "
            "Changes take effect on restart.",
        ]
        if isinstance(diag, dict):
            probe = diag.get("probe") or {}
            effective = str(diag.get("effective_mode") or "unconfigured")
            profile = str(diag.get("profile") or "unconfigured")
            primary = str(probe.get("primary_vendor") or "none").upper()
            vendors = [str(v).upper() for v in (probe.get("vendors") or [])]
            ds = str(probe.get("display_server") or probe.get("os") or "unknown")
            has_hw = bool(probe.get("has_hardware_gpu"))
            nv_ver = probe.get("nvidia_driver_version")
            fallback_reason = str(diag.get("auto_fallback_reason") or "").strip()
            hw_desc = f"{', '.join(vendors)} (primary: {primary})" if vendors else "No hardware GPU detected"
            if nv_ver:
                hw_desc += f" · NVIDIA driver {nv_ver}"
            eff_label = (
                "Hardware GPU" if effective == "gpu"
                else ("Software Safe Mode" if effective == "software" else effective)
            )
            lines.append("")
            lines.append(f"Active renderer: {eff_label} ({profile}) · Display: {ds}")
            lines.append(f"Detected graphics: {hw_desc} · Hardware GPU: {'Yes' if has_hw else 'No'}")
            runtime_renderer = str(diag.get("runtime_renderer") or "").strip()
            if runtime_renderer:
                hw_tag = "Hardware verified" if diag.get("runtime_hw_verified") else "Software fallback"
                lines.append(f"Live WebGL/Canvas GPU: {runtime_renderer} ({hw_tag})")
            if fallback_reason:
                lines.append(f"Auto-fallback notice: {fallback_reason}")
        return "\n".join(lines)

    def _refresh_gpu_controls(self) -> None:
        """Sync top-bar Hardware Acceleration icon menu and hover tooltip."""
        if not hasattr(self, "btn_gpu_mode"):
            return
        try:
            from desktop.gpu_bootstrap import get_gpu_diagnostics, get_gpu_mode

            mode = get_gpu_mode()
            diag = get_gpu_diagnostics()
        except Exception as exc:
            log.debug("Could not load GPU diagnostics: %s", exc)
            tip = self._build_gpu_tooltip(None) + "\n\nGPU diagnostics unavailable in this environment."
            self.btn_gpu_mode.setToolTip(tip)
            return

        for m, act in getattr(self, "_gpu_actions", {}).items():
            act.blockSignals(True)
            act.setChecked(m == mode)
            act.blockSignals(False)

        mode_label = {"auto": "Auto", "force_gpu": "GPU", "software": "CPU"}.get(mode, mode)
        tip = f"Mode: {mode_label}\n" + self._build_gpu_tooltip(diag)
        self.btn_gpu_mode.setToolTip(tip)

    def _on_gpu_mode_selected(self, mode: str) -> None:
        """Persist Hardware Acceleration mode selected from the icon menu."""
        mode = str(mode or "auto")
        label = {"auto": "Auto", "force_gpu": "GPU", "software": "CPU"}.get(mode, mode)
        try:
            from desktop.gpu_bootstrap import set_gpu_mode

            set_gpu_mode(mode)
            self._refresh_gpu_controls()
            if hasattr(self, "status") and self.status is not None:
                self.status.showMessage(f"Hardware Acceleration ({label}) saved — restart Lytrize to apply.", 5000)
        except Exception as exc:
            log.warning("Failed to save GPU mode %r: %s", mode, exc)
            if hasattr(self, "status") and self.status is not None:
                self.status.showMessage(f"Could not save GPU preference: {exc}", 5000)

    def _toggle_sidebar(self) -> None:
        """Toggle sidebar visibility."""
        self._sidebar_visible = not self._sidebar_visible
        if self._sidebar_visible:
            self.sidebar.show()
            self.sidebar.setFixedWidth(220)
        else:
            self.sidebar.hide()
            self.sidebar.setFixedWidth(0)

    def _build_statusbar(self) -> None:
        """Build statusbar."""
        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status_version = QLabel(_read_app_version())
        self.status_version.setObjectName("version")
        self.status.addWidget(self.status_version)

    def _connect_signals(self) -> None:
        """Connect signals."""
        self.bridge.user_changed.connect(self._on_user_changed)

    # -- Session initialisation ----------------------------------------------

    def _init_session(self) -> None:
        """Initialise the database and guest user on startup."""
        try:
            init_db()
        except Exception as exc:
            log.warning("init_db failed: %s", exc)
            self.bridge.set("db_init_error", str(exc))
            try:
                self.status.showMessage(
                    "⚠ Database unavailable — sessions and counters will not persist. "
                    f"({exc})", 15000)
            except Exception:
                pass

        try:
            guest = get_or_create_guest_user()
            if guest.get("id") is not None:
                self.bridge.set("user_id", guest["id"])
                self.bridge.set("username", guest["username"])
                self.bridge.set("is_guest", True)
                self.bridge.user_changed.emit(guest["id"])
        except Exception as exc:
            log.warning("get_or_create_guest_user failed: %s", exc)

    def _restore_draft_if_any(self) -> None:
        """Offer to resume the auto-saved draft; ALWAYS start on Home.

        Decision (Batch 9, Q1b): the app used to restore the draft and then
        jump straight to whatever page was last open, so a restart dumped the
        user on a half-loaded Dashboard instead of the Home screen. Launching
        into Home is now unconditional -- the draft is rebuilt in the
        background and offered as a one-click Resume button on Home, so the
        work is never lost but the start point is predictable.

        Runs once from a zero-delay timer after the window is up. Guards on
        ``_draft_restored`` so a later rebuild/re-entry can never re-apply a
        stale draft over live work. A failure here is logged and swallowed:
        an unreadable draft must degrade to a normal empty start, never block
        launch.
        """
        if getattr(self, "_draft_restored", False):
            return
        self._draft_restored = True

        # Never auto-navigate on launch: Home is the start page.
        self.navigate_to("home")

        try:
            restored = self.bridge.restore_draft()
        except Exception as exc:
            log.warning("Draft restore failed, starting empty: %s", exc)
            return

        if not restored:
            return

        page = self.bridge.get("draft_page", "")
        # Hand the resume target to Home rather than navigating there.
        try:
            from services.database_service import get_draft
            label = self.bridge.get("file_name", "") or ""
            if not label:
                draft = get_draft(self.bridge.get("user_id")) or {}
                label = str(draft.get("file_name") or "")
        except Exception:
            label = self.bridge.get("file_name", "") or ""
        try:
            self.home_page.refresh()
        except Exception:
            log.debug("home_page initial refresh failed", exc_info=True)
        self.home_page.offer_resume(page, label)
        self.status.showMessage("Draft restored \u2014 Resume it from Home", 4000)

    # -- Slots ---------------------------------------------------------------

    def _on_nav_changed(self, row: int) -> None:
        """Handle the nav changed event."""
        if row < 0 or row >= len(self.nav_items):
            return
        key = self.nav_items[row][0]
        self.stack.setCurrentWidget(self.pages[key])
        self.bridge.set("page", key)

        # Refresh page-specific data when navigating
        if key == "home" and hasattr(self, "home_page"):
            self.home_page.refresh()
        elif key == "upload" and hasattr(self, "upload_page"):
            if self.bridge.df is not None and hasattr(self.upload_page, "_on_df_changed"):
                try:
                    self.upload_page._on_df_changed(self.bridge.df)
                except Exception:
                    log.debug("upload_page refresh on nav failed", exc_info=True)
        elif key == "analysis" and hasattr(self, "analysis_page"):
            self.analysis_page.refresh()
        elif key == "dashboard" and hasattr(self, "dashboard_page"):
            self.dashboard_page.refresh()
        elif key == "profile" and hasattr(self, "profile_page"):
            self.profile_page.refresh()

    def _on_user_changed(self, user_id) -> None:
        """Handle the user changed event."""
        if hasattr(self, "home_page"):
            try:
                self.home_page.refresh()
            except Exception:
                log.debug("home_page refresh on user change failed", exc_info=True)

    def _auto_save_draft(self) -> None:
        """Auto-save the current draft state only when unsaved changes exist."""
        user_id = self.bridge.get("user_id")
        if not user_id:
            return
        if not getattr(self.bridge, "is_dirty", False):
            return

        try:
            if self.bridge.save_draft():
                self.status.showMessage("Draft auto-saved", 3000)
        except Exception as exc:
            log.warning("Auto-save draft failed: %s", exc)

    def _focused_text_undo_redo(self, action: str) -> bool:
        """If a text/editable widget has focus, run its native undo/redo."""
        fw = QApplication.focusWidget()
        if fw is None:
            return False
        if isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit)):
            getattr(fw, action)()
            return True
        if isinstance(fw, QComboBox) and fw.isEditable() and fw.lineEdit() is not None:
            getattr(fw.lineEdit(), action)()
            return True
        if isinstance(fw, QAbstractSpinBox):
            le = fw.findChild(QLineEdit)
            if le is not None:
                getattr(le, action)()
                return True
        return False

    def _active_page_key(self) -> str:
        """Return the active navigation page key (e.g. 'dashboard', 'upload')."""
        cur = self.stack.currentWidget() if hasattr(self, "stack") else None
        for k, page in (getattr(self, "pages", {}) or {}).items():
            if page is cur:
                return str(k)
        return ""

    def _on_global_undo(self) -> None:
        """Handle the global undo event, scoped to the active page."""
        if self._focused_text_undo_redo("undo"):
            return
        if self._active_page_key() == "dashboard" and hasattr(self, "dashboard_page"):
            label = self.dashboard_page.undo_board_step()
            if label:
                self.status.showMessage(f"↩️ Undid {label}", 3500)
            else:
                self.status.showMessage("Nothing to undo on board", 2500)
            return
        if hasattr(self.bridge, "undo_pipeline") and self.bridge.undo_pipeline():
            msg = "↩️ Undid last transformation step"
            if hasattr(self, "upload_page") and hasattr(self.upload_page, "_on_operation_applied"):
                self.upload_page._on_operation_applied(msg)
            self.status.showMessage(msg, 4000)
        else:
            self.status.showMessage("Nothing to undo", 2500)

    def _on_global_redo(self) -> None:
        """Handle the global redo event, scoped to the active page."""
        if self._focused_text_undo_redo("redo"):
            return
        if self._active_page_key() == "dashboard" and hasattr(self, "dashboard_page"):
            label = self.dashboard_page.redo_board_step()
            if label:
                self.status.showMessage(f"↪️ Redid {label}", 3500)
            else:
                self.status.showMessage("Nothing to redo on board", 2500)
            return
        if hasattr(self.bridge, "redo_pipeline") and self.bridge.redo_pipeline():
            msg = "↪️ Redid transformation step"
            if hasattr(self, "upload_page") and hasattr(self.upload_page, "_on_operation_applied"):
                self.upload_page._on_operation_applied(msg)
            self.status.showMessage(msg, 4000)
        else:
            self.status.showMessage("Nothing to redo", 2500)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        """Map mouse side Back/Forward buttons to Undo/Redo on Dashboard & Data Studio."""
        btn = event.button() if hasattr(event, "button") else None
        if btn == Qt.MouseButton.BackButton:
            self._on_global_undo()
            event.accept()
            return
        if btn == Qt.MouseButton.ForwardButton:
            self._on_global_redo()
            event.accept()
            return
        super().mousePressEvent(event)

    # -- Convenience ---------------------------------------------------------

    def navigate_to(self, page_key: str) -> None:
        """Programmatically switch to a page by key."""
        for i, entry in enumerate(self.nav_items):
            if entry[0] == page_key:
                self.nav_list.setCurrentRow(i)
                return

    def toggle_sidebar(self) -> None:
        """Public method to toggle sidebar from other components."""
        self._toggle_sidebar()

    def closeEvent(self, event) -> None:  # noqa: N802
        """Flush in-progress draft and DataFrame snapshot synchronously on exit."""
        try:
            if getattr(self, "_lytrize_initial_paint_done", False):
                try:
                    from desktop.gpu_bootstrap import mark_boot_healthy
                    mark_boot_healthy()
                except Exception:
                    pass
            if getattr(self, "_auto_save_timer", None) is not None:
                self._auto_save_timer.stop()
            up = getattr(self, "upload_page", None)
            if up is not None and hasattr(up, "stop_cloud_sync"):
                up.stop_cloud_sync()
            dash = getattr(self, "dashboard_page", None)
            if dash is not None and getattr(dash, "_draft_save_timer", None) is not None:
                dash._draft_save_timer.stop()
            # Gracefully cancel and stop any active page/panel background QThreads before Qt tears down widgets
            for _page_attr in (
                "upload_page",
                "analysis_page",
                "dashboard_page",
                "profile_page",
            ):
                _pg = getattr(self, _page_attr, None)
                if _pg is None:
                    continue
                if hasattr(_pg, "cancel_workers"):
                    try:
                        _pg.cancel_workers()
                    except Exception:
                        pass
                for _w_attr in (
                    "_worker",
                    "_active_worker",
                    "_chart_worker",
                    "_export_worker",
                    "_gen_worker",
                    "_descriptive_worker",
                    "_inputs_worker",
                    "_preview_worker",
                    "_pushdown_worker",
                    "_export_inputs_worker",
                    "_autoload_worker",
                    "_dash_cloud_worker",
                    "_dash_cloud_read_worker",
                    "_dash_compose_worker",
                    "_import_worker",
                    "_cloud_sync_worker",
                    "_cloud_read_worker",
                    "_compose_worker",
                    "_db_worker",
                    "_refresh_load_worker",
                    "_refresh_apply_worker",
                    "_cloud_compose_worker",
                    "_cloud_validate_worker",
                ):
                    _w = getattr(_pg, _w_attr, None)
                    if _w is None:
                        continue
                    try:
                        try:
                            import shiboken6 as _shb
                            if not _shb.isValid(_w):
                                continue
                        except Exception:
                            pass
                        if hasattr(_w, "isRunning") and _w.isRunning():
                            if hasattr(_w, "requestInterruption"):
                                _w.requestInterruption()
                            _w.quit()
                            _w.wait(1500)
                    except RuntimeError:
                        # Underlying C++ QThread was already deleted via deleteLater().
                        pass
                    except Exception:
                        pass
                for _list_attr in ("_retiring_workers", "_retired_workers"):
                    _wlist = getattr(_pg, _list_attr, None)
                    if isinstance(_wlist, list):
                        for _w in list(_wlist):
                            if _w is None:
                                continue
                            try:
                                try:
                                    import shiboken6 as _shb
                                    if not _shb.isValid(_w):
                                        continue
                                except Exception:
                                    pass
                                if hasattr(_w, "isRunning") and _w.isRunning():
                                    if hasattr(_w, "request_cancel"):
                                        _w.request_cancel()
                                    elif hasattr(_w, "requestInterruption"):
                                        _w.requestInterruption()
                                    _w.quit()
                                    _w.wait(1500)
                            except RuntimeError:
                                pass
                            except Exception:
                                pass
                        _wlist.clear()
            try:
                from desktop.workers import drain_retiring_workers
                drain_retiring_workers(1500)
            except Exception:
                pass
            user_id = self.bridge.get("user_id")
            if user_id and getattr(self.bridge, "is_dirty", False):
                self.bridge.save_draft(flush_df=True)
        except Exception as exc:
            log.warning("Draft flush on close failed: %s", exc)
        super().closeEvent(event)
