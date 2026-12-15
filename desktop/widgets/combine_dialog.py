"""desktop/widgets/combine_dialog.py -- Multi-Dataset Union, Join & Relationship Model dialog."""
from __future__ import annotations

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
                name = s["name"]
                src = ComposeSource(
                    name=name,
                    path=Path(s["path"]),
                    sheet_name=s.get("sheet_name"),
                )
                frames[name] = load_source_lazy(src).collect()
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
        self.setMinimumSize(860, 720)
        self._sources: list[dict[str, Any]] = []  # [{"name": str, "path": str, "sheet_name": Any, "columns": list[str], "dtypes": dict}]
        self._join_rows: list[dict[str, Any]] = []
        # Relationship Model state
        self._model_roles: dict[str, str] = {}
        self._auto_calendar_enabled: bool = False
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

        # Tab 2: Tableau-style Relationship Model (Star Schema)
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

        self.btn_auto_rel = QPushButton("✨ Auto-Detect Keys")
        self.btn_auto_rel.setProperty("kind", "ghost")
        self.btn_auto_rel.setToolTip(
            "Inspect table schemas and key uniqueness to automatically link Fact & Dim tables."
        )
        self.btn_auto_rel.clicked.connect(self._on_auto_detect_relationships)
        bar.addWidget(self.btn_auto_rel)

        self.btn_add_rel = QPushButton("➕ Add Link")
        self.btn_add_rel.setProperty("kind", "ghost")
        self.btn_add_rel.clicked.connect(self._on_add_relationship)
        bar.addWidget(self.btn_add_rel)

        self.btn_del_rel = QPushButton("🗑 Remove Link")
        self.btn_del_rel.setProperty("kind", "ghost")
        self.btn_del_rel.setEnabled(False)
        self.btn_del_rel.clicked.connect(self._on_remove_relationship)
        bar.addWidget(self.btn_del_rel)

        self.btn_model_tools = QToolButton()
        self.btn_model_tools.setText("⚙ Model Tools ▾")
        self.btn_model_tools.setPopupMode(QToolButton.InstantPopup)
        self.btn_model_tools.setToolTip(
            "Optional Star Schema helpers: auto-generate a Calendar Date Table for YTD/YoY "
            "or configure Sort-by-Column (e.g. sort Month by MonthNum)."
        )
        tools_menu = QMenu(self.btn_model_tools)
        self._act_auto_cal = tools_menu.addAction("📅 Auto-Generate Calendar Date Table")
        self._act_auto_cal.setCheckable(True)
        self._act_auto_cal.setChecked(False)
        self._act_auto_cal.setToolTip(
            "Create a Calendar table (Date, Year, Quarter, Month, MonthNum, DayOfWeek) "
            "with automatic Sort-by-Column and link it to your primary date column."
        )
        self._act_auto_cal.toggled.connect(self._on_toggle_auto_calendar)
        act_sort_by = tools_menu.addAction("↕ Sort Column by Another Column…")
        act_sort_by.setToolTip(
            "Define custom label order (e.g. sort MonthName by MonthNum) across all charts and slicers."
        )
        act_sort_by.triggered.connect(self._on_configure_sort_by)
        self.btn_model_tools.setMenu(tools_menu)
        bar.addWidget(self.btn_model_tools)
        bar.addStretch(1)
        lay.addLayout(bar)

        # Interactive Tableau-style Node & Noodle Canvas
        self.rel_canvas = RelationshipCanvas(tab)
        self.rel_canvas.relationship_selected.connect(self._on_canvas_rel_selected)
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
        row2.addWidget(QLabel("Match Type:"))
        self.cmb_rel_card = QComboBox()
        _card_choices = [
            ("Many → One (N:1)", "N:1"),
            ("One → One (1:1)", "1:1"),
            ("One → Many (1:N)", "1:N"),
            ("Many ↔ Many (M:N)", "M:N"),
        ]
        for _lbl, _code in _card_choices:
            self.cmb_rel_card.addItem(_lbl, _code)
        self.cmb_rel_card.setToolTip(
            "How keys match between the two tables:\n"
            "• Many → One (N:1): Many rows on left match one unique row on right (Fact → Lookup).\n"
            "• One → One (1:1): Unique key on both sides.\n"
            "• One → Many (1:N): One unique row on left matches many rows on right.\n"
            "• Many ↔ Many (M:N): Repeated keys on both sides (auto-deduplicated to prevent row inflation)."
        )
        row2.addWidget(self.cmb_rel_card)

        self.chk_rel_active = QCheckBox("Active")
        self.chk_rel_active.setChecked(True)
        self.chk_rel_active.setToolTip(
            "Keep checked for the primary active path between two tables.\n"
            "Uncheck for secondary/role-playing links (e.g. ShipDate) and activate them on demand\n"
            "inside a metric using CALCULATE(..., USERELATIONSHIP(From.Col, To.Col))."
        )
        row2.addWidget(self.chk_rel_active)

        self.lbl_rel_diag = QLabel(
            "Click a noodle line to edit keys, or click Auto-Detect Keys."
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
        self.cmb_rel_card.currentTextChanged.connect(self._on_rel_editor_changed)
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
        self._existing_model = model
        self._sources.clear()
        self._model_roles = {}
        self._model_diagnostics = {}

        for name, meta in model.tables.items():
            self._sources.append({
                "name": name,
                "path": str(meta.dataset_uri or ""),
                "sheet_name": None,
                "columns": list(meta.columns or []),
                "dtypes": dict(meta.dtypes or {}),
                "in_memory": True,
            })
            self._model_roles[name] = str(meta.role or "fact")

        self._model_rels = [r.to_dict() for r in (model.relationships or [])]
        self._selected_rel_id = self._model_rels[0]["id"] if self._model_rels else ""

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
            ok_btn.setText("Save Relationships ✓")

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
        src = ComposeSource(
            name=name,
            path=Path(src_dict["path"]),
            sheet_name=src_dict.get("sheet_name"),
        )
        return load_source_lazy(src).head(max_rows).collect()

    def apply_to_model(self, model: RelationshipModel) -> RelationshipModel:
        """Return an updated RelationshipModel reflecting edits made in this dialog."""
        positions = self.rel_canvas.node_positions()
        new_tables: dict[str, ModelTable] = {}
        new_frames: dict[str, Any] = {}

        for s in self._sources:
            name = s["name"]
            role = self._model_roles.get(name, "fact")
            pos = positions.get(name)
            if name in model.tables:
                old_meta = model.tables[name]
                df = model.get_frame(name)
                new_tables[name] = ModelTable(
                    name=name,
                    role=role,
                    rows=int(df.height) if df is not None else old_meta.rows,
                    cols=int(df.width) if df is not None else old_meta.cols,
                    columns=list(df.columns) if df is not None else list(old_meta.columns),
                    dtypes={c: str(dt) for c, dt in df.schema.items()} if df is not None else dict(old_meta.dtypes),
                    dataset_uri=old_meta.dataset_uri,
                    dataset_hash=old_meta.dataset_hash,
                    position=pos or old_meta.position,
                )
                if df is not None:
                    new_frames[name] = df
            else:
                df = self._preloaded_frames.get(name)
                if df is None:
                    src = ComposeSource(name=name, path=Path(s["path"]), sheet_name=s.get("sheet_name"))
                    df = load_source_lazy(src).collect()
                new_tables[name] = ModelTable(
                    name=name,
                    role=role,
                    rows=int(df.height),
                    cols=int(df.width),
                    columns=list(df.columns),
                    dtypes={c: str(dt) for c, dt in df.schema.items()},
                    dataset_uri=str(s["path"]),
                    position=pos,
                )
                new_frames[name] = df

        default_tbl = self.cmb_model_default.currentText()
        if default_tbl not in new_tables and new_tables:
            default_tbl = next(iter(new_tables.keys()))

        new_rels = [Relationship.from_dict(r) for r in self._model_rels]
        return RelationshipModel(
            tables=new_tables,
            relationships=new_rels,
            default_table=default_tbl,
            frames=new_frames,
        )

    def _on_toggle_auto_calendar(self, checked: bool) -> None:
        """Toggle automatic Calendar Date Table generation on model load."""
        self._auto_calendar_enabled = bool(checked)
        if checked:
            self.lbl_rel_diag.setText(
                "📅 Calendar Date Table will be generated and auto-linked on Load (enables YTD / YoY)."
            )
        else:
            self.lbl_rel_diag.setText("Click a noodle line to edit keys, or click Auto-Detect Keys.")

    def _on_configure_sort_by(self) -> None:
        """Open a compact dropdown dialog to configure model-level Sort-by-Column."""
        if not self._sources:
            QMessageBox.information(self, "Sort by Column", "Add at least one table first.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Sort Column by Another Column")
        dlg.setMinimumWidth(380)
        v = QVBoxLayout(dlg)
        hint = QLabel(
            "Choose a display column (e.g. Month) and the numeric/order column (e.g. MonthNum) "
            "that should control its sort order in charts and slicers."
        )
        hint.setWordWrap(True)
        hint.setProperty("class", "faint")
        v.addWidget(hint)

        form = QFormLayout()
        cmb_tbl = QComboBox()
        cmb_col = QComboBox()
        cmb_sort = QComboBox()
        for s in self._sources:
            cmb_tbl.addItem(s["name"])

        def _populate_cols(tname: str) -> None:
            cols = []
            for s in self._sources:
                if s["name"] == tname:
                    cols = list(s.get("columns") or [])
                    break
            cmb_col.clear()
            cmb_sort.clear()
            cmb_sort.addItem("(Default alphabetical / natural)", "")
            for c in cols:
                cmb_col.addItem(c)
                cmb_sort.addItem(c, c)
            cur_map = self._model_sort_by.get(tname) or {}
            if cols and cols[0] in cur_map:
                idx_s = cmb_sort.findData(cur_map[cols[0]])
                if idx_s >= 0:
                    cmb_sort.setCurrentIndex(idx_s)

        def _sync_existing(col_name: str) -> None:
            tname = cmb_tbl.currentText()
            existing = (self._model_sort_by.get(tname) or {}).get(col_name, "")
            idx_s = cmb_sort.findData(existing)
            cmb_sort.setCurrentIndex(idx_s if idx_s >= 0 else 0)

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
                    self.lbl_rel_diag.setText(f"↕ Configured Sort-by-Column: {tname}.{col} sorted by {scol}.")
                else:
                    tmap.pop(col, None)
                    self.lbl_rel_diag.setText(f"Cleared custom Sort-by-Column for {tname}.{col}.")

    def compose_spec(self) -> dict[str, Any]:
        """Build specification dictionary consumable by ``DatasetComposeWorker``."""
        sources = [
            ComposeSource(
                name=s["name"],
                path=Path(s["path"]),
                sheet_name=s["sheet_name"],
            )
            for s in self._sources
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
            fact_idx = max(0, self.cmb_fact.currentIndex())
            fact_src = sources[fact_idx]
            join_configs: list[dict[str, Any]] = []
            for row in self._join_rows:
                idx = row["source_index"]
                if idx >= len(sources):
                    continue
                cols_lw: QListWidget = row["list_cols"]
                cols_to_bring = [
                    cols_lw.item(i).text()
                    for i in range(cols_lw.count())
                    if cols_lw.item(i).isSelected()
                ]
                join_configs.append({
                    "dim_source": sources[idx],
                    "dim_name": sources[idx].name,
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
        """Handle the remove selected event."""
        row = self.list_files.currentRow()
        if 0 <= row < len(self._sources):
            removed = self._sources.pop(row)
            rname = removed["name"]
            self._model_roles.pop(rname, None)
            self._model_rels = [
                r for r in self._model_rels
                if r.get("from_table") != rname and r.get("to_table") != rname
            ]
            if not any(r.get("id") == self._selected_rel_id for r in self._model_rels):
                self._selected_rel_id = self._model_rels[0]["id"] if self._model_rels else ""
            self._refresh_source_widgets()

    def _refresh_source_widgets(self) -> None:
        """Refresh source widgets."""
        self.list_files.clear()
        self.cmb_fact.blockSignals(True)
        self.cmb_model_default.blockSignals(True)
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
            if isinstance(cref, dict) and cref.get("file_id"):
                prov = _prov_names.get(str(cref.get("provider") or ""), "Cloud")
                orig = str(cref.get("name") or Path(s["path"]).name)
                label_txt = f"☁️ {s['name']} — {len(s['columns'])} cols ({prov}: {orig})"
            else:
                label_txt = f"📄 {s['name']} — {len(s['columns'])} cols ({Path(s['path']).name})"
            self.list_files.addItem(QListWidgetItem(label_txt))
            self.cmb_fact.addItem(f"{s['name']} ({len(s['columns'])} cols)")
            self.cmb_model_default.addItem(s["name"])

        if 0 <= cur_fact < self.cmb_fact.count():
            self.cmb_fact.setCurrentIndex(cur_fact)
        if cur_def and self.cmb_model_default.findText(cur_def) >= 0:
            self.cmb_model_default.setCurrentText(cur_def)

        self.cmb_fact.blockSignals(False)
        self.cmb_model_default.blockSignals(False)
        self._rebuild_join_configs()
        self._sync_rel_table_combos()
        self._redraw_relationship_canvas()
        # Source/schema changes invalidate the previous preview.
        if hasattr(self, "preview_table"):
            self._clear_preview_table()
            if len(self._sources) < 2:
                self.lbl_preview.setText("Add 2+ files to combine, merge, or build a Relationship Model.")
            else:
                self.lbl_preview.setText("Settings changed — click Test & Preview to inspect sampled rows.")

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
            self.cmb_rel_card, self.chk_rel_active, self.btn_del_rel,
        ):
            w.setEnabled(enabled)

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
        """Perform redraw relationship canvas."""
        tables = [
            {
                "name": s["name"],
                "role": self._model_roles.get(s["name"], "fact"),
                "columns": s["columns"],
            }
            for s in self._sources
        ]
        if saved_positions and hasattr(self.rel_canvas, "_positions"):
            self.rel_canvas._positions.update(saved_positions)
        self.rel_canvas.set_graph(
            tables,
            self._model_rels,
            default_table=self.cmb_model_default.currentText(),
            selected_rel_id=self._selected_rel_id,
            diagnostics=self._model_diagnostics,
        )

    def _on_model_default_changed(self, table_name: str) -> None:
        """Handle the model default changed event."""
        if table_name:
            self._model_roles[table_name] = "fact"
        self._redraw_relationship_canvas()

    def _on_auto_detect_relationships(self) -> None:
        """Handle the auto detect relationships event."""
        if len(self._sources) < 2:
            self.lbl_rel_diag.setText("Add at least 2 tables first to auto-detect relationships.")
            return
        try:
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
            for r in rels:
                model.add_relationship(r)
            val = model.validate_model()
            self._model_diagnostics = val.get("diagnostics") or {}

            self._load_selected_rel_into_editor()
            self._redraw_relationship_canvas()
            if rels:
                if val["ok"] and not val["warnings"]:
                    ok_msg = (
                        f"✅ Model valid: {len(sample_frames)} tables, "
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
                        f"⚠️ Model valid ({len(sample_frames)} tables, {len(rels)} links) · "
                        f"{len(val['warnings'])} note(s) (hover for details)"
                    )
                    self.lbl_preview.setToolTip("\n".join(f"• {w}" for w in val["warnings"]))
            else:
                self.lbl_rel_diag.setText(
                    "No obvious shared key columns found automatically — click '➕ Add Link' to connect tables manually."
                )
        except Exception as exc:
            self.lbl_rel_diag.setText(f"Auto-detect failed: {exc}")

    def _on_add_relationship(self) -> None:
        """Handle the add relationship event."""
        if len(self._sources) < 2:
            self.lbl_rel_diag.setText("Add at least 2 tables before creating a relationship.")
            return
        t1 = self.cmb_model_default.currentText() or self._sources[0]["name"]
        other = next((s["name"] for s in self._sources if s["name"] != t1), self._sources[1]["name"])
        s1 = self._source_by_name(t1)
        s2 = self._source_by_name(other)
        c1s = s1["columns"] if s1 else []
        c2s = s2["columns"] if s2 else []
        fk, dk = suggest_join_keys(c1s, c2s)
        rid = f"rel_{uuid.uuid4().hex[:8]}"
        self._model_rels.append({
            "id": rid,
            "from_table": t1,
            "from_col": fk or (c1s[0] if c1s else ""),
            "to_table": other,
            "to_col": dk or (c2s[0] if c2s else ""),
            "cardinality": "N:1",
            "active": True,
        })
        self._selected_rel_id = rid
        self._load_selected_rel_into_editor()
        self._redraw_relationship_canvas()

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

            card_code = rel.get("cardinality") or "N:1"
            c_idx = self.cmb_rel_card.findData(card_code)
            if c_idx >= 0:
                self.cmb_rel_card.setCurrentIndex(c_idx)
            self.chk_rel_active.setChecked(bool(rel.get("active", True)))

            diag = self._model_diagnostics.get(rel["id"])
            if diag and diag.get("message"):
                full_msg = str(diag["message"])
                pct = diag.get("match_rate_pct")
                badge = "⚠️" if diag.get("fanout_risk") else "✅"
                short_txt = (
                    f"{badge} {pct:.1f}% matched — hover for details"
                    if pct is not None
                    else f"{badge} Validated — hover for details"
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
        """Handle the rel editor changed event."""
        if self._syncing_rel_editor:
            return
        rel = self._rel_by_id(self._selected_rel_id)
        if not rel:
            return
        rel["from_table"] = self.cmb_rel_from_tbl.currentText()
        rel["from_col"] = self.cmb_rel_from_col.currentText()
        rel["to_table"] = self.cmb_rel_to_tbl.currentText()
        rel["to_col"] = self.cmb_rel_to_col.currentText()
        rel["cardinality"] = self.cmb_rel_card.currentData() or "N:1"
        rel["active"] = self.chk_rel_active.isChecked()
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
                        f"❌ Model error ({len(val['errors'])} issue{'s' if len(val['errors']) != 1 else ''}) — hover for details"
                    )
                    self.lbl_preview.setToolTip(full_err)
                elif val["warnings"]:
                    full_warn = "\n".join(f"• {w}" for w in val["warnings"])
                    n_warn = len(val["warnings"])
                    self.lbl_preview.setText(
                        f"⚠️ Model valid ({len(sample_frames)} tables, {len(spec['relationships'])} links) · "
                        f"{n_warn} note{'s' if n_warn != 1 else ''} (hover for details)"
                    )
                    self.lbl_preview.setToolTip(full_warn)
                else:
                    ok_msg = (
                        f"✅ Model valid: {len(sample_frames)} tables, "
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

    def _start_model_table_load(self, pending: list[dict]) -> None:
        """Load newly added model tables on a background QThread before accepting."""
        if self._model_load_worker is not None and self._model_load_worker.isRunning():
            return
        self.buttons.setEnabled(False)
        lbl = getattr(self, "lbl_preview_status", None)
        if lbl is not None:
            lbl.setText(f"Loading {len(pending)} new table(s)...")
        worker = _ModelTableLoadWorker(pending, self)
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
