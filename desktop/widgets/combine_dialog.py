"""desktop/widgets/combine_dialog.py -- Multi-Dataset Union, Join & Relationship Model dialog."""
from __future__ import annotations
from desktop.widgets import block_signals

import logging
import uuid
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QSize, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QTableView,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from desktop.widgets.relationship_canvas import RelationshipCanvas
from desktop.widgets.icon_registry import get_icon
from desktop.widgets.resizable_table import ResizableTableView
from services.data_engine import excel_sheet_names
from services.dataset_composer import (
    ComposeSource,
    compose_join,
    compose_union,
    inspect_source_schema,
    load_source_lazy,
    suggest_join_keys,
)
from services.relationship_model import (
    ModelTable,
    Relationship,
    RelationshipModel,
    VALID_CARDINALITIES,
    auto_detect_relationships,
)

log = logging.getLogger(__name__)

_CARDINALITY_LABELS: dict[str, str] = {
    "N:1": "Many → One (N:1)",
    "1:1": "One → One (1:1)",
    "1:N": "One → Many (1:N)",
    "M:N": "Many ↔ Many (M:N)",
}


class _ModelTableLoadWorker(QThread):
    """Background loader for newly added RelationshipModel tables."""

    loaded = Signal(dict)
    failed = Signal(str)

    def __init__(self, pending_sources: list[dict], parent=None) -> None:
        super().__init__(parent)
        self._pending_sources = list(pending_sources)

    def run(self) -> None:
        """Materialize newly added tables off the Qt main thread."""
        frames: dict[str, Any] = {}
        try:
            for s in self._pending_sources:
                if self.isInterruptionRequested():
                    return
                name = s["name"]
                src = ComposeSource(
                    name=name,
                    path=Path(s["path"]),
                    sheet_name=s.get("sheet_name"),
                )
                frames[name] = load_source_lazy(src).collect()
            if self.isInterruptionRequested():
                return
            self.loaded.emit(frames)
        except Exception as exc:
            log.debug("background model table load failed", exc_info=True)
            self.failed.emit(str(exc))


class _ModeTabWidget(QTabWidget):
    """QTabWidget that uses current-page sizeHint for compact tabs.

    QTabWidget's default sizeHint is the max across all pages, which makes the
    compact Union tab leave a large empty gap. For compact indices we report the
    current page sizeHint; other tabs keep the normal Qt behavior.
    """

    def __init__(self, parent=None):
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._compact_indices = {0}  # Union tab

    def _use_compact(self) -> bool:
        """Perform use compact."""
        return self.currentIndex() in self._compact_indices

    def sizeHint(self):  # noqa: N802
        """Return the preferred widget size."""
        if not self._use_compact():
            return super().sizeHint()
        cur = self.currentWidget()
        if cur is None:
            return super().sizeHint()
        hint = cur.sizeHint()
        bar = self.tabBar()
        if bar is not None:
            hint.setHeight(hint.height() + bar.sizeHint().height() + 8)
        return hint

    def minimumSizeHint(self):  # noqa: N802
        """Return the minimum widget size."""
        if not self._use_compact():
            return super().minimumSizeHint()
        cur = self.currentWidget()
        if cur is None:
            return super().minimumSizeHint()
        hint = cur.minimumSizeHint()
        bar = self.tabBar()
        if bar is not None:
            hint.setHeight(hint.height() + bar.minimumSizeHint().height() + 8)
        return hint


class CombineDatasetsDialog(QDialog):
    """Combine multiple CSV/Parquet/Excel datasets via Union, Join, or Relationship Model."""

    def __init__(self, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.setWindowTitle("Combine / Merge Datasets")
        self.setMinimumSize(940, 720)
        self._sources: list[dict[str, Any]] = []  # [{"name": str, "path": str, "sheet_name": Any, "columns": list[str], "dtypes": dict}]
        self._join_rows: list[dict[str, Any]] = []
        # Relationship Model state
        self._model_roles: dict[str, str] = {}
        self._auto_calendar_enabled: bool = False
        self._existing_date_table: Optional[str] = None
        self._existing_date_col: Optional[str] = None
        self._model_sort_by: dict[str, dict[str, str]] = {}
        self._model_rels: list[dict[str, Any]] = []
        self._selected_rel_id: str = ""
        self._model_diagnostics: dict[str, dict] = {}
        self._existing_model: Optional[RelationshipModel] = None
        self._preloaded_frames: dict[str, Any] = {}
        self._model_load_worker: Optional[_ModelTableLoadWorker] = None
        self._auto_detected_once: bool = False
        self._syncing_rel_editor = False
        self._build_ui()

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setSpacing(10)

        # Keep header clean; full help is available on hover.
        intro = QLabel("ℹ  Hover for mode details")
        intro.setProperty("class", "faint")
        intro.setToolTip(
            "Append (Union): stack rows from files with the same structure.\n"
            "Merge (Join): combine columns using matching keys.\n"
            "Relationship Model: keep tables separate and link them (star schema)."
        )
        root.addWidget(intro)

        # File picker bar + list
        file_bar = QHBoxLayout()
        self.btn_add_files = QPushButton("Local Files")
        _ico_lf = get_icon("unify.local_files")
        if not _ico_lf.isNull():
            self.btn_add_files.setIcon(_ico_lf)
            self.btn_add_files.setIconSize(QSize(18, 18))
        self.btn_add_files.setProperty("kind", "primary")
        self.btn_add_files.setToolTip("Add local CSV, Parquet, or Excel files.")
        self.btn_add_files.clicked.connect(self._on_add_files)
        self.btn_add_cloud = QPushButton("Cloud")
        _ico_cl = get_icon("unify.cloud")
        if not _ico_cl.isNull():
            self.btn_add_cloud.setIcon(_ico_cl)
            self.btn_add_cloud.setIconSize(QSize(18, 18))
        self.btn_add_cloud.setProperty("kind", "secondary")
        self.btn_add_cloud.setToolTip(
            "Import a dataset from Google Drive, OneDrive, or SharePoint into this Union, Join, or Relationship Model."
        )
        self.btn_add_cloud.clicked.connect(self._on_add_cloud_file)
        self.btn_remove_file = QPushButton("Remove Selected")
        _ico_rm = get_icon("unify.remove_selected")
        if not _ico_rm.isNull():
            self.btn_remove_file.setIcon(_ico_rm)
            self.btn_remove_file.setIconSize(QSize(18, 18))
        self.btn_remove_file.setProperty("kind", "secondary")
        self.btn_remove_file.clicked.connect(self._on_remove_selected)
        file_bar.addWidget(self.btn_add_files)
        file_bar.addWidget(self.btn_add_cloud)
        file_bar.addWidget(self.btn_remove_file)
        file_bar.addStretch()
        root.addLayout(file_bar)

        self.list_files = QListWidget()
        self.list_files.setMaximumHeight(110)
        root.addWidget(self.list_files)

        # Mode tabs: Union vs Join vs Relationship Model
        self.tabs = _ModeTabWidget()
        self.tabs.setIconSize(QSize(18, 18))

        # Tab 0: Union / Append
        union_tab = QWidget()
        u_lay = QVBoxLayout(union_tab)
        u_lay.setContentsMargins(14, 14, 14, 14)
        u_lay.setSpacing(12)

        # Consolidated guide note (compact, so preview area gets space)
        note_frame = QFrame()
        note_frame.setObjectName("unionGuideNote")
        note_frame.setStyleSheet(
            "QFrame#unionGuideNote {"
            "  border: 1px solid rgba(120, 120, 120, 0.25);"
            "  border-radius: 8px;"
            "  background: rgba(127, 127, 127, 0.06);"
            "}"
        )
        note_lay = QVBoxLayout(note_frame)
        note_lay.setContentsMargins(12, 10, 12, 10)
        note_lay.setSpacing(4)

        union_title = QLabel("Stack files vertically (Append / Union)")
        union_title.setStyleSheet("font-size: 13px; font-weight: 600;")
        note_lay.addWidget(union_title)

        union_desc = QLabel(
            "Use when files share the same structure (e.g. monthly or regional exports). "
            "Rows are appended top-to-bottom, columns match by name, and missing columns are filled with nulls. "
            "Steps: Add 2+ files → choose options → Test & Preview → Combine & Load."
        )
        union_desc.setWordWrap(True)
        union_desc.setProperty("class", "muted")
        note_lay.addWidget(union_desc)
        u_lay.addWidget(note_frame)

        # Option 1: Optional source filename column (off by default to avoid surprise columns)
        src_row = QHBoxLayout()
        src_row.setContentsMargins(0, 4, 0, 0)
        src_row.setSpacing(10)
        self.chk_source_col = QCheckBox("Add source file name column (optional)")
        self.chk_source_col.setChecked(False)
        self.chk_source_col.setToolTip(
            "Adds a column that records which input file each row came from. "
            "Useful when appending monthly/regional files; leave off if you don't need it."
        )
        self.lbl_source_col_name = QLabel("Column name:")
        self.lbl_source_col_name.setProperty("class", "muted")
        self.txt_source_col = QLineEdit("_source_file")
        self.txt_source_col.setMaximumWidth(220)
        self.txt_source_col.setPlaceholderText("_source_file")
        self.txt_source_col.setToolTip("Name for the added source-file column")

        def _sync_source_col_ui(checked: bool) -> None:
            self.lbl_source_col_name.setVisible(checked)
            self.txt_source_col.setVisible(checked)
            self.txt_source_col.setEnabled(checked)
            # Union tab is compact-sized to content; update cap when content height changes.
            if getattr(self, "tabs", None) is not None and self.tabs.currentIndex() == 0:
                try:
                    self.tabs.setMaximumHeight(225)
                    self.tabs.updateGeometry()
                except Exception:
                    pass

        self.chk_source_col.toggled.connect(_sync_source_col_ui)
        src_row.addWidget(self.chk_source_col)
        src_row.addWidget(self.lbl_source_col_name)
        src_row.addWidget(self.txt_source_col)
        src_row.addStretch()
        u_lay.addLayout(src_row)
        _sync_source_col_ui(self.chk_source_col.isChecked())

        # Option 2: DuckDB streaming (flush-left aligned directly under Option 1)
        self.chk_duckdb_union = QCheckBox(
            "Stream large CSVs via embedded DuckDB (out-of-core disk spill)"
        )
        self.chk_duckdb_union.setChecked(True)
        self.chk_duckdb_union.setToolTip(
            "Recommended for large multi-hundred-MB CSVs to keep RAM usage low."
        )
        u_lay.addWidget(self.chk_duckdb_union)

        self.tabs.addTab(union_tab, get_icon("unify.union"), "Append Rows (Union)")

        # Tab 1: Join / Flat Denormalized Merge
        join_tab = QWidget()
        j_lay = QVBoxLayout(join_tab)
        top_row = QHBoxLayout()
        top_row.addWidget(QLabel("Primary (Fact) dataset:"))
        self.cmb_fact = QComboBox()
        self.cmb_fact.currentIndexChanged.connect(self._rebuild_join_configs)
        top_row.addWidget(self.cmb_fact, stretch=1)
        j_lay.addLayout(top_row)

        self._join_scroll = QScrollArea()
        self._join_scroll.setWidgetResizable(True)
        self._join_container = QWidget()
        self._join_layout = QVBoxLayout(self._join_container)
        self._join_layout.setContentsMargins(4, 4, 4, 4)
        self._join_layout.addStretch()
        self._join_scroll.setWidget(self._join_container)
        j_lay.addWidget(self._join_scroll, stretch=1)
        self.tabs.addTab(join_tab, get_icon("unify.join"), "Merge Columns (Join)")

        # Tab 2: logical Relationship Model (Star Schema)
        model_tab = self._build_relationship_tab()
        self.tabs.addTab(model_tab, get_icon("unify.model"), "Relationship Model (Star Schema)")

        self.tabs.currentChanged.connect(self._on_tab_changed)
        self._root_layout = root
        # Union tab is compact; give the preview table the extra space by default.
        self.tabs.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        root.addWidget(self.tabs, stretch=0)

        # Schema preview strip
        prev_row = QHBoxLayout()
        self.btn_preview = QPushButton("Test && Preview Schema (50 rows)")
        _ico_pv = get_icon("unify.preview")
        if not _ico_pv.isNull():
            self.btn_preview.setIcon(_ico_pv)
            self.btn_preview.setIconSize(QSize(18, 18))
        self.btn_preview.setProperty("kind", "secondary")
        self.btn_preview.clicked.connect(self._on_preview)
        self.lbl_preview = QLabel("Add 2+ files to combine, merge, or build a Relationship Model.")
        self.lbl_preview.setWordWrap(True)
        self.lbl_preview.setProperty("class", "faint")
        prev_row.addWidget(self.btn_preview)
        prev_row.addWidget(self.lbl_preview, stretch=1)
        root.addLayout(prev_row)

        # Actual data preview table (populated by "Test & Preview Schema")
        self.preview_table = ResizableTableView(None, self)
        self.preview_table.setMinimumHeight(180)
        self.preview_table.setVisible(True)
        self.preview_table.setToolTip(
            "Sampled preview of the combined result. Use this to confirm columns/rows before loading."
        )
        root.addWidget(self.preview_table, stretch=1)

        # Accept / Cancel buttons
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel,
        )
        ok_btn = self.buttons.button(QDialogButtonBox.Ok)
        if ok_btn is not None:
            ok_btn.setText("Combine && Load Dataset →")
            ok_btn.setProperty("kind", "primary")
        cancel_btn = self.buttons.button(QDialogButtonBox.Cancel)
        if cancel_btn is not None:
            cancel_btn.setProperty("kind", "secondary")
        self.buttons.accepted.connect(self._on_accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

        # Apply initial compact sizing for Union tab (after all widgets exist).
        self._on_tab_changed(self.tabs.currentIndex())

    def _build_relationship_tab(self) -> QWidget:
        """Build relationship tab."""
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(6, 8, 6, 6)
        lay.setSpacing(8)

        # Toolbar: Primary table + Auto-Detect + Add/Remove Link
        bar = QHBoxLayout()
        bar.setSpacing(6)
        bar.addWidget(QLabel("Primary table:"))
        self.cmb_model_default = QComboBox()
        self.cmb_model_default.setMinimumWidth(160)
        self.cmb_model_default.currentTextChanged.connect(self._on_model_default_changed)
        bar.addWidget(self.cmb_model_default)

        self.btn_auto_rel = QPushButton("Auto-Detect Keys")
        _ico_auto_k = get_icon("unify.auto_detect_keys")
        if not _ico_auto_k.isNull():
            self.btn_auto_rel.setIcon(_ico_auto_k)
            self.btn_auto_rel.setIconSize(QSize(18, 18))
        self.btn_auto_rel.setProperty("kind", "ghost")
        self.btn_auto_rel.setToolTip(
            "Inspect table schemas and key uniqueness to automatically link Fact & Dim tables."
        )
        self.btn_auto_rel.clicked.connect(self._on_auto_detect_relationships)
        bar.addWidget(self.btn_auto_rel)

        self.btn_add_rel = QPushButton("Add Link")
        _ico_add_lnk = get_icon("unify.add_link")
        if not _ico_add_lnk.isNull():
            self.btn_add_rel.setIcon(_ico_add_lnk)
            self.btn_add_rel.setIconSize(QSize(18, 18))
        self.btn_add_rel.setProperty("kind", "ghost")
        self.btn_add_rel.clicked.connect(self._on_add_relationship)
        bar.addWidget(self.btn_add_rel)

        self.btn_del_rel = QPushButton("Remove Link")
        _ico_rm_lnk = get_icon("unify.remove_link")
        if not _ico_rm_lnk.isNull():
            self.btn_del_rel.setIcon(_ico_rm_lnk)
            self.btn_del_rel.setIconSize(QSize(18, 18))
        self.btn_del_rel.setProperty("kind", "ghost")
        self.btn_del_rel.setEnabled(False)
        self.btn_del_rel.clicked.connect(self._on_remove_relationship)
        bar.addWidget(self.btn_del_rel)

        self.btn_model_tools = QToolButton()
        self.btn_model_tools.setText("Schema Tools ▾")
        self.btn_model_tools.setPopupMode(QToolButton.InstantPopup)
        self.btn_model_tools.setToolTip(
            "Optional Star Schema helpers: auto-generate a Calendar Date Table for YTD/YoY "
            "or configure Sort-by-Column (e.g. sort Month by MonthNum)."
        )
        tools_menu = QMenu(self.btn_model_tools)
        self._act_auto_cal = tools_menu.addAction("Auto-Generate Calendar Date Table")
        self._act_auto_cal.setCheckable(True)
        self._act_auto_cal.setChecked(False)
        self._act_auto_cal.setToolTip(
            "Create a Calendar table (Date, Year, Quarter, Month, MonthNum, DayOfWeek) "
            "with automatic Sort-by-Column and link it to your primary date column."
        )
        self._act_auto_cal.toggled.connect(self._on_toggle_auto_calendar)
        self._act_del_cal = tools_menu.addAction("Delete Calendar Date Table")
        self._act_del_cal.setToolTip("Remove the generated Calendar dimension table and all of its relationships.")
        self._act_del_cal.setEnabled(False)
        self._act_del_cal.triggered.connect(self._on_delete_calendar_table)
        tools_menu.addSeparator()
        act_sort_by = tools_menu.addAction("Sort Column by Another Column…")
        act_sort_by.setToolTip(
            "Define custom label order (e.g. sort MonthName by MonthNum) across all charts and slicers."
        )
        act_sort_by.triggered.connect(self._on_configure_sort_by)
        act_arrange = tools_menu.addAction("Auto-Arrange Star Schema")
        act_arrange.setToolTip("Arrange Dimension tables on the left and Fact tables on the right.")
        act_arrange.triggered.connect(lambda: self.rel_canvas.auto_arrange())
        self.btn_model_tools.setMenu(tools_menu)
        bar.addWidget(self.btn_model_tools)
        bar.addStretch(1)
        lay.addLayout(bar)

        # Interactive executive Star Schema Canvas (drag column-to-column to link)
        self.rel_canvas = RelationshipCanvas(tab)
        self.rel_canvas.relationship_selected.connect(self._on_canvas_rel_selected)
        self.rel_canvas.link_requested.connect(self._on_canvas_link_requested)
        self.rel_canvas.table_role_toggled.connect(self._on_canvas_toggle_table_role)
        self.rel_canvas.table_default_requested.connect(self._on_canvas_set_default_table)
        self.rel_canvas.table_link_requested.connect(self._on_canvas_open_add_link_for_table)
        self.rel_canvas.table_delete_requested.connect(self._on_canvas_delete_table)
        self.rel_canvas.relationship_toggle_active.connect(self._on_canvas_toggle_rel_active)
        self.rel_canvas.relationship_delete_requested.connect(self._on_canvas_delete_rel)
        lay.addWidget(self.rel_canvas, stretch=1)

        # Compact Inspector Panel for the currently selected relationship
        insp_frame = QFrame()
        insp_frame.setObjectName("relInspectorBar")
        insp_frame.setStyleSheet(
            "QFrame#relInspectorBar { border: 1px solid rgba(128,128,128,0.28); "
            "border-radius: 6px; padding: 6px; }"
        )
        insp_lay = QVBoxLayout(insp_frame)
        insp_lay.setContentsMargins(8, 6, 8, 6)
        insp_lay.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        row1.addWidget(QLabel("From:"))
        self.cmb_rel_from_tbl = QComboBox()
        self.cmb_rel_from_col = QComboBox()
        row1.addWidget(self.cmb_rel_from_tbl, stretch=1)
        row1.addWidget(self.cmb_rel_from_col, stretch=1)

        row1.addWidget(QLabel("→ To:"))
        self.cmb_rel_to_tbl = QComboBox()
        self.cmb_rel_to_col = QComboBox()
        row1.addWidget(self.cmb_rel_to_tbl, stretch=1)
        row1.addWidget(self.cmb_rel_to_col, stretch=1)
        insp_lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(QLabel("Cardinality:"))
        self.lbl_rel_card = QLabel("—")
        self.lbl_rel_card.setStyleSheet(
            "QLabel { padding: 2px 8px; border-radius: 4px; "
            "background: rgba(99, 102, 241, 0.14); font-weight: 600; font-size: 11px; }"
        )
        self.lbl_rel_card.setToolTip(
            "Auto-detected from key uniqueness in your data:\n"
            "• Many → One (N:1): Many rows on left match one unique row on right (Fact → Lookup).\n"
            "• One → One (1:1): Unique key on both sides.\n"
            "• One → Many (1:N): One unique row on left matches many rows on right.\n"
            "• Many ↔ Many (M:N): Repeated keys on both sides (auto-deduplicated to prevent row inflation)."
        )
        row2.addWidget(self.lbl_rel_card)

        self.chk_rel_active = QCheckBox("Active")
        self.chk_rel_active.setChecked(True)
        self.chk_rel_active.setToolTip(
            "Keep checked for the primary active path between two tables.\n"
            "Uncheck for secondary/role-playing links (e.g. ShipDate) and activate them on demand\n"
            "inside a metric using CALCULATE(..., USERELATIONSHIP(From.Col, To.Col))."
        )
        row2.addWidget(self.chk_rel_active)

        self.lbl_rel_diag = QLabel(
            "Drag a column onto another table to link, click Add Link, or click Auto-Detect Keys."
        )
        self.lbl_rel_diag.setProperty("class", "faint")
        self.lbl_rel_diag.setWordWrap(False)
        row2.addWidget(self.lbl_rel_diag, stretch=1)
        insp_lay.addLayout(row2)

        # Wire inspector controls
        self.cmb_rel_from_tbl.currentTextChanged.connect(self._on_rel_from_table_changed)
        self.cmb_rel_to_tbl.currentTextChanged.connect(self._on_rel_to_table_changed)
        self.cmb_rel_from_col.currentTextChanged.connect(self._on_rel_editor_changed)
        self.cmb_rel_to_col.currentTextChanged.connect(self._on_rel_editor_changed)
        self.chk_rel_active.toggled.connect(self._on_rel_editor_changed)

        self._set_rel_editor_enabled(False)
        lay.addWidget(insp_frame)
        return tab

    def _on_tab_changed(self, index: int) -> None:
        # Keep Union tab compact so the preview table gets the free vertical space.
        # Join needs some room but still benefits from preview; Model needs full space.
        """Handle the tab changed event."""
        is_union = index == 0
        is_model = index == 2
        root = getattr(self, "_root_layout", None)
        try:
            self.tabs.setSizePolicy(
                QSizePolicy.Preferred,
                QSizePolicy.Maximum if is_union else QSizePolicy.Expanding,
            )
            # QTabWidget sizeHint is based on the largest tab; cap Union explicitly.
            self.tabs.setMaximumHeight(16777215)
            if is_union:
                # Compact cap: avoid tallest-tab / word-wrap sizeHint inflation gap.
                self.tabs.setMaximumHeight(225)

            if hasattr(self, "preview_table"):
                # Data preview is for Union/Join; Relationship Model is validated separately.
                self.preview_table.setVisible(not is_model)
                if is_model and "Preview OK:" in (self.lbl_preview.text() or ""):
                    self.lbl_preview.setText("Validate the relationship model to check links and keys.")

            if root is not None and hasattr(self, "preview_table"):
                if is_model:
                    root.setStretchFactor(self.tabs, 1)
                    root.setStretchFactor(self.preview_table, 0)
                elif is_union:
                    root.setStretchFactor(self.tabs, 0)
                    root.setStretchFactor(self.preview_table, 1)
                else:
                    root.setStretchFactor(self.tabs, 1)
                    root.setStretchFactor(self.preview_table, 1)
            self.tabs.updateGeometry()
        except Exception:
            pass

        ok_btn = self.buttons.button(QDialogButtonBox.Ok)
        if ok_btn is not None:
            if index == 2:
                ok_btn.setText("Load Relationship Model →")
                self.btn_preview.setText("Validate Relationship Model")
            else:
                ok_btn.setText("Combine && Load Dataset →")
                self.btn_preview.setText("Test && Preview Schema (50 rows)")
        if index == 2:
            if (
                len(self._sources) >= 2
                and not self._model_rels
                and self._existing_model is None
                and not self._auto_detected_once
            ):
                self._auto_detected_once = True
                self._on_auto_detect_relationships()
            else:
                self._redraw_relationship_canvas()

    # -- Public helpers -----------------------------------------------------

    def add_source_path(
        self,
        path: str | Path,
        sheet_name: Any = None,
        *,
        cloud_ref: Any = None,
    ) -> dict[str, Any]:
        """Inspect file schema cheaply (header/few rows) and register it."""
        p = Path(path).expanduser().resolve()
        cloud_ref_dict: Optional[dict[str, Any]] = None
        display_stem = p.stem
        display_file = p.name
        if cloud_ref is not None:
            if hasattr(cloud_ref, "to_dict"):
                cloud_ref_dict = cloud_ref.to_dict()
                eff_name = cloud_ref.effective_filename()
            elif isinstance(cloud_ref, dict):
                cloud_ref_dict = dict(cloud_ref)
                eff_name = str(cloud_ref_dict.get("name") or p.name)
            else:
                eff_name = p.name
            if eff_name:
                display_file = eff_name
                display_stem = Path(eff_name).stem or p.stem

        ext = p.suffix.lower()
        if ext in (".xlsx", ".xlsm", ".xlsb", ".xls") and sheet_name is None:
            sheets = excel_sheet_names(p)
            sheet_name = sheets[0] if sheets else 0
            if len(sheets) > 1 and self.isVisible():
                picked, ok = QInputDialog.getItem(
                    self, "Select Excel Sheet",
                    f"Choose sheet from {display_file}:", sheets, 0, False,
                )
                if ok and picked:
                    sheet_name = picked
        info = inspect_source_schema(
            ComposeSource(name=display_stem, path=p, sheet_name=sheet_name),
            sample_rows=5,
        )
        base_name = display_stem if sheet_name is None else f"{display_stem}:{sheet_name}"
        disp_name = base_name
        existing_names = {s["name"] for s in self._sources}
        suffix_n = 2
        while disp_name in existing_names:
            disp_name = f"{base_name}_{suffix_n}"
            suffix_n += 1

        entry: dict[str, Any] = {
            "name": disp_name,
            "path": str(p),
            "sheet_name": sheet_name,
            "columns": list(info["columns"]),
            "dtypes": dict(info["dtypes"]),
        }
        if cloud_ref_dict:
            entry["cloud_ref"] = cloud_ref_dict
        self._sources.append(entry)
        self._model_roles.setdefault(disp_name, "fact")
        self._auto_detected_once = False
        self._refresh_source_widgets()
        return entry

    def load_existing_model(self, model: RelationshipModel) -> None:
        """Pre-populate the dialog from an already-loaded RelationshipModel for re-editing."""
        from services.relationship_model import _is_calendar_table_name

        self._existing_model = model
        self._sources.clear()
        self._model_roles = {}
        self._model_diagnostics = {}
        self._model_sort_by = {}
        dt_info = model.get_date_table() if hasattr(model, "get_date_table") else None
        self._existing_date_table = dt_info[0] if dt_info else None
        self._existing_date_col = dt_info[1] if dt_info else None

        has_cal = False
        for name, meta in model.tables.items():
            is_cal = (name == self._existing_date_table) or _is_calendar_table_name(name, meta.columns or [])
            if is_cal:
                has_cal = True
            role = "dim" if is_cal else str(meta.role or "fact")
            self._sources.append({
                "name": name,
                "path": str(meta.source_path or meta.dataset_uri or ""),
                "source_path": str(meta.source_path or ""),
                "sheet_name": getattr(meta, "sheet_name", None),
                "separator": getattr(meta, "separator", None),
                "cloud_ref": (
                    dict(meta.cloud_ref)
                    if isinstance(getattr(meta, "cloud_ref", None), dict)
                    else None
                ),
                "display_name": str(getattr(meta, "display_name", "") or ""),
                "is_derived": bool(getattr(meta, "is_derived", False)),
                "derivation_recipe": (
                    dict(meta.derivation_recipe)
                    if isinstance(getattr(meta, "derivation_recipe", None), dict)
                    else {}
                ),
                "is_date_table": bool(getattr(meta, "is_date_table", False)),
                "date_column": str(getattr(meta, "date_column", "") or ""),
                "columns": list(meta.columns or []),
                "dtypes": dict(meta.dtypes or {}),
                "in_memory": True,
                "is_calendar": is_cal,
            })
            self._model_roles[name] = role
            if getattr(meta, "sort_by", None):
                self._model_sort_by[name] = dict(meta.sort_by)

        self._auto_calendar_enabled = has_cal
        if hasattr(self, "_act_auto_cal"):
            with block_signals(self._act_auto_cal):
                self._act_auto_cal.setChecked(has_cal)
        if hasattr(self, "_act_del_cal"):
            self._act_del_cal.setEnabled(has_cal)

        self._model_rels = [r.to_dict() for r in (model.relationships or [])]
        self._selected_rel_id = self._model_rels[0]["id"] if self._model_rels else ""

        # Run diagnostics on existing relationships so valid Calendar links show green immediately
        try:
            val = model.validate_model()
            self._model_diagnostics = val.get("diagnostics") or {}
        except Exception:
            pass

        self._refresh_source_widgets()
        if model.default_table:
            idx = self.cmb_model_default.findText(model.default_table)
            if idx >= 0:
                self.cmb_model_default.setCurrentIndex(idx)

        # Switch directly to Relationship Model tab
        self.tabs.setCurrentIndex(2)
        self.setWindowTitle("Edit Relationship Model")
        ok_btn = self.buttons.button(QDialogButtonBox.Ok)
        if ok_btn is not None:
            ok_btn.setText("Save Relationships")

        # Restore saved node coordinates if present
        positions = {
            name: tuple(meta.position)
            for name, meta in model.tables.items()
            if getattr(meta, "position", None)
        }
        self._redraw_relationship_canvas(saved_positions=positions or None)
        self._load_selected_rel_into_editor()

    def _sample_frame_for_source(self, src_dict: dict, max_rows: int = 5_000):
        """Perform sample frame for source."""
        name = src_dict["name"]
        if self._existing_model is not None and name in self._existing_model.tables:
            df = self._existing_model.get_frame(name)
            if df is not None:
                return df.head(max_rows)
        if name in self._preloaded_frames and self._preloaded_frames[name] is not None:
            return self._preloaded_frames[name].head(max_rows)
        src = ComposeSource(
            name=name,
            path=Path(src_dict["path"]),
            sheet_name=src_dict.get("sheet_name"),
        )
        return load_source_lazy(src).head(max_rows).collect()

    def apply_to_model(self, model: RelationshipModel) -> RelationshipModel:
        """Return an updated RelationshipModel reflecting edits made in this dialog."""
        from services.relationship_model import _is_calendar_table_name

        positions = self.rel_canvas.node_positions()
        new_tables: dict[str, ModelTable] = {}
        new_frames: dict[str, Any] = {}
        cal_pos = positions.get("Calendar")
        if cal_pos is None and "Calendar" in model.tables:
            cal_pos = model.tables["Calendar"].position
        cal_custom_sort = dict(self._model_sort_by.get("Calendar") or {})

        for s in self._sources:
            name = s["name"]
            is_cal = bool(s.get("is_calendar")) or _is_calendar_table_name(name, s.get("columns") or [])
            # Always regenerate Calendar over the FULL frames below when auto-calendar is enabled
            # (never persisting the 5,000-row dialog sample with empty sort_by).
            if self._auto_calendar_enabled and name == "Calendar":
                continue
            role = "dim" if is_cal else self._model_roles.get(name, "fact")
            pos = positions.get(name)
            if name in model.tables:
                old_meta = model.tables[name]
                df = model.get_frame(name)
                sort_rules = dict(self._model_sort_by.get(name) or getattr(old_meta, "sort_by", None) or {})
                new_tables[name] = ModelTable(
                    name=name,
                    role=role,
                    source_path=str(s.get("source_path") or old_meta.source_path or ""),
                    sheet_name=s.get("sheet_name") if s.get("sheet_name") is not None else old_meta.sheet_name,
                    separator=s.get("separator") if s.get("separator") is not None else getattr(old_meta, "separator", None),
                    cloud_ref=(
                        dict(s["cloud_ref"])
                        if isinstance(s.get("cloud_ref"), dict)
                        else (
                            dict(old_meta.cloud_ref)
                            if isinstance(getattr(old_meta, "cloud_ref", None), dict)
                            else None
                        )
                    ),
                    rows=int(df.height) if df is not None else old_meta.rows,
                    cols=int(df.width) if df is not None else old_meta.cols,
                    columns=list(df.columns) if df is not None else list(old_meta.columns),
                    dtypes={c: str(dt) for c, dt in df.schema.items()} if df is not None else dict(old_meta.dtypes),
                    dataset_uri=old_meta.dataset_uri,
                    dataset_hash=old_meta.dataset_hash,
                    position=pos or old_meta.position,
                    display_name=str(s.get("display_name") or old_meta.display_name or ""),
                    is_date_table=bool(s.get("is_date_table", old_meta.is_date_table)),
                    date_column=str(s.get("date_column") or old_meta.date_column or ""),
                    sort_by=sort_rules,
                    is_derived=bool(s.get("is_derived", old_meta.is_derived)),
                    derivation_recipe=(
                        dict(s["derivation_recipe"])
                        if isinstance(s.get("derivation_recipe"), dict) and s["derivation_recipe"]
                        else dict(old_meta.derivation_recipe or {})
                    ),
                )
                if df is not None:
                    new_frames[name] = df
            else:
                df = self._preloaded_frames.get(name)
                if df is None and s.get("path"):
                    log.warning("apply_to_model: table '%s' missing from preloaded frames; loading synchronously", name)
                    src = ComposeSource(
                        name=name,
                        path=Path(s["path"]),
                        sheet_name=s.get("sheet_name"),
                        separator=str(s.get("separator") or ""),
                    )
                    df = load_source_lazy(src).collect()
                if df is not None:
                    new_tables[name] = ModelTable(
                        name=name,
                        role=role,
                        source_path=str(s.get("source_path") or s.get("path") or ""),
                        sheet_name=s.get("sheet_name"),
                        separator=s.get("separator"),
                        cloud_ref=dict(s["cloud_ref"]) if isinstance(s.get("cloud_ref"), dict) else None,
                        rows=int(df.height),
                        cols=int(df.width),
                        columns=list(df.columns),
                        dtypes={c: str(dt) for c, dt in df.schema.items()},
                        dataset_uri=str(s.get("path") or ""),
                        position=pos or (0.0, 0.0),
                        display_name=str(s.get("display_name") or ""),
                        is_date_table=bool(s.get("is_date_table", False)),
                        date_column=str(s.get("date_column") or ""),
                        sort_by=dict(self._model_sort_by.get(name) or {}),
                        is_derived=bool(s.get("is_derived", False)),
                        derivation_recipe=(
                            dict(s["derivation_recipe"])
                            if isinstance(s.get("derivation_recipe"), dict)
                            else {}
                        ),
                    )
                    new_frames[name] = df

        default_tbl = self.cmb_model_default.currentText()
        if default_tbl not in new_tables and new_tables:
            facts = [t for t, mt in new_tables.items() if mt.role == "fact"]
            default_tbl = facts[0] if facts else next(iter(new_tables.keys()))

        updated = RelationshipModel(
            tables=new_tables,
            relationships=[],
            default_table=default_tbl,
            frames=new_frames,
            semantic_catalog=getattr(model, "semantic_catalog", None),
        )

        # Regenerate Calendar over the FULL frames whenever Calendar is enabled
        has_explicit_cal_rels = any(
            r.get("from_table") == "Calendar" or r.get("to_table") == "Calendar"
            for r in self._model_rels
        )
        _existing_date_tbl_obj = next(
            (tm for tm in updated.tables.values() if getattr(tm, "is_date_table", False)),
            None,
        )
        if self._auto_calendar_enabled and _existing_date_tbl_obj is None:
            try:
                cal_mt = updated.generate_calendar_table(
                    name="Calendar",
                    auto_link=not has_explicit_cal_rels,
                )
                if cal_pos is not None:
                    cal_mt.position = cal_pos
                if cal_custom_sort:
                    cal_mt.sort_by.update(cal_custom_sort)
            except Exception as exc:
                log.warning("Calendar generation in apply_to_model failed: %s", exc)

        # Attach user-edited relationships (after full Calendar exists in updated.tables)
        for r in self._model_rels:
            if r.get("from_table") in updated.tables and r.get("to_table") in updated.tables:
                updated.add_relationship(Relationship.from_dict(r))

        # Preserve existing Date Table designation if still present
        if self._existing_date_table and self._existing_date_table in updated.tables:
            updated.mark_date_table(self._existing_date_table, self._existing_date_col or "Date")
        elif "Calendar" in updated.tables:
            updated.mark_date_table("Calendar", "Date")

        return updated

    def _ensure_calendar_table_in_state(self, *, auto_link: bool = True) -> None:
        """Materialize a real Calendar DIM table (and real N:1 links) in dialog state.

        This avoids phantom preview edges so every Calendar relationship is
        selectable, editable in the bottom bar, and deletable via Remove Link.
        """
        from services.relationship_model import _is_date_col_name

        cal_cols = [
            "Date", "Year", "Quarter", "QuarterNum", "Month",
            "MonthNum", "MonthShort", "YearMonth", "Week",
            "DayOfWeek", "DayNum", "IsWeekend",
        ]
        # Build a real sampled Calendar Polars DataFrame when source frames exist
        non_cal_sources = [s for s in self._sources if not s.get("is_calendar") and s["name"] != "Calendar"]
        if "Calendar" not in self._preloaded_frames and non_cal_sources:
            try:
                sample_frames = {
                    s["name"]: self._sample_frame_for_source(s, max_rows=5_000)
                    for s in non_cal_sources
                }
                tmp = RelationshipModel(frames=sample_frames, default_table=non_cal_sources[0]["name"])
                tmp.generate_calendar_table(auto_link=False)
                cal_df = tmp.get_frame("Calendar")
                if cal_df is not None:
                    self._preloaded_frames["Calendar"] = cal_df
                    cal_cols = list(cal_df.columns)
            except Exception as exc:
                log.debug("Sample Calendar frame generation skipped: %s", exc)

        if not any(s["name"] == "Calendar" for s in self._sources):
            cal_df = self._preloaded_frames.get("Calendar")
            dtypes = (
                {c: str(dt) for c, dt in cal_df.schema.items()}
                if cal_df is not None else {c: ("Date" if c == "Date" else "String") for c in cal_cols}
            )
            self._sources.append({
                "name": "Calendar",
                "path": "",
                "sheet_name": None,
                "columns": list(cal_cols),
                "dtypes": dtypes,
                "in_memory": True,
                "is_calendar": True,
            })
        self._model_roles["Calendar"] = "dim"
        self._existing_date_table = "Calendar"
        self._existing_date_col = "Date"

        if auto_link:
            existing_pairs = {
                (r.get("from_table"), r.get("to_table"))
                for r in self._model_rels
            } | {
                (r.get("to_table"), r.get("from_table"))
                for r in self._model_rels
            }
            for s in non_cal_sources:
                tname = s["name"]
                if (tname, "Calendar") in existing_pairs:
                    continue
                for c in (s.get("columns") or []):
                    if _is_date_col_name(str(c), (s.get("dtypes") or {}).get(c, "")):
                        rel = Relationship(
                            from_table=tname,
                            from_col=str(c),
                            to_table="Calendar",
                            to_col="Date",
                            cardinality="N:1",
                            active=True,
                        )
                        rd = rel.to_dict()
                        self._model_rels.append(rd)
                        diag = self._diagnose_single_rel(rd)
                        if diag:
                            self._model_diagnostics[rd["id"]] = diag
                        existing_pairs.add((tname, "Calendar"))
                        break

    def _on_toggle_auto_calendar(self, checked: bool) -> None:
        """Toggle Calendar Date Table: materialize real DIM + links when ON, remove when OFF."""
        self._auto_calendar_enabled = bool(checked)
        if checked:
            self._ensure_calendar_table_in_state(auto_link=True)
            if self._model_rels and not self._rel_by_id(self._selected_rel_id):
                self._selected_rel_id = self._model_rels[0]["id"]
        else:
            self._remove_calendar_table_from_state()
        if hasattr(self, "_act_del_cal"):
            self._act_del_cal.setEnabled(
                self._auto_calendar_enabled or any(s["name"] == "Calendar" for s in self._sources)
            )
        self._refresh_source_widgets()
        self.rel_canvas.auto_arrange()
        self._load_selected_rel_into_editor()
        if checked:
            self.lbl_rel_diag.setText(
                "Calendar Date Table created and linked to fact date columns. Click any link to edit or remove it."
            )
        else:
            self.lbl_rel_diag.setText(
                "Calendar Date Table removed. Drag a column to link, or click Auto-Detect Keys."
            )

    def _on_delete_calendar_table(self) -> None:
        """Explicitly delete the Calendar Date Table and all of its relationships."""
        self._auto_calendar_enabled = False
        if hasattr(self, "_act_auto_cal"):
            with block_signals(self._act_auto_cal):
                self._act_auto_cal.setChecked(False)
        self._remove_calendar_table_from_state()
        if hasattr(self, "_act_del_cal"):
            self._act_del_cal.setEnabled(False)
        self._refresh_source_widgets()
        self.lbl_rel_diag.setText("Calendar Date Table deleted from the model.")

    def _remove_calendar_table_from_state(self) -> None:
        """Remove any existing Calendar table source and its relationships from dialog state."""
        from services.relationship_model import _is_calendar_table_name

        cal_names = [
            s["name"] for s in self._sources
            if s.get("is_calendar") or _is_calendar_table_name(s["name"], s.get("columns") or [])
        ]
        if not cal_names:
            return
        cal_set = set(cal_names)
        self._sources = [s for s in self._sources if s["name"] not in cal_set]
        for cn in cal_names:
            self._model_roles.pop(cn, None)
            self._model_sort_by.pop(cn, None)
            self._preloaded_frames.pop(cn, None)
            if self._existing_date_table == cn:
                self._existing_date_table = None
                self._existing_date_col = None
        self._model_rels = [
            r for r in self._model_rels
            if r.get("from_table") not in cal_set and r.get("to_table") not in cal_set
        ]
        if not any(r.get("id") == self._selected_rel_id for r in self._model_rels):
            self._selected_rel_id = self._model_rels[0]["id"] if self._model_rels else ""

    def _on_configure_sort_by(self) -> None:
        """Open a dialog to configure model-level Sort-by-Column rules."""
        if not self._sources:
            QMessageBox.information(self, "Sort by Column", "Add at least one table first.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Sort Column by Another Column")
        dlg.setMinimumWidth(420)
        v = QVBoxLayout(dlg)
        hint = QLabel(
            "Choose a display column (e.g. Month) and the numeric/order column (e.g. MonthNum) "
            "that should control its sort order in charts and slicers."
        )
        hint.setWordWrap(True)
        hint.setProperty("class", "faint")
        v.addWidget(hint)

        lbl_active = QLabel()
        lbl_active.setWordWrap(True)
        lbl_active.setProperty("class", "muted")
        v.addWidget(lbl_active)

        def _refresh_active_summary() -> None:
            pairs = [
                f"{t}.{c} -> {sc}"
                for t, m in self._model_sort_by.items()
                for c, sc in (m or {}).items()
                if sc
            ]
            lbl_active.setText(
                "Active rules: " + ", ".join(pairs) if pairs else "Active rules: None configured yet."
            )

        _refresh_active_summary()

        form = QFormLayout()
        cmb_tbl = QComboBox()
        cmb_col = QComboBox()
        cmb_sort = QComboBox()
        for s in self._sources:
            cmb_tbl.addItem(s["name"])

        def _sync_existing(col_name: str) -> None:
            tname = cmb_tbl.currentText()
            existing = (self._model_sort_by.get(tname) or {}).get(col_name, "")
            idx_s = cmb_sort.findData(existing)
            cmb_sort.setCurrentIndex(idx_s if idx_s >= 0 else 0)

        def _populate_cols(tname: str) -> None:
            cols = []
            for s in self._sources:
                if s["name"] == tname:
                    cols = list(s.get("columns") or [])
                    break
            with block_signals(cmb_col, cmb_sort):
                cmb_col.clear()
                cmb_sort.clear()
                cmb_sort.addItem("(Default alphabetical / natural)", "")
                for c in cols:
                    cmb_col.addItem(c)
                    cmb_sort.addItem(c, c)
            if cols:
                _sync_existing(cmb_col.currentText())

        cmb_tbl.currentTextChanged.connect(_populate_cols)
        cmb_col.currentTextChanged.connect(_sync_existing)
        _populate_cols(cmb_tbl.currentText())

        form.addRow("Table:", cmb_tbl)
        form.addRow("Display Column:", cmb_col)
        form.addRow("Sort By Column:", cmb_sort)
        v.addLayout(form)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        v.addWidget(btns)

        if dlg.exec() == QDialog.Accepted:
            tname = cmb_tbl.currentText()
            col = cmb_col.currentText()
            scol = str(cmb_sort.currentData() or "")
            if tname and col:
                tmap = self._model_sort_by.setdefault(tname, {})
                if scol and scol != col:
                    tmap[col] = scol
                    self.lbl_rel_diag.setText(f"Configured Sort-by-Column: {tname}.{col} sorted by {scol}.")
                elif col in tmap:
                    tmap.pop(col, None)
                    self.lbl_rel_diag.setText(f"Cleared custom Sort-by-Column for {tname}.{col}.")
                else:
                    self.lbl_rel_diag.setText(
                        f"Select a different 'Sort By Column' to override default sort for {tname}.{col}."
                    )

    def compose_spec(self) -> dict[str, Any]:
        """Build specification dictionary consumable by ``DatasetComposeWorker``."""
        sources = [
            ComposeSource(
                name=s["name"],
                path=Path(s["path"]),
                sheet_name=s["sheet_name"],
                separator=s.get("separator"),
            )
            for s in self._sources
            if s.get("path") and not s.get("is_calendar")
        ]
        cloud_sources = {
            s["name"]: dict(s["cloud_ref"])
            for s in self._sources
            if isinstance(s.get("cloud_ref"), dict) and s["cloud_ref"].get("file_id")
        }
        if self.tabs.currentIndex() == 2:
            default_tbl = self.cmb_model_default.currentText() or (
                sources[0].name if sources else ""
            )
            spec: dict[str, Any] = {
                "mode": "model",
                "sources": sources,
                "relationships": [dict(r) for r in self._model_rels],
                "default_table": default_tbl,
                "roles": dict(self._model_roles),
                "positions": self.rel_canvas.node_positions(),
                "label": f"{default_tbl}_model" if default_tbl else "relationship_model",
            }
            if self._auto_calendar_enabled:
                spec["auto_calendar"] = True
            if self._model_sort_by:
                spec["sort_by"] = {t: dict(m) for t, m in self._model_sort_by.items() if m}
            if cloud_sources:
                spec["cloud_sources"] = cloud_sources
            return spec
        if self.tabs.currentIndex() == 1:
            src_by_orig_idx: dict[int, ComposeSource] = {}
            for orig_i, s in enumerate(self._sources):
                if s.get("path") and not s.get("is_calendar"):
                    src_by_orig_idx[orig_i] = ComposeSource(
                        name=s["name"],
                        path=Path(s["path"]),
                        sheet_name=s["sheet_name"],
                        separator=s.get("separator"),
                    )
            fact_idx = max(0, self.cmb_fact.currentIndex())
            fact_src = src_by_orig_idx.get(fact_idx) or (sources[0] if sources else None)
            if fact_src is None:
                raise ValueError("Select a file-backed primary dataset for Join.")
            join_configs: list[dict[str, Any]] = []
            for row in self._join_rows:
                idx = row["source_index"]
                dim_src = src_by_orig_idx.get(idx)
                if dim_src is None or dim_src.name == fact_src.name:
                    continue
                cols_lw: QListWidget = row["list_cols"]
                cols_to_bring = [
                    cols_lw.item(i).text()
                    for i in range(cols_lw.count())
                    if cols_lw.item(i).isSelected()
                ]
                join_configs.append({
                    "dim_source": dim_src,
                    "dim_name": dim_src.name,
                    "fact_key": row["cmb_fact_key"].currentText(),
                    "dim_key": row["cmb_dim_key"].currentText(),
                    "join_type": row["cmb_join"].currentText(),
                    "cols_to_bring": cols_to_bring,
                    "dedupe_dim": row["chk_dedupe"].isChecked(),
                })
            spec = {
                "mode": "join",
                "fact_source": fact_src,
                "join_configs": join_configs,
                "label": f"{fact_src.name}_merged",
            }
            if cloud_sources:
                spec["cloud_sources"] = cloud_sources
            return spec
        src_col = (
            self.txt_source_col.text().strip() or "_source_file"
            if self.chk_source_col.isChecked() else None
        )
        spec = {
            "mode": "union",
            "sources": sources,
            "source_column": src_col,
            "use_duckdb": self.chk_duckdb_union.isChecked(),
            "label": f"combined_{len(sources)}_datasets",
        }
        if cloud_sources:
            spec["cloud_sources"] = cloud_sources
        return spec

    # -- Slots: File list ---------------------------------------------------

    def _on_add_files(self) -> None:
        """Handle the add files event."""
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Select Datasets to Combine",
            str(Path.home()),
            "Data Files (*.csv *.tsv *.parquet *.pq *.xlsx *.xlsm *.xlsb);;CSV Files (*.csv *.tsv);;All Files (*)",
        )
        for fp in files:
            try:
                self.add_source_path(fp)
            except Exception as exc:
                QMessageBox.warning(self, "Could Not Read File", f"{Path(fp).name}:\n{exc}")

    def _on_add_cloud_file(self) -> None:
        """Handle the add cloud file event."""
        from desktop.widgets.cloud_import_dialog import ImportSourceDialog

        dlg = ImportSourceDialog(self, cloud_only=True)
        if dlg.exec() != QDialog.Accepted:
            return
        if dlg.choice == "cloud" and dlg.local_cache_path:
            try:
                self.add_source_path(dlg.local_cache_path, cloud_ref=dlg.cloud_ref)
            except Exception as exc:
                label = (
                    dlg.cloud_ref.effective_filename()
                    if getattr(dlg, "cloud_ref", None) is not None
                    else Path(dlg.local_cache_path).name
                )
                QMessageBox.warning(self, "Could Not Read Cloud File", f"{label}:\n{exc}")

    def _on_remove_selected(self) -> None:
        """Remove the selected table from the model (including Calendar DIM)."""
        row = self.list_files.currentRow()
        if 0 <= row < len(self._sources):
            rname = self._sources[row]["name"]
            self._delete_table_by_name(rname)

    def _delete_table_by_name(self, rname: str) -> None:
        """Remove *rname* and all of its relationships from the dialog state."""
        from services.relationship_model import _is_calendar_table_name

        target = self._source_by_name(rname)
        if target is None:
            if rname == "Calendar" and self._auto_calendar_enabled:
                self._on_delete_calendar_table()
            return
        is_cal = bool(target.get("is_calendar")) or _is_calendar_table_name(rname, target.get("columns") or [])
        self._sources = [s for s in self._sources if s["name"] != rname]
        self._model_roles.pop(rname, None)
        self._model_sort_by.pop(rname, None)
        self._model_rels = [
            r for r in self._model_rels
            if r.get("from_table") != rname and r.get("to_table") != rname
        ]
        if is_cal:
            self._auto_calendar_enabled = False
            if self._existing_date_table == rname:
                self._existing_date_table = None
                self._existing_date_col = None
            if hasattr(self, "_act_auto_cal"):
                with block_signals(self._act_auto_cal):
                    self._act_auto_cal.setChecked(False)
            if hasattr(self, "_act_del_cal"):
                self._act_del_cal.setEnabled(False)
        if not any(r.get("id") == self._selected_rel_id for r in self._model_rels):
            self._selected_rel_id = self._model_rels[0]["id"] if self._model_rels else ""
        self._refresh_source_widgets()

    def _refresh_source_widgets(self) -> None:
        """Refresh source widgets with clean labels (no raw parquet hashes or emojis)."""
        self.list_files.clear()
        with block_signals(self.cmb_fact, self.cmb_model_default):
            cur_fact = self.cmb_fact.currentIndex()
            cur_def = self.cmb_model_default.currentText()
            self.cmb_fact.clear()
            self.cmb_model_default.clear()

            _prov_names = {
                "gdrive": "Google Drive",
                "onedrive": "OneDrive",
                "sharepoint": "SharePoint",
            }
            for s in self._sources:
                cref = s.get("cloud_ref")
                role_tag = self._model_roles.get(s["name"], "fact").upper()
                raw_fname = Path(s["path"]).name if s.get("path") else ""
                is_hash_parquet = (
                    raw_fname.endswith(".parquet")
                    and len(raw_fname) >= 40
                    and all(ch in "0123456789abcdef" for ch in raw_fname[:-8].lower())
                )
                if isinstance(cref, dict) and cref.get("file_id"):
                    prov = _prov_names.get(str(cref.get("provider") or ""), "Cloud")
                    orig = str(cref.get("name") or raw_fname)
                    label_txt = f"{s['name']} — {len(s['columns'])} cols ({prov}: {orig})"
                elif s.get("is_calendar") or s["name"].lower() == "calendar":
                    label_txt = f"{s['name']} — {len(s['columns'])} cols (Date Dimension · DIM)"
                elif is_hash_parquet or not raw_fname:
                    label_txt = f"{s['name']} — {len(s['columns'])} cols (Model table · {role_tag})"
                else:
                    label_txt = f"{s['name']} — {len(s['columns'])} cols ({raw_fname})"
                self.list_files.addItem(QListWidgetItem(label_txt))
                self.cmb_fact.addItem(f"{s['name']} ({len(s['columns'])} cols)")
                self.cmb_model_default.addItem(s["name"])

            if 0 <= cur_fact < self.cmb_fact.count():
                self.cmb_fact.setCurrentIndex(cur_fact)
            if cur_def and self.cmb_model_default.findText(cur_def) >= 0:
                self.cmb_model_default.setCurrentText(cur_def)

        self._rebuild_join_configs()
        self._sync_rel_table_combos()
        self._redraw_relationship_canvas()
        if hasattr(self, "preview_table"):
            self._clear_preview_table()
            if len(self._sources) < 2:
                self.lbl_preview.setText("Add 2+ files to combine, merge, or build a Relationship Model.")
            else:
                self.lbl_preview.setText("Settings changed — click Validate Relationship Model to inspect links.")

    # -- Slots: Relationship Model tab --------------------------------------

    def _source_by_name(self, name: str) -> Optional[dict]:
        """Perform source by name."""
        for s in self._sources:
            if s["name"] == name:
                return s
        return None

    def _rel_by_id(self, rel_id: str) -> Optional[dict]:
        """Perform rel by id."""
        for r in self._model_rels:
            if r.get("id") == rel_id:
                return r
        return None

    def _set_rel_editor_enabled(self, enabled: bool) -> None:
        """Set rel editor enabled."""
        for w in (
            self.cmb_rel_from_tbl, self.cmb_rel_from_col,
            self.cmb_rel_to_tbl, self.cmb_rel_to_col,
            self.lbl_rel_card, self.chk_rel_active, self.btn_del_rel,
        ):
            w.setEnabled(enabled)
        if not enabled:
            self.lbl_rel_card.setText("—")

    def _sync_rel_table_combos(self) -> None:
        """Synchronize rel table combos."""
        names = [s["name"] for s in self._sources]
        self._syncing_rel_editor = True
        try:
            for cmb in (self.cmb_rel_from_tbl, self.cmb_rel_to_tbl):
                cur = cmb.currentText()
                cmb.clear()
                cmb.addItems(names)
                if cur in names:
                    cmb.setCurrentText(cur)
        finally:
            self._syncing_rel_editor = False
        self._load_selected_rel_into_editor()

    def _redraw_relationship_canvas(self, saved_positions=None) -> None:
        """Render current tables, roles, and real relationships on the Lytrize Model View canvas."""
        tables = [
            {
                "name": s["name"],
                "role": self._model_roles.get(s["name"], "fact"),
                "columns": s["columns"],
            }
            for s in self._sources
        ]
        if saved_positions:
            self.rel_canvas.set_saved_positions(saved_positions)
        self.rel_canvas.set_graph(
            tables,
            list(self._model_rels),
            default_table=self.cmb_model_default.currentText(),
            selected_rel_id=self._selected_rel_id,
            diagnostics=self._model_diagnostics,
        )

    def _on_model_default_changed(self, table_name: str) -> None:
        """Handle the model default changed event."""
        if table_name:
            self._model_roles[table_name] = "fact"
        self._redraw_relationship_canvas()

    def _diagnose_single_rel(self, rel_dict: dict) -> Optional[dict]:
        """Run fast sampled diagnostics on a single relationship dict and detect cardinality."""
        try:
            s_from = self._source_by_name(rel_dict["from_table"])
            s_to = self._source_by_name(rel_dict["to_table"])
            if s_from is None or s_to is None:
                return None
            frames = {
                s_from["name"]: self._sample_frame_for_source(s_from, max_rows=5_000),
                s_to["name"]: self._sample_frame_for_source(s_to, max_rows=5_000),
            }
            tmp_model = RelationshipModel(frames=frames, default_table=s_from["name"])
            rel_obj = Relationship.from_dict(rel_dict)
            diag = tmp_model.diagnose_relationship(rel_obj)
            return diag.to_dict()
        except Exception:
            return None

    def _create_link_with_diagnostics(
        self,
        from_table: str,
        from_col: str,
        to_table: str,
        to_col: str,
        *,
        cardinality: Optional[str] = None,
        active: bool = True,
    ) -> None:
        """Create a new relationship cleanly (never overwriting an existing selected link)."""
        if not from_table or not to_table or from_table == to_table:
            self.lbl_rel_diag.setText("Choose two different tables to create a relationship.")
            return
        if not from_col or not to_col:
            self.lbl_rel_diag.setText("Choose a key column on both tables.")
            return
        # Avoid exact duplicate link
        for existing in self._model_rels:
            same_dir = (
                existing.get("from_table") == from_table
                and existing.get("from_col") == from_col
                and existing.get("to_table") == to_table
                and existing.get("to_col") == to_col
            )
            rev_dir = (
                existing.get("from_table") == to_table
                and existing.get("from_col") == to_col
                and existing.get("to_table") == from_table
                and existing.get("to_col") == from_col
            )
            if same_dir or rev_dir:
                self._selected_rel_id = str(existing.get("id") or "")
                self._load_selected_rel_into_editor()
                self._redraw_relationship_canvas()
                self.lbl_rel_diag.setText("That relationship already exists — selected it for editing.")
                return

        # Auto-deactivate a 2nd link between the same table pair (role-playing link)
        pair_set = {from_table, to_table}
        has_active_pair = any(
            bool(r.get("active", True)) and {r.get("from_table"), r.get("to_table")} == pair_set
            for r in self._model_rels
        )
        eff_active = False if (active and has_active_pair) else bool(active)

        rid = f"rel_{uuid.uuid4().hex[:8]}"
        rel_dict = {
            "id": rid,
            "from_table": from_table,
            "from_col": from_col,
            "to_table": to_table,
            "to_col": to_col,
            "cardinality": cardinality or "N:1",
            "active": eff_active,
        }
        diag = self._diagnose_single_rel(rel_dict)
        if diag:
            det = diag.get("detected_cardinality")
            if cardinality is None and det in ("N:1", "1:1", "1:N", "M:N"):
                rel_dict["cardinality"] = det
                diag = self._diagnose_single_rel(rel_dict) or diag
            self._model_diagnostics[rid] = diag

        self._model_rels.append(rel_dict)
        self._selected_rel_id = rid
        self._load_selected_rel_into_editor()
        self._redraw_relationship_canvas()

    def _on_canvas_link_requested(self, ft: str, fc: str, tt: str, tc: str) -> None:
        """Handle executive column-to-column drag-and-drop link creation on the canvas."""
        self._create_link_with_diagnostics(ft, fc, tt, tc)

    def _on_canvas_toggle_table_role(self, table_name: str) -> None:
        """Toggle a table card's Star Schema role between FACT and DIM."""
        cur = self._model_roles.get(table_name, "fact")
        self._model_roles[table_name] = "dim" if cur == "fact" else "fact"
        self._refresh_source_widgets()

    def _on_canvas_set_default_table(self, table_name: str) -> None:
        """Set a table card as the model's primary grain table."""
        idx = self.cmb_model_default.findText(table_name)
        if idx >= 0:
            self.cmb_model_default.setCurrentIndex(idx)

    def _on_canvas_open_add_link_for_table(self, table_name: str) -> None:
        """Open the Create Relationship dialog pre-selected with *table_name*."""
        self._open_create_relationship_dialog(default_from=table_name)

    def _on_canvas_delete_table(self, table_name: str) -> None:
        """Delete a table (including Calendar DIM) directly from its card context menu."""
        self._delete_table_by_name(table_name)

    def _on_canvas_toggle_rel_active(self, rel_id: str) -> None:
        """Toggle a relationship's active/inactive state from its noodle context menu."""
        rel = self._rel_by_id(rel_id)
        if rel is None:
            return
        new_active = not bool(rel.get("active", True))
        rel["active"] = new_active
        if new_active:
            pair = frozenset((rel.get("from_table", ""), rel.get("to_table", "")))
            for other in self._model_rels:
                if other is not rel and other.get("active", True):
                    if frozenset((other.get("from_table", ""), other.get("to_table", ""))) == pair:
                        other["active"] = False
        self._selected_rel_id = rel_id
        self._load_selected_rel_into_editor()
        self._redraw_relationship_canvas()

    def _on_canvas_delete_rel(self, rel_id: str) -> None:
        """Delete a relationship directly from its noodle context menu."""
        self._selected_rel_id = rel_id
        self._on_remove_relationship()

    def _on_auto_detect_relationships(self) -> None:
        """Run executive Star Schema auto-detection across all loaded tables."""
        if len(self._sources) < 2:
            self.lbl_rel_diag.setText("Add at least 2 tables first to auto-detect relationships.")
            return
        try:
            if self._auto_calendar_enabled and not any(s["name"] == "Calendar" for s in self._sources):
                self._ensure_calendar_table_in_state(auto_link=False)
                self._refresh_source_widgets()

            sample_frames = {
                s["name"]: self._sample_frame_for_source(s, max_rows=5_000)
                for s in self._sources
            }

            rels, roles = auto_detect_relationships(
                sample_frames,
                default_table=self.cmb_model_default.currentText(),
            )
            self._model_roles.update(roles)
            self._model_rels = [r.to_dict() for r in rels]
            self._selected_rel_id = self._model_rels[0]["id"] if self._model_rels else ""

            # Run quick diagnostics on the sampled frames
            model = RelationshipModel(frames=sample_frames, default_table=self.cmb_model_default.currentText())
            for tname, role in self._model_roles.items():
                if tname in model.tables:
                    model.tables[tname].role = role
            for r in rels:
                model.add_relationship(r)
            val = model.validate_model()
            self._model_diagnostics = val.get("diagnostics") or {}

            self._redraw_relationship_canvas()
            self.rel_canvas.auto_arrange()
            self._load_selected_rel_into_editor()
            if rels:
                if val["ok"] and not val["warnings"]:
                    ok_msg = (
                        f"Model valid: {len(sample_frames)} tables, "
                        f"{len(rels)} active link(s)"
                    )
                    self.lbl_preview.setText(ok_msg)
                    self.lbl_preview.setToolTip(
                        "\n".join(
                            f"• {d.get('message', '')}"
                            for d in self._model_diagnostics.values()
                            if d.get("message")
                        ) or ok_msg
                    )
                elif val["warnings"]:
                    self.lbl_preview.setText(
                        f"Model valid ({len(sample_frames)} tables, {len(rels)} links) · "
                        f"{len(val['warnings'])} note(s) (hover for details)"
                    )
                    self.lbl_preview.setToolTip("\n".join(f"• {w}" for w in val["warnings"]))
            else:
                self.lbl_rel_diag.setText(
                    "No obvious shared key columns found automatically — drag a column onto another table or click Add Link."
                )
        except Exception as exc:
            self.lbl_rel_diag.setText(f"Auto-detect failed: {exc}")

    def _on_add_relationship(self) -> None:
        """Open a dedicated Create Relationship dialog so manual linking never overwrites existing links."""
        self._open_create_relationship_dialog()

    def _open_create_relationship_dialog(self, default_from: str = "") -> None:
        """Modal executive Create Relationship dialog with live cardinality preview."""
        if len(self._sources) < 2:
            self.lbl_rel_diag.setText("Add at least 2 tables before creating a relationship.")
            return
        names = [s["name"] for s in self._sources]
        dlg = QDialog(self)
        dlg.setWindowTitle("Create Relationship")
        dlg.setMinimumWidth(460)
        v = QVBoxLayout(dlg)
        v.setSpacing(10)

        hint = QLabel(
            "Select the From and To tables and their matching key columns. "
            "Tip: you can also drag a column directly from one table card onto another on the canvas."
        )
        hint.setWordWrap(True)
        hint.setProperty("class", "faint")
        v.addWidget(hint)

        form = QFormLayout()
        cmb_ft = QComboBox()
        cmb_fc = QComboBox()
        cmb_tt = QComboBox()
        cmb_tc = QComboBox()
        lbl_card = QLabel("Auto-detected from data")
        lbl_card.setStyleSheet(
            "QLabel { padding: 2px 8px; border-radius: 4px; "
            "background: rgba(99, 102, 241, 0.14); font-weight: 600; font-size: 11px; }"
        )
        chk_act = QCheckBox("Make this relationship active")
        chk_act.setChecked(True)

        cmb_ft.addItems(names)
        cmb_tt.addItems(names)
        start_from = default_from if default_from in names else (self.cmb_model_default.currentText() or names[0])
        if start_from in names:
            cmb_ft.setCurrentText(start_from)
        # Prefer an unlinked table or Calendar as default target
        linked_to_from = {
            r["to_table"] if r["from_table"] == start_from else r["from_table"]
            for r in self._model_rels
            if r.get("from_table") == start_from or r.get("to_table") == start_from
        }
        other_candidates = [n for n in names if n != start_from]
        unlinked = [n for n in other_candidates if n not in linked_to_from]
        start_to = unlinked[0] if unlinked else other_candidates[0]
        cmb_tt.setCurrentText(start_to)

        form.addRow("From table:", cmb_ft)
        form.addRow("From column:", cmb_fc)
        form.addRow("To table:", cmb_tt)
        form.addRow("To column:", cmb_tc)
        form.addRow("Cardinality:", lbl_card)
        form.addRow("", chk_act)
        v.addLayout(form)

        def _refresh_modal_card() -> None:
            ft_v, fc_v = cmb_ft.currentText(), cmb_fc.currentText()
            tt_v, tc_v = cmb_tt.currentText(), cmb_tc.currentText()
            if not ft_v or not tt_v or ft_v == tt_v or not fc_v or not tc_v:
                lbl_card.setText("Choose two different tables")
                return
            diag = self._diagnose_single_rel({
                "id": "__preview__",
                "from_table": ft_v,
                "from_col": fc_v,
                "to_table": tt_v,
                "to_col": tc_v,
                "cardinality": "N:1",
                "active": True,
            })
            if diag and diag.get("detected_cardinality") in VALID_CARDINALITIES:
                det = diag["detected_cardinality"]
                rate = diag.get("match_rate_from")
                pct_str = f" · {float(rate) * 100.0:.1f}% matched" if rate is not None else ""
                lbl_card.setText(f"{_CARDINALITY_LABELS.get(det, det)}{pct_str}")
            else:
                lbl_card.setText("Auto-detected from data")

        def _sync_cols(suggest: bool = False) -> None:
            sf = self._source_by_name(cmb_ft.currentText())
            st = self._source_by_name(cmb_tt.currentText())
            c1s = list(sf["columns"]) if sf else []
            c2s = list(st["columns"]) if st else []
            prev1 = cmb_fc.currentText()
            prev2 = cmb_tc.currentText()
            with block_signals(cmb_fc, cmb_tc):
                cmb_fc.clear()
                cmb_tc.clear()
                cmb_fc.addItems(c1s)
                cmb_tc.addItems(c2s)
                if suggest and c1s and c2s:
                    fk, dk = suggest_join_keys(c1s, c2s)
                    if fk and fk in c1s:
                        cmb_fc.setCurrentText(fk)
                    if dk and dk in c2s:
                        cmb_tc.setCurrentText(dk)
                else:
                    if prev1 in c1s:
                        cmb_fc.setCurrentText(prev1)
                    if prev2 in c2s:
                        cmb_tc.setCurrentText(prev2)
            _refresh_modal_card()

        cmb_ft.currentTextChanged.connect(lambda _: _sync_cols(suggest=True))
        cmb_tt.currentTextChanged.connect(lambda _: _sync_cols(suggest=True))
        cmb_fc.currentTextChanged.connect(lambda _: _refresh_modal_card())
        cmb_tc.currentTextChanged.connect(lambda _: _refresh_modal_card())
        _sync_cols(suggest=True)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok_b = btns.button(QDialogButtonBox.Ok)
        if ok_b is not None:
            ok_b.setText("Create Link")
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        v.addWidget(btns)

        if dlg.exec() == QDialog.Accepted:
            self._create_link_with_diagnostics(
                cmb_ft.currentText(),
                cmb_fc.currentText(),
                cmb_tt.currentText(),
                cmb_tc.currentText(),
                cardinality=None,
                active=chk_act.isChecked(),
            )

    def _on_remove_relationship(self) -> None:
        """Handle the remove relationship event."""
        if not self._selected_rel_id:
            return
        self._model_rels = [r for r in self._model_rels if r.get("id") != self._selected_rel_id]
        self._model_diagnostics.pop(self._selected_rel_id, None)
        self._selected_rel_id = self._model_rels[0]["id"] if self._model_rels else ""
        self._load_selected_rel_into_editor()
        self._redraw_relationship_canvas()

    def _on_canvas_rel_selected(self, rel_id: str) -> None:
        """Handle the canvas rel selected event."""
        self._selected_rel_id = rel_id
        self._load_selected_rel_into_editor()

    def _load_selected_rel_into_editor(self) -> None:
        """Load selected rel into editor."""
        rel = self._rel_by_id(self._selected_rel_id)
        if not rel:
            self._set_rel_editor_enabled(False)
            self.lbl_rel_diag.setText(
                "No link selected — drag a column onto another table or click Add Link."
            )
            return
        self._set_rel_editor_enabled(True)
        self._syncing_rel_editor = True
        try:
            self.cmb_rel_from_tbl.setCurrentText(rel["from_table"])
            s_from = self._source_by_name(rel["from_table"])
            self.cmb_rel_from_col.clear()
            if s_from:
                self.cmb_rel_from_col.addItems(s_from["columns"])
                self.cmb_rel_from_col.setCurrentText(rel["from_col"])

            self.cmb_rel_to_tbl.setCurrentText(rel["to_table"])
            s_to = self._source_by_name(rel["to_table"])
            self.cmb_rel_to_col.clear()
            if s_to:
                self.cmb_rel_to_col.addItems(s_to["columns"])
                self.cmb_rel_to_col.setCurrentText(rel["to_col"])

            card_code = str(rel.get("cardinality") or "N:1")
            self.lbl_rel_card.setText(_CARDINALITY_LABELS.get(card_code, card_code))
            self.chk_rel_active.setChecked(bool(rel.get("active", True)))

            diag = self._model_diagnostics.get(rel["id"])
            if diag and diag.get("message"):
                full_msg = str(diag["message"])
                raw_rate = diag.get("match_rate_from")
                pct = float(raw_rate) * 100.0 if raw_rate is not None else None
                prefix = "Warning:" if diag.get("fanout_risk") else "Valid:"
                short_txt = (
                    f"{prefix} {pct:.1f}% matched — hover for details"
                    if pct is not None
                    else f"{prefix} {full_msg}"
                )
                self.lbl_rel_diag.setText(short_txt)
                self.lbl_rel_diag.setToolTip(full_msg)
            else:
                edit_msg = (
                    f"Editing: {rel['from_table']}.{rel['from_col']} = "
                    f"{rel['to_table']}.{rel['to_col']}"
                )
                self.lbl_rel_diag.setText(edit_msg)
                self.lbl_rel_diag.setToolTip(edit_msg)
        finally:
            self._syncing_rel_editor = False

    def _on_rel_from_table_changed(self, table_name: str) -> None:
        """Handle the rel from table changed event."""
        if self._syncing_rel_editor:
            return
        s = self._source_by_name(table_name)
        self._syncing_rel_editor = True
        try:
            self.cmb_rel_from_col.clear()
            if s:
                self.cmb_rel_from_col.addItems(s["columns"])
        finally:
            self._syncing_rel_editor = False
        self._on_rel_editor_changed()

    def _on_rel_to_table_changed(self, table_name: str) -> None:
        """Handle the rel to table changed event."""
        if self._syncing_rel_editor:
            return
        s = self._source_by_name(table_name)
        self._syncing_rel_editor = True
        try:
            self.cmb_rel_to_col.clear()
            if s:
                self.cmb_rel_to_col.addItems(s["columns"])
        finally:
            self._syncing_rel_editor = False
        self._on_rel_editor_changed()

    def _on_rel_editor_changed(self, *_args) -> None:
        """Handle the rel editor changed event and refresh live diagnostics."""
        if self._syncing_rel_editor:
            return
        rel = self._rel_by_id(self._selected_rel_id)
        if not rel:
            return

        new_ft = self.cmb_rel_from_tbl.currentText()
        new_fc = self.cmb_rel_from_col.currentText()
        new_tt = self.cmb_rel_to_tbl.currentText()
        new_tc = self.cmb_rel_to_col.currentText()
        new_active = self.chk_rel_active.isChecked()

        # Block self-loops
        if new_ft and new_tt and new_ft == new_tt:
            self._load_selected_rel_into_editor()
            self.lbl_rel_diag.setText("Self-referencing relationships on the same table are not allowed.")
            return

        # Block duplicate edges (same table+column pair in either direction)
        cand_sig = {(new_ft, new_fc), (new_tt, new_tc)}
        for other in self._model_rels:
            if other.get("id") == rel.get("id"):
                continue
            other_sig = {
                (other.get("from_table"), other.get("from_col")),
                (other.get("to_table"), other.get("to_col")),
            }
            if other_sig == cand_sig:
                self._load_selected_rel_into_editor()
                self.lbl_rel_diag.setText("A relationship on those exact columns already exists.")
                return

        # Auto-deactivate a 2nd active link between the same table pair
        auto_deactivated = False
        if new_active and new_ft and new_tt:
            pair_set = {new_ft, new_tt}
            has_other_active = any(
                other.get("id") != rel.get("id")
                and bool(other.get("active", True))
                and {other.get("from_table"), other.get("to_table")} == pair_set
                for other in self._model_rels
            )
            if has_other_active:
                new_active = False
                auto_deactivated = True
                self._syncing_rel_editor = True
                try:
                    self.chk_rel_active.setChecked(False)
                finally:
                    self._syncing_rel_editor = False

        rel["from_table"] = new_ft
        rel["from_col"] = new_fc
        rel["to_table"] = new_tt
        rel["to_col"] = new_tc
        rel["active"] = new_active

        diag = self._diagnose_single_rel(rel)
        if diag:
            det = diag.get("detected_cardinality")
            if det in VALID_CARDINALITIES:
                rel["cardinality"] = det
                diag = self._diagnose_single_rel(rel) or diag
            self.lbl_rel_card.setText(_CARDINALITY_LABELS.get(rel["cardinality"], rel["cardinality"]))
            self._model_diagnostics[rel["id"]] = diag
            full_msg = str(diag.get("message") or "")
            raw_rate = diag.get("match_rate_from")
            pct = float(raw_rate) * 100.0 if raw_rate is not None else None
            prefix = "Warning:" if diag.get("fanout_risk") else "Valid:"
            note = " (inactive: another active link exists for this table pair)" if auto_deactivated else ""
            self.lbl_rel_diag.setText(
                f"{prefix} {pct:.1f}% matched{note} — hover for details"
                if pct is not None
                else f"{prefix} {full_msg}{note}"
            )
            self.lbl_rel_diag.setToolTip(full_msg)
        elif auto_deactivated:
            self.lbl_rel_diag.setText("Deactivated: another active link already exists between these tables.")
        self._redraw_relationship_canvas()

    # -- Slots: Flat Join tab -----------------------------------------------

    def _rebuild_join_configs(self) -> None:
        """Perform rebuild join configs."""
        while self._join_layout.count():
            it = self._join_layout.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self._join_rows.clear()
        if len(self._sources) < 2:
            self._join_layout.addStretch()
            return

        fact_idx = max(0, min(self.cmb_fact.currentIndex(), len(self._sources) - 1))
        fact = self._sources[fact_idx]
        fact_cols = fact["columns"]

        for idx, dim in enumerate(self._sources):
            if idx == fact_idx:
                continue
            dim_cols = dim["columns"]
            fk, dk = suggest_join_keys(fact_cols, dim_cols)

            box = QGroupBox(f"Join: {fact['name']} ←→ {dim['name']}")
            form = QFormLayout(box)

            cmb_fk = QComboBox()
            cmb_fk.addItems(fact_cols)
            if fk in fact_cols:
                cmb_fk.setCurrentText(fk)
            form.addRow("Primary key:", cmb_fk)

            cmb_dk = QComboBox()
            cmb_dk.addItems(dim_cols)
            if dk in dim_cols:
                cmb_dk.setCurrentText(dk)
            form.addRow("Lookup key:", cmb_dk)

            cmb_join = QComboBox()
            cmb_join.addItems(["left", "inner", "full", "semi", "anti"])
            form.addRow("Join type:", cmb_join)

            lw = QListWidget()
            lw.setSelectionMode(QListWidget.MultiSelection)
            lw.setMaximumHeight(90)

            def _fill_cols(_val=None, list_w=lw, key_cmb=cmb_dk, cols=dim_cols):
                key = key_cmb.currentText()
                list_w.clear()
                for c in cols:
                    if c != key:
                        item = QListWidgetItem(c)
                        list_w.addItem(item)
                        item.setSelected(True)

            _fill_cols()
            cmb_dk.currentTextChanged.connect(_fill_cols)
            form.addRow("Columns to bring:", lw)

            chk_dedupe = QCheckBox("Deduplicate lookup keys (prevent row fan-out)")
            chk_dedupe.setChecked(True)
            form.addRow("", chk_dedupe)

            self._join_layout.addWidget(box)
            self._join_rows.append({
                "source_index": idx,
                "cmb_fact_key": cmb_fk,
                "cmb_dim_key": cmb_dk,
                "cmb_join": cmb_join,
                "list_cols": lw,
                "chk_dedupe": chk_dedupe,
            })

        self._join_layout.addStretch()

    # -- Preview & Accept ---------------------------------------------------

    def _on_preview(self) -> None:
        """Handle the preview event."""
        if len(self._sources) < 2:
            self.lbl_preview.setText("Select at least 2 datasets first.")
            self._clear_preview_table()
            return
        try:
            spec = self.compose_spec()
            if spec["mode"] == "model":
                self._clear_preview_table()
                sample_frames = {
                    s["name"]: self._sample_frame_for_source(s, max_rows=5_000)
                    for s in self._sources
                }
                model = RelationshipModel(
                    frames=sample_frames,
                    default_table=spec["default_table"],
                )
                for r in spec["relationships"]:
                    model.add_relationship(Relationship.from_dict(r))
                val = model.validate_model()
                self._model_diagnostics = val.get("diagnostics") or {}
                self._redraw_relationship_canvas()
                self._load_selected_rel_into_editor()
                if not val["ok"]:
                    full_err = "\n".join(val["errors"])
                    self.lbl_preview.setText(
                        f"Model error ({len(val['errors'])} issue{'s' if len(val['errors']) != 1 else ''}) — hover for details"
                    )
                    self.lbl_preview.setToolTip(full_err)
                elif val["warnings"]:
                    full_warn = "\n".join(f"• {w}" for w in val["warnings"])
                    n_warn = len(val["warnings"])
                    self.lbl_preview.setText(
                        f"Model valid ({len(sample_frames)} tables, {len(spec['relationships'])} links) · "
                        f"{n_warn} note{'s' if n_warn != 1 else ''} (hover for details)"
                    )
                    self.lbl_preview.setToolTip(full_warn)
                else:
                    ok_msg = (
                        f"Model valid: {len(sample_frames)} tables, "
                        f"{len(spec['relationships'])} active link(s), 0 fan-out risk."
                    )
                    self.lbl_preview.setText(ok_msg)
                    self.lbl_preview.setToolTip(ok_msg)
                return

            if spec["mode"] == "join":
                res = compose_join(
                    spec["fact_source"], spec["join_configs"], preview_rows=50,
                )
            else:
                res = compose_union(
                    spec["sources"],
                    source_column=spec["source_column"],
                    preview_rows=50,
                )
            preview_df = getattr(res, "df", None)
            self._show_preview_table(preview_df)
            n_rows = int(preview_df.height) if preview_df is not None else 0
            n_cols = int(preview_df.width) if preview_df is not None else 0
            self.lbl_preview.setText(
                f"Preview OK: {n_rows} sampled rows × {n_cols} cols. "
                "Scroll the table below to inspect actual values before loading."
            )
            self.lbl_preview.setToolTip("")
        except Exception as exc:
            self._clear_preview_table()
            self.lbl_preview.setText(f"Preview error: {exc}")
            self.lbl_preview.setToolTip(str(exc))

    def _show_preview_table(self, df) -> None:
        """Render a sampled preview dataframe in the dialog table."""
        table = getattr(self, "preview_table", None)
        if table is None:
            return
        try:
            if df is None:
                self._clear_preview_table()
                return
            table.set_dataframe(df)
            # Data preview is useful for Union/Join; keep hidden on Relationship Model tab.
            is_model = bool(getattr(self, "tabs", None) is not None and self.tabs.currentIndex() == 2)
            table.setVisible(not is_model)
            # Let the last column absorb extra width so the table uses full dialog width.
            try:
                table.horizontalHeader().setStretchLastSection(True)
            except Exception:
                pass
        except Exception:
            self._clear_preview_table()

    def _clear_preview_table(self) -> None:
        """Clear preview table."""
        table = getattr(self, "preview_table", None)
        if table is None:
            return
        try:
            import polars as pl
            table.set_dataframe(pl.DataFrame())
        except Exception:
            pass
        is_model = bool(getattr(self, "tabs", None) is not None and self.tabs.currentIndex() == 2)
        table.setVisible(not is_model)

    def _on_accept(self) -> None:
        """Handle the accept event."""
        if len(self._sources) < 2:
            QMessageBox.warning(
                self, "Need More Files",
                "Please add at least 2 datasets to combine, merge, or link.",
            )
            return
        if self.tabs.currentIndex() == 2 and not self._model_rels:
            ans = QMessageBox.question(
                self,
                "No Relationships Defined",
                "No links have been defined between tables yet. Load them as "
                "unlinked tables anyway, or click No to add/auto-detect links?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return
        if self._existing_model is not None:
            pending = [
                s for s in self._sources
                if s["name"] not in self._existing_model.tables
                and s["name"] not in self._preloaded_frames
            ]
            if pending:
                self._start_model_table_load(pending)
                return
        self.accept()

    def _retire_model_load_worker(self) -> None:
        """Detach and retire any in-flight model table loader before closing."""
        w = getattr(self, "_model_load_worker", None)
        self._model_load_worker = None
        if w is None:
            return
        for sig, slot in (
            (w.loaded, self._on_model_tables_loaded),
            (w.failed, self._on_model_tables_failed),
        ):
            try:
                sig.disconnect(slot)
            except Exception:
                pass
        from desktop.workers import retire_worker
        retire_worker(w)

    def done(self, result: int) -> None:
        """Retire any active model table loader before dialog destruction."""
        self._retire_model_load_worker()
        super().done(result)

    def _start_model_table_load(self, pending: list[dict]) -> None:
        """Load newly added model tables on a background QThread before accepting."""
        if self._model_load_worker is not None and self._model_load_worker.isRunning():
            return
        self.buttons.setEnabled(False)
        lbl = getattr(self, "lbl_preview", None)
        if lbl is not None:
            lbl.setText(f"Loading {len(pending)} new table(s)...")
        worker = _ModelTableLoadWorker(pending, parent=None)
        self._model_load_worker = worker
        worker.loaded.connect(self._on_model_tables_loaded)
        worker.failed.connect(self._on_model_tables_failed)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_model_tables_loaded(self, frames: dict) -> None:
        """Store background-loaded frames and finalize dialog acceptance."""
        self._preloaded_frames.update(frames or {})
        self._model_load_worker = None
        self.buttons.setEnabled(True)
        self.accept()

    def _on_model_tables_failed(self, err: str) -> None:
        """Re-enable controls and report background table load failure."""
        self._model_load_worker = None
        self.buttons.setEnabled(True)
        QMessageBox.warning(
            self,
            "Could Not Load Table",
            f"Failed to load newly added table(s):\n{err}",
        )
