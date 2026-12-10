"""desktop/pages/home_page.py -- Responsive Home workspace page (Qt).

Provides a clean responsive analytics home workspace across compact, standard,
wide, and ultra-wide logical widths with:
  - Separate Page Heading + primary action row
  - Dedicated responsive Welcome Hero card (``HomeHero``) preserving light/dark themes
  - Theme-aware Resume Draft bar
  - Evenly distributed fluid 4/2/1-column KPI grid (``StatCard``)
  - Width-responsive Saved Sessions card with dynamic text elision & empty state
"""

from __future__ import annotations

import getpass
import logging
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QSize, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from desktop.session_bridge import SessionBridge
from desktop.theme import PAGE_MARGINS
from desktop.widgets.home_hero import HomeHero
from desktop.widgets.responsive_layout import (
    HeightDensity,
    ResponsiveController,
    ResponsiveMode,
)
from desktop.widgets.stat_card import StatCard
from services.analysis_service import ANALYSIS_OPTIONS
from services.database_service import (
    delete_session_db,
    get_user_sessions,
    get_user_stats,
    invalidate_sessions_cache,
    rename_session_db,
)

log = logging.getLogger(__name__)

try:
    from modules.runtime_paths import assets_root as _assets_root
    _ASSETS_DIR = _assets_root()
except Exception:
    _ASSETS_DIR = Path(__file__).resolve().parent.parent.parent / "backend" / "assets"


def _asset_path(name: str) -> Path:
    """Resolve a bundled asset path safely without raising on missing assets."""
    for base in (
        _ASSETS_DIR,
        Path(__file__).resolve().parent.parent / "assets",
    ):
        candidate = base / name
        if candidate.exists():
            return candidate
    return _ASSETS_DIR / name


class _SessionRowWidget(QWidget):
    """Width-responsive saved session row with dynamic label elision and compact menu."""

    def __init__(
        self,
        sid,
        name: str,
        meta_text: str,
        on_open,
        on_rename,
        on_delete,
        compact: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._raw_name = str(name or "")
        self._raw_meta = str(meta_text or "")
        self._compact = False
        self._on_open = on_open
        self._on_rename = on_rename
        self._on_delete = on_delete

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 10, 8)
        lay.setSpacing(10)

        text_col = QWidget()
        text_col.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        text_lay = QVBoxLayout(text_col)
        text_lay.setContentsMargins(0, 0, 0, 0)
        text_lay.setSpacing(2)

        self.name_lbl = QLabel()
        name_font = QFont(self.name_lbl.font())
        name_font.setBold(True)
        name_font.setPointSize(12)
        self.name_lbl.setFont(name_font)
        self.name_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.name_lbl.setToolTip(self._raw_name)
        text_lay.addWidget(self.name_lbl)

        self.meta_lbl = QLabel()
        self.meta_lbl.setProperty("class", "faint")
        self.meta_lbl.setStyleSheet("font-size: 11px;")
        self.meta_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.meta_lbl.setToolTip(self._raw_meta)
        text_lay.addWidget(self.meta_lbl)

        lay.addWidget(text_col, 1)

        actions = QWidget()
        actions.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
        actions_lay = QHBoxLayout(actions)
        actions_lay.setContentsMargins(0, 0, 0, 0)
        actions_lay.setSpacing(4)

        def _btn(glyph: str, tip: str, slot) -> QToolButton:
            b = QToolButton()
            b.setText(glyph)
            b.setToolTip(tip)
            b.setAccessibleName(tip)
            b.setAutoRaise(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setFixedSize(30, 30)
            b.setStyleSheet("font-size: 14px;")
            b.clicked.connect(slot)
            return b

        self.btn_open = _btn("📂", "Open session", on_open)
        self.btn_rename = _btn("✏️", "Rename session", on_rename)
        self.btn_delete = _btn("🗑", "Delete session", on_delete)
        self.btn_more = QToolButton()
        self.btn_more.setText("⋯")
        self.btn_more.setToolTip("Session actions")
        self.btn_more.setAccessibleName("More session actions")
        self.btn_more.setAutoRaise(True)
        self.btn_more.setCursor(Qt.PointingHandCursor)
        self.btn_more.setFixedSize(30, 30)
        self.btn_more.clicked.connect(self._open_overflow_menu)

        for b in (self.btn_open, self.btn_rename, self.btn_delete, self.btn_more):
            actions_lay.addWidget(b)
        lay.addWidget(actions, 0, Qt.AlignVCenter)

        self.set_compact(compact)
        self._relayout_text()

    def _open_overflow_menu(self) -> None:
        menu = QMenu(self)
        act_open = menu.addAction("📂 Open")
        act_rename = menu.addAction("✏️ Rename")
        act_delete = menu.addAction("🗑 Delete")
        chosen = menu.exec(self.btn_more.mapToGlobal(self.btn_more.rect().bottomLeft()))
        if chosen == act_open:
            self._on_open()
        elif chosen == act_rename:
            self._on_rename()
        elif chosen == act_delete:
            self._on_delete()

    def set_compact(self, compact: bool) -> None:
        self._compact = bool(compact)
        self.btn_rename.setVisible(not self._compact)
        self.btn_delete.setVisible(not self._compact)
        self.btn_more.setVisible(self._compact)
        self._relayout_text()

    def _relayout_text(self) -> None:
        avail = max(180, self.width() - (92 if self._compact else 132))
        fm_name = self.name_lbl.fontMetrics()
        fm_meta = self.meta_lbl.fontMetrics()
        self.name_lbl.setText(fm_name.elidedText(self._raw_name, Qt.ElideMiddle, avail))
        self.meta_lbl.setText(fm_meta.elidedText(self._raw_meta, Qt.ElideRight, avail))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._relayout_text()


class HomePage(QWidget):
    """Responsive Home page with Hero, KPI grid, and Saved Sessions workspace."""

    navigate_requested = Signal(str)

    def __init__(self, bridge: SessionBridge, parent=None) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self._sessions: list = []
        self._sid_name: dict = {}
        self._row_widgets: list[_SessionRowWidget] = []
        self._kpi_cols: int = 0
        self._responsive = ResponsiveController(self)
        self._responsive.mode_changed.connect(lambda _m: self._apply_responsive_layout())
        self._responsive.density_changed.connect(lambda _d: self._apply_responsive_layout())

        self._build_ui()
        self._connect_signals()
        self._apply_responsive_layout(force=True)
        self._refresh_sessions()
        self._refresh_stats()

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        outer_root = QVBoxLayout(self)
        outer_root.setContentsMargins(0, 0, 0, 0)
        outer_root.setSpacing(0)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        outer_root.addWidget(self.scroll_area, 1)

        # Centered bounded container so ultra-wide displays stay structured
        scroll_host = QWidget()
        host_lay = QHBoxLayout(scroll_host)
        host_lay.setContentsMargins(0, 0, 0, 0)
        host_lay.setSpacing(0)

        self._content_wrap = QWidget()
        self._content_wrap.setMaximumWidth(1640)
        self._content_wrap.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._content_lay = QVBoxLayout(self._content_wrap)
        self._content_lay.setContentsMargins(*PAGE_MARGINS)
        self._content_lay.setSpacing(14)

        host_lay.addStretch(1)
        host_lay.addWidget(self._content_wrap, 100)
        host_lay.addStretch(1)
        self.scroll_area.setWidget(scroll_host)

        # -- 1. Top Heading & Action Row ------------------------------------
        top_row = QHBoxLayout()
        top_row.setSpacing(12)
        self.lbl_page_title = QLabel("🏠 Home Workspace")
        self.lbl_page_title.setProperty("class", "pageTitle")
        top_row.addWidget(self.lbl_page_title, 1, Qt.AlignVCenter | Qt.AlignLeft)

        self.btn_new = QPushButton("🚀 Start New Analysis")
        self.btn_new.setProperty("kind", "primary")
        self.btn_new.setToolTip("Clear the active dataset and start a new analysis workflow")
        top_row.addWidget(self.btn_new, 0, Qt.AlignVCenter | Qt.AlignRight)
        self._content_lay.addLayout(top_row)

        # -- 2. Dedicated Responsive Hero Card ------------------------------
        try:
            username = getpass.getuser().strip() or "user"
        except Exception:
            username = "user"

        self.hero = HomeHero(username, str(_asset_path("welcome-banner.png")), parent=self)
        # Keep `page.banner` exposed cleanly for layout tests and resize checks.
        self.banner = self.hero.banner
        self._content_lay.addWidget(self.hero)

        # -- 3. Theme-Aware Resume Draft Bar --------------------------------
        self.resume_bar = QFrame()
        self.resume_bar.setObjectName("home_resume_bar")
        self.resume_bar.setVisible(False)
        resume_lay = QHBoxLayout(self.resume_bar)
        resume_lay.setContentsMargins(16, 10, 16, 10)
        resume_lay.setSpacing(10)
        self.resume_label = QLabel("")
        self.resume_label.setWordWrap(True)
        resume_lay.addWidget(self.resume_label, 1)
        self.btn_resume = QPushButton("▶ Resume")
        self.btn_resume.setProperty("kind", "primary")
        self.btn_resume.clicked.connect(self._on_resume)
        resume_lay.addWidget(self.btn_resume, 0)
        self.btn_dismiss_resume = QPushButton("Dismiss")
        self.btn_dismiss_resume.setProperty("kind", "ghost")
        self.btn_dismiss_resume.clicked.connect(self._dismiss_resume)
        resume_lay.addWidget(self.btn_dismiss_resume, 0)
        self._content_lay.addWidget(self.resume_bar)
        self._resume_target = ""

        # -- 4. Fluid Responsive KPI Grid -----------------------------------
        self._kpi_wrap = QWidget()
        self._kpi_grid = QGridLayout(self._kpi_wrap)
        self._kpi_grid.setContentsMargins(0, 0, 0, 0)
        self._kpi_grid.setHorizontalSpacing(14)
        self._kpi_grid.setVerticalSpacing(12)

        self.stat_sessions = StatCard(
            "💾", 0, "Sessions Saved",
            tooltip="Saved reusable dashboard sessions for the active user account.",
        )
        self.stat_datasets = StatCard(
            "📂", 0, "Datasets Analyzed",
            tooltip="Datasets recorded as analyzed in the local application database.",
        )
        self.stat_reports = StatCard(
            "📄", 0, "Reports Built",
            tooltip="HTML/PNG analytics reports exported from dashboards.",
        )
        self.stat_analyses = StatCard(
            "📊", 0, "Analyses Available",
            tooltip="Total registered chart and statistical analysis modules in this build.",
        )
        self._stat_cards = [
            self.stat_sessions,
            self.stat_datasets,
            self.stat_reports,
            self.stat_analyses,
        ]
        self._reflow_kpi_grid(cols=4)
        self._content_lay.addWidget(self._kpi_wrap)

        # -- 5. Saved Sessions Workspace Card -------------------------------
        self.sessions_card = QFrame()
        self.sessions_card.setObjectName("home_sessions_card")
        self.sessions_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        sess_lay = QVBoxLayout(self.sessions_card)
        sess_lay.setContentsMargins(18, 14, 18, 16)
        sess_lay.setSpacing(10)

        section_row = QHBoxLayout()
        section_row.setSpacing(10)
        section = QLabel("💾 Saved Sessions")
        section.setProperty("class", "sectionTitle")
        section.setStyleSheet("margin-top: 0px;")
        section_row.addWidget(section)

        self.lbl_sessions_count = QLabel("")
        self.lbl_sessions_count.setProperty("class", "faint")
        section_row.addWidget(self.lbl_sessions_count)
        section_row.addStretch(1)

        self.btn_rename = QPushButton("✏️ Rename")
        self.btn_rename.setEnabled(False)
        self.btn_rename.setProperty("kind", "ghost")
        self.btn_rename.setToolTip("Rename the selected saved session")

        self.btn_delete = QPushButton("🗑 Delete")
        self.btn_delete.setEnabled(False)
        self.btn_delete.setProperty("kind", "danger")
        self.btn_delete.setToolTip("Delete the selected saved session")

        section_row.addWidget(self.btn_rename)
        section_row.addWidget(self.btn_delete)
        sess_lay.addLayout(section_row)

        self.session_list = QListWidget()
        self.session_list.setStyleSheet("font-size: 13px; border: none; background: transparent;")
        self.session_list.setMinimumHeight(140)
        self.session_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sess_lay.addWidget(self.session_list, 1)

        self.empty_state = QFrame()
        self.empty_state.setObjectName("home_empty_state")
        empty_lay = QVBoxLayout(self.empty_state)
        empty_lay.setContentsMargins(24, 24, 24, 24)
        empty_lay.setSpacing(10)
        empty_lay.addStretch(1)

        self.lbl_empty = QLabel("No saved sessions yet. Start a new analysis to begin.")
        self.lbl_empty.setProperty("class", "faint")
        self.lbl_empty.setStyleSheet("font-size: 13px; font-weight: 600;")
        self.lbl_empty.setAlignment(Qt.AlignCenter)
        self.lbl_empty.setWordWrap(True)
        empty_lay.addWidget(self.lbl_empty)

        lbl_empty_sub = QLabel(
            "Load a CSV, Excel workbook, or SQL database table to create charts and reusable dashboards."
        )
        lbl_empty_sub.setProperty("class", "faint")
        lbl_empty_sub.setAlignment(Qt.AlignCenter)
        lbl_empty_sub.setWordWrap(True)
        empty_lay.addWidget(lbl_empty_sub)

        empty_lay.addSpacing(4)
        self.btn_empty_start = QPushButton("🚀 Start New Analysis")
        self.btn_empty_start.setProperty("kind", "ghost")
        self.btn_empty_start.setMinimumHeight(34)
        self.btn_empty_start.clicked.connect(self._start_new_analysis)
        empty_lay.addWidget(self.btn_empty_start, 0, Qt.AlignCenter)
        empty_lay.addStretch(1)

        sess_lay.addWidget(self.empty_state)
        self._content_lay.addWidget(self.sessions_card, 1)

    def _start_new_analysis(self) -> None:
        self.bridge.clear_session()
        self.navigate_requested.emit("upload")

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        self.bridge.user_changed.connect(lambda _uid: self.refresh())
        self.btn_new.clicked.connect(self._start_new_analysis)
        self.hero.import_clicked.connect(self._start_new_analysis)
        self.session_list.itemDoubleClicked.connect(self._on_session_open)
        self.session_list.itemSelectionChanged.connect(self._on_selection_changed)
        self.btn_rename.clicked.connect(self._on_session_rename)
        self.btn_delete.clicked.connect(self._on_session_delete)
        self.session_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.session_list.customContextMenuRequested.connect(self._on_context_menu)

    # -- Responsive adaptation ----------------------------------------------

    def _reflow_kpi_grid(self, cols: int) -> None:
        cols = max(1, min(4, int(cols)))
        if cols == self._kpi_cols:
            return
        self._kpi_cols = cols
        while self._kpi_grid.count():
            self._kpi_grid.takeAt(0)
        for c in range(4):
            self._kpi_grid.setColumnStretch(c, 1 if c < cols else 0)
        compact_cards = cols <= 2
        for idx, card in enumerate(self._stat_cards):
            card.set_compact(compact_cards)
            card.setMaximumWidth(460 if cols == 4 else 16777215)
            r = idx // cols
            c = idx % cols
            self._kpi_grid.addWidget(card, r, c)

    def _apply_responsive_layout(self, *, force: bool = False) -> None:
        w = max(0, self.contentsRect().width() or self.width())
        mode = self._responsive.mode
        density = self._responsive.density

        self.hero.apply_layout_mode(mode, density)

        if w > 0 and w < 540:
            kpi_cols = 1
        elif mode == ResponsiveMode.COMPACT:
            kpi_cols = 2
        else:
            kpi_cols = 4
        self._reflow_kpi_grid(kpi_cols)

        compact_rows = mode == ResponsiveMode.COMPACT
        for rw in self._row_widgets:
            rw.set_compact(compact_rows)

        if mode == ResponsiveMode.COMPACT:
            self._content_lay.setContentsMargins(14, 12, 14, 12)
            self._content_lay.setSpacing(10)
        elif mode == ResponsiveMode.STANDARD:
            self._content_lay.setContentsMargins(*PAGE_MARGINS)
            self._content_lay.setSpacing(12)
        else:
            self._content_lay.setContentsMargins(28, 18, 28, 18)
            self._content_lay.setSpacing(16)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        mode_ch, dens_ch = self._responsive.update_for_size(self.contentsRect().size())
        # Also catch single-col <-> 2-col KPI threshold inside compact mode without recreating cards
        if not mode_ch and not dens_ch and self._responsive.mode == ResponsiveMode.COMPACT:
            target_cols = 1 if self.contentsRect().width() < 540 else 2
            if target_cols != self._kpi_cols:
                self._reflow_kpi_grid(target_cols)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._responsive.update_for_size(self.contentsRect().size())
        self._apply_responsive_layout()

    # -- Session management -------------------------------------------------

    def _refresh_sessions(self) -> None:
        """Reload the saved sessions list from the database."""
        user_id = self.bridge.get("user_id")
        if not user_id:
            self._sessions = []
        else:
            self._sessions = get_user_sessions(user_id)

        self.session_list.clear()
        self._row_widgets.clear()
        self._sid_name = {}
        compact_rows = self._responsive.mode == ResponsiveMode.COMPACT

        for row in self._sessions:
            sid = row[0]
            name = row[1] or "Untitled Session"
            fname = row[2] or ""
            rows = row[3] or 0
            cols = row[4] or 0
            created = row[6] or ""
            dataset_uri = row[7] if len(row) > 7 else ""
            slicers_json = row[9] if len(row) > 9 else "[]"
            try:
                import json as _json
                n_slicers = len(_json.loads(slicers_json or "[]") or [])
            except Exception:
                n_slicers = 0
            has_bundle = bool(dataset_uri)

            self._sid_name[sid] = name
            item = QListWidgetItem()
            item.setData(Qt.UserRole, sid)
            self.session_list.addItem(item)
            item.setSizeHint(QSize(0, 58))
            rw = self._build_session_row(
                sid, name, fname, rows, cols, created, has_bundle, n_slicers, compact=compact_rows
            )
            self._row_widgets.append(rw)
            self.session_list.setItemWidget(item, rw)

        n_sess = len(self._sessions)
        self.lbl_sessions_count.setText(f"({n_sess})" if n_sess else "")
        has_sessions = n_sess > 0
        self.session_list.setVisible(has_sessions)
        self.empty_state.setVisible(not has_sessions)
        self._on_selection_changed()

    def _build_session_row(
        self,
        sid,
        name: str,
        fname: str,
        rows: int,
        cols: int,
        created: str,
        has_data: bool = True,
        n_slicers: int = 0,
        *,
        compact: bool = False,
    ) -> _SessionRowWidget:
        """Build a responsive two-line session row widget."""
        status = "🟢 live" if has_data else "🟠 data missing — view-only"
        slicer_bit = (f"{n_slicers} slicer" + ("s" if n_slicers != 1 else "")) if n_slicers else ""
        meta_bits = [
            b
            for b in (
                fname,
                (f"{rows:,} rows" if rows else ""),
                (f"{cols} cols" if cols else ""),
                slicer_bit,
                status,
                created,
            )
            if b
        ]
        meta_text = "  ·  ".join(meta_bits) or "No dataset info"
        return _SessionRowWidget(
            sid,
            name,
            meta_text,
            on_open=lambda s=sid, n=name: self._open_session(s, n),
            on_rename=lambda s=sid, n=name: self._rename_session(s, n),
            on_delete=lambda s=sid, n=name: self._delete_session(s, n),
            compact=compact,
        )

    def _refresh_stats(self) -> None:
        """Refresh the summary stat cards from the database and analysis registry."""
        user_id = self.bridge.get("user_id")
        analyses_available = len(ANALYSIS_OPTIONS)
        stats = (
            get_user_stats(user_id, analyses_available=analyses_available)
            if user_id
            else {
                "sessions": 0,
                "datasets": 0,
                "reports": 0,
                "analyses": analyses_available,
            }
        )
        db_error = self.bridge.get("db_init_error") or ""
        if db_error:
            hint = (
                f"Statistics are unavailable: the local database could not be "
                f"opened ({db_error}). Sessions, datasets and reports will show 0 "
                "until this is fixed."
            )
            for card in (self.stat_sessions, self.stat_datasets, self.stat_reports):
                card.setToolTip(hint)
        else:
            self.stat_sessions.setToolTip("Saved reusable dashboard sessions for the active user account.")
            self.stat_datasets.setToolTip("Datasets recorded as analyzed in the local application database.")
            self.stat_reports.setToolTip("HTML/PNG analytics reports exported from dashboards.")

        self.stat_sessions.set_value(stats.get("sessions", 0))
        self.stat_datasets.set_value(stats.get("datasets", 0))
        self.stat_reports.set_value(stats.get("reports", 0))
        self.stat_analyses.set_value(stats.get("analyses", 0))

    def _on_selection_changed(self) -> None:
        """Enable/disable header action buttons based on selection."""
        has_selection = self.session_list.currentItem() is not None
        self.btn_rename.setEnabled(has_selection)
        self.btn_delete.setEnabled(has_selection)

    def _on_session_open(self, item: QListWidgetItem) -> None:
        sid = item.data(Qt.UserRole)
        if sid is None:
            return
        self._open_session(sid, self._sid_name.get(sid) or "Untitled Session")

    def _on_context_menu(self, position) -> None:
        item = self.session_list.itemAt(position)
        if not item:
            return

        menu = QMenu()
        action_open = menu.addAction("📂 Open")
        action_rename = menu.addAction("✏️ Rename")
        action_delete = menu.addAction("🗑 Delete")

        action = menu.exec_(self.session_list.viewport().mapToGlobal(position))
        if action == action_open:
            self._on_session_open(item)
        elif action == action_rename:
            self._on_session_rename()
        elif action == action_delete:
            self._on_session_delete()

    def _on_session_rename(self) -> None:
        item = self.session_list.currentItem()
        if item is None:
            return
        sid = item.data(Qt.UserRole)
        if sid is None:
            return
        self._rename_session(sid, self._sid_name.get(sid) or "Untitled Session")

    def _on_session_delete(self) -> None:
        item = self.session_list.currentItem()
        if item is None:
            return
        sid = item.data(Qt.UserRole)
        if sid is None:
            return
        self._delete_session(sid, self._sid_name.get(sid) or "Untitled Session")

    def _open_session(self, sid, name: str) -> None:
        self.bridge.set("view_session_id", sid)
        self.bridge.set("view_session_name", name)
        self.bridge.set("editing_session_id", sid)
        self.bridge.set("editing_session_name", name)
        self.navigate_requested.emit("dashboard")

    def _rename_session(self, sid, name: str) -> None:
        if sid is None:
            return
        new_name, ok = QInputDialog.getText(
            self, "Rename Session", "New name:", text=name,
        )
        if ok and new_name.strip():
            user_id = self.bridge.get("user_id")
            rename_session_db(sid, new_name.strip(), user_id)
            invalidate_sessions_cache()
            self._refresh_sessions()
            self._refresh_stats()

    def _delete_session(self, sid, name: str) -> None:
        if sid is None:
            return
        reply = QMessageBox.question(
            self,
            "Delete Session",
            f"Delete '{name}'? This cannot be undone.",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            user_id = self.bridge.get("user_id")
            delete_session_db(sid, user_id)
            invalidate_sessions_cache()
            self._refresh_sessions()
            self._refresh_stats()

    def offer_resume(self, page: str, label: str = "") -> None:
        """Show the theme-aware 'you have a restored draft' bar."""
        page = str(page or "").strip()
        if not page or page == "home":
            return
        self._resume_target = page
        name = str(label or "").strip()
        self.resume_label.setText(
            f"Your previous work{' on ' + name if name else ''} was restored. "
            "Resume where you left off, or continue below."
        )
        self.resume_bar.setVisible(True)

    def _on_resume(self) -> None:
        target = self._resume_target or "dashboard"
        self._resume_target = ""
        self.resume_bar.setVisible(False)
        self.navigate_requested.emit(target)

    def _dismiss_resume(self) -> None:
        self._resume_target = ""
        self.resume_bar.setVisible(False)

    # -- Public API ----------------------------------------------------------

    def refresh(self) -> None:
        """Refresh the saved session list and metric cards."""
        self._refresh_sessions()
        self._refresh_stats()
