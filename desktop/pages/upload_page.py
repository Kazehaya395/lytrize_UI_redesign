"""desktop/pages/upload_page.py -- Upload & Transform page (Qt).

Replaces the Streamlit ``page_upload()`` with a native Qt page that:
  - Uses QFileDialog for CSV/XLSX import
  - Shows a QTableView with a model-backed preview
  - Supports search, sorting, and row preview modes
  - Persists the DataFrame via the SessionBridge
"""

from __future__ import annotations
from desktop.widgets import block_signals

import logging
from pathlib import Path
from typing import Optional

import polars as pl
from PySide6.QtCore import QSize, Qt, Signal, QThread, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFileDialog, QTableView, QLineEdit, QComboBox, QGroupBox,
    QMessageBox, QProgressBar, QSplitter, QFrame, QTabWidget, QHeaderView,
    QScrollArea, QDialog,
)

from desktop.theme import PAGE_MARGINS
from desktop.widgets.icon_registry import get_icon, make_icon_title
from desktop.session_bridge import SessionBridge
from desktop.widgets.dataframe_model import DataFrameModel
from desktop.widgets.table_index_header import auto_fit_index_header
from desktop.widgets.resizable_table import apply_table_defaults, fit_columns_to_content
from desktop.workers import ImportWorker, DatabaseLoadWorker, DatasetComposeWorker
from desktop.pages.column_classifier_panel import ColumnClassifierPanel
from desktop.pages.descriptive_overview_panel import DescriptiveOverviewPanel
from desktop.pages.column_manager_panel import ColumnManagerPanel
from desktop.pages.metrics_panel import MetricsPanel
from desktop.pages.data_cleaner_panel import DataCleanerPanel
from desktop.pages.dtype_transformer_panel import DtypeTransformerPanel
from desktop.pages.excel_loader_panel import ExcelLoaderPanel
from desktop.widgets.applied_steps_panel import AppliedStepsPanel
from services.column_roles import resolve_roles, value_sig_map

log = logging.getLogger(__name__)


class _CloudFileReadWorker(QThread):
    """Load a downloaded cloud-cached file off the Qt main thread (preserving sheet_name)."""

    loaded = Signal(object, object, object)  # (pl.DataFrame, PolarsDataset, source_spec)
    failed = Signal(str)

    def __init__(self, file_path: str, *, sheet_name=None, parent=None) -> None:
        super().__init__(parent)
        self._file_path = str(file_path or "")
        self._sheet_name = sheet_name

    def run(self) -> None:
        try:
            from services.session_refresh_service import load_replacement_file
            df, polars_ds, new_spec = load_replacement_file(
                self._file_path, sheet_name=self._sheet_name
            )
            self.loaded.emit(df, polars_ds, new_spec)
        except Exception as exc:
            log.error("Cloud file read failed: %s", exc)
            self.failed.emit(str(exc))


class UploadPage(QWidget):
    """Upload & Transform page."""

    # Emitted when the user wants to navigate to the analysis page
    navigate_requested = Signal(str)

    # Emitted when column classification is confirmed, passes the classification dict
    classification_ready = Signal(dict)

    def __init__(self, bridge: SessionBridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge
        # Drop-in database connectors (plugins/*.py) register their kinds at
        # import time of this call. Best-effort: a broken add-on must never
        # block the upload page from loading.
        try:
            from services.connector_plugins import load_connector_plugins
            plugin_result = load_connector_plugins()
            if plugin_result.failures:
                log.warning("%d connector add-on(s) failed to load: %s",
                            len(plugin_result.failures),
                            [f for f, _ in plugin_result.failures])
        except Exception:
            log.exception("connector plugin discovery failed")
        self._model = DataFrameModel()
        self._current_file: Optional[str] = None

        # Debounce timers: search-across-all-columns and per-column filters
        # both scan the full DataFrame (149k+ rows is common), so running
        # that on every keystroke is what makes typing feel laggy. A short
        # delay after the user stops typing avoids a full scan per
        # character while still feeling immediate once they pause.
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(200)
        self._search_timer.timeout.connect(self._run_search)
        self._pending_search_text = ""

        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(200)
        self._filter_timer.timeout.connect(self._run_filters)

        self._build_ui()
        self._connect_signals()

        # If a DataFrame is already loaded, show it -- through the preview
        # path, not straight into the model. The combo already reads
        # "Top 10", so pushing the raw frame rendered all 149,116 rows
        # behind a "Top 10" label: the very mismatch the compact-index
        # work is about. _on_preview_mode slices the frame AND re-fits the
        # gutter, so the two can never disagree.
        self._switching_model_table = False
        if self.bridge.df is not None:
            self._on_preview_mode()
            self._update_preview_label()
            self._auto_fit_index_width()
        self._sync_model_bar(getattr(self.bridge, "data_model", None))

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(12)

        # -- Header --
        header = QHBoxLayout()
        title_wrap, _title_lbl = make_icon_title(
            "nav.upload", "Data Studio", icon_size=30, title_class="pageTitle"
        )
        header.addWidget(title_wrap)
        header.addStretch()

        self.btn_import = QPushButton("Import")
        _ico_imp = get_icon("nav.upload")
        if not _ico_imp.isNull():
            self.btn_import.setIcon(_ico_imp)
            self.btn_import.setIconSize(QSize(20, 20))
        self.btn_import.setProperty("kind", "primary")
        self.btn_import.setToolTip(
            "Import a dataset from your local computer or a connected cloud drive "
            "(Google Drive, OneDrive, SharePoint)."
        )
        header.addWidget(self.btn_import)
        self.btn_combine = QPushButton("Unify")
        _ico_unify = get_icon("data.unify")
        if not _ico_unify.isNull():
            self.btn_combine.setIcon(_ico_unify)
            self.btn_combine.setIconSize(QSize(20, 20))
        self.btn_combine.setProperty("kind", "secondary")
        self.btn_combine.setToolTip(
            "Unify, append, or join multiple CSV, Parquet, or Excel datasets offline."
        )
        header.addWidget(self.btn_combine)
        self.btn_new_table = QPushButton("New Table")
        _ico_new_tbl = get_icon("analysis.data_table")
        if not _ico_new_tbl.isNull():
            self.btn_new_table.setIcon(_ico_new_tbl)
            self.btn_new_table.setIconSize(QSize(20, 20))
        self.btn_new_table.setProperty("kind", "secondary")
        self.btn_new_table.setToolTip(
            "Create a new derived/calculated table (Summarize & Score, Distinct, Filter & Formula, Join/Union, Calendar, or SQL) from the current dataset or relational model."
        )
        header.addWidget(self.btn_new_table)
        self.btn_db = QPushButton("Database")
        _ico_db = get_icon("data.database")
        if not _ico_db.isNull():
            self.btn_db.setIcon(_ico_db)
            self.btn_db.setIconSize(QSize(20, 20))
        self.btn_db.setProperty("kind", "secondary")
        self.btn_db.setToolTip(
            "Load a table or SQL query from a database (PostgreSQL built in).\n"
            "A row limit is applied server-side, so an exploratory load\n"
            "cannot materialise an entire production table.")
        header.addWidget(self.btn_db)
        root.addLayout(header)

        # -- File info + Cloud Sync bar --
        file_info_row = QHBoxLayout()
        file_info_row.setSpacing(10)
        self.lbl_file = QLabel("No file loaded")
        self.lbl_file.setProperty("class", "muted")
        file_info_row.addWidget(self.lbl_file, stretch=1)

        self.lbl_cloud_status = QLabel("")
        self.lbl_cloud_status.setProperty("class", "muted")
        self.lbl_cloud_status.setVisible(False)
        file_info_row.addWidget(self.lbl_cloud_status)

        self.btn_apply_cloud_update = QPushButton("⚡ Apply Update")
        self.btn_apply_cloud_update.setProperty("kind", "success")
        self.btn_apply_cloud_update.setToolTip(
            "Remote cloud file changed (Notify Mode for large datasets). Click to download and refresh."
        )
        self.btn_apply_cloud_update.setVisible(False)
        self.btn_apply_cloud_update.clicked.connect(self._on_sync_now)
        file_info_row.addWidget(self.btn_apply_cloud_update)

        self.cmb_auto_sync = QComboBox()
        self.cmb_auto_sync.addItem("Auto-Sync: Off", 0)
        self.cmb_auto_sync.addItem("Auto-Sync: 30s", 30)
        self.cmb_auto_sync.addItem("Auto-Sync: 60s", 60)
        self.cmb_auto_sync.addItem("Auto-Sync: 5m", 300)
        self.cmb_auto_sync.setToolTip(
            "Poll lightweight remote file metadata in the background.\n"
            "Pauses when minimized; switches to Notify Mode for large datasets (>25 MB or >250k rows)."
        )
        self.cmb_auto_sync.setVisible(False)
        self.cmb_auto_sync.currentIndexChanged.connect(self._on_auto_sync_changed)
        file_info_row.addWidget(self.cmb_auto_sync)

        self.btn_sync_now = QPushButton("Sync Now")
        _ico_sync = get_icon("vault.sync")
        if not _ico_sync.isNull():
            self.btn_sync_now.setIcon(_ico_sync)
            self.btn_sync_now.setIconSize(QSize(20, 20))
        self.btn_sync_now.setProperty("kind", "secondary")
        self.btn_sync_now.setToolTip("Check the connected cloud file for updates and re-sync if changed")
        self.btn_sync_now.setVisible(False)
        self.btn_sync_now.clicked.connect(self._on_sync_now)
        file_info_row.addWidget(self.btn_sync_now)
        root.addLayout(file_info_row)

        self._active_cloud_ref = None
        self._active_compose_cloud_spec = None
        self._cloud_sync_worker = None
        self._auto_sync_ctrl = None

        # -- Progress bar (hidden until import) --
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.setVisible(False)
        root.addWidget(self.progress)

        # -- Preview controls --
        controls = QHBoxLayout()
        controls.setSpacing(8)

        self.cmb_filter_col = QComboBox()
        self.cmb_filter_col.addItem("All columns")
        self.cmb_filter_col.setMaximumWidth(200)
        self.cmb_filter_col.setToolTip("Choose 'All columns' for universal search or pick one column to filter")
        controls.addWidget(self.cmb_filter_col)

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("🔍 Search or filter rows…")
        self.search_box.setClearButtonEnabled(True)

        controls.addWidget(self.search_box, stretch=1)

        self.preview_mode = QComboBox()
        self.preview_mode.addItems(["Top 10", "Bottom 10", "Random 10", "All rows"])

        controls.addWidget(self.preview_mode)

        self.btn_go_analysis = QPushButton("Go to Analysis →")
        _ico_ana = get_icon("nav.analysis")
        if not _ico_ana.isNull():
            self.btn_go_analysis.setIcon(_ico_ana)
            self.btn_go_analysis.setIconSize(QSize(20, 20))
        self.btn_go_analysis.setProperty("kind", "success")
        self.btn_go_analysis.setEnabled(False)
        controls.addWidget(self.btn_go_analysis)

        self.btn_save_csv = QPushButton("Save CSV")
        _ico_save = get_icon("vault.save")
        if not _ico_save.isNull():
            self.btn_save_csv.setIcon(_ico_save)
            self.btn_save_csv.setIconSize(QSize(20, 20))
        self.btn_save_csv.setProperty("kind", "primary")
        self.btn_save_csv.setEnabled(False)
        self.btn_save_csv.clicked.connect(self._on_save_csv)
        controls.addWidget(self.btn_save_csv)

        self.btn_clear_data = QPushButton("Clear Data")
        _ico_clr = get_icon("hub.session_delete")
        if not _ico_clr.isNull():
            self.btn_clear_data.setIcon(_ico_clr)
            self.btn_clear_data.setIconSize(QSize(20, 20))
        self.btn_clear_data.setProperty("kind", "danger")
        self.btn_clear_data.setEnabled(False)
        self.btn_clear_data.setToolTip("Remove the currently loaded dataset and reset to a fresh state")
        self.btn_clear_data.clicked.connect(self._on_clear_data)
        controls.addWidget(self.btn_clear_data)

        root.addLayout(controls)

        # -- Relationship Model active table switcher (visible only when a model is loaded) --
        self.model_bar = QFrame()
        self.model_bar.setObjectName("modelSwitcherBar")
        mb_lay = QHBoxLayout(self.model_bar)
        mb_lay.setContentsMargins(10, 6, 10, 6)
        mb_lay.setSpacing(10)
        lbl_m = QLabel("🧩 Relationship Model — Inspect / Clean Table:")
        lbl_m.setStyleSheet("font-weight: 600;")
        mb_lay.addWidget(lbl_m)
        self.cmb_model_table = QComboBox()
        self.cmb_model_table.setMinimumWidth(260)
        mb_lay.addWidget(self.cmb_model_table)
        self.lbl_model_meta = QLabel("")
        self.lbl_model_meta.setProperty("class", "faint")
        self.lbl_model_meta.setStyleSheet("font-size: 12px;")
        mb_lay.addWidget(self.lbl_model_meta)
        mb_lay.addStretch()
        self.btn_edit_derived = QPushButton("Edit Definition")
        _ico_der_edit = get_icon("analysis.data_table")
        if not _ico_der_edit.isNull():
            self.btn_edit_derived.setIcon(_ico_der_edit)
            self.btn_edit_derived.setIconSize(QSize(16, 16))
        self.btn_edit_derived.setProperty("kind", "ghost")
        self.btn_edit_derived.setToolTip("Edit the recipe/formulas of this derived table and recompute.")
        self.btn_edit_derived.clicked.connect(self._on_edit_derived_table)
        self.btn_edit_derived.setVisible(False)
        mb_lay.addWidget(self.btn_edit_derived)
        self.btn_edit_relationships = QPushButton("Edit Relationships")
        _ico_rel_edit = get_icon("hub.session_rename")
        if not _ico_rel_edit.isNull():
            self.btn_edit_relationships.setIcon(_ico_rel_edit)
            self.btn_edit_relationships.setIconSize(QSize(16, 16))
        self.btn_edit_relationships.setProperty("kind", "ghost")
        self.btn_edit_relationships.setToolTip("Re-open the Relationship Model canvas to edit links, keys, or add tables.")
        self.btn_edit_relationships.clicked.connect(self._on_edit_relationships)
        mb_lay.addWidget(self.btn_edit_relationships)
        self.model_bar.setVisible(False)
        root.addWidget(self.model_bar)

        # -- Stats label --
        self.lbl_stats = QLabel("")
        self.lbl_stats.setProperty("class", "faint")
        self.lbl_stats.setStyleSheet("font-size: 12px;")
        root.addWidget(self.lbl_stats)

        self._filter_inputs = []
        self.cmb_filter_col.currentTextChanged.connect(lambda _t: self._run_search())

        # -- Table view --
        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(True)
        apply_table_defaults(self.table)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.verticalHeader().setDefaultAlignment(Qt.AlignCenter)
        self.table.verticalHeader().setMinimumSectionSize(22)
        self.table.verticalHeader().setFixedWidth(36)
        self._auto_fit_index_width()

        # -- Transform Tools Tabs (hidden until data loaded) --
        self._transform_tabs = QTabWidget()
        self._transform_tabs.setIconSize(QSize(18, 18))


        # Column Classification tab -- goes first since classifying column
        # types is the natural first step after import, before cleaning
        # or managing columns. Previously this panel was added directly to
        # the page's root layout below the splitter, as its own full-width
        # container -- that's why it always took a large fixed block of
        # space regardless of which other tab was active. It now lives
        # inside the same tab bar as the other transform tools, matching
        # how Column Manager/Data Cleaner/etc. already behave.
        self._classifier_panel = ColumnClassifierPanel(self.bridge)
        self._classifier_panel.classification_confirmed.connect(self._on_classification_confirmed)
        self._transform_tabs.addTab(self._classifier_panel, get_icon("studio.column_classification"), "Column Classification")

        # Descriptive Overview tab -- sits between Column Classification and Column Manager
        # so users can inspect full summary statistics before cleaning/transformation.
        self._descriptive_overview_panel = DescriptiveOverviewPanel(self.bridge)
        self._classifier_panel.classification_changed.connect(
            self._descriptive_overview_panel.set_classification
        )
        self._transform_tabs.addTab(
            self._descriptive_overview_panel,
            get_icon("studio.descriptive_overview"),
            "Descriptive Overview",
        )

        # Column Manager tab
        self._column_manager_panel = ColumnManagerPanel(self.bridge)
        self._column_manager_panel.operation_applied.connect(self._on_operation_applied)
        self._column_manager_panel.settings_width_changed.connect(
            lambda w: self._sync_transform_settings_width(self._column_manager_panel, w)
        )
        self._transform_tabs.addTab(self._column_manager_panel, get_icon("studio.column_manager"), "Column Manager")

        # Semantic Metrics Studio tab
        self._metrics_panel = MetricsPanel(self.bridge)
        self._metrics_panel.metric_changed.connect(self._on_operation_applied)
        self._transform_tabs.addTab(self._metrics_panel, get_icon("studio.metrics"), "Metrics")

        # Data Cleaner tab
        self._data_cleaner_panel = DataCleanerPanel(self.bridge)
        self._data_cleaner_panel.operation_applied.connect(self._on_operation_applied)
        self._data_cleaner_panel.settings_width_changed.connect(
            lambda w: self._sync_transform_settings_width(self._data_cleaner_panel, w)
        )
        self._transform_tabs.addTab(self._data_cleaner_panel, get_icon("studio.data_cleaner"), "Data Cleaner")

        # Dtype Transformer tab
        self._dtype_transformer_panel = DtypeTransformerPanel(self.bridge)
        self._dtype_transformer_panel.operation_applied.connect(self._on_operation_applied)
        self._dtype_transformer_panel.settings_width_changed.connect(
            lambda w: self._sync_transform_settings_width(self._dtype_transformer_panel, w)
        )
        self._transform_tabs.addTab(self._dtype_transformer_panel, get_icon("studio.dtype_transformer"), "Dtype Transformer")

        # Excel Loader tab (hidden for CSV files)
        self._excel_loader_panel = ExcelLoaderPanel(self.bridge)
        self._excel_loader_panel.sheet_selected.connect(self._on_excel_sheet_selected)
        self._excel_loader_panel.merged_table_ready.connect(self._on_excel_merged_ready)
        self._excel_loader_panel.settings_width_changed.connect(
            lambda w: self._sync_transform_settings_width(self._excel_loader_panel, w)
        )
        self._transform_tabs.addTab(self._excel_loader_panel, get_icon("studio.excel_sheets"), "Excel Sheets")

        # Applied Steps timeline & Undo/Redo / JSON Recipe tab
        self._applied_steps_panel = AppliedStepsPanel(self.bridge)
        self._applied_steps_panel.status_message.connect(self._on_operation_applied)
        self._transform_tabs.addTab(self._applied_steps_panel, get_icon("studio.applied_steps"), "Applied Steps")

        # -- Splitter for resizable table / transform area --
        # Both panes live in the SAME splitter so a real drag handle appears
        # between them (a splitter with only one child renders no usable handle).
        splitter = QSplitter(Qt.Vertical)
        splitter.setHandleWidth(6)
        splitter.addWidget(self.table)

        # Wrap the transform-tools tab widget in a QScrollArea rather than
        # adding it to the splitter directly. A bare QTabWidget's
        # minimumSizeHint is the SUM of every stacked control in whichever
        # sub-tab is tallest (Data Cleaner's Validate tab alone easily
        # reaches 400+px once its label/combo/pattern-field/checkbox/
        # preview-table are all stacked) -- and that floor applies to the
        # whole splitter pane even when a much smaller tab like "Add
        # Column" is the one actually visible. A resizable QScrollArea
        # reports a small, mostly-fixed minimum (just enough for its own
        # chrome) independent of its content's natural size, and scrolls
        # the content instead of forcing the pane to stay tall. This is
        # the same technique already used for the Dashboard page's left
        # control panel.
        self._transform_scroll = QScrollArea()
        self._transform_scroll.setWidgetResizable(True)
        self._transform_scroll.setWidget(self._transform_tabs)
        self._transform_scroll.setVisible(False)
        splitter.addWidget(self._transform_scroll)

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setChildrenCollapsible(False)
        self.table.setMinimumHeight(100)
        self._transform_scroll.setMinimumHeight(48)
        splitter.setSizes([334, 420])
        self._main_splitter = splitter
        self._user_resized_splitter = False
        splitter.splitterMoved.connect(self._on_main_splitter_moved)
        root.addWidget(splitter, stretch=1)

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        """Connect signals."""
        self.btn_import.clicked.connect(self._on_import)
        self.btn_combine.clicked.connect(self._on_combine_datasets)
        self.btn_new_table.clicked.connect(self._on_new_table)
        self.btn_db.clicked.connect(self._on_db_import)
        self.btn_go_analysis.clicked.connect(self._on_go_analysis)
        self.preview_mode.currentIndexChanged.connect(self._on_preview_mode)
        self.search_box.textChanged.connect(self._on_search)
        self.bridge.df_changed.connect(self._on_df_changed)
        self.classification_ready.connect(self._on_classification_ready)
        self.bridge.theme_changed.connect(self._on_theme_changed)
        if hasattr(self.bridge, "data_model_changed"):
            self.bridge.data_model_changed.connect(self._sync_model_bar)
        self.bridge.state_changed.connect(self._on_bridge_state_changed)
        self.cmb_model_table.currentIndexChanged.connect(self._on_model_table_selected)

    def _on_undo_pipeline(self) -> None:
        """Handle the undo pipeline event."""
        if hasattr(self.bridge, "undo_pipeline") and self.bridge.undo_pipeline():
            self._on_operation_applied("↩️ Undid last transformation step")

    def _on_redo_pipeline(self) -> None:
        """Handle the redo pipeline event."""
        if hasattr(self.bridge, "redo_pipeline") and self.bridge.redo_pipeline():
            self._on_operation_applied("↪️ Redid transformation step")

    def _on_main_splitter_moved(self, _pos: int, _index: int) -> None:
        """Handle the main splitter moved event."""
        self._user_resized_splitter = True

    def resizeEvent(self, event) -> None:  # noqa: N802
        """Handle widget resize adjustments."""
        super().resizeEvent(event)
        if not getattr(self, "_user_resized_splitter", False) and getattr(self, "_transform_scroll", None) is not None:
            if self._transform_scroll.isVisible():
                QTimer.singleShot(0, self._fit_table_splitter_to_preview)

    def _fit_table_splitter_to_preview(self) -> None:
        """Size the top preview table snugly to visible rows so there is no dead gap."""
        splitter = getattr(self, "_main_splitter", None)
        if splitter is None or getattr(self, "_user_resized_splitter", False):
            return
        if not self._transform_scroll.isVisible():
            return
        total_h = splitter.height()
        if total_h <= 0:
            return
        mode = self.preview_mode.currentText() if hasattr(self, "preview_mode") else "Top 10"
        row_cnt = self._model.rowCount()
        if mode == "All rows" and row_cnt > 12:
            top_h = max(260, int(total_h * 0.52))
        else:
            header_h = self.table.horizontalHeader().height() or 32
            visible_rows = min(max(row_cnt, 1), 10)
            rows_h = sum(
                (self.table.rowHeight(r) or self.table.verticalHeader().defaultSectionSize() or 28)
                for r in range(visible_rows)
            )
            hbar = self.table.horizontalScrollBar()
            hbar_h = (hbar.sizeHint().height() or 14) if (hbar is not None and hbar.maximum() > 0) else 0
            # Exact table content height: header + actual row heights + horizontal scrollbar (if needed) + 2px border
            top_h = max(120, min(int(total_h * 0.50), header_h + rows_h + hbar_h + 2))
        bot_h = max(220, total_h - top_h)
        splitter.blockSignals(True)
        try:
            splitter.setSizes([top_h, bot_h])
        finally:
            splitter.blockSignals(False)

    def _sync_transform_settings_width(self, source_panel, width: int) -> None:
        """Keep the settings vs preview split width synchronized across all transform tabs."""
        for panel in (
            self._excel_loader_panel,
            self._column_manager_panel,
            self._data_cleaner_panel,
            self._dtype_transformer_panel,
        ):
            if panel is not None and panel is not source_panel and hasattr(panel, "set_settings_width"):
                panel.set_settings_width(width)

    def _on_theme_changed(self, _mode: str) -> None:
        """Re-resolve model header colors + repolish the view after a
        dark/light toggle (the global QSS is palette-driven and updates
        itself; only model-provided colors need an explicit reset)."""
        self._model.on_theme_changed()

    # -- Slots ---------------------------------------------------------------

    def _on_import(self) -> None:
        """Open unified Import Source dialog (Local File or Cloud Drive)."""
        from desktop.widgets.cloud_import_dialog import ImportSourceDialog

        dlg = ImportSourceDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        if dlg.choice == "local":
            self._on_import_local()
        elif dlg.choice == "cloud" and dlg.local_cache_path:
            self._start_file_import(dlg.local_cache_path, cloud_ref=dlg.cloud_ref)

    def _on_import_local(self) -> None:
        """Open the native local file picker for CSV/Parquet/Excel."""
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Import Dataset",
            str(Path.home()),
            "Data Files (*.csv *.parquet *.pq *.xlsx *.xls);;CSV Files (*.csv);;Parquet Files (*.parquet *.pq);;Excel Files (*.xlsx *.xls)",
        )
        if not file_path:
            return
        self._start_file_import(file_path, cloud_ref=None)

    def _start_file_import(self, file_path: str, *, cloud_ref=None) -> None:
        """Load a local or cloud-cached file via the background ImportWorker."""
        self._current_file = file_path
        self._active_cloud_ref = cloud_ref
        self._active_compose_cloud_spec = None
        self.progress.setVisible(True)
        self.progress.setValue(10)
        self.btn_import.setEnabled(False)
        self.btn_sync_now.setEnabled(False)
        label = cloud_ref.effective_filename() if cloud_ref is not None else Path(file_path).name
        self.lbl_file.setText(f"Importing {label}…")

        self._import_worker = ImportWorker(file_path, self)
        self._import_worker.finished_ok.connect(self._on_import_finished)
        self._import_worker.polars_ready.connect(self.bridge.set_polars_dataset)
        self._import_worker.failed.connect(self._on_import_failed)
        self._import_worker.start()

    def _on_import_finished(self, df: pl.DataFrame) -> None:
        """Handle successful import from the worker thread."""
        if hasattr(self.bridge, "set_data_model") and self.bridge.data_model is not None:
            self.bridge.set_data_model(None)
        path = Path(self._current_file or "")
        suffix = path.suffix.lower()
        cloud_ref = getattr(self, "_active_cloud_ref", None)
        display_name = cloud_ref.effective_filename() if cloud_ref is not None else (path.name or "dataset")
        try:
            signature = (
                f"cloud:{cloud_ref.provider}:{cloud_ref.file_id}"
                if cloud_ref is not None
                else f"{path.name}:{path.stat().st_size}"
            )
        except OSError:
            signature = display_name
        from services.session_refresh_service import (
            infer_format_from_name,
            redact_source_spec,
        )
        try:
            resolved_path = str(path.expanduser().resolve()) if str(path) else ""
        except OSError:
            resolved_path = str(path)
        raw_spec = {
            "kind": "cloud" if cloud_ref is not None else "file",
            "format": infer_format_from_name(display_name),
            "file_name": display_name,
            "label": display_name,
            "source_path": resolved_path,
        }
        if cloud_ref is not None:
            raw_spec["cloud_ref"] = cloud_ref.to_dict()
        source_spec = redact_source_spec(raw_spec, df=df)
        self._ingest_loaded(
            df, source_name=display_name,
            signature=signature,
            is_excel=suffix in (".xlsx", ".xls"),
            display=display_name,
            source_spec=source_spec,
        )
        if cloud_ref is not None and getattr(self, "_auto_sync_ctrl", None) is not None:
            _ref_key = f"{getattr(cloud_ref, 'provider', '')}:{getattr(cloud_ref, 'file_id', '')}"
            if getattr(self, "_auto_sync_opted_in_key", None) == _ref_key:
                _interval = int(self.cmb_auto_sync.currentData() or 0)
                if _interval > 0:
                    try:
                        self._auto_sync_ctrl.configure(cloud_ref, interval_sec=_interval, row_count=int(getattr(df, 'height', 0) or 0))
                    except Exception:
                        pass
        self._update_cloud_sync_bar(cloud_ref, synced_note="Synced just now")

    def _ensure_auto_sync_ctrl(self):
        """Ensure auto sync ctrl."""
        if self._auto_sync_ctrl is None:
            from services.cloud_connectors.sync_engine import CloudAutoSyncController

            ctrl = CloudAutoSyncController(self)
            ctrl.status_updated.connect(self._on_auto_sync_status)
            ctrl.auto_apply_requested.connect(self._on_auto_sync_apply)
            ctrl.update_available.connect(self._on_auto_sync_notify)
            ctrl.auth_required.connect(self._on_auto_sync_auth_required)
            self._auto_sync_ctrl = ctrl
        return self._auto_sync_ctrl

    def cancel_workers(self) -> None:
        """Cancel/retire background workers owned by UploadPage and its sub-panels."""
        self.stop_cloud_sync()
        mp = getattr(self, "_metrics_panel", None)
        if mp is not None and hasattr(mp, "cancel_workers"):
            try:
                mp.cancel_workers()
            except Exception:
                pass
        from desktop.workers import retire_worker
        for panel_attr in (
            "_descriptive_overview_panel",
            "_data_cleaner_panel",
            "_column_manager_panel",
            "_dtype_transformer_panel",
            "_excel_loader_panel",
        ):
            panel = getattr(self, panel_attr, None)
            if panel is None:
                continue
            if hasattr(panel, "cancel_workers"):
                try:
                    panel.cancel_workers()
                except Exception:
                    pass
            for w_attr in ("_worker", "_merge_worker"):
                w = getattr(panel, w_attr, None)
                if w is not None:
                    setattr(panel, w_attr, None)
                    try:
                        retire_worker(w)
                    except Exception:
                        pass

    def stop_cloud_sync(self) -> None:
        """Cleanly stop any active Auto-Sync timer and background probe/sync worker."""
        if getattr(self, "_auto_sync_ctrl", None) is not None:
            self._auto_sync_ctrl.stop()
            if hasattr(self._auto_sync_ctrl, "wait_retiring_workers"):
                self._auto_sync_ctrl.wait_retiring_workers(1500)
        w = getattr(self, "_cloud_sync_worker", None)
        self._cloud_sync_worker = None
        if w is not None:
            try:
                if hasattr(w, "request_cancel"):
                    w.request_cancel()
                if w.isRunning():
                    retiring = getattr(self, "_retiring_workers", None)
                    if retiring is None:
                        retiring = []
                        self._retiring_workers = retiring
                    retiring.append(w)
                    w.finished.connect(lambda wk=w, lst=retiring: lst.remove(wk) if wk in lst else None)
                    w.finished.connect(w.deleteLater)
                else:
                    w.deleteLater()
            except RuntimeError:
                pass

    def _compose_cloud_label(self, compose_spec: Optional[dict]) -> str:
        """Perform compose cloud label."""
        cs = (compose_spec or {}).get("cloud_sources") or {}
        if not isinstance(cs, dict) or not cs:
            return "Cloud"
        prov_map = {
            "gdrive": "Google Drive",
            "onedrive": "OneDrive",
            "sharepoint": "SharePoint",
        }
        provs: list[str] = []
        for raw_ref in cs.values():
            if isinstance(raw_ref, dict):
                pl = prov_map.get(str(raw_ref.get("provider") or ""), "Cloud")
                if pl not in provs:
                    provs.append(pl)
        n = len(cs)
        prov_str = ", ".join(provs) if provs else "Cloud"
        return f"{prov_str} ({n} file{'s' if n != 1 else ''})"

    def _update_cloud_sync_bar(
        self,
        cloud_ref,
        *,
        synced_note: str = "",
        compose_spec: Optional[dict] = None,
    ) -> None:
        """Update cloud sync bar."""
        if cloud_ref is None:
            self._auto_sync_opted_in_key = None
            if isinstance(compose_spec, dict) and compose_spec.get("cloud_sources"):
                if getattr(self, "_auto_sync_ctrl", None) is not None:
                    self._auto_sync_ctrl.stop()
                lbl = self._compose_cloud_label(compose_spec)
                suffix = f" · {synced_note}" if synced_note else ""
                self.lbl_cloud_status.setText(f"☁️ {lbl}{suffix}")
                self.lbl_cloud_status.setVisible(True)
                self.btn_sync_now.setVisible(True)
                self.btn_sync_now.setEnabled(True)
                self.cmb_auto_sync.setVisible(False)
                self.btn_apply_cloud_update.setVisible(False)
                return
            self.lbl_cloud_status.setVisible(False)
            self.btn_sync_now.setVisible(False)
            self.cmb_auto_sync.setVisible(False)
            self.btn_apply_cloud_update.setVisible(False)
            if getattr(self, "_auto_sync_ctrl", None) is not None:
                self._auto_sync_ctrl.stop()
            return
        prov_label = {
            "gdrive": "Google Drive",
            "onedrive": "OneDrive",
            "sharepoint": "SharePoint",
        }.get(getattr(cloud_ref, "provider", ""), "Cloud")
        suffix = f" · {synced_note}" if synced_note else ""
        self.lbl_cloud_status.setText(f"☁️ {prov_label}{suffix}")
        self.lbl_cloud_status.setVisible(True)
        self.btn_sync_now.setVisible(True)
        self.btn_sync_now.setEnabled(True)
        self.cmb_auto_sync.setVisible(True)
        self.btn_apply_cloud_update.setVisible(False)

        # Security / offline-first default: restored or newly loaded sessions
        # always start with Auto-Sync OFF (0) so opening a saved or shared
        # session never triggers unsolicited outbound polling. Keep polling
        # active only if the user explicitly opted in for this file in the
        # current live session.
        ref_key = f"{getattr(cloud_ref, 'provider', '')}:{getattr(cloud_ref, 'file_id', '')}"
        if getattr(self, "_auto_sync_opted_in_key", None) != ref_key:
            off_idx = self.cmb_auto_sync.findData(0)
            if off_idx >= 0 and self.cmb_auto_sync.currentIndex() != off_idx:
                with block_signals(self.cmb_auto_sync):
                    self.cmb_auto_sync.setCurrentIndex(off_idx)
            if getattr(self, "_auto_sync_ctrl", None) is not None:
                self._auto_sync_ctrl.stop()

    def _on_auto_sync_changed(self, _index: int) -> None:
        """Handle the auto sync changed event."""
        cloud_ref = getattr(self, "_active_cloud_ref", None)
        if cloud_ref is None:
            return
        interval = int(self.cmb_auto_sync.currentData() or 0)
        if isinstance(getattr(cloud_ref, "extra", None), dict):
            cloud_ref.extra["auto_sync_interval"] = interval
        # Persist preference into active source_spec so saved sessions remember it
        src_spec = self.bridge.get("source_spec")
        if isinstance(src_spec, dict) and isinstance(src_spec.get("cloud_ref"), dict):
            src_spec["cloud_ref"] = cloud_ref.to_dict()
            self.bridge.set("source_spec", src_spec)
        row_count = int(getattr(self.bridge.df, "height", 0) or 0) if self.bridge.df is not None else 0
        ref_key = f"{getattr(cloud_ref, 'provider', '')}:{getattr(cloud_ref, 'file_id', '')}"
        ctrl = self._ensure_auto_sync_ctrl()
        if interval > 0:
            self._auto_sync_opted_in_key = ref_key
            ctrl.configure(cloud_ref, interval_sec=interval, row_count=row_count)
            self._on_auto_sync_status(f"Auto-Sync every {interval}s")
        else:
            self._auto_sync_opted_in_key = None
            ctrl.stop()
            self._on_auto_sync_status("Auto-Sync off")

    def _on_auto_sync_status(self, note: str) -> None:
        """Handle the auto sync status event."""
        cloud_ref = getattr(self, "_active_cloud_ref", None)
        if cloud_ref is None:
            return
        prov_label = {
            "gdrive": "Google Drive",
            "onedrive": "OneDrive",
            "sharepoint": "SharePoint",
        }.get(getattr(cloud_ref, "provider", ""), "Cloud")
        self.lbl_cloud_status.setText(f"☁️ {prov_label} · {note}")

    def _on_auto_sync_apply(self, _ref) -> None:
        """Handle the auto sync apply event."""
        if getattr(self, "_cloud_sync_worker", None) is None:
            self._on_sync_now(interactive=False)

    def _on_auto_sync_notify(self, _ref) -> None:
        """Handle the auto sync notify event."""
        self.btn_apply_cloud_update.setVisible(True)

    def _on_auto_sync_auth_required(self, _msg: str) -> None:
        """Handle the auto sync auth required event."""
        with block_signals(self.cmb_auto_sync):
            self.cmb_auto_sync.setCurrentIndex(0)

    def _on_sync_now(self, _checked: bool = False, *, interactive: bool = True) -> None:
        """Manually check connected cloud file(s) for changes and refresh if updated."""
        cloud_ref = getattr(self, "_active_cloud_ref", None)
        compose_cloud = getattr(self, "_active_compose_cloud_spec", None)
        if cloud_ref is None and isinstance(compose_cloud, dict) and compose_cloud.get("cloud_sources"):
            self._on_sync_compose_cloud(compose_cloud, interactive=interactive)
            return
        if cloud_ref is None:
            return
        from desktop.widgets.cloud_import_dialog import CloudSyncWorker

        self.btn_apply_cloud_update.setVisible(False)
        self.btn_sync_now.setEnabled(False)
        self.btn_import.setEnabled(False)
        if getattr(self, "_auto_sync_ctrl", None) is not None:
            self._auto_sync_ctrl.set_busy(True)
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.lbl_cloud_status.setText("☁️ Checking for updates…")

        worker = CloudSyncWorker(cloud_ref, interactive=interactive, parent=None)
        worker.status_changed.connect(lambda msg: self.lbl_cloud_status.setText(f"☁️ {msg}"))
        worker.progress_changed.connect(
            lambda pct: (
                self.progress.setRange(0, 0)
                if pct < 0
                else (self.progress.setRange(0, 100), self.progress.setValue(pct))
            )
        )
        worker.up_to_date.connect(self._on_cloud_sync_up_to_date)
        worker.downloaded.connect(self._on_cloud_sync_downloaded)
        worker.failed.connect(self._on_cloud_sync_failed)
        self._cloud_sync_worker = worker
        worker.start()

    def _finish_cloud_sync_worker(self) -> None:
        """Perform finish cloud sync worker."""
        w = getattr(self, "_cloud_sync_worker", None)
        self._cloud_sync_worker = None
        if getattr(self, "_auto_sync_ctrl", None) is not None:
            self._auto_sync_ctrl.set_busy(False)
        if w is not None:
            try:
                if w.isRunning():
                    retiring = getattr(self, "_retiring_cloud_workers", None)
                    if retiring is None:
                        retiring = []
                        self._retiring_cloud_workers = retiring
                    retiring.append(w)
                    def _drop_w(tw=w) -> None:
                        try:
                            retiring.remove(tw)
                        except ValueError:
                            pass
                        try:
                            tw.deleteLater()
                        except RuntimeError:
                            pass
                    w.finished.connect(_drop_w)
                    if not w.isRunning():
                        _drop_w()
                else:
                    w.deleteLater()
            except RuntimeError:
                pass

    def _on_cloud_sync_up_to_date(self, cloud_ref) -> None:
        """Handle the cloud sync up to date event."""
        from datetime import datetime

        self._finish_cloud_sync_worker()
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        self.btn_import.setEnabled(True)
        self.btn_sync_now.setEnabled(True)
        stamp = datetime.now().strftime("%H:%M")
        self._update_cloud_sync_bar(cloud_ref, synced_note=f"Up to date ({stamp})")

    def _on_cloud_sync_downloaded(self, cloud_ref, local_path: str) -> None:
        """Non-destructive in-place refresh for a synced single cloud file."""
        self._finish_cloud_sync_worker()
        existing_spec = dict(self.bridge.get("source_spec") or {}) if isinstance(self.bridge.get("source_spec"), dict) else {}
        sheet_name = existing_spec.get("sheet_name")
        self._pending_sync_cloud_ref = cloud_ref
        self._pending_sync_local_path = local_path
        self._pending_sync_sheet_name = sheet_name
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.lbl_cloud_status.setText("☁️ Refreshing dataset in place…")

        reader = _CloudFileReadWorker(local_path, sheet_name=sheet_name, parent=self)
        reader.loaded.connect(self._on_cloud_sync_frame_loaded)
        reader.failed.connect(self._on_cloud_sync_failed)
        reader.finished.connect(reader.deleteLater)
        self._cloud_read_worker = reader
        reader.start()

    def _on_cloud_sync_frame_loaded(self, df: pl.DataFrame, polars_ds, new_spec: dict) -> None:
        """Apply refreshed cloud frame in place, preserving model, pipeline, sheet_name & semantic catalog."""
        from datetime import datetime
        from services.session_refresh_service import infer_format_from_name, redact_source_spec

        cloud_ref = getattr(self, "_pending_sync_cloud_ref", None) or getattr(self, "_active_cloud_ref", None)
        local_path = str(getattr(self, "_pending_sync_local_path", "") or "")
        sheet_name = getattr(self, "_pending_sync_sheet_name", None)
        existing_spec = dict(self.bridge.get("source_spec") or {}) if isinstance(self.bridge.get("source_spec"), dict) else {}
        saved_sem_cat = existing_spec.get("_semantic_catalog")

        display_name = (
            cloud_ref.effective_filename()
            if cloud_ref is not None
            else str(existing_spec.get("file_name") or Path(local_path).name or "dataset")
        )
        raw_spec = {
            **existing_spec,
            **(new_spec if isinstance(new_spec, dict) else {}),
            "kind": "cloud",
            "format": infer_format_from_name(display_name),
            "file_name": display_name,
            "label": display_name,
            "source_path": local_path or existing_spec.get("source_path", ""),
        }
        if sheet_name is not None:
            raw_spec["sheet_name"] = sheet_name
        if cloud_ref is not None:
            raw_spec["cloud_ref"] = cloud_ref.to_dict()
        updated_spec = redact_source_spec(raw_spec, df=df)
        if saved_sem_cat is not None:
            updated_spec["_semantic_catalog"] = saved_sem_cat

        self._current_file = local_path or self._current_file
        self._active_cloud_ref = cloud_ref
        self.bridge.set("source_spec", updated_spec)

        model = getattr(self.bridge, "data_model", None)
        out_df = df
        if model is not None and getattr(model, "tables", None):
            # Locate target table matching this cloud_ref (or fallback to active/default table)
            ref_fid = str(getattr(cloud_ref, "file_id", "") or "")
            target_tbl = ""
            if ref_fid:
                for tname, tmeta in model.tables.items():
                    tcref = getattr(tmeta, "cloud_ref", None)
                    if isinstance(tcref, dict) and str(tcref.get("file_id") or "") == ref_fid:
                        target_tbl = tname
                        break
            if not target_tbl:
                target_tbl = str(self.bridge.get("active_model_table") or model.default_table or "")
            if target_tbl and target_tbl in model.tables:
                self.bridge.pipeline.base_dfs[target_tbl] = df
                if target_tbl == model.default_table:
                    self.bridge.pipeline.base_df = df
                if self.bridge.pipeline.steps:
                    replayed, _errs = self.bridge.pipeline.replay(
                        df, data_model=model, active_table=target_tbl, target_table=target_tbl
                    )
                    if replayed is not None:
                        out_df = replayed
                model.set_frame(target_tbl, out_df)
                if cloud_ref is not None:
                    model.tables[target_tbl].cloud_ref = cloud_ref.to_dict()
                if local_path:
                    model.tables[target_tbl].source_path = local_path
                if sheet_name is not None:
                    model.tables[target_tbl].sheet_name = sheet_name
                try:
                    from services.derived_table_service import recompute_derived_tables
                    recompute_derived_tables(model)
                except Exception:
                    log.debug("recompute_derived_tables failed after cloud sync", exc_info=True)
                active_tbl = str(self.bridge.get("active_model_table") or model.default_table or "")
                active_df = model.get_frame(active_tbl) if active_tbl in model.tables else out_df
                if active_df is None:
                    active_df = out_df
                self.bridge.set_df(active_df, reset_pipeline=False)
                self.bridge.data_model_changed.emit(model)
                self.bridge.state_changed.emit("model_table_updated", target_tbl)
                self._sync_model_bar(model)
            else:
                self.bridge.set_df(out_df, reset_pipeline=False)
        else:
            self.bridge.pipeline.base_df = df
            if self.bridge.pipeline.steps:
                replayed, _errs = self.bridge.pipeline.replay(df)
                if replayed is not None:
                    out_df = replayed
            if polars_ds is not None and not self.bridge.pipeline.steps:
                self.bridge.set_polars_dataset(polars_ds)
            self.bridge.set_df(out_df, reset_pipeline=False)

        user_id = self.bridge.get("user_id")
        if user_id:
            self.bridge.save_df_snapshot_async(user_id)

        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        self.btn_import.setEnabled(True)
        self.btn_combine.setEnabled(True)
        self.btn_sync_now.setEnabled(True)
        self.lbl_file.setText(f"{display_name} — {out_df.shape[0]:,} rows × {out_df.shape[1]} columns")
        stamp = datetime.now().strftime("%H:%M")
        self._update_cloud_sync_bar(cloud_ref, synced_note=f"Synced ({stamp})")

    def _on_cloud_sync_failed(self, error: str) -> None:
        """Handle the cloud sync failed event."""
        self._finish_cloud_sync_worker()
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        self.btn_import.setEnabled(True)
        self.btn_combine.setEnabled(True)
        self.btn_sync_now.setEnabled(True)
        self._update_cloud_sync_bar(
            self._active_cloud_ref,
            synced_note="Sync failed",
            compose_spec=self._active_compose_cloud_spec,
        )
        QMessageBox.warning(self, "Cloud Sync Error", error)

    def _on_sync_compose_cloud(self, compose_spec: dict, *, interactive: bool = True) -> None:
        """Check all cloud sources in a composed Union/Join/Star Schema and re-compose if changed."""
        from desktop.widgets.cloud_import_dialog import MultiCloudSyncWorker

        self.btn_apply_cloud_update.setVisible(False)
        self.btn_sync_now.setEnabled(False)
        self.btn_import.setEnabled(False)
        self.btn_combine.setEnabled(False)
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.lbl_cloud_status.setText("☁️ Checking cloud sources…")

        worker = MultiCloudSyncWorker(compose_spec, interactive=interactive, parent=None)
        worker.status_changed.connect(lambda msg: self.lbl_cloud_status.setText(f"☁️ {msg}"))
        worker.progress_changed.connect(
            lambda pct: (
                self.progress.setRange(0, 0)
                if pct < 0
                else (self.progress.setRange(0, 100), self.progress.setValue(pct))
            )
        )
        worker.up_to_date.connect(self._on_multi_cloud_sync_up_to_date)
        worker.synced.connect(self._on_multi_cloud_sync_synced)
        worker.partial_failed.connect(self._on_multi_cloud_sync_partial_failed)
        worker.failed.connect(self._on_cloud_sync_failed)
        self._cloud_sync_worker = worker
        worker.start()

    def _on_multi_cloud_sync_up_to_date(self, compose_spec: dict) -> None:
        """Handle the multi cloud sync up to date event."""
        from datetime import datetime

        self._finish_cloud_sync_worker()
        self._active_compose_cloud_spec = compose_spec
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        self.btn_import.setEnabled(True)
        self.btn_combine.setEnabled(True)
        self.btn_sync_now.setEnabled(True)
        stamp = datetime.now().strftime("%H:%M")
        self._update_cloud_sync_bar(
            None,
            compose_spec=compose_spec,
            synced_note=f"Up to date ({stamp})",
        )

    def _on_multi_cloud_sync_partial_failed(self, updated_spec: dict, changed_names: list, table_errors: dict) -> None:
        """Apply synced cloud tables while notifying about any tables that failed to sync."""
        err_summary = "; ".join(f"{k}: {v}" for k, v in list((table_errors or {}).items())[:3])
        if changed_names:
            self.lbl_cloud_status.setText(f"⚠️ Partial sync ({len(table_errors)} error(s)) — applying updated tables…")
            self._on_multi_cloud_sync_synced(updated_spec, changed_names)
            QMessageBox.warning(
                self,
                "Partial Cloud Sync",
                f"Updated {', '.join(changed_names)}, but some cloud tables could not sync:\n{err_summary}",
            )
        else:
            self._on_cloud_sync_failed(err_summary or "One or more cloud tables failed to sync.")

    def _on_multi_cloud_sync_synced(self, updated_spec: dict, changed_names: list) -> None:
        """Handle the multi cloud sync synced event."""
        from services.dataset_composer import ComposeSource

        self._finish_cloud_sync_worker()
        self._active_compose_cloud_spec = updated_spec

        def _to_cs(item):
            if isinstance(item, ComposeSource):
                return item
            if isinstance(item, dict):
                return ComposeSource(
                    name=str(item.get("name") or ""),
                    path=Path(str(item.get("path") or "")),
                    sheet_name=item.get("sheet_name"),
                    separator=item.get("separator"),
                )
            return item

        rebuilt = dict(updated_spec)
        mode = str(rebuilt.get("mode") or "union").lower()
        if mode in ("union", "model") and isinstance(rebuilt.get("sources"), list):
            rebuilt["sources"] = [_to_cs(s) for s in rebuilt["sources"]]
        elif mode == "join":
            if rebuilt.get("fact_source") is not None:
                rebuilt["fact_source"] = _to_cs(rebuilt["fact_source"])
            if isinstance(rebuilt.get("join_configs"), list):
                new_jcs = []
                for jc in rebuilt["join_configs"]:
                    if isinstance(jc, dict):
                        jc_copy = dict(jc)
                        if jc_copy.get("dim_source") is not None:
                            jc_copy["dim_source"] = _to_cs(jc_copy["dim_source"])
                        new_jcs.append(jc_copy)
                rebuilt["join_configs"] = new_jcs

        # Preserve unchanged local tables in memory so local+cloud sync works even if a local file moved
        existing_model = getattr(self.bridge, "data_model", None)
        if mode == "model" and existing_model is not None and getattr(existing_model, "tables", None):
            changed_set = {str(x) for x in (changed_names or [])}
            preloaded: dict = {}
            for _tname, _tmeta in existing_model.tables.items():
                if getattr(_tmeta, "is_derived", False) or _tname in changed_set:
                    continue
                _f = existing_model.get_frame(_tname)
                if _f is not None:
                    preloaded[_tname] = _f
            if preloaded:
                rebuilt["preloaded_frames"] = preloaded

        self._last_compose_spec = rebuilt
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.btn_import.setEnabled(False)
        self.btn_combine.setEnabled(False)
        self.btn_db.setEnabled(False)
        self.lbl_file.setText(f"Re-composing updated cloud sources ({', '.join(changed_names[:3])})…")

        self._pending_multi_sync_model = None
        self._pending_multi_sync_polars = None
        worker = DatasetComposeWorker(rebuilt, self)
        worker.model_ready.connect(lambda m: setattr(self, "_pending_multi_sync_model", m))
        worker.polars_ready.connect(lambda ds: setattr(self, "_pending_multi_sync_polars", ds))
        worker.finished_ok.connect(self._on_multi_cloud_recompose_finished)
        worker.failed.connect(self._on_compose_failed)
        worker.finished.connect(worker.deleteLater)
        self._compose_worker = worker
        worker.start()

    def _on_multi_cloud_recompose_finished(self, df: pl.DataFrame, summary: str, label: str) -> None:
        """Non-destructive in-place refresh after multi-source cloud sync re-composition."""
        from datetime import datetime
        from services.session_refresh_service import redact_source_spec

        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        self.btn_import.setEnabled(True)
        self.btn_combine.setEnabled(True)
        self.btn_db.setEnabled(True)
        self.btn_sync_now.setEnabled(True)

        existing_spec = dict(self.bridge.get("source_spec") or {}) if isinstance(self.bridge.get("source_spec"), dict) else {}
        saved_sem_cat = existing_spec.get("_semantic_catalog")
        raw_compose = getattr(self, "_last_compose_spec", None) or {}
        existing_model = getattr(self.bridge, "data_model", None)
        new_model = getattr(self, "_pending_multi_sync_model", None)
        new_polars = getattr(self, "_pending_multi_sync_polars", None)
        self._pending_multi_sync_model = None
        self._pending_multi_sync_polars = None

        compose_mode = str(raw_compose.get("mode") or ("model" if (existing_model or new_model) else "union"))
        compose_source_spec = redact_source_spec({
            **existing_spec,
            "kind": "compose",
            "format": "parquet",
            "file_name": existing_spec.get("file_name") or f"{label}.parquet",
            "label": existing_spec.get("label") or label,
            "compose_mode": compose_mode,
            "compose_spec": raw_compose,
        }, df=df)
        if saved_sem_cat is not None:
            compose_source_spec["_semantic_catalog"] = saved_sem_cat
        ser_cspec = compose_source_spec.get("compose_spec") if isinstance(compose_source_spec, dict) else None
        if isinstance(ser_cspec, dict) and ser_cspec.get("cloud_sources"):
            self._active_compose_cloud_spec = ser_cspec
        self.bridge.set("source_spec", compose_source_spec)

        out_df = df
        if existing_model is not None and getattr(existing_model, "tables", None) and new_model is not None:
            cloud_map = (ser_cspec.get("cloud_sources") if isinstance(ser_cspec, dict) else None) or {}
            updated_tables: list[str] = []
            for tname, tmeta in list(existing_model.tables.items()):
                if getattr(tmeta, "is_derived", False):
                    continue
                if tname in getattr(new_model, "tables", {}):
                    fresh_df = new_model.get_frame(tname)
                    if fresh_df is None:
                        continue
                    self.bridge.pipeline.base_dfs[tname] = fresh_df
                    if tname == existing_model.default_table:
                        self.bridge.pipeline.base_df = fresh_df
                    replayed = fresh_df
                    if self.bridge.pipeline.steps:
                        r_df, _errs = self.bridge.pipeline.replay(
                            fresh_df, data_model=existing_model, active_table=tname, target_table=tname
                        )
                        if r_df is not None:
                            replayed = r_df
                    existing_model.set_frame(tname, replayed)
                    new_tmeta = new_model.tables.get(tname)
                    if new_tmeta is not None and getattr(new_tmeta, "source_path", ""):
                        tmeta.source_path = new_tmeta.source_path
                    if isinstance(cloud_map.get(tname), dict):
                        tmeta.cloud_ref = dict(cloud_map[tname])
                    updated_tables.append(tname)
            try:
                from services.derived_table_service import recompute_derived_tables
                recompute_derived_tables(existing_model)
            except Exception:
                log.debug("recompute_derived_tables failed after multi-cloud sync", exc_info=True)
            active_tbl = str(self.bridge.get("active_model_table") or existing_model.default_table or "")
            active_df = existing_model.get_frame(active_tbl) if active_tbl in existing_model.tables else existing_model.default_frame()
            if active_df is not None:
                out_df = active_df
            self.bridge.set_df(out_df, reset_pipeline=False)
            self.bridge.data_model_changed.emit(existing_model)
            self.bridge.state_changed.emit("model_table_updated", active_tbl or (updated_tables[0] if updated_tables else ""))
            self._sync_model_bar(existing_model)
        else:
            if new_model is not None:
                try:
                    from services.derived_table_service import recompute_derived_tables
                    recompute_derived_tables(new_model)
                except Exception:
                    pass
                self.bridge.set_data_model(new_model)
            self.bridge.pipeline.base_df = df
            if self.bridge.pipeline.steps:
                replayed, _errs = self.bridge.pipeline.replay(df)
                if replayed is not None:
                    out_df = replayed
            if new_polars is not None and not self.bridge.pipeline.steps:
                self.bridge.set_polars_dataset(new_polars)
            self.bridge.set_df(out_df, reset_pipeline=False)

        user_id = self.bridge.get("user_id")
        if user_id:
            self.bridge.save_df_snapshot_async(user_id)

        self.lbl_file.setText(f"{label} — {out_df.shape[0]:,} rows × {out_df.shape[1]} columns")
        stamp = datetime.now().strftime("%H:%M")
        self._update_cloud_sync_bar(
            None,
            compose_spec=self._active_compose_cloud_spec,
            synced_note=f"Synced ({stamp})",
        )

    def _on_db_import(self) -> None:
        """Open the database connection dialog and load the chosen view."""
        from desktop.widgets.database_dialog import DatabaseDialog

        dialog = DatabaseDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        spec = dialog.load_spec()
        if not spec:
            return
        self._db_spec = dict(spec)
        self.progress.setVisible(True)
        self.progress.setValue(10)
        self.btn_db.setEnabled(False)
        self.btn_import.setEnabled(False)
        self.lbl_file.setText("Loading from database…")
        worker = DatabaseLoadWorker(spec, self)
        worker.finished_ok.connect(self._on_db_loaded)
        worker.polars_ready.connect(self.bridge.set_polars_dataset)
        worker.failed.connect(self._on_db_failed)
        self._db_worker = worker
        worker.start()

    def _on_db_loaded(self, df: pl.DataFrame) -> None:
        """Handle the db loaded event."""
        if hasattr(self.bridge, "set_data_model") and self.bridge.data_model is not None:
            self.bridge.set_data_model(None)
        """Route a successful database load through the common ingest path."""
        spec = getattr(self, "_db_spec", {}) or {}
        try:
            from services import data_source as ds
            kwargs = {"engine": str(spec.get("engine") or ""),
                      "limit": spec.get("limit")}
            if spec.get("table"):
                kwargs["table"] = spec["table"]
            elif spec.get("query"):
                kwargs["query"] = spec["query"]
            source = ds.make_source(str(spec.get("kind", "postgres")),
                                    uri=str(spec.get("uri", "")), **kwargs)
            signature = source.fingerprint()
        except Exception:
            signature = "db:unknown"
        label = self._db_label(spec)
        from services.session_refresh_service import redact_source_spec
        source_spec = redact_source_spec({
            "kind": str(spec.get("kind") or "sql"),
            "format": str(spec.get("kind") or "sql"),
            "uri": str(spec.get("uri") or ""),
            "table": str(spec.get("table") or ""),
            "query": str(spec.get("query") or ""),
            "engine": str(spec.get("engine") or ""),
            "limit": spec.get("limit"),
            "label": label,
            "file_name": label,
            "fingerprint": signature,
        }, df=df)
        self._ingest_loaded(df, source_name=label, signature=signature,
                            is_excel=False, display=label,
                            source_spec=source_spec)
        self.btn_db.setEnabled(True)
        self.btn_import.setEnabled(True)

    def _on_db_failed(self, error: str) -> None:
        """Handle the db failed event."""
        from services.data_source import _redact
        log.error("database load failed: %s", _redact(str(error)))
        QMessageBox.critical(self, "Database Error",
                             "Failed to load from database:\n"
                             + _redact(str(error)))
        self.lbl_file.setText("Database load failed")
        self.progress.setVisible(False)
        self.btn_db.setEnabled(True)
        self.btn_import.setEnabled(True)

    @staticmethod
    def _db_label(spec: dict) -> str:
        """Human-readable, credential-free label for a connection spec."""
        from urllib.parse import urlsplit
        try:
            parts = urlsplit(str(spec.get("uri", "") or ""))
            host = parts.hostname or "database"
            database = (parts.path or "").strip("/")
            base = f"{host}/{database}" if database else host
        except Exception:
            base = "database"
        if spec.get("table"):
            base += f" — {spec['table']}"
        elif spec.get("query"):
            base += " — query"
        return base[:80]

    def _ingest_loaded(self, df: pl.DataFrame, *, source_name: str,
                       signature: str, is_excel: bool,
                       display: str, source_spec: Optional[dict] = None,
                       keep_model: bool = False) -> None:
        """Shared ingest path for file and database imports."""
        self.progress.setValue(60)

        # Clear stale per-table classifications when loading a different dataset
        prev_sig = self.bridge.get("file_signature")
        if prev_sig and prev_sig != signature:
            self.bridge.set("table_classifications", {})
            # New dataset replaces old context: clear stale charts/analysis
            # state that may reference old columns.
            if self.bridge.get("charts") or []:
                self.bridge.clear_charts()
            if not keep_model:
                try:
                    self.bridge.set_data_model(None)
                except Exception:
                    pass

        # Store in session
        self.bridge.set("file_name", source_name)
        self.bridge.set("file_signature", signature)
        self.bridge.set("source_spec", dict(source_spec or {}))
        self._user_resized_splitter = False
        same_dataset = bool(prev_sig) and prev_sig == signature
        self.bridge.set_df(df, reset_pipeline=not same_dataset)

        # Update model -- through the preview path so the grid always shows
        # what the combo says (and the gutter is sized to those rows), not
        # the raw frame.
        self._on_preview_mode()
        self._update_preview_label()
        self._auto_fit_index_width()
        self.btn_go_analysis.setEnabled(True)
        self.btn_save_csv.setEnabled(True)

        # Excel Sheets tab is inserted/removed based on source type, not just
        # enabled/disabled. File and database loads land here with
        # is_excel=False; only a real .xlsx/.xls gets the sheet browser.
        excel_tab_index = self._transform_tabs.indexOf(self._excel_loader_panel)
        if is_excel:
            # Populate sheet browser and multi-sheet join controls from the workbook.
            self._excel_loader_panel.load_file(str(Path(self._current_file or "")))
            if excel_tab_index == -1:
                self._transform_tabs.insertTab(0, self._excel_loader_panel, get_icon("studio.excel_sheets"), "Excel Sheets")
            elif excel_tab_index != 0:
                self._transform_tabs.removeTab(excel_tab_index)
                self._transform_tabs.insertTab(0, self._excel_loader_panel, get_icon("studio.excel_sheets"), "Excel Sheets")
            self._transform_tabs.setCurrentIndex(0)
        else:
            if excel_tab_index != -1:
                self._transform_tabs.removeTab(excel_tab_index)
            self._transform_tabs.setCurrentIndex(0)

        # Save snapshot in background
        user_id = self.bridge.get("user_id")
        if user_id:
            self.bridge.save_df_snapshot_async(user_id)

        self.progress.setValue(100)
        self.lbl_file.setText(f"{display} — {df.shape[0]:,} rows × {df.shape[1]} columns")

        self.progress.setVisible(False)
        self.btn_import.setEnabled(True)
        self.btn_combine.setEnabled(True)
        self.btn_db.setEnabled(True)

    def _on_import_failed(self, error: str) -> None:
        """Handle import failure from the worker thread."""
        log.error("Import failed: %s", error)
        QMessageBox.critical(self, "Import Error", f"Failed to import file:\n{error}")
        self.lbl_file.setText("Import failed")
        self.progress.setVisible(False)
        self.btn_import.setEnabled(True)
        self.btn_combine.setEnabled(True)
        self.btn_db.setEnabled(True)

    def _on_combine_datasets(self) -> None:
        """Open multi-file Union/Join composer and run composition off-thread."""
        from desktop.widgets.combine_dialog import CombineDatasetsDialog

        dialog = CombineDatasetsDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        spec = dialog.compose_spec()
        self._last_compose_spec = spec
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.btn_import.setEnabled(False)
        self.btn_combine.setEnabled(False)
        self.btn_db.setEnabled(False)
        self.lbl_file.setText(f"Combining datasets ({spec.get('mode', 'union')})…")

        worker = DatasetComposeWorker(spec, self)
        worker.finished_ok.connect(self._on_compose_finished)
        worker.polars_ready.connect(self.bridge.set_polars_dataset)
        worker.model_ready.connect(self.bridge.set_data_model)
        worker.failed.connect(self._on_compose_failed)
        worker.finished.connect(worker.deleteLater)
        self._compose_worker = worker
        worker.start()

    def _on_compose_finished(self, df: pl.DataFrame, summary: str, label: str) -> None:
        """Handle the compose finished event."""
        self.progress.setRange(0, 100)
        self.btn_import.setEnabled(True)
        self.btn_combine.setEnabled(True)
        self.btn_db.setEnabled(True)
        # Compose worker may have already set a RelationshipModel via signal.
        keep_model = bool(getattr(self.bridge, "data_model", None))
        from services.session_refresh_service import redact_source_spec
        raw_compose = getattr(self, "_last_compose_spec", None) or {}
        compose_mode = str(raw_compose.get("mode") or ("model" if keep_model else "union"))
        compose_source_spec = redact_source_spec({
            "kind": "compose",
            "format": "parquet",
            "file_name": f"{label}.parquet",
            "label": label,
            "compose_mode": compose_mode,
            "compose_spec": raw_compose,
        }, df=df)
        self._active_cloud_ref = None
        ser_cspec = compose_source_spec.get("compose_spec") if isinstance(compose_source_spec, dict) else None
        if isinstance(ser_cspec, dict) and ser_cspec.get("cloud_sources"):
            self._active_compose_cloud_spec = ser_cspec
            _cur_dm = getattr(self.bridge, "data_model", None)
            if _cur_dm is not None and getattr(_cur_dm, "tables", None):
                for _cn, _cref in (ser_cspec.get("cloud_sources") or {}).items():
                    if _cn in _cur_dm.tables and isinstance(_cref, dict) and _cref.get("file_id"):
                        _cur_dm.tables[_cn].cloud_ref = dict(_cref)
        else:
            self._active_compose_cloud_spec = None
        self._ingest_loaded(
            df,
            source_name=f"{label}.parquet",
            signature=f"composed:{compose_mode}:{label}",
            is_excel=False,
            display=label,
            source_spec=compose_source_spec,
            keep_model=keep_model,
        )
        if self._active_compose_cloud_spec is not None:
            self._update_cloud_sync_bar(
                None,
                compose_spec=self._active_compose_cloud_spec,
                synced_note="Synced just now",
            )
        else:
            self._update_cloud_sync_bar(None)
        QMessageBox.information(
            self,
            "Combine Complete",
            f"{summary}\n\nLoaded {df.height:,} rows × {df.width} columns.",
        )

    def _on_compose_failed(self, error: str) -> None:
        """Handle the compose failed event."""
        self.progress.setRange(0, 100)
        self.progress.setVisible(False)
        self.btn_import.setEnabled(True)
        self.btn_combine.setEnabled(True)
        self.btn_db.setEnabled(True)
        self.lbl_file.setText("Combine failed")
        QMessageBox.critical(self, "Combine Failed", f"Failed to combine datasets:\n{error}")

    def _sync_model_bar(self, model=None) -> None:
        """Show/hide and populate the multi-table Relationship Model switcher."""
        if model is None:
            model = getattr(self.bridge, "data_model", None)
        if model is None or not getattr(model, "tables", None):
            self.model_bar.setVisible(False)
            return
        self.cmb_model_table.blockSignals(True)
        try:
            self.cmb_model_table.clear()
            active = str(self.bridge.get("active_model_table") or model.default_table or "")
            selected_idx = 0
            for idx, (name, meta) in enumerate(model.tables.items()):
                role_tag = str(getattr(meta, "role", "fact") or "fact").upper()
                der_tag = " · DERIVED" if getattr(meta, "is_derived", False) else ""
                label = f"{name} ({role_tag}{der_tag} · {int(meta.rows):,} × {int(meta.cols)})"
                self.cmb_model_table.addItem(label, name)
                if name == active:
                    selected_idx = idx
            if self.cmb_model_table.count() > 0:
                self.cmb_model_table.setCurrentIndex(selected_idx)
                chosen = self.cmb_model_table.itemData(selected_idx)
                if chosen:
                    self.bridge.set("active_model_table", str(chosen))
        finally:
            self.cmb_model_table.blockSignals(False)
        if getattr(self, "_descriptive_overview_panel", None) is not None:
            self._descriptive_overview_panel.sync_tables()
        n_tbl = len(model.tables)
        n_rel = len(getattr(model, "relationships", []) or [])
        self.lbl_model_meta.setText(
            f"{n_tbl} table{'s' if n_tbl != 1 else ''} · "
            f"{n_rel} relationship{'s' if n_rel != 1 else ''}"
        )
        cur_tbl = str(self.bridge.get("active_model_table") or model.default_table or "")
        cur_meta = model.tables.get(cur_tbl) if cur_tbl else None
        self.btn_edit_derived.setVisible(bool(cur_meta and getattr(cur_meta, "is_derived", False)))
        self.model_bar.setVisible(True)

    def _on_new_table(self) -> None:
        """Open NewTableDialog to build a derived table from single dataset or RelationshipModel."""
        from services.derived_table_service import (
            apply_derived_table,
            promote_single_table_to_model,
        )
        from desktop.widgets.new_table_dialog import NewTableDialog

        model = getattr(self.bridge, "data_model", None)
        promoted = False
        if model is None or not getattr(model, "tables", None):
            df = getattr(self.bridge, "df", None)
            if df is None:
                QMessageBox.information(
                    self, "New Table", "Please import a dataset first before creating a derived table."
                )
                return
            raw_name = str(self.bridge.get("file_name") or "Dataset")
            base_name = Path(raw_name).stem or "Dataset"
            src_spec = self.bridge.get("source_spec")
            src_path = str(
                self.bridge.get("source_path")
                or (src_spec.get("source_path") if isinstance(src_spec, dict) else "")
                or getattr(self, "_current_file", "")
                or ""
            )
            cloud_ref_dict = None
            if getattr(self, "_active_cloud_ref", None) is not None:
                try:
                    cloud_ref_dict = self._active_cloud_ref.to_dict()
                except Exception:
                    cloud_ref_dict = None
            elif isinstance(src_spec, dict) and isinstance(src_spec.get("cloud_ref"), dict):
                cloud_ref_dict = dict(src_spec["cloud_ref"])
            model = promote_single_table_to_model(
                df,
                table_name=base_name,
                source_path=src_path,
            )
            if model.default_table in model.tables:
                if cloud_ref_dict:
                    model.tables[model.default_table].cloud_ref = cloud_ref_dict
                if isinstance(src_spec, dict) and src_spec.get("sheet_name") is not None:
                    model.tables[model.default_table].sheet_name = src_spec.get("sheet_name")
            promoted = True

        active_tbl = str(self.bridge.get("active_model_table") or model.default_table or "")
        dlg = NewTableDialog(model, default_source_table=active_tbl, parent=self)
        if dlg.exec() != QDialog.Accepted:
            return
        try:
            _meta, out_df, _rel = apply_derived_table(
                model,
                dlg.result_table_name,
                dlg.result_recipe,
                role=dlg.result_role,
                auto_link=dlg.result_auto_link,
            )
            self.bridge.set_data_model(model)
            self.bridge.set("active_model_table", dlg.result_table_name)
            self.bridge.set_df(out_df, reset_pipeline=False)
            self._sync_model_bar(model)
        except Exception as exc:
            log.warning("New derived table failed: %s", exc)
            QMessageBox.critical(self, "New Table Failed", f"Could not build derived table:\n{exc}")

    def _on_edit_derived_table(self) -> None:
        """Re-open NewTableDialog to edit an existing derived table's recipe."""
        from services.derived_table_service import apply_derived_table
        from desktop.widgets.new_table_dialog import NewTableDialog

        model = getattr(self.bridge, "data_model", None)
        if model is None or not getattr(model, "tables", None):
            return
        active_tbl = str(self.bridge.get("active_model_table") or "")
        meta = model.tables.get(active_tbl)
        if meta is None or not getattr(meta, "is_derived", False):
            return
        dlg = NewTableDialog(
            model,
            default_source_table=str((meta.derivation_recipe or {}).get("source_table") or ""),
            existing_name=active_tbl,
            existing_recipe=meta.derivation_recipe,
            parent=self,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        try:
            _meta, out_df, _rel = apply_derived_table(
                model,
                active_tbl,
                dlg.result_recipe,
                role=dlg.result_role,
                auto_link=dlg.result_auto_link,
            )
            self.bridge.set_data_model(model)
            self.bridge.set_df(out_df, reset_pipeline=False)
            self._sync_model_bar(model)
        except Exception as exc:
            log.warning("Edit derived table failed: %s", exc)
            QMessageBox.critical(self, "Edit Table Failed", f"Could not update derived table:\n{exc}")

    def _on_edit_relationships(self) -> None:
        """Re-open the Relationship Model dialog preloaded with the current model."""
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
            self.bridge.set_data_model(updated)
            active_tbl = str(self.bridge.get("active_model_table") or updated.default_table or "")
            if active_tbl not in updated.tables:
                active_tbl = updated.default_table
                self.bridge.set("active_model_table", active_tbl)
            frame = updated.get_frame(active_tbl)
            if frame is not None:
                self._switching_model_table = True
                try:
                    self.bridge.set_df(frame, reset_pipeline=False)
                finally:
                    self._switching_model_table = False
            # Keep source_spec.compose_spec.cloud_sources and sync bar aligned with edited model
            _cs_map = {
                tn: dict(tm.cloud_ref)
                for tn, tm in updated.tables.items()
                if isinstance(getattr(tm, "cloud_ref", None), dict) and tm.cloud_ref.get("file_id")
            }
            _spec = dict(self.bridge.get("source_spec") or {}) if isinstance(self.bridge.get("source_spec"), dict) else {}
            if _cs_map:
                _cspec = dict(_spec.get("compose_spec") or {}) if isinstance(_spec.get("compose_spec"), dict) else {"mode": "model"}
                _cspec["mode"] = "model"
                _cspec["cloud_sources"] = _cs_map
                _cspec["sources"] = [
                    {
                        "name": tn,
                        "path": str(getattr(tm, "source_path", "") or ""),
                        "sheet_name": getattr(tm, "sheet_name", None),
                        "separator": getattr(tm, "separator", None),
                        **({"cloud_ref": dict(tm.cloud_ref)} if isinstance(getattr(tm, "cloud_ref", None), dict) and tm.cloud_ref.get("file_id") else {}),
                    }
                    for tn, tm in updated.tables.items()
                    if not getattr(tm, "is_derived", False)
                ]
                _spec["kind"] = "compose"
                _spec["compose_mode"] = "model"
                _spec["compose_spec"] = _cspec
                self.bridge.set("source_spec", _spec)
                self._active_cloud_ref = None
                self._active_compose_cloud_spec = _cspec
                self._update_cloud_sync_bar(None, compose_spec=_cspec)
            elif self._active_compose_cloud_spec is not None:
                self._active_compose_cloud_spec = None
                self._update_cloud_sync_bar(self._active_cloud_ref)
            self._sync_model_bar(updated)
        except Exception as exc:
            QMessageBox.critical(self, "Edit Relationships Failed", str(exc))

    def _on_model_table_selected(self, idx: int) -> None:
        """Switch the active preview/cleaning table inside a loaded Relationship Model."""
        if idx < 0:
            return
        model = getattr(self.bridge, "data_model", None)
        if model is None:
            return
        table_name = self.cmb_model_table.itemData(idx)
        if not table_name or table_name not in model.tables:
            return
        try:
            frame = model.get_frame(str(table_name))
        except Exception as exc:
            log.warning("Failed to load model table '%s': %s", table_name, exc)
            return
        if frame is None:
            return
        # Persist the outgoing table's current classification before switching tables
        prev_table = str(self.bridge.get("active_model_table") or "")
        if prev_table and prev_table != str(table_name):
            self._save_current_classification_for_table(prev_table)
        self.bridge.set("active_model_table", str(table_name))
        self.btn_edit_derived.setVisible(bool(getattr(model.tables.get(str(table_name)), "is_derived", False)))
        self._switching_model_table = True
        try:
            if hasattr(self.bridge, "switch_table_pipeline"):
                self.bridge.switch_table_pipeline(prev_table, str(table_name), frame)
            else:
                self.bridge.set_df(frame, reset_pipeline=False)
            self.lbl_file.setText(
                f"{table_name} ({model.tables[table_name].role.upper()}) — "
                f"{frame.height:,} rows × {frame.width} columns"
            )
        finally:
            self._switching_model_table = False

    def _on_df_changed(self, df: pl.DataFrame) -> None:
        """Handle a DataFrame change from the session bridge."""
        model = getattr(self.bridge, "data_model", None)
        active_tbl = (
            str(self.bridge.get("active_model_table") or getattr(model, "default_table", "") or "")
            if model is not None
            else ""
        )
        df_sig = (
            id(df),
            df.shape if df is not None else None,
            tuple(df.columns) if df is not None else (),
            id(model) if model is not None else 0,
            getattr(model, "version", 0) if model is not None else 0,
            active_tbl,
        )
        if getattr(self, "_last_df_changed_sig", None) == df_sig:
            return
        self._last_df_changed_sig = df_sig

        if (
            model is not None
            and df is not None
            and not getattr(self, "_switching_model_table", False)
        ):
            if active_tbl and active_tbl in model.tables:
                try:
                    model.set_frame(active_tbl, df)
                    if not getattr(model.tables.get(active_tbl), "is_derived", False):
                        try:
                            from services.derived_table_service import recompute_derived_tables
                            recomputed = recompute_derived_tables(model)
                            if recomputed:
                                self.bridge.data_model_changed.emit(model)
                                for dt_name in recomputed:
                                    self.bridge.state_changed.emit("model_table_updated", dt_name)
                        except Exception:
                            log.debug("recompute_derived_tables failed after edit on %s", active_tbl, exc_info=True)
                    self.bridge.state_changed.emit("model_table_updated", active_tbl)
                    self._sync_model_bar(model)
                    self._last_df_changed_sig = (
                        id(df),
                        df.shape,
                        tuple(df.columns),
                        id(model),
                        getattr(model, "version", 0),
                        active_tbl,
                    )
                except Exception:
                    log.debug("Could not sync cleaned frame back to model table %s", active_tbl, exc_info=True)
        # 1d: go through the preview path, not straight into the model. The
        # combo already reads "Top 10", so pushing the raw frame rendered the
        # whole file behind a "Top 10" label whenever df_changed fired outside
        # _ingest_loaded. _on_preview_mode slices AND re-fits the gutter.
        self._on_preview_mode()
        self._update_preview_label()
        self._build_filter_row(df)
        # Size the columns to the data once the column set is known, capped
        # to a head slice (see resizable_table.fit_columns_to_content) so a
        # 1.3M-row frame never stalls the fit. Done here, not on every
        # search/filter keystroke, so the user's own resizes are not stomped.
        self._fit_columns()
        has_data = df is not None and len(df) > 0
        if has_data:
            self.btn_go_analysis.setEnabled(True)
            self.btn_save_csv.setEnabled(True)
            self.btn_clear_data.setEnabled(True)
            # Restore Cloud Sync bar if a cloud-backed saved session (single or composed) was opened
            src_spec = self.bridge.get("source_spec")
            if isinstance(src_spec, dict) and isinstance(src_spec.get("cloud_ref"), dict) and src_spec["cloud_ref"].get("file_id"):
                try:
                    from services.cloud_connectors import CloudFileRef

                    self._active_compose_cloud_spec = None
                    self._active_cloud_ref = CloudFileRef.from_dict(src_spec["cloud_ref"])
                    self._update_cloud_sync_bar(self._active_cloud_ref, synced_note="Connected")
                except Exception:
                    pass
            elif (
                isinstance(src_spec, dict)
                and isinstance(src_spec.get("compose_spec"), dict)
                and src_spec["compose_spec"].get("cloud_sources")
            ):
                self._active_cloud_ref = None
                self._active_compose_cloud_spec = src_spec["compose_spec"]
                self._update_cloud_sync_bar(
                    None,
                    compose_spec=self._active_compose_cloud_spec,
                    synced_note="Connected",
                )
            elif (
                getattr(self, "_active_cloud_ref", None) is not None
                or getattr(self, "_active_compose_cloud_spec", None) is not None
            ) and not (
                isinstance(src_spec, dict) and src_spec.get("kind") in ("cloud", "compose")
            ):
                self._active_cloud_ref = None
                self._active_compose_cloud_spec = None
                self._update_cloud_sync_bar(None)
            # Show transform tabs (now includes Column Classification as
            # its first tab, alongside Column Manager/Data Cleaner/etc.)
            self._transform_scroll.setVisible(True)
            QTimer.singleShot(0, self._fit_table_splitter_to_preview)
            if self._classifier_panel is not None:
                saved_cls = self._saved_classification_for_current_table()
                self._classifier_panel.set_dataframe(df, saved_classification=saved_cls)
                if saved_cls:
                    self.bridge.set("num_cols", list(saved_cls.get("numeric", [])))
                    self.bridge.set("cat_cols", list(saved_cls.get("categorical", [])))
                    self.bridge.set("dt_cols", list(saved_cls.get("datetime", [])))
            # Load data into all transform panels
            if getattr(self, "_descriptive_overview_panel", None) is not None:
                live_cls = (
                    self._classifier_panel.get_classification()
                    if self._classifier_panel is not None
                    else self._saved_classification_for_current_table()
                )
                self._descriptive_overview_panel.set_dataframe(
                    df,
                    classification=live_cls,
                    active_table=active_tbl or None,
                )
            if self._column_manager_panel is not None:
                self._column_manager_panel.set_dataframe(df)
            if self._data_cleaner_panel is not None:
                self._data_cleaner_panel.set_dataframe(df)
            if self._dtype_transformer_panel is not None:
                self._dtype_transformer_panel.set_dataframe(df)
        else:
            # No data: reset upload UI so stale previews/labels do not linger.
            self.btn_go_analysis.setEnabled(False)
            self.btn_save_csv.setEnabled(False)
            self.btn_clear_data.setEnabled(False)
            self._transform_scroll.setVisible(False)
            self.lbl_file.setText("No file loaded")
            self._current_file = None
            self._active_cloud_ref = None
            self._active_compose_cloud_spec = None
            self._update_cloud_sync_bar(None)
            self._model_table_frames = {}
            self._model_sig = None
            try:
                self.search_box.blockSignals(True)
                self.search_box.clear()
            finally:
                self.search_box.blockSignals(False)
            if hasattr(self, "cmb_filter_col"):
                with block_signals(self.cmb_filter_col):
                    self.cmb_filter_col.clear()
                    self.cmb_filter_col.addItem("All columns")
            if self._classifier_panel is not None and hasattr(self._classifier_panel, "set_dataframe"):
                try:
                    self._classifier_panel.set_dataframe(None)
                except Exception:
                    pass
            if getattr(self, "_descriptive_overview_panel", None) is not None:
                try:
                    self._descriptive_overview_panel.set_dataframe(None)
                except Exception:
                    pass
            if self._column_manager_panel is not None and hasattr(self._column_manager_panel, "set_dataframe"):
                try:
                    self._column_manager_panel.set_dataframe(None)
                except Exception:
                    pass
            if self._data_cleaner_panel is not None and hasattr(self._data_cleaner_panel, "set_dataframe"):
                try:
                    self._data_cleaner_panel.set_dataframe(None)
                except Exception:
                    pass
            if self._dtype_transformer_panel is not None and hasattr(self._dtype_transformer_panel, "set_dataframe"):
                try:
                    self._dtype_transformer_panel.set_dataframe(None)
                except Exception:
                    pass
            try:
                self._sync_model_bar(None)
            except Exception:
                pass
            try:
                excel_tab_index = self._transform_tabs.indexOf(self._excel_loader_panel)
                if excel_tab_index != -1:
                    self._transform_tabs.removeTab(excel_tab_index)
                    self._transform_tabs.setCurrentIndex(0)
            except Exception:
                pass

    def _on_preview_mode(self, index: int = -1) -> None:
        """Handle preview mode change (Top/Bottom/Random/All).

        *index* is the combo's currentIndexChanged argument; it is accepted
        for the signal connection but deliberately unused (the current text
        is the source of truth). It defaults so the same method can be
        called directly to (re)apply the preview after a load/import.
        """
        df = self._view_source()
        if df is None:
            self._model.set_dataframe(pl.DataFrame())
            self._auto_fit_index_width()
            return

        mode = self.preview_mode.currentText()
        try:
            if mode == "Top 10":
                preview = df.head(10)
            elif mode == "Bottom 10":
                preview = df.tail(10)
            elif mode == "Random 10":
                n_sample = min(10, len(df))
                preview = df.sample(n=n_sample) if isinstance(df, pl.DataFrame) else df.sample(n_sample, random_state=None)
            else:
                preview = df
            self._model.set_dataframe(preview)
        except Exception as exc:
            log.warning("Preview mode failed: %s", exc)
        finally:
            # The displayed row count just changed (Top/Bottom/Random 10 vs
            # All rows), so the index gutter has to be re-measured -- this
            # is what stops a 6-digit-wide gutter on a 10-row preview.
            self._auto_fit_index_width()
            QTimer.singleShot(0, self._fit_table_splitter_to_preview)

    def _on_search(self, text: str) -> None:
        """Debounce entry point: restart the timer on every keystroke
        instead of scanning the whole DataFrame immediately."""
        self._pending_search_text = text
        self._search_timer.start()

    def _run_search(self) -> None:
        """Filter the table by searching across all columns. Runs only
        after the user pauses typing for the debounce interval."""
        df = self.bridge.df
        if df is None:
            self._model.set_dataframe(pl.DataFrame())
            self._auto_fit_index_width()
            return
        if not self._pending_search_text.strip():
            # 1d: the per-column filter widgets live in _filter_inputs (a LIST,
            # built by _build_filter_row). Reading a non-existent
            # _column_filters DICT made this always False, so clearing the
            # global search box silently reset the grid through
            # _on_preview_mode() and threw away every active column filter.
            has_col_filters = any(
                bool(inp.text().strip())
                for inp in getattr(self, "_filter_inputs", []) or []
            )
            if not has_col_filters:
                self._on_preview_mode()
                return

        try:
            # Goes through the shared helper so the search COMBINES with the
            # per-column filters instead of replacing them.
            self._model.set_dataframe(self._current_view_df())
        except Exception as exc:
            log.warning("Search failed: %s", exc)
        finally:
            # A search can shrink the result to a handful of rows (or empty
            # it), so the index gutter has to follow the new row count.
            self._auto_fit_index_width()

    # -- Helpers -------------------------------------------------------------

    @staticmethod
    def _value_sig(series: pl.Series) -> tuple:
        """Fingerprint a column's value profile (dtype + sampled value types).

        The Polars dtype alone cannot detect a date/time conversion -- a text
        column converted to real ``date``/``datetime`` objects keeps the same
        *kind* of column but changes what its values ARE -- so the sample of
        actual value types is part of the signature.

        This is the same fingerprint ``services.column_roles`` uses; the
        helper is kept here so the page can compute one without importing the
        service module at class-definition time.
        """
        non_null = series.drop_nulls()
        types = tuple(sorted({type(v).__name__
                              for v in non_null.head(20).to_list()}))
        return (str(series.dtype), types)

    def _effective_classification(self, df: pl.DataFrame) -> tuple:
        """Resolve the active column families for the current df.

        Delegates to ``services.column_roles.resolve_roles`` -- the single
        source of truth shared with the Analysis page, so the counts shown
        here and the drop-downs offered there can never disagree. The
        user's confirmed Column Classification wins; columns whose value
        profile changed since (a Dtype Transformer conversion) are
        re-derived; nothing is ever dropped.
        """
        roles = resolve_roles(
            df,
            explicit=self._confirmed_classification(),
            value_sig_map=self.bridge.get("cls_value_sig") or None,
        )
        num, cat, dt = (roles["numeric"], roles["categorical"],
                        roles["datetime"])

        # Persist so Analysis / other pages agree with what the label shows.
        self.bridge.set("num_cols", num)
        self.bridge.set("cat_cols", cat)
        self.bridge.set("dt_cols", dt)
        self.bridge.set("cls_value_sig", value_sig_map(df))
        return num, cat, dt

    def _confirmed_classification(self) -> Optional[dict]:
        """The user's Column Classification in resolver shape, or None."""
        num = self.bridge.get("num_cols")
        cat = self.bridge.get("cat_cols")
        dt = self.bridge.get("dt_cols")
        if not (num or cat or dt):
            return None
        return {"numeric": list(num or []),
                "categorical": list(cat or []),
                "datetime": list(dt or [])}

    def _update_preview_label(self) -> None:
        """Update the stats label with column type counts.

        Counts mirror the app's pipeline truth via
        ``_effective_classification`` -> ``services.column_roles``: the
        user-confirmed Column Classification (bridge keys
        num_cols/cat_cols/dt_cols), self-healed after dtype conversions --
        NOT raw pandas dtypes, which disagree with the pipeline (e.g. a
        column converted to 'date'/'time' keeps pandas dtype ``object``
        but is datetime-family for analysis).
        """
        df = self.bridge.df
        if df is None:
            self.lbl_stats.setText("")
            return

        num_cols, cat_cols, dt_cols = self._effective_classification(df)
        self.lbl_stats.setText(
            f"{len(num_cols)} numeric  ·  {len(cat_cols)} text"
            f"  ·  {len(dt_cols)} datetime"
        )

    def _auto_fit_index_width(self) -> None:
        """Size the row-index gutter to the rows actually on screen.

        Delegates to the shared helper so every table preview in the app
        sizes its gutter the same way. The important part is *when* this
        runs: it must follow the DISPLAYED row count, not the loaded
        dataset size, otherwise a 149k-row file keeps a 6-digit-wide
        gutter even in "Top 10" mode (where only "1".."10" are drawn).
        Every path that swaps the model -- import, preview-mode change,
        search, per-column filters, transforms -- calls this.
        """
        auto_fit_index_header(self.table)

    def _fit_columns(self) -> None:
        """Fit the columns to the loaded data, capped to a head slice.

        The complement to ``_auto_fit_index_width``: the gutter follows the
        row count, this follows the columns. Only called when the data set
        (not just a filter) changes, so it never fights a user's manual
        column resize.
        """
        fit_columns_to_content(self.table)

    def _build_filter_row(self, df: pl.DataFrame) -> None:
        """Populate the single merged filter-column dropdown cleanly."""
        if not hasattr(self, "cmb_filter_col"):
            return
        prev = self.cmb_filter_col.currentText()
        self.cmb_filter_col.blockSignals(True)
        try:
            self.cmb_filter_col.clear()
            self.cmb_filter_col.addItem("All columns")
            if df is not None and len(df.columns) > 0:
                self.cmb_filter_col.addItems(list(df.columns))
                idx = self.cmb_filter_col.findText(prev)
                if idx > 0:
                    self.cmb_filter_col.setCurrentIndex(idx)
        finally:
            self.cmb_filter_col.blockSignals(False)

    def _active_filter_columns(self, df: pl.DataFrame) -> Optional[list[str]]:
        """Perform active filter columns."""
        if not hasattr(self, "cmb_filter_col"):
            return None
        col = self.cmb_filter_col.currentText()
        if col and col != "All columns" and col in df.columns:
            return [col]
        return None

    def _view_source(self) -> Optional[pl.DataFrame]:
        """The frame a preview slice is taken FROM: the filtered rows."""
        df = self.bridge.df
        if df is None:
            return None
        try:
            text = (getattr(self, "_pending_search_text", "") or "").strip()
            if text:
                df = self._rows_matching(df, text, columns=self._active_filter_columns(df))
            for inp, col in zip(getattr(self, "_filter_inputs", []) or [],
                                df.columns):
                col_text = inp.text().strip()
                if not col_text:
                    continue
                try:
                    df = df.filter(
                        pl.col(col).cast(pl.Utf8)
                        .str.contains(col_text, literal=True)
                        .fill_null(False))
                except Exception as exc:
                    log.debug("column filter %r skipped: %s", col, exc)
        except Exception as exc:
            log.warning("view source filtering failed: %s", exc)
            return self.bridge.df
        return df

    def _current_view_df(self) -> pl.DataFrame:
        """The rows currently on screen, as a real DataFrame."""
        df = self.bridge.df
        if df is None:
            return pl.DataFrame()

        text = (getattr(self, "_pending_search_text", "") or "").strip()
        if text:
            df = self._rows_matching(df, text, columns=self._active_filter_columns(df))

        for inp, col in zip(self._filter_inputs, df.columns):
            col_text = inp.text().strip()
            if not col_text:
                continue
            try:
                df = df.filter(
                    pl.col(col).cast(pl.Utf8)
                    .str.contains(col_text, literal=True)
                    .fill_null(False))
            except Exception as exc:
                log.warning("Column filter on %r failed: %s", col, exc)
        return df

    @staticmethod
    def _rows_matching(df: pl.DataFrame, text: str, columns: Optional[list[str]] = None) -> pl.DataFrame:
        """Rows where *text* appears in *columns* (or any column), scanning one at a time."""
        if df is None or df.height == 0 or not text:
            return df
        needle = text.lower()
        total = df.height
        keep = None

        for column in (columns or df.columns):
            try:
                # One column at a time. The case folding is folded into the
                # match so there is no second full string Series per column,
                # which is the very cost this rewrite exists to remove.
                hit = (pl.col(column).cast(pl.Utf8)
                       .str.to_lowercase()
                       .str.contains(needle, literal=True)
                       .fill_null(False))
                keep = hit if keep is None else (keep | hit)
            except Exception as exc:
                log.debug("global search skipped %r: %s", column, exc)
                continue

        if keep is None:
            return df
        return df.filter(keep)

    def _run_filters(self) -> None:
        """Apply all active filters (search + per-column). Runs only after
        the user pauses typing for the debounce interval (see _filter_timer).
        """
        df = self.bridge.df
        if df is None or df.height == 0:
            return

        self._model.set_dataframe(self._current_view_df())
        # Filtered row count changed -> re-measure the index gutter.
        self._auto_fit_index_width()

    # -- Operation feedback -------------------------------------------------

    def _on_operation_applied(self, message: str) -> None:
        """Show a status message when a transform operation succeeds."""
        self.lbl_file.setText(message)
        # Refresh everything that reflects dtype/shape: the main grid
        # (filter-aware), the stats label, and all transform panels. Some
        # panels mutate the df and only emit `operation_applied` (without
        # set_df), so this is the single guaranteed sync point.
        df = self.bridge.df
        self._update_preview_label()
        self._refresh_table_preserving_filter()
        if df is not None:
            model = getattr(self.bridge, "data_model", None)
            if model is not None and getattr(model, "tables", None):
                active_tbl = str(self.bridge.get("active_model_table") or model.default_table or "")
                if active_tbl and active_tbl in model.tables and not getattr(model.tables.get(active_tbl), "is_derived", False):
                    try:
                        model.set_frame(active_tbl, df)
                        from services.derived_table_service import recompute_derived_tables
                        recomputed = recompute_derived_tables(model)
                        if recomputed:
                            self.bridge.data_model_changed.emit(model)
                            for dt_name in recomputed:
                                self.bridge.state_changed.emit("model_table_updated", dt_name)
                        self._sync_model_bar(model)
                    except Exception:
                        log.debug("recompute_derived_tables failed in _on_operation_applied", exc_info=True)
            self._column_manager_panel.set_dataframe(df)
            self._data_cleaner_panel.set_dataframe(df)
            self._dtype_transformer_panel.set_dataframe(df)
            self.btn_save_csv.setEnabled(True)

    def _refresh_table_preserving_filter(self) -> None:
        """Re-render the preview grid from the current bridge df, keeping
        the active search filter / per-column filters so an operation does
        not silently reset the user's view."""
        df = self.bridge.df
        if df is None:
            self._model.set_dataframe(pl.DataFrame())
            return
        self._model.set_dataframe(self._current_view_df())

    def _on_clear_data(self) -> None:
        """Clear the currently loaded dataset and reset to a fresh state."""
        has_data = self.bridge.df is not None
        has_charts = bool(self.bridge.get("charts") or [])
        if not has_data and not has_charts:
            self._on_df_changed(None)
            return
        msg = "Remove the currently loaded dataset and reset the workspace to a fresh state?"
        if has_charts:
            msg += "\n\nThis will also clear charts/analysis state in the current session."
        reply = QMessageBox.question(
            self,
            "Clear Data",
            msg,
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            from modules.report_data import clear_payload_caches
            clear_payload_caches()
        except Exception:
            pass
        try:
            from modules.echarts_export import clear_export_caches
            clear_export_caches()
        except Exception:
            pass
        self._last_df_changed_sig = None
        try:
            self.bridge.clear_session()
        except Exception as exc:
            log.warning("clear_session failed during Clear Data: %s", exc)
            try:
                self.bridge.set_df(None)
            except Exception:
                pass
        # Ensure upload UI is fully reset even if a signal was missed.
        try:
            self._on_df_changed(None)
        except Exception:
            pass

    def _on_save_csv(self) -> None:
        """Save the rows the user is currently looking at to a CSV file.

        This used to write ``self.bridge.df`` -- the raw loaded frame -- so
        every filter on screen was ignored and you got all 149,116 rows back
        regardless of what the grid showed. The preview mode is still
        deliberately excluded: "Top 10" is a viewport, not a filter, so it
        must not truncate the export.
        """
        if self.bridge.df is None:
            QMessageBox.warning(self, "No Data", "No dataset loaded to save.")
            return

        df = self._current_view_df()
        total = len(self.bridge.df)
        filtered_out = total - len(df)

        if df is None or (df.is_empty() if hasattr(df, "is_empty") else len(df) == 0):
            QMessageBox.warning(
                self,
                "Nothing to Save",
                "The current filters match no rows.\n\n"
                "Clear the filters, or widen them, and try again.",
            )
            return

        # Pre-fill the filename from the dataset so the dialog is usable
        # without typing, and make the filtered state visible in the title
        # rather than only in the confirmation afterwards.
        suggestion = str(self.bridge.get("file_name") or "dataset")
        default_name = Path(suggestion).stem or "dataset"
        if filtered_out:
            default_name = f"{default_name}_filtered"
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save CSV",
            str(Path.home() / f"{default_name}.csv"),
            "CSV Files (*.csv)",
        )
        if not file_path:
            return

        if not file_path.endswith(".csv"):
            file_path += ".csv"

        try:
            if hasattr(df, "write_csv"):
                df.write_csv(file_path)
            else:
                df.to_csv(file_path, index=False)
            scope = (
                f"{len(df):,} of {total:,} rows (filters applied)"
                if filtered_out
                else f"{len(df):,} rows"
            )
            QMessageBox.information(
                self,
                "Success",
                f"Dataset saved successfully:\n{file_path}\n\n"
                f"{scope} × {df.shape[1]} columns",
            )
            self.lbl_file.setText(
                f"Saved {Path(file_path).name} — {scope}"
                if filtered_out
                else f"Saved to {Path(file_path).name}"
            )
        except Exception as exc:
            QMessageBox.critical(self, "Save Failed", f"Failed to save CSV:\n{exc}")

    # -- Excel handling -----------------------------------------------------

    def _on_excel_sheet_selected(self, df: pl.DataFrame, sheet_name: str) -> None:
        """Handle single sheet selection from Excel loader and record in Applied Steps."""
        existing_spec = dict(self.bridge.get("source_spec") or {})
        has_cloud = bool(
            isinstance(existing_spec.get("cloud_ref"), dict)
            and existing_spec["cloud_ref"].get("file_id")
        )
        cur_path = str(Path(self._current_file).expanduser().resolve()) if self._current_file else ""
        disp_name = existing_spec.get("file_name") or (
            Path(cur_path).name if cur_path else f"{sheet_name}.xlsx"
        )
        try:
            from services.session_refresh_service import redact_source_spec
            updated_spec = redact_source_spec({
                **existing_spec,
                "kind": "cloud" if has_cloud else "file",
                "format": "xlsx",
                "file_name": disp_name,
                "label": disp_name,
                "source_path": cur_path or existing_spec.get("source_path", ""),
                "sheet_name": sheet_name,
            }, df=df)
            self.bridge.set("source_spec", updated_spec)
        except Exception:
            log.debug("Failed to update source_spec for Excel sheet %s", sheet_name, exc_info=True)

        self.bridge.set("file_name", disp_name)
        self.bridge.set("file_signature", f"{disp_name}:{sheet_name}:{df.height}x{len(df.columns)}")
        if self.bridge.df is not None and hasattr(self.bridge, "record_pipeline_step"):
            self.bridge.record_pipeline_step(
                "excel_sheet",
                f"Use Excel sheet '{sheet_name}'",
                {"sheet_name": sheet_name},
                df,
            )
        else:
            self.bridge.set_df(df)

        self._on_preview_mode()
        self._update_preview_label()
        self.btn_go_analysis.setEnabled(True)
        self.lbl_file.setText(
            f"{disp_name} [{sheet_name}] — {df.shape[0]:,} rows × {df.shape[1]} columns"
        )
        if getattr(self, "_excel_loader_panel", None) is not None:
            self._excel_loader_panel.notify_applied(
                f"Applied sheet '{sheet_name}' ({df.shape[0]:,} rows × {df.shape[1]} cols) and recorded in Applied Steps."
            )

    def _on_excel_merged_ready(self, df: pl.DataFrame, summary: str) -> None:
        """Handle merged table from Excel loader and record in Applied Steps."""
        existing_spec = dict(self.bridge.get("source_spec") or {})
        has_cloud = bool(
            isinstance(existing_spec.get("cloud_ref"), dict)
            and existing_spec["cloud_ref"].get("file_id")
        )
        first_line = (summary or "").splitlines()[0].strip() if summary else "join"
        self.bridge.set("file_name", "merged_table.xlsx")
        self.bridge.set("file_signature", f"merged_table.xlsx:{df.height}x{len(df.columns)}")
        if self.bridge.df is not None and hasattr(self.bridge, "record_pipeline_step"):
            self.bridge.record_pipeline_step(
                "excel_merge",
                f"Merge Excel sheets ({first_line})",
                {"summary": summary},
                df,
            )
        else:
            self.bridge.set_df(df)

        if has_cloud and getattr(self, "_active_cloud_ref", None) is not None:
            self._update_cloud_sync_bar(self._active_cloud_ref, synced_note="Merged")

        self._on_preview_mode()
        self._update_preview_label()
        self.btn_go_analysis.setEnabled(True)
        self.lbl_file.setText(f"Merged table — {df.shape[0]:,} rows × {df.shape[1]} columns")
        if getattr(self, "_excel_loader_panel", None) is not None:
            self._excel_loader_panel.notify_applied(
                f"Merged table applied ({df.shape[0]:,} rows × {df.shape[1]} cols) and recorded in Applied Steps."
            )

    # -- Column classification -----------------------------------------------

    def _current_table_key(self) -> str:
        """Return the storage key for the currently inspected table's classification."""
        model = getattr(self.bridge, "data_model", None)
        if model is not None and getattr(model, "tables", None):
            active = str(self.bridge.get("active_model_table") or model.default_table or "")
            if active:
                return active
        return str(self.bridge.get("file_name") or "__default__")

    def _saved_classification_for_current_table(self) -> Optional[dict]:
        """Look up any saved column classification for the active table."""
        all_cls = self.bridge.get("table_classifications") or {}
        if not isinstance(all_cls, dict):
            return None
        key = self._current_table_key()
        entry = all_cls.get(key)
        return dict(entry) if isinstance(entry, dict) else None

    def _save_current_classification_for_table(self, table_key: str) -> None:
        """Persist the classifier panel's current state under *table_key*."""
        if not table_key or self._classifier_panel is None:
            return
        if self._classifier_panel._df is None or self._classifier_panel._df.is_empty():
            return
        current = self._classifier_panel.get_classification()
        if not any(current.values()):
            return
        all_cls = dict(self.bridge.get("table_classifications") or {})
        all_cls[table_key] = {
            "numeric": list(current.get("numeric", [])),
            "categorical": list(current.get("categorical", [])),
            "datetime": list(current.get("datetime", [])),
        }
        self.bridge.set("table_classifications", all_cls)

    def _on_bridge_state_changed(self, key: str, value) -> None:
        """Refresh classifier panel when classification is reverted from Applied Steps."""
        if key != "table_classifications":
            return
        if self._classifier_panel is None or self.bridge.df is None:
            return
        table_key = self._current_table_key()
        all_cls = value if isinstance(value, dict) else {}
        saved = all_cls.get(table_key)
        if isinstance(saved, dict):
            try:
                self._classifier_panel.populate(self.bridge.df, saved=saved)
                self._classifier_panel._auto_num = list(saved.get("numeric") or [])
                self._classifier_panel._auto_cat = list(saved.get("categorical") or [])
                self._classifier_panel._auto_dt = list(saved.get("datetime") or [])
                if getattr(self, "_descriptive_overview_panel", None) is not None:
                    self._descriptive_overview_panel.set_classification(saved)
            except Exception:
                pass

    def _on_classification_confirmed(self, classification: dict) -> None:
        """Apply and persist column classification without leaving the Upload page."""
        cleaned = {
            "numeric": list(classification.get("numeric", [])),
            "categorical": list(classification.get("categorical", [])),
            "datetime": list(classification.get("datetime", [])),
        }
        table_key = self._current_table_key()
        all_cls = dict(self.bridge.get("table_classifications") or {})
        prev_cls = all_cls.get(table_key)
        if not isinstance(prev_cls, dict):
            # Capture exact auto-detected baseline from classifier panel before writing cleaned
            if self._classifier_panel is not None and hasattr(self._classifier_panel, "_auto_num"):
                prev_cls = {
                    "numeric": list(getattr(self._classifier_panel, "_auto_num", []) or []),
                    "categorical": list(getattr(self._classifier_panel, "_auto_cat", []) or []),
                    "datetime": list(getattr(self._classifier_panel, "_auto_dt", []) or []),
                }
            else:
                prev_cls = {
                    "numeric": list(self.bridge.get("num_cols") or []),
                    "categorical": list(self.bridge.get("cat_cols") or []),
                    "datetime": list(self.bridge.get("dt_cols") or []),
                }
        # Snapshot initial classification baseline before recording steps so toggle/delete can revert cleanly
        if hasattr(self.bridge, "pipeline") and table_key not in self.bridge.pipeline.base_classifications:
            self.bridge.pipeline.base_classifications[table_key] = {
                "numeric": list(prev_cls.get("numeric") or []),
                "categorical": list(prev_cls.get("categorical") or []),
                "datetime": list(prev_cls.get("datetime") or []),
            }
        # Store active table's classification in both global and per-table maps
        self.bridge.set("num_cols", cleaned["numeric"])
        self.bridge.set("cat_cols", cleaned["categorical"])
        self.bridge.set("dt_cols", cleaned["datetime"])
        all_cls[table_key] = cleaned
        self.bridge.set("table_classifications", all_cls)
        if getattr(self, "_descriptive_overview_panel", None) is not None:
            self._descriptive_overview_panel.set_classification(cleaned)
        # Record individual per-column classification changes in Applied Steps
        if hasattr(self.bridge, "record_pipeline_step") and self.bridge.df is not None:
            role_labels = {"numeric": "Numeric", "categorical": "Categorical", "datetime": "Date/Time"}
            prev_map = {}
            for rk, rlbl in role_labels.items():
                for c in (prev_cls.get(rk) or []):
                    prev_map[c] = rlbl
            changes = []
            for rk, rlbl in role_labels.items():
                for c in cleaned[rk]:
                    old_rlbl = prev_map.get(c)
                    if old_rlbl and old_rlbl != rlbl:
                        changes.append((c, old_rlbl, rlbl))
            if changes:
                for col_name, old_rlbl, new_rlbl in changes:
                    self.bridge.record_pipeline_step(
                        "column_classification",
                        f"Classify '{col_name}': {old_rlbl} → {new_rlbl}",
                        {"table": table_key, "col": col_name, "from_role": old_rlbl, "to_role": new_rlbl},
                        self.bridge.df,
                        emit_df_changed=False,
                        table=table_key,
                    )
            else:
                n_num = len(cleaned["numeric"])
                n_cat = len(cleaned["categorical"])
                n_dt = len(cleaned["datetime"])
                self.bridge.record_pipeline_step(
                    "column_classification",
                    f"Confirm Classification ({n_num} num, {n_cat} cat, {n_dt} dt)",
                    {"table": table_key, **cleaned},
                    self.bridge.df,
                    emit_df_changed=False,
                    table=table_key,
                )
        # Baseline the value-profile fingerprint NOW so later Dtype
        # Transformer conversions (string -> date/time objects) are detected
        # as changes and the stats label re-derives those columns.
        self._update_preview_label()
        if self._classifier_panel is not None:
            self._classifier_panel._auto_num = list(cleaned["numeric"])
            self._classifier_panel._auto_cat = list(cleaned["categorical"])
            self._classifier_panel._auto_dt = list(cleaned["datetime"])
            model = getattr(self.bridge, "data_model", None)
            if model is not None and table_key in getattr(model, "tables", {}):
                self._classifier_panel.set_status(
                    f"✓ Classification applied for {table_key}"
                )
            else:
                self._classifier_panel.set_status("✓ Classification applied")
        self.classification_ready.emit(cleaned)

    def _on_classification_ready(self, classification: dict) -> None:
        """Stay on Upload page after applying classification (user navigates via Go to Analysis)."""
        return

    def _on_go_analysis(self) -> None:
        """Proceed to the Analysis page via the 'Go to Analysis' button."""
        self._mark_dataset_analysed()
        self.navigate_requested.emit("analysis")

    def _mark_dataset_analysed(self) -> None:
        """Count this dataset as analysed on the way to the Analysis page.

        This is one of the two points that make a dataset "counted": reaching
        the analysis stage counts even if the user never generates a chart.
        The bridge de-duplicates on file name + size, so pressing this twice,
        or re-analysing the same file in a later session, does not inflate the
        Home counter -- while an updated file of the same name does count.
        """
        if self.bridge.df is None:
            return
        self.bridge.record_dataset_analysed()
