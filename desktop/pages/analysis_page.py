"""desktop/pages/analysis_page.py -- Analysis page (Qt).

Replaces the Streamlit ``page_analysis()`` with a native Qt page that:
  - Shows analysis type cards (Descriptive, Statistical, Distribution, etc.)
  - Builds a config panel from the WIDGET_SPEC schema
  - Generates charts via the headless analysis service
  - Displays charts in a scrollable grid with per-chart cards
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import polars as pl
from PySide6.QtCore import QSize, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QGridLayout, QComboBox, QListWidget, QListWidgetItem,
    QLineEdit, QSpinBox, QCheckBox, QFrame, QMessageBox, QSplitter,
    QStackedWidget, QSizePolicy, QTabWidget, QDialog,
)

from desktop.theme import PAGE_MARGINS
from desktop.widgets.icon_registry import get_analysis_icon, get_icon, make_icon_title
from desktop.session_bridge import SessionBridge
from desktop.widgets.analysis_config_panel import AnalysisConfigPanel
from desktop.widgets.chart_card import ChartCard
from desktop.widgets.wheel_navigator import attach_wheel_step_navigation
from desktop.workers import ChartGenerationWorker
from services.analysis_service import (
    ANALYSIS_OPTIONS, WIDGET_SPEC, run_analysis_with_config, run_analysis,
    num_cols, cat_cols, dt_cols, dim_cols,
)
from services.column_roles import resolve_roles
from services.chart_service import PALETTES

log = logging.getLogger(__name__)

# Live-preview debounce. Sliders/spinboxes stream values while dragging, so
# they stay coalesced; a combo box is one deliberate pick and must feel
# instant. Both apply the same ~40ms Plotly layout rebuild on the GUI thread,
# so the short path is safe -- there is no flood behind it to coalesce.
_PREVIEW_DEBOUNCE_MS = 120
_PREVIEW_FAST_MS = 25
_ANALYSIS_SWITCH_DEBOUNCE_MS = 65


class _GeoProfileWorker(QThread):
    """Profile geographic columns off the UI thread so Map Plot never stalls."""

    completed = Signal(int, object, object)

    def __init__(self, token: int, revision: object, frame, schema, row_id=None, parent=None) -> None:
        super().__init__(parent)
        self._token = token
        self._revision = revision
        self._frame = frame
        self._schema = schema
        self._row_id = row_id

    def run(self) -> None:
        geo_prof = None
        try:
            from services.geo_engine import profile_geo_columns
            from services.polars_chart_service import _natural_earth_lookup
            geo_prof = profile_geo_columns(
                self._frame,
                self._schema,
                lookup=_natural_earth_lookup(),
                row_id=self._row_id,
            )
        except Exception:
            log.debug('background geo profiling failed', exc_info=True)
        self.completed.emit(self._token, self._revision, geo_prof)

# id -> friendly display name, built from the same list the analysis-type
# picker on the left already uses -- so tab labels ("Pie Chart 1") stay
# consistent with what the user actually selected, not a re-derived guess.
_ANALYSIS_TYPE_NAMES = {opt["id"]: opt["name"] for opt in ANALYSIS_OPTIONS}

# ── Shared design tokens (one source for the compact, modern form) ─────

# Field grouping for a consistent element order across every chart type:
# Data → Options → Appearance.
_GROUP_DATA = {
    "x", "y", "color", "x_col", "y_col", "color_col", "size_col",
    "index_col", "columns_col", "values_col", "lat_col", "lon_col",
    "location_col", "value_col", "geo_col", "dual_y", "dual_y_ts",
}
_GROUP_APPEARANCE = {
    "palette", "map_style", "choropleth_colorscale", "choropleth_projection",
    "choropleth_scope", "render_mode", "invert_colorscale", "show_borders",
    "choropleth_show_borders", "marker_opacity",
}
_FIELD_GROUP = {k: "Data" for k in _GROUP_DATA}
_FIELD_GROUP.update({k: "Appearance" for k in _GROUP_APPEARANCE})

# Field -> which option pool a data picker draws from.
_NUMERIC_ONLY = {"y", "x_col", "y_col", "size_col", "values_col",
                 "lat_col", "lon_col", "value_col"}
_CAT_ONLY = {"color", "color_col", "index_col", "columns_col",
             "location_col", "geo_col"}

def _field_label(key: str) -> str:
    """Human label for a widget key, e.g. 'color_col' -> 'Color Col'."""
    return key.replace("_", " ").title()


# Chart deletes have no undo, so every delete entry point asks first. The
# automated suites flip this to False -- QMessageBox.question() blocks on
# user input, which never arrives in an offscreen test run.
CONFIRM_CHART_DELETE = True


class AnalysisPage(QWidget):
    """Analysis page: chart generation and management."""

    navigate_requested = Signal(str)

    def __init__(self, bridge: SessionBridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge
        self._active_analysis: Optional[str] = None
        self._chart_cards: dict[str, ChartCard] = {}
        self._mru_web_uids: list[str] = []
        self._tab_order: list[str] = []  # uid per tab index, for restore-selection-by-uid on refresh
        self._config_widgets: dict[str, Any] = {}
        self._pending_prefill: Optional[dict] = None   # config snapshot to prefill on next rebuild
        self._suppress_rebuild = False                 # guard recursion when selecting the chart's own type
        self._collect_at_generate: dict = {}           # widget values captured when Generate/Re-Generate fired
        self._collect_layout: dict = {}                # Layout Options snapshot at generate time
        self._collect_typo: dict = {}                  # Typography Options snapshot at generate time
        self._gen_analysis: Optional[str] = None       # analysis type the in-flight worker RUNS
        self._gen_worker = None                        # in-flight ChartGenerationWorker, if any
        self._gen_mode = "new"                         # "new" (append) | "regen" (replace in place)
        self._gen_target: Optional[str] = None         # uid to replace when _gen_mode == "regen"
        self._settings_target_uid: Optional[str] = None  # chart the settings form is bound to
        self._refreshing_charts = False                # suppress tab-change binding during rebuilds
        self._needs_refresh = False                    # defer chart rebuilds while page is hidden
        self._needs_df_refresh = False                 # defer df context rebuilds while page is hidden
        self._bridge_write_guard = False               # suppress charts_changed rebuild during live preview
        self._bulk_bridge_write = False                # suppress charts_changed rebuild during Generate/Re-Generate (one refresh at the end)
        self._pending_select_uid: str | None = None      # chart to select on the next refresh (Generate/Re-Generate target)
        self._df_context_sig: Optional[tuple] = None     # last (df_id, rows, cols, cls, grain) synced into config_panel

        # Debounced live preview for Layout/Typography edits (design:
        # "changes appear instantly on the chart").
        #
        # Two intervals, because the two kinds of edit feel nothing alike.
        # Dragging a slider fires a flood of changes and each re-render is
        # ~40ms of Plotly layout rebuilding on the GUI thread, so those stay
        # debounced. A combo box (font family, legend position, bar mode) is a
        # single deliberate pick, and making the user wait 300ms to see it was
        # almost immediately instead.
        self._preview_fast_timer = QTimer(self)
        self._preview_fast_timer.setSingleShot(True)
        self._preview_fast_timer.setInterval(_PREVIEW_FAST_MS)
        self._preview_fast_timer.timeout.connect(self._apply_live_preview)
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(_PREVIEW_DEBOUNCE_MS)
        self._preview_timer.timeout.connect(self._apply_live_preview)

        self._build_ui()
        self._connect_signals()
        self._refresh_charts()

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(12)

        # -- Header --
        header = QHBoxLayout()
        title_wrap, _title_lbl = make_icon_title(
            "nav.analysis", "Visual Lab", icon_size=30, title_class="pageTitle"
        )
        header.addWidget(title_wrap)
        header.addStretch()

        self.btn_clear = QPushButton("Clear All")
        _ico_clear = get_icon("hub.session_delete")
        if not _ico_clear.isNull():
            self.btn_clear.setIcon(_ico_clear)
            self.btn_clear.setIconSize(QSize(20, 20))
        self.btn_clear.setProperty("kind", "danger")
        header.addWidget(self.btn_clear)

        self.btn_dashboard = QPushButton("Proceed to Dashboard →")
        _ico_dash = get_icon("nav.dashboard")
        if not _ico_dash.isNull():
            self.btn_dashboard.setIcon(_ico_dash)
            self.btn_dashboard.setIconSize(QSize(20, 20))
        self.btn_dashboard.setProperty("kind", "success")
        header.addWidget(self.btn_dashboard)
        root.addLayout(header)

        # -- Relationship Model Table / Grain bar (visible only when a model is active) --
        self.model_grain_bar = QFrame()
        self.model_grain_bar.setObjectName("modelGrainBar")
        mg_lay = QHBoxLayout(self.model_grain_bar)
        mg_lay.setContentsMargins(10, 6, 10, 6)
        mg_lay.setSpacing(10)
        lbl_g = QLabel("Table / Grain:")
        lbl_g.setStyleSheet("font-weight: 600;")
        mg_lay.addWidget(lbl_g)
        self.cmb_grain_table = QComboBox()
        self.cmb_grain_table.setMinimumWidth(240)
        mg_lay.addWidget(self.cmb_grain_table)
        self.chk_include_lookups = QCheckBox("Include linked tables' columns")
        self.chk_include_lookups.setChecked(True)
        self.chk_include_lookups.setToolTip(
            "Bring dimension attributes from related lookup tables via deduplicated joins (zero fan-out)."
        )
        mg_lay.addWidget(self.chk_include_lookups)
        self.lbl_grain_hint = QLabel("")
        self.lbl_grain_hint.setProperty("class", "faint")
        self.lbl_grain_hint.setStyleSheet("font-size: 12px;")
        mg_lay.addWidget(self.lbl_grain_hint)
        mg_lay.addStretch()
        self.btn_edit_relationships = QPushButton("Edit Relationships")
        _ico_rel_edit = get_icon("hub.session_rename")
        if not _ico_rel_edit.isNull():
            self.btn_edit_relationships.setIcon(_ico_rel_edit)
            self.btn_edit_relationships.setIconSize(QSize(16, 16))
        self.btn_edit_relationships.setProperty("kind", "ghost")
        self.btn_edit_relationships.setToolTip("Re-open the Relationship Model canvas to edit links, keys, or add tables.")
        self.btn_edit_relationships.clicked.connect(self._on_edit_relationships)
        mg_lay.addWidget(self.btn_edit_relationships)
        self.model_grain_bar.setVisible(False)
        root.addWidget(self.model_grain_bar)
        self._grain_frame_cache = None

        # -- Splitter: left = analysis types, right = content --
        # Same handle styling as Upload/Dashboard splitters -- previously
        # this one had no setHandleWidth/setStyleSheet at all, so it fell
        # back to the native Qt default handle (a thin bar with a small
        # dot-grip icon), which looked inconsistent next to the other two
        # pages' clean colored-bar handles.
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(6)

        root.addWidget(splitter, stretch=1)

        # -- Left: analysis type list --
        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 8, 0)
        left_layout.setSpacing(4)

        self.analysis_list = QListWidget()
        self.analysis_list.setIconSize(QSize(26, 26))
        self.analysis_list.setStyleSheet("font-size: 12px; font-weight: 700;")
        for opt in ANALYSIS_OPTIONS:
            item = QListWidgetItem(opt["name"])
            ico = get_analysis_icon(opt["id"], opt["name"])
            if not ico.isNull():
                item.setIcon(ico)
            item.setData(Qt.UserRole, opt["id"])
            item.setToolTip(opt["desc"])
            self.analysis_list.addItem(item)
        if attach_wheel_step_navigation is not None:
            attach_wheel_step_navigation(self.analysis_list)
        left_layout.addWidget(self.analysis_list, stretch=1)

        splitter.addWidget(left_panel)

        # -- Right: vertical splitter (TOP compact config | BOTTOM preview) --
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(8, 0, 0, 0)
        right_layout.setSpacing(0)

        self._v_split = QSplitter(Qt.Vertical)
        self._v_split.setHandleWidth(6)
        self._v_split.setChildrenCollapsible(False)
        # Same colored-bar handle styling as the outer splitter / other pages.
        self._apply_splitter_theme()

        # TOP pane: tabbed config shell (tabs only in this phase).
        self.config_panel = AnalysisConfigPanel()
        self.config_panel.collapse_toggled.connect(self._on_collapse_toggled)
        self.config_panel.setVisible(False)
        self._v_split.addWidget(self.config_panel)

        # BOTTOM pane: chart-tab strip + chart preview (one full-view chart
        # per tab). The strip IS the tab bar -- tab labels on the left, the
        # "New chart" action as the bar's top-right corner widget -- so the
        # chart keeps every pixel the old separate 42px icon row used to
        # take (chart_designs.pdf: one compact strip above the tile).
        #
        # The three mutually-exclusive views (empty state / chart tabs /
        # descriptive table) live in a QStackedWidget, NOT stacked in one
        # QVBoxLayout. Toggling setVisible() on siblings in a box layout was
        # the root cause of the Generate "reopen" flash: hiding one child
        # re-runs the layout, and because the pages were rebuilt while
        # repaints were disabled, charts_tabs was left at HALF the pane
        # height -- and the ChartCard's fixed-height header + notes ate the
        # rest, leaving the QWebEngineView with height == 0. Chromium
        # suspends painting at zero height, so loadFinished never fired and
        # the freshly generated chart stayed blank until the user resized
        # something. A QStackedWidget gives the active page the full pane
        # unconditionally and switches it with a single atomic call.
        bottom = QWidget()
        self._chart_stack = QStackedWidget()
        self._chart_stack.setContentsMargins(0, 0, 0, 0)
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(0)
        bl.addWidget(self._chart_stack)

        # Stack page order is fixed; _show_chart_area() picks the index.
        self._STACK_EMPTY = 0
        self._STACK_CHARTS = 1
        self._STACK_DESCRIPTIVE = 2

        self.charts_tabs = QTabWidget()
        self.charts_tabs.setTabsClosable(True)
        self.charts_tabs.setMovable(True)
        self.charts_tabs.setUsesScrollButtons(True)
        # Compact strip: tabs size to their own label instead of stretching
        # across the bar, and long labels elide (never wrap) so adding charts
        # of the same analysis can't push the bar into a second row.
        _tab_bar = self.charts_tabs.tabBar()
        _tab_bar.setExpanding(False)
        _tab_bar.setElideMode(Qt.ElideRight)
        _tab_bar.tabMoved.connect(self._on_tab_moved)
        self.charts_tabs.tabCloseRequested.connect(self._on_tab_close)
        self.charts_tabs.currentChanged.connect(self._on_tab_changed)

        # No-charts placeholder. Added FIRST so the stack's initial page
        # (and the _STACK_EMPTY == 0 constant) agree -- addWidget order IS
        # the page order, so the blocks below must be added in index order.
        self.lbl_no_charts = QLabel("No charts yet. Configure an analysis and click Generate.")
        self.lbl_no_charts.setAlignment(Qt.AlignCenter)
        self.lbl_no_charts.setProperty("class", "faint"); self.lbl_no_charts.setStyleSheet("font-size: 13px; padding: 40px;")
        self._chart_stack.addWidget(self.lbl_no_charts)  # _STACK_EMPTY = 0

        self._chart_stack.addWidget(self.charts_tabs)  # _STACK_CHARTS = 1

        # Descriptive-only full-area table view.
        self.descriptive_container = QWidget()
        self.descriptive_container_layout = QVBoxLayout(self.descriptive_container)
        self.descriptive_container_layout.setContentsMargins(0, 0, 0, 0)
        self._chart_stack.addWidget(self.descriptive_container)  # _STACK_DESCRIPTIVE = 2

        self._v_split.addWidget(bottom)
        self._v_split.setStretchFactor(0, 0)
        self._v_split.setStretchFactor(1, 1)
        self._v_split.setSizes([360, 480])
        self.config_panel.setMinimumHeight(48)
        bottom.setMinimumHeight(248)

        right_layout.addWidget(self._v_split)
        splitter.addWidget(right_panel)
        splitter.setSizes([220, 800])

        # Initial view: nothing selected yet -> show the empty state.
        # (A QStackedWidget shows its first page by default, and _STACK_EMPTY
        # is index 0, so the empty hint is already the visible page.)
        self._chart_stack.setCurrentIndex(self._STACK_EMPTY)

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        """Connect signals."""
        self.analysis_list.currentItemChanged.connect(self._on_analysis_selected)
        self.btn_clear.clicked.connect(self._on_clear_all)
        self.btn_dashboard.clicked.connect(
            lambda: self.navigate_requested.emit("dashboard")
        )
        # Settings panel -> page (Generate / Re-Generate / live changes).
        self.config_panel.generate_requested.connect(self._on_generate)
        self.config_panel.regenerate_requested.connect(self._on_regenerate)
        self.config_panel.settings_changed.connect(self._on_settings_changed)
        self.bridge.charts_changed.connect(self._on_charts_changed)
        self.bridge.theme_changed.connect(self._on_theme_changed)
        self.bridge.df_changed.connect(self._on_df_changed)
        if hasattr(self.bridge, "data_model_changed"):
            self.bridge.data_model_changed.connect(self._sync_model_grain_bar)
        if hasattr(self.bridge, "semantic_catalog_changed"):
            self.bridge.semantic_catalog_changed.connect(self._on_semantic_catalog_changed)
        if hasattr(self.bridge, "state_changed"):
            self.bridge.state_changed.connect(self._on_bridge_state_changed)
        self.cmb_grain_table.currentIndexChanged.connect(self._on_grain_changed)
        self.chk_include_lookups.toggled.connect(self._on_grain_changed)
        self._sync_model_grain_bar(getattr(self.bridge, "data_model", None))

    def _on_bridge_state_changed(self, key: str, _value=None) -> None:
        """Invalidate cached grain frames when a RelationshipModel table updates."""
        if str(key) == "model_table_updated":
            self._grain_frame_cache = None
            self._sync_model_grain_bar(getattr(self.bridge, "data_model", None))

    def _sync_model_grain_bar(self, model=None) -> None:
        """Populate and toggle the Relationship Model Table/Grain selector."""
        self._grain_frame_cache = None
        if model is None:
            model = getattr(self.bridge, "data_model", None)
        if model is None or not getattr(model, "tables", None):
            self.model_grain_bar.setVisible(False)
            return
        self.cmb_grain_table.blockSignals(True)
        try:
            prev = self.cmb_grain_table.currentData()
            self.cmb_grain_table.clear()
            preferred = str(prev or self.bridge.get("active_model_table") or model.default_table or "")
            selected_idx = 0
            for idx, (name, meta) in enumerate(model.tables.items()):
                role_tag = str(getattr(meta, "role", "fact") or "fact").upper()
                label = f"{name} ({role_tag} · {int(meta.rows):,} × {int(meta.cols)})"
                self.cmb_grain_table.addItem(label, name)
                if name == preferred:
                    selected_idx = idx
            if self.cmb_grain_table.count() > 0:
                self.cmb_grain_table.setCurrentIndex(selected_idx)
        finally:
            self.cmb_grain_table.blockSignals(False)
        self._update_grain_hint()
        self.model_grain_bar.setVisible(True)

    def _selected_grain_table(self) -> Optional[str]:
        """Return the currently selected Relationship Model base table, or None."""
        model = getattr(self.bridge, "data_model", None)
        if model is None or not getattr(model, "tables", None):
            return None
        chosen = self.cmb_grain_table.currentData()
        if chosen and chosen in model.tables:
            return str(chosen)
        return str(model.default_table) if model.default_table in model.tables else None

    def _update_grain_hint(self) -> None:
        """Update grain hint."""
        model = getattr(self.bridge, "data_model", None)
        tbl = self._selected_grain_table()
        if model is None or not tbl:
            self.lbl_grain_hint.setText("")
            return
        lookups = model.lookup_tables_for(tbl)
        if lookups and self.chk_include_lookups.isChecked():
            self.lbl_grain_hint.setText(f"Linked tables: {', '.join(lookups)}")
        elif lookups:
            self.lbl_grain_hint.setText(f"{len(lookups)} linked table(s) available")
        else:
            self.lbl_grain_hint.setText("Native table grain")

    def _active_analysis_df(self) -> Optional[pl.DataFrame]:
        """Return the active DataFrame for analysis (model-resolved grain or bridge.df)."""
        model = getattr(self.bridge, "data_model", None)
        tbl = self._selected_grain_table()
        if model is None or not tbl:
            return self.bridge.df
        inc_lookups = bool(self.chk_include_lookups.isChecked())
        struct_sig = (
            model.structural_signature()
            if hasattr(model, "structural_signature")
            else (
                getattr(model, "version", 0),
                tuple((k, v.rows, v.cols) for k, v in model.tables.items()),
                len(model.relationships),
            )
        )
        sig = (id(model), struct_sig, tbl, inc_lookups)
        if self._grain_frame_cache is not None and self._grain_frame_cache[0] == sig:
            return self._grain_frame_cache[1]
        try:
            frame = model.build_analysis_frame(tbl, include_lookup_dims=inc_lookups)
            self._grain_frame_cache = (sig, frame)
            dedup_warns = list(getattr(model, "last_dedup_warnings", []) or [])
            if dedup_warns and hasattr(self, "lbl_grain_hint"):
                self.lbl_grain_hint.setText(f"⚠ {dedup_warns[0]}")
                self.lbl_grain_hint.setToolTip("\n".join(dedup_warns))
            return frame
        except Exception as exc:
            log.warning("RelationshipModel analysis frame failed for '%s': %s", tbl, exc)
            return self.bridge.df

    def _on_edit_relationships(self) -> None:
        """Re-open the Relationship Model dialog from Analysis and refresh column pools."""
        model = getattr(self.bridge, "data_model", None)
        if model is None:
            return
        from desktop.widgets.combine_dialog import CombineDatasetsDialog

        dialog = CombineDatasetsDialog(self)
        dialog.load_existing_model(model)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            updated = dialog.apply_to_model(model)
            self._grain_frame_cache = None
            self.bridge.set_data_model(updated)
            self._sync_model_grain_bar(updated)
            self._on_grain_changed()
        except Exception as exc:
            QMessageBox.critical(self, "Edit Relationships Failed", str(exc))

    def _on_grain_changed(self, *_args) -> None:
        """Refresh column dropdowns / descriptive stats when the user switches grain table."""
        self._grain_frame_cache = None
        self._update_grain_hint()
        if self._active_analysis == "descriptive":
            self._refresh_descriptive_table()
        elif self._active_analysis:
            self._build_config_panel(self._active_analysis, bind=False)

    def _apply_splitter_theme(self, mode: str | None = None) -> None:
        split = getattr(self, "_v_split", None)
        if split is None:
            return
        try:
            from desktop.theme import current_mode
            m = str(mode or current_mode() or "dark").lower()
        except Exception:
            m = "dark"
        if m == "light":
            split.setStyleSheet(
                "QSplitter::handle { background: #cbd5e1; }"
                "QSplitter::handle:hover { background: #94a3b8; }"
            )
        else:
            split.setStyleSheet(
                "QSplitter::handle { background: #1e293b; }"
                "QSplitter::handle:hover { background: #334155; }"
            )

    def _on_theme_changed(self, _mode: str) -> None:
        self._apply_splitter_theme(_mode)
        """Re-apply the per-widget token styles on a dark<->light switch.

        Section/hint labels inside the chart-settings form are styled with
        widget-level setStyleSheet() (group_label_style/label_style), which
        freezes the colours captured at build time -- the global QSS
        re-polish does NOT reach them. Without this, toggling to light mode
        left the settings text painted in the old dark palette (near-white
        on white = the "transparent/unreadable tiles" report). restyle_tree
        re-resolves those roles against the current mode; colour swatches
        are re-tinted the same way.
        """
        try:
            from desktop.widgets.analysis_settings.base import restyle_tree
            restyle_tree(self.config_panel)
        except Exception:
            log.debug("theme restyle of settings panel failed", exc_info=True)
        # The charts themselves have to follow the mode too: their canvas is
        # painted by the figure/plot page, not by the app's QSS, so each open
        # view re-themes and repaints in place (Plotly.react -- no reload, no
        # flash, no regeneration needed).
        for card in self._chart_cards.values():
            try:
                if getattr(card, "plot_view", None) is not None:
                    card.plot_view.apply_theme()
            except Exception:
                log.debug("chart theme repaint failed", exc_info=True)
        # Descriptive Statistics lives in descriptive_container_layout rather
        # than _chart_cards, so re-theme its table view explicitly too.
        desc_lay = getattr(self, "descriptive_container_layout", None)
        if desc_lay is not None:
            for idx in range(desc_lay.count()):
                item = desc_lay.itemAt(idx)
                widget = item.widget() if item is not None else None
                pv = getattr(widget, "plot_view", None)
                if pv is not None and hasattr(pv, "apply_theme"):
                    try:
                        pv.apply_theme()
                    except Exception:
                        log.debug("descriptive table theme repaint failed", exc_info=True)

    # -- Analysis selection -------------------------------------------------

    def _on_analysis_selected(self, current: QListWidgetItem, previous) -> None:
        """Handle the analysis selected event with rapid-scroll coalescing."""
        if current is None:
            return
        # A fresh manual selection always starts clean (the edit path
        # explicitly re-builds with its target bound afterwards).
        if self._suppress_rebuild:
            return
        aid = current.data(Qt.UserRole)
        if self._pending_prefill is not None:
            prefill = self._pending_prefill
            self._pending_prefill = None
            self._apply_analysis_selection(aid, prefill=prefill)
            return
        self._pending_switch_aid = aid
        timer = getattr(self, "_switch_debounce_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._flush_pending_analysis_selection)
            self._switch_debounce_timer = timer
        timer.start(_ANALYSIS_SWITCH_DEBOUNCE_MS)

    def _flush_pending_analysis_selection(self) -> None:
        aid = getattr(self, "_pending_switch_aid", None)
        self._pending_switch_aid = None
        if aid:
            self._apply_analysis_selection(aid)

    def _apply_analysis_selection(self, aid: str, prefill: Optional[dict] = None) -> None:
        self._build_config_panel(aid, prefill=prefill)
        # The chart tab strip is scoped to the selected analysis type, so
        # it has to be rebuilt on every type change -- otherwise the tabs
        # keep showing the previous type's charts.
        self._refresh_charts()

    # -- Config panel construction -----------------------------------------

    def _user_classification(self) -> Optional[dict]:
        """The user's confirmed Column Classification, in resolver shape.

        Returns ``None`` when the user never confirmed one, which tells
        ``column_roles.resolve_roles`` to auto-detect every column. Any
        column named here keeps the user's family regardless of its dtype.
        In Relationship Model mode, merges per-table saved classifications
        for the active base table (and any linked tables when included).
        """
        b = self.bridge
        model = getattr(b, "data_model", None)
        table_cls = b.get("table_classifications") or {}

        if model is not None and getattr(model, "tables", None) and isinstance(table_cls, dict) and table_cls:
            base_tbl = str(
                b.get("active_model_table") or getattr(model, "default_table", "") or ""
            )
            merged_num: list[str] = []
            merged_cat: list[str] = []
            merged_dt: list[str] = []
            seen: set[str] = set()

            def _absorb(entry: Optional[dict], prefix: Optional[str] = None) -> None:
                if not isinstance(entry, dict):
                    return
                for bucket, target in (
                    ("numeric", merged_num),
                    ("categorical", merged_cat),
                    ("datetime", merged_dt),
                ):
                    for col in entry.get(bucket) or []:
                        names = [col] if prefix is None else [f"{prefix}.{col}", col]
                        for name in names:
                            if name not in seen:
                                seen.add(name)
                                target.append(name)

            # Base table takes priority for unqualified column names
            _absorb(table_cls.get(base_tbl), prefix=None)

            # Linked tables contribute both qualified ("tbl.col") and unique unqualified names
            include_linked = (
                bool(self.chk_include_lookups.isChecked())
                if hasattr(self, "chk_include_lookups")
                else False
            )
            if include_linked and base_tbl:
                for linked_tbl in model.lookup_tables_for(base_tbl):
                    _absorb(table_cls.get(linked_tbl), prefix=linked_tbl)

            if merged_num or merged_cat or merged_dt:
                return {
                    "numeric": merged_num,
                    "categorical": merged_cat,
                    "datetime": merged_dt,
                }

        num = b.get("num_cols")
        cat = b.get("cat_cols")
        dt = b.get("dt_cols")
        if not (num or cat or dt):
            return None
        return {"numeric": list(num or []),
                "categorical": list(cat or []),
                "datetime": list(dt or [])}

    def _refresh_roles(self, df) -> dict:
        """Resolve and cache column roles from the user's Column Classification."""
        roles = resolve_roles(
            df,
            explicit=self._user_classification(),
            value_sig_map=self.bridge.get("cls_value_sig") or None,
        )
        self._roles = roles
        self._num = num_cols(df, roles=roles)
        self._cat = cat_cols(df, roles=roles)
        self._dt = dt_cols(df, roles=roles)
        self._dims = dim_cols(df, roles=roles)
        self._all_cols = df.columns
        return roles

    def _on_semantic_catalog_changed(self, _catalog) -> None:
        """Refresh Visual Lab metric dropdowns when reusable Metrics are added/edited."""
        self._df_context_sig = None
        if getattr(self, "_active_analysis", None):
            self._build_config_panel(self._active_analysis, bind=False)

    def _semantic_metric_maps(self) -> tuple[list[str], dict[str, str], dict[str, str]]:
        """Return ``(display_labels, label_to_ref, ref_to_label)`` for saved Metrics."""
        from services.semantic_model import make_metric_ref
        catalog = getattr(self.bridge, "semantic_catalog", None)
        if catalog is None:
            return [], {}, {}
        labels: list[str] = []
        l2r: dict[str, str] = {}
        r2l: dict[str, str] = {}
        for m in catalog.list_metrics():
            lbl = f"📐 {m.name}"
            ref = make_metric_ref(m.id)
            labels.append(lbl)
            l2r[lbl] = ref
            r2l[ref] = lbl
        return labels, l2r, r2l

    def _translate_config_metrics(self, cfg: Optional[dict], *, to_ref: bool) -> dict:
        """Translate ``📐 <Name>`` <-> ``metric:<id>`` inside a chart config dict."""
        if not isinstance(cfg, dict):
            return {}
        _, l2r, r2l = self._semantic_metric_maps()
        mapping = l2r if to_ref else r2l
        if not mapping:
            return dict(cfg)
        out: dict = {}
        for k, v in cfg.items():
            if isinstance(v, str) and v in mapping:
                out[k] = mapping[v]
            elif isinstance(v, list):
                out[k] = [mapping.get(x, x) if isinstance(x, str) else x for x in v]
            else:
                out[k] = v
        return out

    def _build_config_panel(self, aid: str, prefill: Optional[dict] = None,
                            target_uid: Optional[str] = None,
                            bind: bool = True) -> None:
        """Build the config form for the selected analysis type.

        Descriptive is special-cased: it is a pure data overview that does
        NOT belong on the dashboard, so it shows only a clean full-area
        table (no config form, no Generate, no tabs, no legend, and nothing
        is added to the bridge charts -- so it can never reach a saved
        dashboard). Everything else renders through the 3-tab
        AnalysisConfigPanel in the splitter's top pane.

        ``target_uid`` binds the form to that chart (prefill all three tabs
        from its stored meta; it becomes the Re-Generate target). With no
        target/prefill, ``bind=True`` follows the selected chart tab when it
        holds a chart of this type; the "New chart" action passes
        ``bind=False`` to start unbound/blank.
        """
        if aid == "descriptive":
            self._show_descriptive()
            return

        self._active_analysis = aid
        df = self._active_analysis_df()
        if df is None:
            self.config_panel.setVisible(False)
            return
        self._config_widgets = {}

        # Refresh column pools for the settings builder context.
        #
        # These MUST come from the user's Column Classification (confirmed on
        # the Upload page), not from raw pandas dtypes: a user who
        # deliberately reclassified an id-like numeric as a dimension has to
        # see it in "Group by" everywhere, or the app silently ignores them.
        # ``column_roles`` owns the precedence rules (user wins, auto-detect
        # is the fallback, no column is ever dropped) so every chart type
        # behaves identically without each one re-deriving anything.
        roles = self._refresh_roles(df)

        opt = next((o for o in ANALYSIS_OPTIONS if o["id"] == aid), None)
        name = opt["name"] if opt else aid

        self.config_panel.set_logic(
            spec=WIDGET_SPEC.get(aid, []),
            scalar_options_fn=self._column_scalar_options,
            field_group_fn=self._field_group_of,
        )
        geo_prof = None
        if aid == "map_plot":
            try:
                ds = self.bridge.polars_dataset(create_if_missing=True)
                if ds is not None:
                    rev = getattr(ds, "revision", None)
                    cached = getattr(self, "_geo_profile_cache", None)
                    if isinstance(cached, tuple) and cached[0] == rev:
                        geo_prof = cached[1]
                    else:
                        self._start_geo_profile_worker(ds, rev)
            except Exception:
                geo_prof = None

        _sem_labels, _, _ = self._semantic_metric_maps()
        _num_with_metrics = list(_sem_labels) + list(self._num)
        _all_with_metrics = list(_sem_labels) + list(self._all_cols)
        self.config_panel.set_context(
            num_cols=_num_with_metrics, cat_cols=self._cat, dt_cols=self._dt,
            palette_names=list(PALETTES.keys()), all_cols=_all_with_metrics,
            # "Group by" offers every dimension (text AND datetime), because a
            # date is a legitimate grouping key. Passing all_cols here -- as
            # this used to -- instead advertised raw metrics as grouping
            # choices, while the *default* pool (cat_cols alone) hid the
            # category/string/bool columns entirely.
            dim_cols=self._dims,
            geo_profile=geo_prof,
        )
        self.config_panel.set_active(aid, name, editing=(target_uid is not None))

        if target_uid is not None:
            self._settings_target_uid = target_uid
            meta = self._chart_settings_meta(target_uid)
            self.config_panel.prefill(
                self._translate_config_metrics(
                    prefill if prefill is not None else (meta.get("config") or {}),
                    to_ref=False,
                )
            )
            self.config_panel.prefill_layout(meta.get("layout") or {})
            self.config_panel.prefill_typography(meta.get("typography") or {})
            self.config_panel.set_tooltip_model(self._chart_model_for_uid(target_uid))
        elif prefill:
            self._settings_target_uid = None
            self.config_panel.prefill(self._translate_config_metrics(prefill, to_ref=False))
        elif bind:
            self._bind_selected_chart_settings(switch_type=False)
        else:
            self._settings_target_uid = None

        self._df_context_sig = self._current_df_context_sig(df)
        self.config_panel.reset_dirty()
        self.config_panel.setVisible(True)

        self._update_config_chart_no()
        self._show_chart_area(False)
        self._update_regen_state()

    def cancel_workers(self) -> None:
        """Retire all active background QThreads owned by AnalysisPage before teardown."""
        from desktop.workers import retire_worker
        for attr in ("_gen_worker", "_descriptive_worker"):
            w = getattr(self, attr, None)
            if w is not None:
                setattr(self, attr, None)
                try:
                    retire_worker(w)
                except Exception:
                    pass
        geo_workers = list(getattr(self, "_geo_profile_workers", None) or [])
        if hasattr(self, "_geo_profile_workers"):
            self._geo_profile_workers = []
        for w in geo_workers:
            try:
                retire_worker(w)
            except Exception:
                pass

    def _start_geo_profile_worker(self, ds, rev: object) -> None:
        """Run Map Plot geo profiling on a background thread so UI switching stays instant."""
        inflight_rev = getattr(self, "_geo_profile_inflight_rev", None)
        if inflight_rev is not None and inflight_rev == rev:
            return
        token = getattr(self, "_geo_profile_token", 0) + 1
        self._geo_profile_token = token
        self._geo_profile_inflight_rev = rev
        worker = _GeoProfileWorker(
            token,
            rev,
            ds.frame,
            ds.schema,
            row_id=getattr(ds, "row_id", None),
            parent=None,
        )
        # Keep strong reference until thread finishes so Qt never destroys an active QThread
        workers = getattr(self, "_geo_profile_workers", None)
        if workers is None:
            workers = []
            self._geo_profile_workers = workers
        workers.append(worker)
        worker.completed.connect(self._on_geo_profile_ready)
        worker.finished.connect(
            lambda w=worker: (
                workers.remove(w) if w in workers else None,
                w.deleteLater(),
            )
        )
        worker.start()

    def _on_geo_profile_ready(self, token: int, rev: object, geo_prof: object) -> None:
        if getattr(self, "_geo_profile_inflight_rev", None) == rev:
            self._geo_profile_inflight_rev = None
        if geo_prof is not None:
            self._geo_profile_cache = (rev, geo_prof)
        if token != getattr(self, "_geo_profile_token", 0):
            return
        if (
            self._active_analysis == "map_plot"
            and geo_prof is not None
            and not self.config_panel.is_dirty()
        ):
            self._build_config_panel(
                "map_plot",
                target_uid=self._settings_target_uid,
                bind=(self._settings_target_uid is None),
            )

    def _bind_selected_chart_settings(self, switch_type: bool = True,
                                      force: bool = False) -> None:
        """Bind the settings form to the currently selected chart tab.

        Prefills Generate/Layout/Typography from the chart's stored meta and
        resets the dirty gate (Re-Generate disabled until something changes).
        Re-binding the SAME chart keeps in-progress edits, so an unrelated
        refresh can't wipe what the user is typing. With ``switch_type`` the
        form is rebuilt first when the selected chart belongs to another
        analysis type (so "selecting a chart shows that chart's settings").
        """
        aid = self._active_analysis
        if self._suppress_rebuild or not aid or aid == "descriptive":
            return
        idx = self.charts_tabs.currentIndex()
        if not (0 <= idx < len(self._tab_order)):
            if self._settings_target_uid is not None:
                self._settings_target_uid = None
                self._update_config_chart_no()
                self._update_regen_state()
            return
        uid = self._tab_order[idx]
        ctype = self.bridge.get(f"chart_type_{uid}", "")
        if ctype and ctype != aid:
            if switch_type:
                self._build_config_panel(ctype, target_uid=uid)
            elif self._settings_target_uid is not None:
                # Chose a different analysis type while another type's
                # chart tab is selected: start blank for the chosen type.
                self._settings_target_uid = None
                self._update_regen_state()
            return
        if uid == self._settings_target_uid and not force:
            # Same chart already bound -- keep in-progress edits.
            self._update_regen_state()
            return
        meta = self._chart_settings_meta(uid)
        self._settings_target_uid = uid
        self._preview_timer.stop()
        self._preview_fast_timer.stop()
        self._suppress_preview = True
        try:
            self.config_panel.prefill(self._translate_config_metrics(meta.get("config") or {}, to_ref=False))
            self.config_panel.prefill_layout(meta.get("layout") or {})
            self.config_panel.prefill_typography(meta.get("typography") or {})
            self.config_panel.set_tooltip_model(self._chart_model_for_uid(uid))
        finally:
            self._suppress_preview = False
            self._preview_timer.stop()
            self._preview_fast_timer.stop()
        self.config_panel.reset_dirty()
        self._update_config_chart_no()
        self._update_regen_state()

    def _chart_model_for_uid(self, uid: str | None) -> dict | None:
        """Return the rendered ChartModel dict for *uid*, if available."""
        if not uid:
            return None
        chart = next((item for item in self.bridge.get("charts", []) if item[0] == uid), None)
        return chart[2] if chart and isinstance(chart[2], dict) else None

    def _chart_settings_meta(self, uid: str) -> dict:
        """Return saved per-chart settings, including older native sessions.

        The bridge metadata is authoritative when present. A few sessions
        created during the renderer migration have the settings only inside
        the ChartModel recipe, so use that recipe to fill any missing blocks.
        """
        meta = dict(self.bridge.get_chart_meta(uid) or {})
        chart = next((item for item in self.bridge.get("charts", [])
                      if item[0] == uid), None)
        model = chart[2] if chart and isinstance(chart[2], dict) else None
        recipe = (model or {}).get("recipe") if (model or {}).get("schema_version") == 1 else None
        if isinstance(recipe, dict):
            for key in ("config", "layout", "typography"):
                if isinstance(recipe.get(key), dict):
                    meta[key] = dict(recipe[key])
        return meta

    def _update_config_chart_no(self) -> None:
        """Tell the settings header WHICH chart the form is bound to.

        Numbered per analysis type, exactly like the tab labels ("Statistical
        2" <-> "Chart 2"), so with several charts of the same analysis on
        screen it is always clear which one Generate/Re-Generate will target.
        """
        uid = self._settings_target_uid
        n = 0
        title = ""
        if uid:
            aid = self._active_analysis
            same_type = [u for u in self._tab_order
                         if self.bridge.get(f"chart_type_{u}", "") == aid]
            if uid in same_type:
                n = same_type.index(uid) + 1
            for c_uid, c_title, _fig in self.bridge.get("charts", []):
                if c_uid == uid:
                    title = c_title
                    break
        self.config_panel.set_chart_number(n, title)
        self.config_panel.set_tooltip_model(self._chart_model_for_uid(uid))

    def _column_scalar_options(self, key: str) -> list:
        """Perform column scalar options."""
        NONE = "None"
        if key in _NUMERIC_ONLY:
            return [NONE] + self._num
        if key in _CAT_ONLY:
            return [NONE] + self._cat
        return [NONE] + self._num + self._cat

    def _field_group_of(self, key: str) -> str:
        """Perform field group of."""
        return _FIELD_GROUP.get(key, "Options")

    def _show_descriptive(self) -> None:
        """Display descriptive."""
        self._active_analysis = "descriptive"
        self.config_panel.setVisible(False)
        self._show_chart_area(True)
        self._refresh_descriptive_table()

    def _refresh_descriptive_table(self) -> None:
        """Build the descriptive overview off the UI thread.

        ``run_analysis("descriptive", df)`` runs a full ``describe()`` over
        every column on the CALLER's thread, so selecting Descriptive from
        the sidebar used to stall the whole app on a large frame. The work
        now runs in a ChartGenerationWorker (its default config path already
        handles "descriptive"); a generation token discards a stale result
        when the user switches type mid-run. Widget creation stays on the UI
        thread in the completion slot -- Qt forbids it anywhere else.
        """
        df = self._active_analysis_df()
        if df is None:
            self._clear_descriptive_table()
            self._sync_stack(self._STACK_EMPTY)
            return
        while self.descriptive_container_layout.count():
            item = self.descriptive_container_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        placeholder = QLabel("Computing overview…")
        placeholder.setProperty("class", "faint")
        self.descriptive_container_layout.addWidget(placeholder)
        self._refresh_roles(df)
        roles = getattr(self, "_roles", None)
        polars_ds = (
            None
            if self._selected_grain_table()
            else self.bridge.polars_dataset(create_if_missing=False)
        )
        token = getattr(self, "_descriptive_token", 0) + 1
        self._descriptive_token = token
        worker = ChartGenerationWorker(
            "descriptive", df, {}, self,
            roles=roles, polars_dataset=polars_ds,
        )
        worker.finished_ok.connect(
            lambda results: self._on_descriptive_finished(token, results))
        worker.failed.connect(
            lambda err: self._on_descriptive_failed(token, err))
        worker.finished.connect(worker.deleteLater)
        self._descriptive_worker = worker
        worker.start()

    def _take_descriptive_placeholder(self):
        """Perform take descriptive placeholder."""
        while self.descriptive_container_layout.count():
            item = self.descriptive_container_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _clear_descriptive_table(self) -> None:
        """Invalidate any in-flight descriptive worker and clear the table pane."""
        self._descriptive_token = getattr(self, "_descriptive_token", 0) + 1
        self._take_descriptive_placeholder()

    def _on_descriptive_finished(self, token: int, results) -> None:
        """Handle the descriptive finished event."""
        if token != getattr(self, "_descriptive_token", 0):
            return  # stale: the user already moved to another type
        self._take_descriptive_placeholder()
        if results:
            uid, title, fig = results[0]
            chart_model = (fig if isinstance(fig, dict)
                           and fig.get("schema_version") == 1
                           and fig.get("kind") == "chart" else None)
            card = ChartCard(uid, title, fig, "descriptive",
                             chart_model=chart_model)
            card.set_note("")
            for btn in (card.btn_edit, card.btn_style, card.btn_delete,
                        card.btn_up, card.btn_down, card.btn_fullwidth):
                btn.setVisible(False)
            self.descriptive_container_layout.addWidget(card, stretch=1)
        else:
            empty_lbl = QLabel(
                "No numeric metric columns available for Descriptive Statistics. "
                "Classify at least one numeric column as Metric in Data Studio."
            )
            empty_lbl.setProperty("class", "muted")
            empty_lbl.setWordWrap(True)
            self.descriptive_container_layout.addWidget(empty_lbl)

    def _on_descriptive_failed(self, token: int, error: str) -> None:
        """Handle the descriptive failed event."""
        if token != getattr(self, "_descriptive_token", 0):
            return
        self._take_descriptive_placeholder()
        err_lbl = QLabel(f"Could not compute Descriptive Statistics: {error}")
        err_lbl.setProperty("class", "warning")
        err_lbl.setWordWrap(True)
        self.descriptive_container_layout.addWidget(err_lbl)
        log.error("Descriptive run failed: %s", error)

    def _show_chart_area(self, descriptive: bool) -> None:
        """Switch the bottom pane between the chart tabs, the descriptive
        table, and the empty-state hint. New charts come from the
        Generate button in the settings panel.

        One atomic ``setCurrentIndex`` on the QStackedWidget -- never a
        set of setVisible() calls on box-layout siblings. The active page
        is laid out at the full pane size the moment it is selected, which
        is what gives a freshly generated QWebEngineView a real height (and
        therefore a real first paint) without the user touching a splitter.
        """
        has = len(self.bridge.get("charts", [])) > 0
        if descriptive:
            target = self._STACK_DESCRIPTIVE
        elif has:
            target = self._STACK_CHARTS
        else:
            target = self._STACK_EMPTY
        self._sync_stack(target)

    def _sync_stack(self, target: int) -> None:
        """Point the stacked chart area at *target* and force a layout pass.

        ``QStackedWidget.setCurrentIndex`` only marks the layout dirty; the
        new page keeps its previous (often zero) size until Qt runs the
        next layout pass. Since chart generation can complete while the
        event loop is busy, activate the stack's layout explicitly so the
        selected page -- and every QWebEngineView inside it -- has its real
        geometry before the pending figure is pushed to Chromium.
        """
        if self._chart_stack.currentIndex() != target:
            self._chart_stack.setCurrentIndex(target)
        try:
            self._chart_stack.layout().activate()
        except Exception:
            log.debug("chart stack layout activation failed", exc_info=True)

    def _collect_widget_values(self) -> dict:
        """Collect widget values."""
        return self.config_panel.collect_values()

    # -- Config panel hooks (signals) -------------------------------------

    def _on_collapse_toggled(self, collapsed: bool) -> None:
        """Handle the collapse toggled event."""
        if not self.config_panel.isVisible():
            return
        sizes = list(self._v_split.sizes())
        sizes[0] = 40 if collapsed else 360
        self._v_split.setSizes(sizes)

    # -- Settings changes (live preview + Re-Generate dirty gate) -----------

    def _on_settings_changed(self, kind: str, payload: dict) -> None:
        """A settings builder reported a change.

        Layout/Typography edits live-apply to the bound chart tile
        (debounced); any change marks the form dirty, which -- together
        with having a chart selected -- is the Re-Generate gate.

        ``discrete`` picks the short debounce: a combo box changed once by a
        deliberate click, so there is no flood to coalesce and no reason to
        make the user wait out the slider debounce before the chart updates.
        """
        if kind in ("layout", "typography") and self._settings_target_uid and not getattr(self, "_suppress_preview", False):
            if payload.get("discrete"):
                self._preview_timer.stop()      # cancel a pending slow pass
                self._preview_fast_timer.start()
            else:
                self._preview_fast_timer.stop()
                self._preview_timer.start()
        self._update_regen_state()

    def _update_regen_state(self) -> None:
        """Re-Generate is enabled only when a chart is selected AND the
        form differs from that chart's stored settings (dirty gate)."""
        enabled = bool(self._settings_target_uid) and self.config_panel.is_dirty()
        self.config_panel.set_regenerate_enabled(enabled)

    def _apply_live_preview(self) -> None:
        """Re-render the bound chart tile from its ORIGINAL figure + the
        current Layout/Typography options ("changes appear instantly on
        the chart"). Always re-derives from the pre-display-options figure
        so repeated edits can't compound."""
        uid = self._settings_target_uid
        if not uid:
            return
        card = self._chart_cards.get(uid)
        if card is None:
            return
        layout = self.config_panel.collect_layout()
        typo = self.config_panel.collect_typography()
        if card._chart_model is not None and card._fig is None:
            # Native chart families update their renderer-neutral display
            # contract directly; no Plotly figure is created for live preview.
            try:
                from services.polars_chart_service import (
                    apply_chart_model_display_options, build_distribution_charts)
                old_model = card._chart_model
                if (old_model.get("chart_type") == "distribution" and
                        int(layout.get("histogram_bins", (old_model.get("display") or {}).get("histogram_bins", 35))) !=
                        int((old_model.get("display") or {}).get("histogram_bins", 35))):
                    dataset = self.bridge.polars_dataset(create_if_missing=False)
                    # 1g: a transform/edit clears _polars_dataset, and
                    # build_distribution_charts(None, ...) raises -- dragging
                    # the histogram-bins slider right after an edit crashed the
                    # live preview. Recreate the snapshot instead of passing
                    # None through; if even that fails, leave the tile alone
                    # rather than taking the page down.
                    if dataset is None:
                        dataset = self.bridge.polars_dataset(create_if_missing=True)
                    if dataset is None:
                        log.warning("histogram preview skipped: no dataset yet")
                        return
                    config = dict((old_model.get("recipe") or {}).get("config") or {})
                    rebuilt = build_distribution_charts(
                        dataset, config, layout=layout, typography=typo)
                    metric = ((old_model.get("data") or {}).get("dimensions") or [None])[0]
                    new_model = next((item for item in rebuilt
                                      if metric in ((item.get("data") or {}).get("dimensions") or [])), None)
                    if new_model is None:
                        raise ValueError("The selected distribution chart has no valid values to bin")
                    new_model["uid"] = uid
                    old_tm = (old_model.get("display") or {}).get("theme_mode")
                    if old_tm:
                        new_model.setdefault("display", {})["theme_mode"] = old_tm
                else:
                    new_model = apply_chart_model_display_options(old_model, layout, typo)
            except Exception:
                log.exception("native chart preview failed for %s", uid)
                return
            default_title = str(old_model.get("default_title") or old_model.get("title") or new_model.get("title") or "")
            new_model["default_title"] = default_title
            new_title = str(layout.get("title") or "").strip() or default_title or new_model["title"]
            new_model["title"] = new_title
            self._bridge_write_guard = True
            try:
                self.bridge.replace_chart(uid, new_model, new_title, emit_signal=False)
                recipe = dict(new_model.get("recipe") or {})
                existing_meta = dict(self.bridge.get_chart_meta(uid) or {})
                preserved_cfg = dict(existing_meta.get("config") or recipe.get("config") or {})
                self.bridge.set_chart_meta(
                    uid, config=preserved_cfg,
                    layout=dict(recipe.get("layout") or layout),
                    typography=dict(recipe.get("typography") or typo))
            finally:
                self._bridge_write_guard = False
            card.set_chart_model(new_model)
            try:
                idx = self._tab_order.index(uid)
            except ValueError:
                return
            self.charts_tabs.setTabToolTip(idx, new_title)
            self._update_config_chart_no()
            return
        log.error("Chart %s has no native ECharts model; cannot apply preview", uid)
        # NOTE: an unreachable block used to follow this return -- it referenced
        # an undefined `final_title`, so it had never run. The tooltip update it
        # was reaching for already happens above with `new_title`.

    def _on_generate(self) -> None:
        """Generate a NEW chart (always appends)."""
        self._start_generation("new", None)

    def _on_regenerate(self) -> None:
        """Re-Generate: replace the settings form's bound chart in place."""
        if not self._settings_target_uid:
            return
        self._start_generation("regen", self._settings_target_uid)

    def _start_generation(self, mode: str, target: Optional[str]) -> None:
        """Run the generation worker for the active analysis type.

        Snapshots all three settings blocks (Generate values, Layout,
        Typography) so the finished handler can persist them as the chart's
        config/layout/typography meta -- the same snapshot edit-mode prefill
        reads back later.
        """
        if self._active_analysis is None:
            return
        # One generation at a time. Two ChartGenerationWorkers in flight used to
        # be possible (Generate is only disabled once this returns, and the
        # type list stays clickable), and the second start overwrote
        # _gen_analysis/_collect_* while the first was still running -- so the
        # first worker's charts were described and filed with the SECOND run's
        # type. Refuse the overlap instead of corrupting both.
        running = getattr(self, "_gen_worker", None)
        if running is not None and running.isRunning():
            log.info("generate ignored: a %s generation is still running",
                     self._gen_analysis)
            return
        df = self._active_analysis_df()
        if df is None:
            QMessageBox.warning(self, "No Data", "Please upload a dataset first.")
            return

        self._collect_at_generate = dict(self.config_panel.collect_values())
        self._collect_layout = dict(self.config_panel.collect_layout())
        self._collect_typo = dict(self.config_panel.collect_typography())
        # The analysis type is part of the generation REQUEST, exactly like the
        # three settings snapshots above, so it has to be snapshotted here too.
        # _on_generate_finished used to read self._active_analysis -- i.e. the
        # type selected when the worker LANDED, not the one it ran. Clicking
        # "Map Plot" while a Categorical Bar was still building therefore filed
        # the finished bar chart under Map Plot, and it appeared in the Map Plot
        # tab. The type is fixed at start and never re-read at finish.
        self._gen_analysis = self._active_analysis
        self._gen_mode = mode
        self._gen_target = target
        self._gen_base_table = self._selected_grain_table()
        self._gen_include_lookups = bool(self.chk_include_lookups.isChecked())

        # Disable both action buttons while working.
        self.config_panel.set_actions_busy(True, "⏳ Working…")

        # Use a background worker to avoid blocking the UI.
        # When a multi-table Relationship Model is active, pass polars_dataset=None
        # so the worker uses the grain-resolved DataFrame (with lookup dims) directly.
        p_ds = (
            None
            if self._gen_base_table
            else self.bridge.polars_dataset(create_if_missing=False)
        )
        self._collect_at_generate = self._translate_config_metrics(
            self._collect_at_generate, to_ref=True
        )
        self._gen_worker = ChartGenerationWorker(
            self._active_analysis, df, self._collect_at_generate, self,
            layout_opts=self._collect_layout,
            typography_opts=self._collect_typo,
            roles=getattr(self, "_roles", None),
            polars_dataset=p_ds,
            data_model=getattr(self.bridge, "data_model", None),
            semantic_catalog=getattr(self.bridge, "semantic_catalog", None),
        )
        self._gen_worker.finished_ok.connect(self._on_generate_finished)
        self._gen_worker.failed.connect(self._on_generate_failed)
        self._gen_worker.finished.connect(self._gen_worker.deleteLater)
        self._gen_worker.start()

    def _on_generate_finished(self, new_charts) -> None:
        """Handle successful chart generation from the worker."""
        self.config_panel.set_actions_busy(False)
        # The run is over; drop the handle so the next Generate is accepted.
        # The QThread object itself is parented to this page and reaped there.
        self._gen_worker = None

        # The type this run was STARTED under (see _start_generation). Reading
        # self._active_analysis here instead is the "bar chart shows up in Map
        # Plot" bug: the worker's result was attributed to whatever tab the
        # user had clicked while it was still building.
        gen_analysis = getattr(self, "_gen_analysis", None) or self._active_analysis
        # True when the user moved to a different analysis type while this
        # generation was in flight. The chart is still saved correctly, but it
        # must NOT be auto-selected in a tab strip that now belongs to another
        # type -- _refresh_charts would not even show it.
        superseded = bool(self._active_analysis
                          and gen_analysis
                          and self._active_analysis != gen_analysis)

        if not new_charts:
            QMessageBox.warning(self, "No Charts",
                                "No charts were generated. Check your configuration.")
            self._update_regen_state()
            return

        meta = {
            "config": dict(self._collect_at_generate),
            "layout": dict(self._collect_layout),
            "typography": dict(self._collect_typo),
        }
        if getattr(self, "_gen_base_table", None):
            meta["base_table"] = str(self._gen_base_table)
            meta["include_lookup_dims"] = bool(getattr(self, "_gen_include_lookups", True))
        if new_charts and isinstance(new_charts[0][2], dict):
            engine = (new_charts[0][2].get("source") or {}).get("engine")
            if engine:
                meta["engine"] = engine

        def _meta_for_chart(chart):
            chart_meta = dict(meta)
            if isinstance(chart, dict) and chart.get("schema_version") == 1:
                source = chart.get("source") or {}
                if source.get("engine"):
                    chart_meta["engine"] = source["engine"]
                if chart.get("recipe"):
                    chart_meta["chart_model_recipe"] = dict(chart["recipe"])
            return chart_meta

        # Second "counted" trigger: the user jumped straight to Analysis from
        # the sidebar and produced a real chart, without ever pressing
        # "Go to Analysis". Reaching a successful chart is what makes this
        # dataset analysed under that route. Placed after the
        # `if not new_charts` guard so a failed/empty run does not count.
        self.bridge.record_dataset_analysed()
        # Batch the bridge writes below: each add/replace emits charts_changed,
        # and without this guard every emit rebuilds all tabs + rebinds the
        # settings form (Generate looked like the app "reopened itself";
        # Re-Generate could rebuild mid-batch and blank the chart). One
        # explicit _refresh_charts() at the end is the only rebuild.
        # When superseded, leave the pending selection alone: the tab strip now
        # belongs to a different analysis type and the new chart is not in it.
        self._pending_select_uid = (
            None if superseded else
            (self._gen_target if self._gen_mode == "regen" and self._gen_target
             else (new_charts[0][0] if new_charts else None)))
        self._bulk_bridge_write = True
        # An explicit Layout title is what the figure shows (the worker
        # applied it), so the chart's stored title/tab label must match it
        # instead of the runner's default title.
        display_title = str(self._collect_layout.get("title") or "").strip()
        select_uid = None

        if self._gen_mode == "regen" and self._gen_target:
            # Replace the bound chart in place with the first regenerated
            # figure (a multi-select config may produce more than one; those
            # extras become brand-new charts rather than being lost).
            target = self._gen_target
            _first_uid, first_title, first_fig = new_charts[0]
            self.bridge.set_chart_meta(target, **_meta_for_chart(new_charts[0][2]))
            self.bridge.replace_chart(target, first_fig,
                                      display_title or first_title)
            for uid, title, fig in new_charts[1:]:
                self.bridge.add_chart(uid, display_title or title, fig,
                                      chart_type=gen_analysis,
                                      meta=_meta_for_chart(fig))
            select_uid = target
        else:
            # Always append -- generating the same type again with different
            # values creates a new chart instead of overwriting work.
            for uid, title, fig in new_charts:
                self.bridge.add_chart(uid, display_title or title, fig,
                                      chart_type=gen_analysis,
                                      meta=_meta_for_chart(fig))
            select_uid = new_charts[0][0]

        self._bulk_bridge_write = False
        self._refresh_charts()
        if superseded:
            # Stay on the type the user is now looking at. Re-selecting the
            # finished chart would switch the strip out from under them -- the
            # same surprise as the misfiled tab, from the other direction.
            log.info(
                "chart generated as %s finished while %s was selected; kept in "
                "its own tab", gen_analysis, self._active_analysis)
            select_uid = None
        if select_uid:
            # The refresh above already restored selection to the pending
            # target and bound the form to it (trailing bind); selecting
            # again is a no-op in that case. No forced rebuild here: the
            # form already shows the values just used, and a full panel
            # teardown/rebuild is exactly the "app reopened itself" flash.
            self._select_chart_tab(select_uid)
        # The chart now matches the form, so the form is no longer dirty and
        # Re-Generate goes back to disabled. This used to happen as a side
        # effect of the settings form being torn down and re-bound with every
        # refresh; the chart tiles are reused now, the bind is a no-op, and
        # the gate has to be cleared explicitly or the button would stay
        # enabled (looking like unsaved changes) right after a Re-Generate.
        self.config_panel.reset_dirty()
        self._update_regen_state()
        QTimer.singleShot(0, self.bridge.save_draft)

    def _on_generate_failed(self, error: str) -> None:
        """Handle chart generation failure from the worker."""
        self._gen_worker = None
        self.config_panel.set_actions_busy(False)
        self._update_regen_state()
        log.error("Generate failed: %s", error)
        QMessageBox.critical(self, "Generation Error", error)

    # -- Chart management ---------------------------------------------------

    def _chart_tab_label(self, title: str, chart_type: str, type_counter: dict) -> str:
        """Compact, stable tab label: "{Friendly Type} {n}", numbered per
        chart type so several charts of the SAME analysis stay tellable apart
        ("Statistical 1", "Statistical 2" -- the duplicate-config case that
        used to produce identical truncated-title tabs).

        The chart's own (often long) title lives in the tab's tooltip instead
        of the tab, which keeps every tab the same short width -- so adding
        charts never squeezes the chart area or wraps the strip.
        """
        type_counter[chart_type] = type_counter.get(chart_type, 0) + 1
        friendly = (_ANALYSIS_TYPE_NAMES.get(chart_type)
                    or chart_type.replace("_", " ").title() or "Chart")
        return f"{friendly} {type_counter[chart_type]}"

    def _refresh_charts(self) -> None:
        """Rebuild the chart tabs from the session bridge.

        Wraps the actual rebuild so tab-change binding is suppressed while
        tabs are torn down/re-added, then re-syncs the settings form with
        the surviving selection once done.
        """
        if self._bridge_write_guard or self._bulk_bridge_write:
            return
        # Freeze repaints/resize propagation while tabs are torn down and
        # re-added: without this the vertical splitter collapses to zero for
        # one frame and springs back -- the visible "reopen" bounce.
        self.setUpdatesEnabled(False)
        self._refreshing_charts = True
        try:
            self._refresh_charts_locked()
        finally:
            self._refreshing_charts = False
            self.setUpdatesEnabled(True)
        if self._active_analysis and self._active_analysis != "descriptive":
            self._bind_selected_chart_settings()

    def _refresh_charts_locked(self) -> None:
        # Remember which chart was selected so regenerating/adding a
        # chart doesn't always bounce the view back to the first tab --
        # tracked by uid, not index, since index alone doesn't survive
        # charts being added/removed/reordered.
        """Refresh charts locked."""
        pending = self._pending_select_uid
        self._pending_select_uid = None
        prev_uid = pending
        cur_idx = self.charts_tabs.currentIndex()
        if prev_uid is None and 0 <= cur_idx < len(self._tab_order):
            prev_uid = self._tab_order[cur_idx]

        all_charts = self.bridge.get("charts", [])
        # Stale-card removal is keyed off EVERY chart in the bridge, never the
        # filtered view: cards for other analysis types are merely not shown,
        # and deleting them here would destroy (and on return reload) their
        # QWebEngineView.
        wanted = [c[0] for c in all_charts]

        # The tab strip shows the SELECTED analysis type only. A flat strip
        # mixed every type together, so with Statistical selected you could
        # still see (and land on) a Distribution chart, and the numbered tab
        # labels had to carry the type name to disambiguate. Cards of the
        # other types stay alive in _chart_cards and are re-attached when the
        # user switches back, so nothing is regenerated.
        for c in all_charts:
            _uid, _fig = c[0], c[2]
            if not self.bridge.get(f"chart_type_{_uid}", "") and isinstance(_fig, dict) and _fig.get("chart_type"):
                self.bridge.set(f"chart_type_{_uid}", str(_fig.get("chart_type")))
        aid = self._active_analysis
        if aid and aid != "descriptive":
            charts = [c for c in all_charts
                      if self.bridge.get(f"chart_type_{c[0]}", "") == aid]
        else:
            charts = list(all_charts)

        # Drop the cards whose chart is gone -- and ONLY those.  A ChartCard
        # owns a QWebEngineView, and destroying/recreating one reloads the
        # whole plotly.js shell and repaints the chart from scratch; doing
        # that to every card on the page (which is what this used to do) is
        # the "the app closed and reopened itself" flash on Generate.
        # Reusing the surviving tiles turns every later update into an
        # in-place Plotly.react().
        for uid in [u for u in list(self._chart_cards) if u not in wanted]:
            stale = self._chart_cards.pop(uid, None)
            if hasattr(self, "_mru_web_uids") and uid in self._mru_web_uids:
                self._mru_web_uids.remove(uid)
            if stale is None:
                continue
            stale_idx = self.charts_tabs.indexOf(stale)
            if stale_idx >= 0:
                self.charts_tabs.removeTab(stale_idx)
            if hasattr(stale, "dispose_webview"):
                stale.dispose_webview()
            stale.deleteLater()

        # Detach the cards of the other analysis types from the tab strip.
        # removeTab only unparents -- the card and its loaded QWebEngineView
        # stay alive in _chart_cards, so switching back re-attaches the very
        # same widget (no plotly.js reload, no re-generation, no flash).
        # This must run for every non-visible card, otherwise a type switch
        # would APPEND the new type's charts and leave the old ones in place.
        visible_uids = {c[0] for c in charts}
        for uid, card in list(self._chart_cards.items()):
            if uid in visible_uids or card is None:
                continue
            idx = self.charts_tabs.indexOf(card)
            if idx >= 0:
                self.charts_tabs.removeTab(idx)

        self._tab_order = []
        type_counter: dict = {}
        restore_idx = 0
        for i, (uid, title, fig) in enumerate(charts):
            chart_type = self.bridge.get(f"chart_type_{uid}", "")
            meta = self.bridge.get_chart_meta(uid)
            note = self.bridge.get_note(uid)
            card = self._chart_cards.get(uid)
            # Native ChartModels bypass Plotly entirely. Legacy saved figures
            # continue through the temporary conversion path while each chart
            # family is migrated.
            if (card is not None and card._chart_model is not None
                    and getattr(card, "_bridge_figure_ref", None) is fig):
                # A type switch rebuilds the tab strip. Reuse the validated
                # model when its bridge source is unchanged so large charts
                # are not repeatedly converted and reloaded.
                chart_model = card._chart_model
            elif (isinstance(fig, dict) and fig.get("schema_version") == 1
                    and fig.get("kind") == "chart"):
                try:
                    from modules.chart_model import validate_chart_model
                    chart_model = validate_chart_model(fig)
                except Exception as exc:
                    log.debug("stored ChartModel validation failed: %s", exc)
                    chart_model = None
            else:
                try:
                    from modules.legacy_plotly_adapter import figure_to_chart_model
                    chart_model = figure_to_chart_model(
                        fig, uid=uid, chart_type=chart_type, title=title, meta=meta)
                except Exception as exc:
                    log.debug("legacy figure to ChartModel conversion failed: %s", exc)
                    chart_model = None

            if card is None:
                card = ChartCard(uid, title, fig, chart_type, meta,
                                 chart_model=chart_model, lazy_view=True)
                card.set_note(note)
                card.delete_requested.connect(self._on_delete_chart)
                card.edit_requested.connect(self._on_edit_chart)
                # The per-chart slicer entry point: the card is where the
                # user is looking when they decide this ONE chart needs a
                # filter, so the form opens from here, pre-scoped to it.
                card.slicer_requested.connect(self._on_add_chart_slicer)
                # Visual Lab cards omit redundant header action buttons: editing
                # lives in the top panel, deletion on the tab close (x), reorder via tab drag.
                for _btn in (card.btn_up, card.btn_down, card.btn_edit,
                             card.btn_style, card.btn_delete):
                    _btn.setVisible(False)
                card.note_changed.connect(self._on_note_changed)
                self._chart_cards[uid] = card
            else:
                # Existing tile: refresh it in place.  The tab keeps the
                # label/number it was created with (stable under the user's
                # cursor), so the counter is advanced without renaming it.
                if getattr(card, "_title", None) != title:
                    card.set_title(title)
                card.set_note(note)
                card._legacy_source_fig = (
                    None if isinstance(fig, dict)
                    and fig.get("schema_version") == 1 else fig)
                if chart_model is not None:
                    if chart_model is not card._chart_model:
                        old_model = dict(card._chart_model or {})
                        old_display = dict(old_model.get("display") or {})
                        old_display.pop("theme_mode", None)
                        old_model["display"] = old_display
                        new_model = dict(chart_model)
                        new_display = dict(new_model.get("display") or {})
                        new_display.pop("theme_mode", None)
                        new_model["display"] = new_display
                        if old_model == new_model:
                            chart_model = card._chart_model
                        else:
                            card.set_chart_model(chart_model, source_figure=fig)
                elif card._chart_model is not None or fig is not card._fig:
                    # This chart family is not yet supported by the ECharts
                    # adapter; return its existing card to the legacy path.
                    card.set_figure(fig)
            card._bridge_figure_ref = fig

            # Compact per-chart tab: keep short stable labels (see
            # _chart_tab_label) so N charts of one analysis can't widen
            # the strip into the chart area.
            label = self._chart_tab_label(title, chart_type, type_counter)
            tab_idx = self.charts_tabs.indexOf(card)
            if tab_idx < 0:
                # First time this card belongs to the visible strip (it was
                # built while another analysis type was selected). Re-attach
                # the existing widget -- do NOT build a new one, or its
                # web view would have to reload plotly.js from scratch.
                self.charts_tabs.addTab(card, label.replace("&", "&&"))
                tab_idx = self.charts_tabs.indexOf(card)

            tab_idx = self.charts_tabs.indexOf(card)
            if tab_idx >= 0:
                self.charts_tabs.setTabToolTip(
                    tab_idx, title or self.charts_tabs.tabText(tab_idx))
            self._tab_order.append(uid)
            if prev_uid is not None and uid == prev_uid:
                restore_idx = i

        if charts and 0 <= restore_idx < len(self._tab_order):
            self._touch_webview_mru(self._tab_order[restore_idx])
        self._prune_hidden_webviews(visible_uids=visible_uids)

        # Re-order the tabs to match the bridge order by MOVING them: a tab
        # move keeps its page (and its already-loaded web view) alive, while
        # removeTab+addTab would drop the page and force a reload.
        for pos, uid in enumerate(self._tab_order):
            card = self._chart_cards.get(uid)
            if card is None:
                continue
            cur = self.charts_tabs.indexOf(card)
            if cur >= 0 and cur != pos:
                self.charts_tabs.tabBar().moveTab(cur, pos)

        descriptive = self._active_analysis == "descriptive"
        # Keep chart-area visibility in sync (descriptive shows the table).
        # Uses the same single stacked-page switch as _show_chart_area so
        # the newly created/selected tab is laid out at the full pane size
        # right away -- the tab's QWebEngineView must have real geometry
        # before its pending figure is pushed, or Chromium holds the render
        # until the user happens to resize something.
        self._show_chart_area(descriptive)

        if charts:
            self.charts_tabs.setCurrentIndex(restore_idx)
            # The selected page is now current: re-run the stack layout so
            # the QTabWidget and its ChartCards pick up their real sizes in
            # this same call stack, before the event loop gets to paint.
            try:
                self._chart_stack.layout().activate()
            except Exception:
                log.debug("chart stack layout activation failed", exc_info=True)
            if not descriptive and 0 <= restore_idx < len(self._tab_order):
                active_uid = self._tab_order[restore_idx]
                active_card = self._chart_cards.get(active_uid)
                if active_card is not None:
                    self._touch_webview_mru(active_uid)
                    active_card.refresh_view()
                    self._prune_hidden_webviews(keep_uid=active_uid,
                                                visible_uids=visible_uids)

    def _on_charts_changed(self, charts) -> None:
        """Handle charts_changed signal from the bridge."""
        if self._bridge_write_guard or self._bulk_bridge_write:
            # Our own write-through (live preview) or an in-flight
            # Generate/Re-Generate batch: the card was/will be updated by the
            # page itself -- a rebuild here would tear down the new tab and
            # rebind the settings form mid-flight (the Generate 'reopen'
            # flicker / Re-Generate blank-chart bugs).
            return
        if not self.isVisible():
            self._needs_refresh = True
            return
        self._refresh_charts()

    def showEvent(self, event) -> None:  # noqa: N802
        """Handle widget show initialization."""
        super().showEvent(event)
        if getattr(self, "_needs_df_refresh", False):
            self._needs_df_refresh = False
            self._on_df_changed(self.bridge.df)
        else:
            df = self._active_analysis_df()
            if df is not None and self._current_df_context_sig(df) != self._df_context_sig:
                self._on_df_changed(df)
        if getattr(self, "_needs_refresh", False):
            self._needs_refresh = False
            self._refresh_charts()

    def _on_tab_changed(self, *args) -> None:
        """Bind the settings form to the newly selected chart (per-chart
        settings: prefill + dirty-gate reset) and repaint its view.

        A hidden tab's web view may never have run its pending page load
        while off-screen ("only the last chart shows, other tabs blank") --
        now that the tab is visible, replay its already-computed figure so
        it paints immediately. showEvent on PlotlyWebView covers the same
        case from the widget side; this is the page-side belt-and-braces.
        Runs unconditionally (even when the settings bind is a no-op) so
        every tab switch repaints. Plotly.react is in-place: flicker-free.
        """
        if self._refreshing_charts:
            return
        if self._active_analysis:
            self._bind_selected_chart_settings()
        try:
            idx = self.charts_tabs.currentIndex()
            if 0 <= idx < len(self._tab_order):
                uid = self._tab_order[idx]
                card = self._chart_cards.get(uid)
                if card is not None:
                    self._touch_webview_mru(uid)
                    card.refresh_view()
                    self._prune_hidden_webviews(keep_uid=uid)
        except Exception:
            log.debug("tab-change view refresh failed", exc_info=True)

    def _touch_webview_mru(self, uid: str) -> None:
        """Perform touch webview mru."""
        mru = getattr(self, "_mru_web_uids", None)
        if mru is None:
            mru = []
            self._mru_web_uids = mru
        if uid in mru:
            mru.remove(uid)
        mru.append(uid)

    def _prune_hidden_webviews(self, *, keep_uid: Optional[str] = None,
                               visible_uids: Optional[set] = None,
                               max_alive: int = 2) -> None:
        """Keep at most *max_alive* hidden ChartCard WebEngine renderers resident."""
        cards = getattr(self, "_chart_cards", {}) or {}
        if len(cards) <= max_alive:
            return
        mru = list(getattr(self, "_mru_web_uids", []) or [])
        protected: set[str] = set()
        if keep_uid:
            protected.add(str(keep_uid))
        elif hasattr(self, "charts_tabs"):
            cur = self.charts_tabs.currentIndex()
            if 0 <= cur < len(getattr(self, "_tab_order", [])):
                protected.add(str(self._tab_order[cur]))
        # Keep the current tab plus the most recently used cards up to max_alive
        for u in reversed(mru):
            if len(protected) >= max_alive:
                break
            if u in cards:
                protected.add(str(u))
        for u, card in list(cards.items()):
            if str(u) in protected or card is None:
                continue
            if hasattr(card, "plot_view") and card.plot_view is not None:
                if hasattr(card, "dispose_webview"):
                    card.dispose_webview()

    def _ask_delete(self, uid: str) -> bool:
        """Confirm a chart deletion. There is no undo, and the ✕ on a tab used
        to delete whatever chart the tab indices pointed at rather than the
        one on screen -- so both delete paths ask before dropping a chart."""
        if not CONFIRM_CHART_DELETE:
            return True
        title = next((t for u, t, _f in self.bridge.get("charts", []) if u == uid), "")
        reply = QMessageBox.question(
            self, "Delete Chart",
            f"Delete this chart?\n\n{title}" if title else "Delete this chart?",
            QMessageBox.Yes | QMessageBox.No,
        )
        return reply == QMessageBox.Yes

    def _on_add_chart_slicer(self, uid: str) -> None:
        """Open the slicer form pre-scoped to *uid*.

        The per-chart entry point: the same dialog the dashboard's
        "Add Slicer" opens, but born on "One chart" with this chart already
        chosen, so the scope decision is made right where the user is
        looking at the chart. The result is stored through the bridge --
        slicers belong to the report, not to the analysis page, and the
        dashboard rebuilds itself when it sees ``state_changed("slicers")``.
        """
        df = self._active_analysis_df()
        if df is None or (hasattr(df, "is_empty") and callable(df.is_empty)
                          and df.is_empty()):
            QMessageBox.warning(self, "No Data",
                                "Load a dataset before adding slicers.")
            return
        from desktop.widgets.slicer_dialog import SlicerDialog

        charts = self.bridge.get("charts", [])
        # Recipes (chart metas) let the dialog report which charts the draft
        # will actually reach -- the same affected_charts() the recompute
        # path uses, so the hint cannot drift from behaviour.
        recipes = {c[0]: self.bridge.get_chart_meta(c[0]) for c in charts}
        dialog = SlicerDialog(df, parent=self, charts=charts,
                              recipes=recipes,
                              preset_scope="One chart", preset_target=uid)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            slicer = dialog.result_slicer()
            data_model = getattr(self.bridge, "data_model", None)
            if data_model is not None and isinstance(slicer, dict):
                tbl, _raw = data_model.find_column_table(str(slicer.get("column") or ""))
                if tbl:
                    slicer["table"] = tbl
        except ValueError as exc:
            # make_slicer refuses a chart-scoped slicer with no target; show
            # it as the form error it is rather than swallowing it.
            QMessageBox.warning(self, "Slicer", str(exc))
            return
        if isinstance(slicer, dict) and not slicer.get("page"):
            from services import page_state as _ps
            chart_pages = dict(self.bridge.get("chart_pages", {}) or {})
            owner_page = str(chart_pages.get(str(uid)) or "")
            slicer["page"] = owner_page or str(self.bridge.get("active_page") or _ps.DEFAULT_PAGE_ID)
        slicers = list(self.bridge.get("slicers", []) or [])
        slicers.append(slicer)
        self.bridge.set("slicers", slicers)

    def _on_delete_chart(self, uid: str) -> None:
        """Delete a chart (the card's 🗑 and the tab's ✕ both land here)."""
        if not uid or not self._ask_delete(uid):
            return
        self.bridge.remove_chart(uid)
        self._refresh_charts()
        self.bridge.save_draft()

    def _resolve_edit_chart_type(self, uid: str) -> str:
        """Resolve and normalize a chart's Visual Lab analysis ID from bridge state."""
        _aliases = {
            "bar": "categorical",
            "pie": "pie_chart",
            "pie_donut": "pie_chart",
            "line": "line_area",
            "area": "line_area",
            "scatter": "scatter_plot",
            "heatmap": "matrix_heatmap",
            "rose": "nightingale_rose",
            "gauge": "radial_gauge",
            "map": "map_plot",
            "pivot": "matrix_table",
            "table": "data_table",
        }
        raw = str(self.bridge.get(f"chart_type_{uid}", "") or "").strip()
        if not raw:
            meta = self.bridge.get(f"chart_meta_{uid}", {})
            if isinstance(meta, dict):
                raw = str(meta.get("chart_type") or "").strip()
        if not raw:
            for entry in (self.bridge.get("charts", []) or []):
                if entry and str(entry[0]) == str(uid) and len(entry) >= 3 and isinstance(entry[2], dict):
                    raw = str(entry[2].get("chart_type") or "").strip()
                    break
        resolved = _aliases.get(raw.lower(), raw)
        if resolved:
            self.bridge.set(f"chart_type_{uid}", resolved)
        return resolved

    def _on_edit_chart(self, uid: str) -> None:
        """Edit a chart: load its analysis type + stored settings (all three
        tabs) into the form and bind it as the Re-Generate target, so the
        user only has to change what they actually want."""
        chart_type = self._resolve_edit_chart_type(uid)
        if not chart_type:
            return

        # Select the chart's list entry and tab WITHOUT letting their
        # handlers rebuild -- we rebuild explicitly with the target bound
        # below (the guard flag stops them wiping our target).
        self._suppress_rebuild = True
        try:
            for i in range(self.analysis_list.count()):
                item = self.analysis_list.item(i)
                if item.data(Qt.UserRole) == chart_type:
                    self.analysis_list.setCurrentItem(item)
                    break
        finally:
            self._suppress_rebuild = False

        self._build_config_panel(chart_type, target_uid=uid)
        # The visible tab list is filtered by the previously active analysis
        # type. Refresh it only after activating this chart's type, and carry
        # the exact uid through the refresh so the first chart of that type
        # cannot accidentally remain selected.
        self._pending_select_uid = uid
        self._refresh_charts()
        self.config_panel.tab_bar.setCurrentIndex(0)
        # A collapsed settings pane would swallow the form we just filled in,
        # so edit always re-opens it (the header names the bound chart).
        self.config_panel.expand()
        # Drop the focus back to the config card so the user sees the form.
        self.config_panel.setFocus()

    def _on_tab_close(self, index: int) -> None:
        """Close a chart via its tab's ✕ button (asks before deleting)."""
        if 0 <= index < len(self._tab_order):
            self._on_delete_chart(self._tab_order[index])

    def _on_tab_moved(self, from_index: int, to_index: int) -> None:
        """A user dragged a chart tab into a new position.

        Every uid lookup on this page goes through ``_tab_order[index]``, so
        the tab order and that list have to move together -- Qt re-orders its
        own tab bar, and without this the settings form bound the WRONG chart
        and the ✕ deleted the wrong one (the tab bar and _tab_order drifted
        apart). The bridge list is re-ordered too, so the tab order the user
        sees is also the dashboard/export order.
        """
        if self._refreshing_charts:
            return
        n = len(self._tab_order)
        if not (0 <= from_index < n and 0 <= to_index < n) or from_index == to_index:
            return
        self._tab_order.insert(to_index, self._tab_order.pop(from_index))

        charts = list(self.bridge.get("charts", []))
        order = {u: i for i, (u, _t, _f) in enumerate(charts)}
        if all(u in order for u in self._tab_order):
            by_uid = {u: c for u, c in ((c[0], c) for c in charts)}
            tab_set = set(self._tab_order)
            reordered_iter = iter([by_uid[u] for u in self._tab_order])
            merged = [next(reordered_iter) if c[0] in tab_set else c for c in charts]
            self.bridge.set("charts", merged)
            self.bridge.save_draft()

        # uids follow their new indices: re-point the form at the chart that
        # is still on screen instead of the one that used to sit here.
        self._bind_selected_chart_settings(force=True)

    def _select_chart_tab(self, uid: str) -> None:
        """Select the tab whose chart uid matches (after a refresh)."""
        try:
            idx = self._tab_order.index(uid)
        except ValueError:
            return
        if idx == self.charts_tabs.currentIndex():
            return
        # Programmatic switch: suppress the currentChanged -> full settings
        # rebuild (the caller binds explicitly once afterwards). Without
        # this, every Generate/Re-Generate rebound the form twice -- the
        # visible "reopen" flicker of the whole top panel.
        self._refreshing_charts = True
        try:
            self.charts_tabs.setCurrentIndex(idx)
        finally:
            self._refreshing_charts = False
        self._bind_selected_chart_settings()

    def _on_note_changed(self, uid: str, text: str) -> None:
        """Handle note changes from a chart card."""
        self.bridge.set_note(uid, text)

    def _on_clear_all(self) -> None:
        """Clear all charts."""
        reply = QMessageBox.question(
            self, "Clear All Charts",
            "Remove all generated charts?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            self.bridge.clear_charts()
            self._clear_descriptive_table()
            self._refresh_charts()
            if self._active_analysis == "descriptive":
                self._sync_stack(self._STACK_EMPTY)
            self.bridge.save_draft()

    def _current_df_context_sig(self, df: Optional[pl.DataFrame]) -> Optional[tuple]:
        """Cheap signature identifying the active dataset + column classification."""
        if df is None:
            return None
        try:
            cls = self._user_classification()
            cls_sig = (
                tuple(cls.get("numeric") or ()),
                tuple(cls.get("categorical") or ()),
                tuple(cls.get("datetime") or ()),
            ) if isinstance(cls, dict) else None
            rows = int(df.height) if hasattr(df, "height") else int(len(df))
            return (
                id(df),
                rows,
                tuple(df.columns),
                cls_sig,
                self._selected_grain_table(),
            )
        except Exception:
            return (id(df),)

    def _on_df_changed(self, _df=None) -> None:
        """Synchronously clear or rebuild column dropdowns when the dataset changes."""
        df = self._active_analysis_df()
        if df is None:
            self._preview_fast_timer.stop()
            self._preview_timer.stop()
            self._df_context_sig = None
            self._roles = None
            self._num = []
            self._cat = []
            self._dt = []
            self._dims = []
            self._all_cols = []
            self._geo_profile_cache = None
            self._settings_target_uid = None
            self._needs_df_refresh = False
            self._clear_descriptive_table()
            if hasattr(self.config_panel, "clear_active"):
                self.config_panel.clear_active()
            self.config_panel.setVisible(False)
            self._sync_stack(self._STACK_EMPTY)
            return

        if not self.isVisible():
            self._needs_df_refresh = True
            return

        cur_sig = self._current_df_context_sig(df)
        if cur_sig == self._df_context_sig:
            if self._active_analysis == "descriptive" or self.config_panel.has_builder():
                return

        self._geo_profile_cache = None

        if self._active_analysis is None:
            self._df_context_sig = cur_sig
            return

        if self._active_analysis == "descriptive":
            self._df_context_sig = cur_sig
            try:
                self._refresh_roles(df)
                self._refresh_descriptive_table()
            except Exception:
                log.debug("analysis df_changed: could not refresh descriptive table", exc_info=True)
            return

        try:
            # Rebuild the active builder immediately so every dropdown reflects
            # the new dataset's columns on the very first frame (set_context alone
            # only stores _ctx and leaves stale combo boxes mounted).
            has_charts = bool(self.bridge.get("charts") or [])
            self._build_config_panel(self._active_analysis, bind=has_charts)
        except Exception:
            log.debug("analysis df_changed: could not rebuild config panel", exc_info=True)

    # -- Public API ----------------------------------------------------------

    def refresh(self) -> None:
        """Refresh the page when navigated to."""
        self._on_df_changed(self.bridge.df)
        self._refresh_charts()
        # A dashboard canvas pencil lands here via navigate_requested with
        # the target uid on the bridge. Consumed once (popped first) so a
        # later plain navigation does not re-open a stale chart.
        try:
            pending = self.bridge.pop("_pending_edit_chart", None)
        except Exception:
            pending = None
        if pending and self._resolve_edit_chart_type(pending):
            self._on_edit_chart(pending)
