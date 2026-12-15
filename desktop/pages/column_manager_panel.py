"""desktop/pages/column_manager_panel.py -- Column management widget.

Replaces the Streamlit ``show_column_manager()`` with a native Qt panel that:
  - Add Column: custom formula, column ops, date diff, date part extraction
  - Remove Column: multi-select with confirmation
  - Rename Column: with duplicate validation

Layout: a 2-column workspace -- compact settings/actions on the left and a
live preview table on the right. All controls, handlers and behaviour are
preserved from the original version; only the visual layout changed.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

import polars as pl
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QListWidget, QListWidgetItem, QComboBox, QLineEdit, QMessageBox,
    QTabWidget, QFormLayout, QSpinBox, QCheckBox, QGroupBox,
    QFileDialog, QInputDialog, QProgressBar, QFrame, QTableWidget,
    QTableWidgetItem, QHeaderView, QAbstractItemView, QScrollArea,
    QSplitter, QSizePolicy,
)

from services.expression_engine import (
    ALLOWED_FORMULA_FUNCTIONS,
    expression_summary,
    formula_to_node,
)
from services.transformation_models import (
    OutputSpec,
    TransformationSpec,
    frame_revision_token,
    validate_output_column_name,
)
from services.transformation_runner import (
    apply_transformation,
    preview_transformation,
)
from services.transform_service import (
    safe_formula_eval, add_derived_column, remove_column, rename_column,
    date_diff_column, extract_date_part, add_column_op, moving_average_column,
)
from desktop.workers import TransformWorker
from desktop.widgets.table_index_header import auto_fit_index_header
from desktop.widgets.resizable_table import apply_table_defaults, fit_columns_to_content

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Small icon helper -- themed icons (Linux) with a safe text-only fallback so
# the UI never shows a broken/missing-image glyph.
# ---------------------------------------------------------------------------

def _icon(name: str) -> QIcon:
    """Perform icon."""
    ic = QIcon.fromTheme(name)
    return ic if not ic.isNull() else QIcon()


# Visual operator symbols shown in the UI versus the real Python operators the
# formula parser understands. The combo label uses the nice glyph (× ÷ −); the
# formula handed to the backend must use the ASCII operator (* / -).
_DISPLAY_OP = {
    "Column × Column": "×", "Column ÷ Column": "÷",
    "Column + Column": "+", "Column − Column": "−",
}
_REAL_OP = {
    "Column × Column": "*", "Column ÷ Column": "/",
    "Column + Column": "+", "Column − Column": "-",
}

# Custom-formula unicode operators a user might type/paste -> ASCII equivalent.
_FORMULA_OP_MAP = {"×": "*", "÷": "/", "−": "-", "∕": "/"}


def _normalize_formula(formula: str) -> str:
    """Translate typographic operators a user may have typed (× ÷ − …) into the
    ASCII operators the formula parser understands, so the UI and parser agree."""
    for pretty, real in _FORMULA_OP_MAP.items():
        formula = formula.replace(pretty, real)
    return formula


def _parse_smart_literal(raw: str) -> Any:
    """Parse pure numeric literal text into int/float so numeric IF/ELSE branches stay numeric."""
    s = str(raw if raw is not None else "")
    st = s.strip()
    if not st:
        return s
    try:
        if "." not in st and "e" not in st.lower():
            return int(st)
        return float(st)
    except ValueError:
        return s


def _extract_referenced_columns(spec_dict: dict[str, Any], valid_cols: set[str]) -> list[str]:
    """Return ordered list of column names referenced anywhere inside a TransformationSpec dict."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(name: Any) -> None:
        if isinstance(name, str) and name in valid_cols and name not in seen:
            seen.add(name)
            found.append(name)

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            op = str(obj.get("op") or "").lower()
            if op in ("column", "columnref"):
                _add(obj.get("name"))
            for key in ("source", "col", "col_a", "col_b", "order_by"):
                _add(obj.get(key))
            if isinstance(obj.get("partition_by"), list):
                for p in obj["partition_by"]:
                    _add(p)
            if isinstance(obj.get("formula"), str):
                for m in re.finditer(r"`([^`]+)`", obj["formula"]):
                    _add(m.group(1))
                for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_.]*)\b", obj["formula"]):
                    _add(m.group(1))
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(spec_dict)
    return found




def _flex_field(widget: QWidget, min_w: int = 160, max_w: int = 520) -> None:
    """Allow input controls to grow with the resizable settings pane cleanly."""
    widget.setMinimumWidth(min_w)
    widget.setMaximumWidth(max_w)
    widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)


class ColumnManagerPanel(QWidget):
    """Column management panel with Add / Remove / Rename tabs.

    Emits ``operation_applied`` when a column operation succeeds, passing
    a description string for status display.
    """

    operation_applied = Signal(str)  # emits success message
    settings_width_changed = Signal(int)

    def __init__(self, bridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge
        self._df: Optional[pl.DataFrame] = None
        self._related_df_cache: Optional[tuple] = None
        self._worker = None
        self._syncing_splitter = False

        self._build_ui()
        self._connect_signals()
        if hasattr(self.bridge, "data_model_changed"):
            self.bridge.data_model_changed.connect(
                lambda _m=None: self.set_dataframe(self._df) if self._df is not None else None
            )

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # -- 2-column resizable workspace: settings (left) + preview (right) --
        self.body_splitter = QSplitter(Qt.Horizontal)
        self.body_splitter.setHandleWidth(7)
        self.body_splitter.setChildrenCollapsible(False)

        # Left: settings panel (applies across Add / Remove / Rename tabs) ----
        left = QFrame()
        left.setObjectName("cm_settings")
        left.setMinimumWidth(360)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(4, 4, 4, 4)
        left_lay.setSpacing(8)

        header = QLabel("Column Manager")
        header.setProperty("class", "sectionTitle")
        left_lay.addWidget(header)

        self.tabs = QTabWidget()
        # Tab styling handled by global _tabs_qss

        self.tab_add = QWidget()
        self._build_add_tab()
        self.tabs.addTab(self.tab_add, _icon("list-add"), "Add Column")

        self.tab_remove = QWidget()
        self._build_remove_tab()
        self.tabs.addTab(self.tab_remove, _icon("edit-delete"), "Remove Column")

        self.tab_rename = QWidget()
        self._build_rename_tab()
        self.tabs.addTab(self.tab_rename, _icon("document-edit"), "Rename Column")

        left_lay.addWidget(self.tabs, stretch=1)
        self.body_splitter.addWidget(left)

        # Right: scrollable preview & impact panel ----------------------------
        right = QFrame()
        right.setObjectName("cm_preview")
        right.setMinimumWidth(240)
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(10, 10, 10, 10)
        right_lay.setSpacing(8)

        prev_header = QLabel("Preview & Impact")
        prev_header.setProperty("class", "cardSub")
        right_lay.addWidget(prev_header)

        self.preview_scroll = QScrollArea()
        self.preview_scroll.setWidgetResizable(True)
        self.preview_scroll.setFrameShape(QFrame.NoFrame)
        self.preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.preview_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        prev_inner = QWidget()
        prev_inner.setMinimumSize(300, 220)
        prev_inner_lay = QVBoxLayout(prev_inner)
        prev_inner_lay.setContentsMargins(0, 0, 0, 0)
        prev_inner_lay.setSpacing(8)

        self.lbl_expr_summary = QLabel("")
        self.lbl_expr_summary.setWordWrap(True)
        self.lbl_expr_summary.setStyleSheet(
            "font-size: 11px; padding: 4px 8px; border-radius: 6px; "
            "background: rgba(99, 102, 241, 0.08);"
        )
        self.lbl_expr_summary.setVisible(False)
        prev_inner_lay.addWidget(self.lbl_expr_summary)

        self.table_preview = QTableWidget()
        self.table_preview.setColumnCount(0)
        self.table_preview.setRowCount(0)
        self.table_preview.setAlternatingRowColors(True)
        self.table_preview.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table_preview.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.table_preview.verticalHeader().setDefaultSectionSize(28)
        apply_table_defaults(self.table_preview)
        self.table_preview.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.table_preview.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        auto_fit_index_header(self.table_preview)
        self.table_preview.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table_preview.setMinimumHeight(200)
        prev_inner_lay.addWidget(self.table_preview, stretch=1)

        self.lbl_preview_status = QLabel("Click Preview Result to see the computed column here.")
        self.lbl_preview_status.setWordWrap(True)
        self.lbl_preview_status.setProperty("class", "muted")
        prev_inner_lay.addWidget(self.lbl_preview_status)

        self.preview_scroll.setWidget(prev_inner)
        right_lay.addWidget(self.preview_scroll, stretch=1)

        self.body_splitter.addWidget(right)
        # Keep the settings pane hugged cleanly beside its form inputs by
        # default while giving extra wide-screen room to Preview & Impact;
        # users can still drag the splitter wider at any time.
        self.body_splitter.setStretchFactor(0, 0)
        self.body_splitter.setStretchFactor(1, 1)
        self.body_splitter.setSizes([580, 680])
        self.body_splitter.splitterMoved.connect(self._on_body_splitter_moved)
        root.addWidget(self.body_splitter, stretch=1)

        # Progress bar --------------------------------------------------------
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        root.addWidget(self.progress)

    def _on_body_splitter_moved(self, _pos: int, _index: int) -> None:
        """Handle the body splitter moved event."""
        if self._syncing_splitter:
            return
        sizes = self.body_splitter.sizes()
        if sizes and sizes[0] > 0:
            self.settings_width_changed.emit(int(sizes[0]))

    def set_settings_width(self, width: int) -> None:
        """Apply synchronized settings-pane width without re-emitting."""
        if width <= 0:
            return
        self._pending_settings_width = int(width)
        total = sum(self.body_splitter.sizes()) or max(self.width(), width + 320)
        left_w = max(320, min(width, max(360, total - 240)))
        right_w = max(240, total - left_w)
        self._syncing_splitter = True
        try:
            self.body_splitter.setSizes([left_w, right_w])
        finally:
            self._syncing_splitter = False

    def showEvent(self, event) -> None:
        """Handle widget show initialization."""
        super().showEvent(event)
        pending = getattr(self, "_pending_settings_width", None)
        if pending:
            self.set_settings_width(pending)

    def _build_add_tab(self) -> None:
        """Build add tab."""
        outer = QVBoxLayout(self.tab_add)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(8)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(10)

        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setFormAlignment(Qt.AlignTop)
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        self._add_form = form

        self.cmb_output_mode = QComboBox()
        self.cmb_output_mode.addItems(["Create new column", "Replace existing column"])
        _flex_field(self.cmb_output_mode, 180, 560)
        form.addRow("Output mode", self.cmb_output_mode)

        self.txt_new_col = QLineEdit()
        self.txt_new_col.setPlaceholderText("e.g. Total_Sales")
        _flex_field(self.txt_new_col, 180, 560)
        form.addRow("Output column name", self.txt_new_col)

        self.cmb_replace_col = QComboBox()
        _flex_field(self.cmb_replace_col, 180, 560)
        form.addRow("Target to replace", self.cmb_replace_col)
        form.setRowVisible(self.cmb_replace_col, False)

        self.cmb_output_dtype = QComboBox()
        self.cmb_output_dtype.addItems(["Auto", "String", "Int64", "Float64", "Boolean", "Category"])
        _flex_field(self.cmb_output_dtype, 160, 560)
        form.addRow("Output type", self.cmb_output_dtype)

        self.cmb_calc_type = QComboBox()
        self.cmb_calc_type.addItems([
            "Combine Columns (Concatenate)",
            "Conditional Rules (IF / ELSE IF / ELSE)",
            "Map Values (SWITCH / Exact Lookup)",
            "Format Column as Text",
            "Numeric Binning (Equal-Width / Quantile / Custom)",
            "Group / Recode Categories",
            "Window / Grouped Calc (Rank, Running Total, Lag)",
            "Custom formula (use col names)",
            "Column × Column", "Column ÷ Column",
            "Column + Column", "Column − Column",
            "Date Difference", "Extract Date/Time Part", "Moving Average",
        ])
        _flex_field(self.cmb_calc_type, 200, 560)
        form.addRow("Calculation type", self.cmb_calc_type)

        self.chk_include_related = QCheckBox("Include related tables' columns (Table.column)")
        self.chk_include_related.setChecked(True)
        self.chk_include_related.setToolTip(
            "Use columns from linked Relationship Model tables as inputs; "
            "only the new/replaced column is saved back into the selected table."
        )
        self.chk_include_related.toggled.connect(self._on_include_related_toggled)
        form.addRow("Model columns", self.chk_include_related)
        form.setRowVisible(self.chk_include_related, False)

        layout.addLayout(form)

        # Dynamic options area (rebuilt on calc-type change) -----------------
        self.options_area = QWidget()
        self.options_layout = QVBoxLayout(self.options_area)
        self.options_layout.setContentsMargins(0, 0, 0, 0)
        self.options_layout.setSpacing(8)
        layout.addWidget(self.options_area)
        layout.addStretch(1)

        scroll.setWidget(inner)
        outer.addWidget(scroll, stretch=1)

        # Action buttons pinned cleanly below scroll area --------------------
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_preview = QPushButton(_icon("system-search"), "Preview Result")
        self.btn_preview.setProperty("kind", "primary")
        self.btn_apply_add = QPushButton(_icon("list-add"), "Apply Column")
        self.btn_apply_add.setProperty("kind", "success")
        btn_row.addWidget(self.btn_preview)
        btn_row.addWidget(self.btn_apply_add)
        btn_row.addStretch(1)
        outer.addLayout(btn_row)

        self.cmb_output_mode.currentTextChanged.connect(self._on_output_mode_changed)
        self.cmb_replace_col.currentTextChanged.connect(
            lambda t: self.txt_new_col.setText(t) if (t and self.cmb_output_mode.currentIndex() == 1) else None
        )
        self.cmb_calc_type.currentTextChanged.connect(self._on_calc_type_changed)
        self._on_calc_type_changed(self.cmb_calc_type.currentText())

    def _on_output_mode_changed(self, text: str) -> None:
        """Handle the output mode changed event."""
        is_replace = "Replace" in str(text)
        if hasattr(self, "_add_form"):
            self._add_form.setRowVisible(self.cmb_replace_col, is_replace)
            self._add_form.setRowVisible(self.txt_new_col, not is_replace)
        else:
            self.cmb_replace_col.setVisible(is_replace)
            self.txt_new_col.setVisible(not is_replace)
        if is_replace and self.cmb_replace_col.currentText():
            self.txt_new_col.setText(self.cmb_replace_col.currentText())
        self.btn_apply_add.setText("Replace Column" if is_replace else "Add Column")

    def _build_remove_tab(self) -> None:
        """Build remove tab."""
        layout = QVBoxLayout(self.tab_remove)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        layout.addWidget(QLabel("Select columns to remove:"))
        self.list_remove = QListWidget()
        self.list_remove.setSelectionMode(QListWidget.MultiSelection)
        # List styling handled by global _lists_qss
        layout.addWidget(self.list_remove, stretch=1)

        self.chk_confirm_remove = QCheckBox("I confirm removal of selected columns")
        # Checkbox styling handled by global QSS
        layout.addWidget(self.chk_confirm_remove)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_apply_remove = QPushButton(_icon("edit-delete"), "Remove Selected")
        self.btn_apply_remove.setEnabled(False)
        self.btn_apply_remove.setProperty("kind", "danger")
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_apply_remove)
        layout.addLayout(btn_row)

    def _update_remove_btn_state(self) -> None:
        """Enable Remove Selected only when columns are selected AND confirmed."""
        has_selection = self.list_remove.selectedItems()
        is_checked = self.chk_confirm_remove.isChecked()
        self.btn_apply_remove.setEnabled(bool(has_selection and is_checked))

    def _build_rename_tab(self) -> None:
        """Build rename tab."""
        layout = QVBoxLayout(self.tab_rename)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setFormAlignment(Qt.AlignTop)

        self.cmb_rename_col = QComboBox()
        _flex_field(self.cmb_rename_col, 180, 480)
        form.addRow("Select column", self.cmb_rename_col)

        self.txt_rename = QLineEdit()
        self.txt_rename.setPlaceholderText("Enter new column name")
        _flex_field(self.txt_rename, 180, 480)
        form.addRow("New name", self.txt_rename)

        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_preview_rename = QPushButton(_icon("view-preview"), "Preview")
        self.btn_preview_rename.setEnabled(False)
        self.btn_preview_rename.setToolTip(
            "Preview the renamed column and check affected semantic metrics or relationships before applying.")
        self.btn_apply_rename = QPushButton(_icon("document-edit"), "Rename Column")
        self.btn_apply_rename.setEnabled(False)
        self.btn_apply_rename.setProperty("kind", "success")
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_preview_rename)
        btn_row.addWidget(self.btn_apply_rename)
        layout.addLayout(btn_row)

        layout.addStretch(1)

        def _on_rename_text_changed(text: str) -> None:
            has_txt = bool(text.strip())
            self.btn_preview_rename.setEnabled(has_txt)
            self.btn_apply_rename.setEnabled(has_txt)

        self.txt_rename.textChanged.connect(_on_rename_text_changed)

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        """Connect signals."""
        self.btn_preview.clicked.connect(self._on_preview_add)
        self.btn_apply_add.clicked.connect(self._on_apply_add)
        self.btn_apply_remove.clicked.connect(self._on_apply_remove)
        self.btn_preview_rename.clicked.connect(self._on_preview_rename)
        self.btn_apply_rename.clicked.connect(self._on_apply_rename)
        self.list_remove.itemSelectionChanged.connect(self._update_remove_btn_state)
        self.chk_confirm_remove.stateChanged.connect(self._update_remove_btn_state)

    # -- Public API ---------------------------------------------------------

    def _active_model_context(self) -> tuple:
        """Return ``(model, active_table, linked_tables)`` if a Relationship Model is active."""
        model = getattr(self.bridge, "data_model", None)
        if model is None or not getattr(model, "tables", None):
            return (None, "", [])
        active_tbl = str(self.bridge.get("active_model_table") or getattr(model, "default_table", "") or "")
        if not active_tbl or active_tbl not in model.tables:
            return (None, "", [])
        linked = model.lookup_tables_for(active_tbl)
        return (model, active_tbl, linked)

    def _available_columns_metadata(self) -> tuple[list[str], list[str]]:
        """Return ``(all_cols, num_cols)`` from lightweight schema metadata without joining frames.

        Avoids blocking the Qt main thread with ``build_analysis_frame()`` when
        toggling *Include related tables' columns* or switching calculation types.
        """
        if self._df is None:
            return ([], [])
        all_cols = list(self._df.columns)
        num_cols = [name for name, dtype in self._df.schema.items() if dtype.is_numeric()]
        if not (hasattr(self, "chk_include_related") and self.chk_include_related.isChecked()):
            return (all_cols, num_cols)
        model, _active_tbl, linked = self._active_model_context()
        if model is None or not linked:
            return (all_cols, num_cols)
        seen = set(all_cols)
        for tbl_name in linked:
            tbl_df = model.get_frame(tbl_name)
            if tbl_df is not None and hasattr(tbl_df, "schema"):
                for col, dtype in tbl_df.schema.items():
                    if str(col) == "__ly_row_id":
                        continue
                    qname = f"{tbl_name}.{col}"
                    if qname not in seen:
                        seen.add(qname)
                        all_cols.append(qname)
                        if hasattr(dtype, "is_numeric") and dtype.is_numeric():
                            num_cols.append(qname)
            else:
                meta = model.tables.get(tbl_name)
                for col in (meta.columns if meta else []):
                    if str(col) == "__ly_row_id":
                        continue
                    qname = f"{tbl_name}.{col}"
                    if qname not in seen:
                        seen.add(qname)
                        all_cols.append(qname)
        return (all_cols, num_cols)

    def _calc_df(self) -> Optional[pl.DataFrame]:
        """Return active table DataFrame enriched with linked model columns when enabled."""
        if self._df is None:
            return None
        if not (hasattr(self, "chk_include_related") and self.chk_include_related.isChecked()):
            return self._df
        model, active_tbl, linked = self._active_model_context()
        if model is None or not linked:
            return self._df
        sig = (
            id(model),
            active_tbl,
            self._df.height,
            tuple(self._df.columns),
            tuple((k, v.rows, v.cols) for k, v in model.tables.items()),
            len(model.relationships),
        )
        if self._related_df_cache is not None and self._related_df_cache[0] == sig:
            return self._related_df_cache[1]
        try:
            enriched = model.build_analysis_frame(
                active_tbl, include_lookup_dims=True, qualify_linked_columns=True
            )
            if enriched is not None and enriched.height == self._df.height:
                self._related_df_cache = (sig, enriched)
                return enriched
        except Exception:
            pass
        return self._df

    def _on_include_related_toggled(self, _checked: bool) -> None:
        """Rebuild calculation column dropdowns when toggling related model columns."""
        self._related_df_cache = None
        self._on_calc_type_changed(self.cmb_calc_type.currentText())

    def set_dataframe(self, df: Any) -> None:
        """Load a DataFrame and populate column lists."""
        if df is not None and not isinstance(df, pl.DataFrame):
            df = pl.from_pandas(df)
        self._df = df
        self._related_df_cache = None
        if hasattr(self, "cmb_replace_col"):
            self.cmb_replace_col.clear()
        if hasattr(self, "chk_include_related") and hasattr(self, "_add_form"):
            _m, _tbl, linked = self._active_model_context()
            has_linked = bool(linked)
            self._add_form.setRowVisible(self.chk_include_related, has_linked)
            if has_linked:
                self.chk_include_related.setText(
                    f"Include related tables' columns ({len(linked)} linked)"
                )
                self.chk_include_related.setToolTip(
                    "Linked tables: " + ", ".join(linked)
                    + "\nColumns from linked tables appear as Table.column. "
                    "Only the computed output column is added to the active table."
                )
        if df is None or df.height == 0:
            self.list_remove.clear()
            self.cmb_rename_col.clear()
            return

        self.list_remove.clear()
        for col in df.columns:
            item = QListWidgetItem(col)
            self.list_remove.addItem(item)

        self.cmb_rename_col.clear()
        self.cmb_rename_col.addItems(df.columns)
        if hasattr(self, "cmb_replace_col"):
            self.cmb_replace_col.addItems(df.columns)

        self._on_calc_type_changed(self.cmb_calc_type.currentText())

    # -- Slots: Add Column --------------------------------------------------

    def _on_insert_formula_column(self) -> None:
        """Insert the picked column name, backtick-wrapped, at the
        current cursor position in the formula field."""
        col = self.cmb_formula_col.currentText()
        if not col:
            return
        self.txt_formula.insert(f"`{col}`")
        self.txt_formula.setFocus()

    def _on_insert_formula_func(self) -> None:
        """Insert the chosen whitelisted function skeleton into the formula bar."""
        fn = self.cmb_formula_fn.currentText().split(" ")[0]
        if not fn:
            return
        self.txt_formula.insert(f"{fn}()")
        self.txt_formula.setFocus()

    def _invalidate_add_preview(self) -> None:
        """Clear stale preview marker whenever inputs change."""
        self._add_preview_rev = None
        if hasattr(self, "lbl_expr_summary"):
            self.lbl_expr_summary.setVisible(False)

    def _clear_layout(self, layout) -> None:
        """Recursively delete every widget and sub-layout in ``layout``."""
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())
                item.layout().deleteLater()

    def _on_calc_type_changed(self, text: str) -> None:
        """Rebuild the options area based on calculation type."""
        self._clear_layout(self.options_layout)
        self._invalidate_add_preview()

        if self._df is None or self._df.height == 0:
            return

        all_cols, num_cols = self._available_columns_metadata()

        if text == "Combine Columns (Concatenate)":
            self._build_concat_builder(all_cols)

        elif text == "Conditional Rules (IF / ELSE IF / ELSE)":
            self._build_conditional_builder(all_cols)

        elif text == "Map Values (SWITCH / Exact Lookup)":
            self._build_switch_builder(all_cols)

        elif text == "Format Column as Text":
            self._build_format_text_builder(all_cols)

        elif text == "Numeric Binning (Equal-Width / Quantile / Custom)":
            self._build_binning_builder(num_cols or all_cols)

        elif text == "Group / Recode Categories":
            self._build_group_recode_builder(all_cols)

        elif text == "Window / Grouped Calc (Rank, Running Total, Lag)":
            self._build_window_builder(all_cols)

        elif text == "Custom formula (use col names)":
            form = QFormLayout()
            form.setSpacing(8)
            form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

            self.txt_formula = QLineEdit()
            self.txt_formula.setPlaceholderText("e.g. IF(`Sales` > 100, UPPER(LEFT(`City`, 3)), \"Other\")")
            _flex_field(self.txt_formula, 180, 480)
            form.addRow("Formula", self.txt_formula)

            self.cmb_formula_col = QComboBox()
            self.cmb_formula_col.addItems(all_cols)
            self.cmb_formula_col.setFixedWidth(190)
            btn_insert = QPushButton(_icon("insert-link"), "Insert")
            btn_insert.setProperty("kind", "primary")
            btn_insert.clicked.connect(self._on_insert_formula_column)
            picker_row = QHBoxLayout()
            picker_row.setSpacing(6)
            picker_row.addWidget(self.cmb_formula_col)
            picker_row.addWidget(btn_insert)
            picker_row.addStretch(1)
            form.addRow("Insert column", picker_row)

            self.cmb_formula_fn = QComboBox()
            self.cmb_formula_fn.addItems(list(ALLOWED_FORMULA_FUNCTIONS.keys()))
            self.cmb_formula_fn.setFixedWidth(190)
            btn_fn = QPushButton("Insert Fn")
            btn_fn.setProperty("kind", "ghost")
            btn_fn.clicked.connect(self._on_insert_formula_func)
            fn_row = QHBoxLayout()
            fn_row.setSpacing(6)
            fn_row.addWidget(self.cmb_formula_fn)
            fn_row.addWidget(btn_fn)
            fn_row.addStretch(1)
            form.addRow("Functions", fn_row)

            self.lbl_fn_sig = QLabel(ALLOWED_FORMULA_FUNCTIONS.get("ABS", ""))
            self.lbl_fn_sig.setWordWrap(True)
            self.lbl_fn_sig.setProperty("class", "muted")
            self.cmb_formula_fn.currentTextChanged.connect(
                lambda fn: self.lbl_fn_sig.setText(ALLOWED_FORMULA_FUNCTIONS.get(fn, ""))
            )
            form.addRow("", self.lbl_fn_sig)

            self.options_layout.addLayout(form)

        elif text in ("Column × Column", "Column ÷ Column",
                      "Column + Column", "Column − Column"):
            op = _DISPLAY_OP[text]
            form = QFormLayout()
            form.setSpacing(8)
            form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

            self.cmb_col_a = QComboBox()
            self.cmb_col_a.addItems(num_cols)
            self.cmb_col_a.setFixedWidth(200)
            self.cmb_col_a
            self.cmb_col_b = QComboBox()
            self.cmb_col_b.addItems(num_cols)
            self.cmb_col_b.setFixedWidth(200)
            self.cmb_col_b
            op_lbl = QLabel(op)
            op_lbl.setProperty("class", "cardSub")
            cols_row = QHBoxLayout()
            cols_row.setSpacing(8)
            cols_row.addWidget(self.cmb_col_a)
            cols_row.addWidget(op_lbl)
            cols_row.addWidget(self.cmb_col_b)
            cols_row.addStretch(1)
            form.addRow("Columns", cols_row)

            self.options_layout.addLayout(form)
            self._add_op = _REAL_OP[text]

        elif text == "Date Difference":
            form = QFormLayout()
            form.setSpacing(8)
            form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

            self.cmb_date_a = QComboBox()
            self.cmb_date_a.addItems(all_cols)
            self.cmb_date_a.setFixedWidth(220)
            self.cmb_date_a
            form.addRow("Start date column", self.cmb_date_a)

            row2 = QHBoxLayout()
            row2.setSpacing(8)
            self.rb_today = QPushButton("Today's date")
            self.rb_today.setCheckable(True)
            self.rb_today.setChecked(True)
            self.rb_today.setProperty("kind", "primary")
            self.rb_another_col = QPushButton("Another column")
            self.rb_another_col.setCheckable(True)
            self.rb_another_col.setProperty("kind", "ghost")
            self.rb_today.clicked.connect(lambda: self._set_date_mode("today"))
            self.rb_another_col.clicked.connect(lambda: self._set_date_mode("column"))
            row2.addWidget(self.rb_today)
            row2.addWidget(self.rb_another_col)
            row2.addStretch(1)
            form.addRow("End date", row2)

            self.cmb_date_b = QComboBox()
            self.cmb_date_b.addItems([c for c in all_cols if c != self.cmb_date_a.currentText()])
            self.cmb_date_b.setFixedWidth(220)
            self.cmb_date_b
            form.addRow("End date column", self.cmb_date_b)
            self.cmb_date_a.currentTextChanged.connect(
                lambda t: self.cmb_date_b.clear() or self.cmb_date_b.addItems([c for c in all_cols if c != t])
            )
            self._set_date_mode("today")

            self.cmb_diff_unit = QComboBox()
            self.cmb_diff_unit.addItems([
                "Days", "Months", "Years", "Age (Years from DOB vs Today)",
                "Previous Year (subtract 1 year)", "Previous Month (subtract 1 month)",
            ])
            self.cmb_diff_unit.setFixedWidth(260)
            self.cmb_diff_unit
            form.addRow("Difference unit", self.cmb_diff_unit)

            self.options_layout.addLayout(form)

        elif text == "Extract Date/Time Part":
            form = QFormLayout()
            form.setSpacing(8)
            form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

            self.cmb_date_src = QComboBox()
            self.cmb_date_src.addItems(all_cols)
            self.cmb_date_src.setFixedWidth(200)
            self.cmb_date_src
            self.cmb_date_part = QComboBox()
            self.cmb_date_part.addItems([
                "Date (YYYY-MM-DD)", "Year", "Quarter", "Month (Number)", "Month Name",
                "Week Number", "Day", "Weekday Name", "Hour (12h AM/PM)", "Hour (24h)",
            ])
            self.cmb_date_part.setFixedWidth(220)
            self.cmb_date_part
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addWidget(self.cmb_date_src)
            row.addWidget(self.cmb_date_part)
            row.addStretch(1)
            form.addRow("Source / part", row)

            self.options_layout.addLayout(form)

        elif text == "Moving Average":
            form = QFormLayout()
            form.setSpacing(8)
            form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

            self.cmb_ma_col = QComboBox()
            self.cmb_ma_col.addItems(num_cols)
            self.cmb_ma_col.setFixedWidth(200)
            self.spin_ma_window = QSpinBox()
            self.spin_ma_window.setRange(2, 999)
            self.spin_ma_window.setValue(7)
            self.spin_ma_window.setFixedWidth(80)

            self.cmb_ma_part = QComboBox()
            self.cmb_ma_part.addItems(["None (whole table)"] + all_cols)
            self.cmb_ma_part.setFixedWidth(200)
            self.cmb_ma_order = QComboBox()
            self.cmb_ma_order.addItems(["None (current row order)"] + all_cols)
            self.cmb_ma_order.setFixedWidth(200)
            self.chk_ma_desc = QCheckBox("Descending order")

            form.addRow("Column", self.cmb_ma_col)
            form.addRow("Window (rows)", self.spin_ma_window)
            form.addRow("Partition by", self.cmb_ma_part)
            form.addRow("Order by", self.cmb_ma_order)
            form.addRow("", self.chk_ma_desc)

            self.options_layout.addLayout(form)

    # -- Guided Builders (Phases 2 & 3) -------------------------------------

    def _build_concat_builder(self, all_cols: list[str]) -> None:
        """Build concat builder."""
        info = QLabel("Join two or more columns and literal text in any order (auto-formats numbers & dates).")
        info.setWordWrap(True)
        info.setProperty("class", "muted")
        self.options_layout.addWidget(info)

        self._concat_rows_box = QVBoxLayout()
        self._concat_rows_box.setSpacing(4)
        self._concat_rows: list[dict[str, Any]] = []
        self.options_layout.addLayout(self._concat_rows_box)

        add_btns = QHBoxLayout()
        btn_add_col = QPushButton("+ Add Column Part")
        btn_add_col.setProperty("kind", "primary")
        btn_add_lit = QPushButton("+ Add Literal Text")
        btn_add_lit.setProperty("kind", "ghost")
        btn_add_col.clicked.connect(lambda: self._add_concat_part("column", all_cols))
        btn_add_lit.clicked.connect(lambda: self._add_concat_part("literal", all_cols))
        add_btns.addWidget(btn_add_col)
        add_btns.addWidget(btn_add_lit)
        add_btns.addStretch(1)
        self.options_layout.addLayout(add_btns)

        # Seed two initial column pickers for instant 2-click concatenation
        self._add_concat_part("column", all_cols, initial_col=all_cols[0] if all_cols else "")
        self._add_concat_part("column", all_cols, initial_col=all_cols[1] if len(all_cols) > 1 else (all_cols[0] if all_cols else ""))

        form = QFormLayout()
        form.setSpacing(6)
        self.cmb_concat_sep = QComboBox()
        self.cmb_concat_sep.addItems(["Space ( )", "None", "Comma (, )", "Hyphen (-)", "Underscore (_)", "Slash (/)", "Pipe ( | )", "Custom…"])
        self.txt_concat_custom_sep = QLineEdit()
        self.txt_concat_custom_sep.setPlaceholderText("Custom separator")
        self.txt_concat_custom_sep.setVisible(False)
        self.cmb_concat_sep.currentTextChanged.connect(
            lambda t: self.txt_concat_custom_sep.setVisible(t == "Custom…")
        )
        form.addRow("Separator", self.cmb_concat_sep)
        form.addRow("", self.txt_concat_custom_sep)

        self.cmb_concat_null = QComboBox()
        self.cmb_concat_null.addItems([
            "Ignore null inputs",
            "Propagate null (any null -> null)",
            "Treat null as empty text",
            "Replace null with custom text",
        ])
        self.txt_concat_null_repl = QLineEdit("N/A")
        self.txt_concat_null_repl.setVisible(False)
        self.cmb_concat_null.currentTextChanged.connect(
            lambda t: self.txt_concat_null_repl.setVisible("custom" in t.lower())
        )
        form.addRow("Null policy", self.cmb_concat_null)
        form.addRow("", self.txt_concat_null_repl)

        self.chk_concat_trim = QCheckBox("Trim outer whitespace of each part")
        self.chk_concat_collapse = QCheckBox("Collapse duplicate separators")
        form.addRow("", self.chk_concat_trim)
        form.addRow("", self.chk_concat_collapse)
        self.options_layout.addLayout(form)

    def _add_concat_part(self, kind: str, all_cols: list[str], initial_col: str = "") -> None:
        """Add concat part."""
        row_widget = QFrame()
        row_widget.setStyleSheet("border: 1px solid rgba(148,163,184,0.28); border-radius: 6px; padding: 2px;")
        hl = QHBoxLayout(row_widget)
        hl.setContentsMargins(6, 4, 6, 4)
        hl.setSpacing(4)

        entry: dict[str, Any] = {"widget": row_widget, "kind": kind}
        if kind == "column":
            cmb = QComboBox()
            cmb.addItems(all_cols)
            if initial_col and initial_col in all_cols:
                cmb.setCurrentText(initial_col)
            cmb.setFixedWidth(135)
            fmt = QComboBox()
            fmt.addItems(["Plain", "Zero-pad", "Fixed 2dp", "Date YYYY-MM-DD"])
            fmt.setFixedWidth(110)
            pad_w = QSpinBox()
            pad_w.setRange(1, 16)
            pad_w.setValue(2)
            pad_w.setFixedWidth(52)
            pad_w.setVisible(False)
            fmt.currentTextChanged.connect(lambda t, pw=pad_w: pw.setVisible(t == "Zero-pad"))
            hl.addWidget(cmb)
            hl.addWidget(fmt)
            hl.addWidget(pad_w)
            entry.update({"cmb": cmb, "fmt": fmt, "pad_w": pad_w})
        else:
            lit = QLineEdit()
            lit.setPlaceholderText("Literal text (e.g. STORE-)")
            hl.addWidget(lit, stretch=1)
            entry["lit"] = lit

        btn_up = QPushButton("↑")
        btn_dn = QPushButton("↓")
        btn_rm = QPushButton("✕")
        for b in (btn_up, btn_dn, btn_rm):
            b.setFixedWidth(26)
            b.setProperty("kind", "ghost")
        btn_up.clicked.connect(lambda: self._move_concat_part(entry, -1))
        btn_dn.clicked.connect(lambda: self._move_concat_part(entry, 1))
        btn_rm.clicked.connect(lambda: self._remove_concat_part(entry))
        hl.addWidget(btn_up)
        hl.addWidget(btn_dn)
        hl.addWidget(btn_rm)

        self._concat_rows.append(entry)
        self._concat_rows_box.addWidget(row_widget)

    def _move_concat_part(self, entry: dict[str, Any], delta: int) -> None:
        """Move concat part."""
        idx = self._concat_rows.index(entry)
        nxt = idx + delta
        if not (0 <= nxt < len(self._concat_rows)):
            return
        self._concat_rows[idx], self._concat_rows[nxt] = self._concat_rows[nxt], self._concat_rows[idx]
        for r in self._concat_rows:
            self._concat_rows_box.removeWidget(r["widget"])
            self._concat_rows_box.addWidget(r["widget"])

    def _remove_concat_part(self, entry: dict[str, Any]) -> None:
        """Remove concat part."""
        if len(self._concat_rows) <= 1:
            return
        self._concat_rows.remove(entry)
        self._concat_rows_box.removeWidget(entry["widget"])
        entry["widget"].deleteLater()

    def _build_conditional_builder(self, all_cols: list[str]) -> None:
        """Build conditional builder."""
        info = QLabel("Evaluate ordered IF / ELSE IF rules top-to-bottom, with a fallback ELSE output.")
        info.setWordWrap(True)
        info.setProperty("class", "muted")
        self.options_layout.addWidget(info)

        self._cond_rows_box = QVBoxLayout()
        self._cond_rows_box.setSpacing(6)
        self._cond_rows: list[dict[str, Any]] = []
        self.options_layout.addLayout(self._cond_rows_box)

        btn_add = QPushButton("+ Add IF / ELSE IF Rule")
        btn_add.setProperty("kind", "primary")
        btn_add.clicked.connect(lambda: self._add_cond_rule(all_cols))
        self.options_layout.addWidget(btn_add)

        self._add_cond_rule(all_cols)

        else_form = QFormLayout()
        else_form.setSpacing(6)
        self.cmb_else_kind = QComboBox()
        self.cmb_else_kind.addItems(["Literal text/number", "Column value", "Formula", "Null"])
        self.txt_else_val = QLineEdit("Other")
        self.cmb_else_col = QComboBox()
        self.cmb_else_col.addItems(all_cols)
        self.cmb_else_col.setVisible(False)
        self.txt_else_formula = QLineEdit()
        self.txt_else_formula.setPlaceholderText("Formula, e.g. `Balance` * 0.20")
        self.txt_else_formula.setVisible(False)
        self.cmb_else_kind.currentTextChanged.connect(self._sync_else_widgets)
        else_row = QHBoxLayout()
        else_row.addWidget(self.cmb_else_kind)
        else_row.addWidget(self.txt_else_val)
        else_row.addWidget(self.cmb_else_col)
        else_row.addWidget(self.txt_else_formula)
        else_form.addRow("ELSE (default)", else_row)

        self._else_formula_bar = QWidget()
        ef_bar_l = QHBoxLayout(self._else_formula_bar)
        ef_bar_l.setContentsMargins(0, 0, 0, 0)
        ef_bar_l.setSpacing(6)
        self.cmb_else_f_col = QComboBox()
        self.cmb_else_f_col.addItems(all_cols)
        self.cmb_else_f_col.setMinimumWidth(140)
        btn_else_f_col = QPushButton("+ Col")
        btn_else_f_col.setProperty("kind", "ghost")
        btn_else_f_col.setToolTip("Insert selected column (`ColName`) into ELSE formula")
        btn_else_f_col.clicked.connect(
            lambda: (
                self.txt_else_formula.insert(f"`{self.cmb_else_f_col.currentText()}`")
                if self.cmb_else_f_col.currentText() else None,
                self.txt_else_formula.setFocus(),
            )
        )
        ef_bar_l.addWidget(self.cmb_else_f_col, 1)
        ef_bar_l.addWidget(btn_else_f_col)
        self._else_formula_bar.setVisible(False)
        else_form.addRow("", self._else_formula_bar)
        self.options_layout.addLayout(else_form)

    def _sync_else_widgets(self, text: str) -> None:
        """Synchronize else widgets."""
        self.txt_else_val.setVisible(text == "Literal text/number")
        self.cmb_else_col.setVisible(text == "Column value")
        if hasattr(self, "txt_else_formula"):
            self.txt_else_formula.setVisible(text == "Formula")
        if hasattr(self, "_else_formula_bar"):
            self._else_formula_bar.setVisible(text == "Formula")

    def _add_cond_rule(self, all_cols: list[str]) -> None:
        """Add cond rule."""
        card = QFrame()
        card.setStyleSheet("border: 1px solid rgba(148,163,184,0.28); border-radius: 6px; padding: 4px;")
        vl = QVBoxLayout(card)
        vl.setContentsMargins(6, 4, 6, 4)
        vl.setSpacing(4)

        lbl_idx = QLabel("IF" if not self._cond_rows else "ELSE IF")
        lbl_idx.setStyleSheet("font-weight: 600; font-size: 11px;")
        top = QHBoxLayout()
        top.addWidget(lbl_idx)
        top.addStretch(1)
        btn_up = QPushButton("↑")
        btn_dn = QPushButton("↓")
        btn_rm = QPushButton("✕")
        for b in (btn_up, btn_dn, btn_rm):
            b.setFixedWidth(26)
            b.setProperty("kind", "ghost")
        top.addWidget(btn_up)
        top.addWidget(btn_dn)
        top.addWidget(btn_rm)
        vl.addLayout(top)

        c_col = QComboBox()
        c_col.addItems(all_cols)
        c_op = QComboBox()
        c_op.addItems(["=", "!=", ">", ">=", "<", "<=", "between", "contains", "starts_with", "ends_with", "in_list", "is_null", "not_null", "regex"])
        c_val = QLineEdit()
        c_val.setPlaceholderText("Value (or col`Name`)")
        c_val2 = QLineEdit()
        c_val2.setPlaceholderText("Upper bound")
        c_val2.setVisible(False)
        c_op.currentTextChanged.connect(lambda op, v1=c_val, v2=c_val2: (
            v1.setVisible(op not in ("is_null", "not_null")),
            v2.setVisible(op == "between"),
        ))

        r1 = QHBoxLayout()
        r1.setSpacing(6)
        c_col.setMinimumWidth(110)
        c_op.setMinimumWidth(85)
        r1.addWidget(c_col, 2)
        r1.addWidget(c_op, 1)
        vl.addLayout(r1)

        r1b = QHBoxLayout()
        r1b.setSpacing(6)
        r1b.addWidget(c_val, 1)
        r1b.addWidget(c_val2, 1)
        vl.addLayout(r1b)

        # Optional AND / OR second clause
        comb = QComboBox()
        comb.addItems(["Single condition", "AND condition 2", "OR condition 2"])
        c2_col = QComboBox()
        c2_col.addItems(all_cols)
        c2_op = QComboBox()
        c2_op.addItems(["=", "!=", ">", ">=", "<", "<=", "contains", "in_list", "is_null", "not_null"])
        c2_val = QLineEdit()
        c2_val.setPlaceholderText("Second value")
        r2_w = QWidget()
        r2_l = QHBoxLayout(r2_w)
        r2_l.setContentsMargins(0, 0, 0, 0)
        r2_l.addWidget(c2_col)
        r2_l.addWidget(c2_op)
        r2_l.addWidget(c2_val)
        r2_w.setVisible(False)
        comb.currentTextChanged.connect(lambda t, w=r2_w: w.setVisible(t != "Single condition"))

        r_comb = QHBoxLayout()
        r_comb.addWidget(QLabel("Group:"))
        r_comb.addWidget(comb)
        r_comb.addStretch(1)
        vl.addLayout(r_comb)
        vl.addWidget(r2_w)

        then_kind = QComboBox()
        then_kind.addItems(["Literal", "Column", "Formula"])
        then_val = QLineEdit()
        then_val.setPlaceholderText("THEN output value")
        then_col = QComboBox()
        then_col.addItems(all_cols)
        then_col.setVisible(False)
        then_formula = QLineEdit()
        then_formula.setPlaceholderText("Formula, e.g. `Balance` * 0.10")
        then_formula.setVisible(False)

        then_formula_bar = QWidget()
        tf_bar_l = QHBoxLayout(then_formula_bar)
        tf_bar_l.setContentsMargins(0, 0, 0, 0)
        tf_bar_l.setSpacing(6)
        then_f_col = QComboBox()
        then_f_col.addItems(all_cols)
        then_f_col.setMinimumWidth(140)
        btn_then_f_col = QPushButton("+ Col")
        btn_then_f_col.setProperty("kind", "ghost")
        btn_then_f_col.setToolTip("Insert selected column (`ColName`) into THEN formula")
        btn_then_f_col.clicked.connect(
            lambda _checked=False, cmb=then_f_col, ed=then_formula: (
                ed.insert(f"`{cmb.currentText()}`") if cmb.currentText() else None,
                ed.setFocus(),
            )
        )
        tf_bar_l.addWidget(QLabel("Insert col:"))
        tf_bar_l.addWidget(then_f_col, 1)
        tf_bar_l.addWidget(btn_then_f_col)
        then_formula_bar.setVisible(False)

        then_kind.currentTextChanged.connect(
            lambda t, tv=then_val, tc=then_col, tf=then_formula, tfb=then_formula_bar: (
                tv.setVisible(t == "Literal"),
                tc.setVisible(t == "Column"),
                tf.setVisible(t == "Formula"),
                tfb.setVisible(t == "Formula"),
            )
        )
        r_then = QHBoxLayout()
        r_then.addWidget(QLabel("THEN"))
        r_then.addWidget(then_kind)
        r_then.addWidget(then_val)
        r_then.addWidget(then_col)
        r_then.addWidget(then_formula)
        vl.addLayout(r_then)
        vl.addWidget(then_formula_bar)

        entry = {
            "widget": card, "lbl": lbl_idx,
            "col": c_col, "op": c_op, "val": c_val, "val2": c_val2,
            "comb": comb, "col2": c2_col, "op2": c2_op, "val_c2": c2_val,
            "then_kind": then_kind, "then_val": then_val, "then_col": then_col,
            "then_formula": then_formula, "then_formula_bar": then_formula_bar,
            "then_f_col": then_f_col,
        }
        btn_up.clicked.connect(lambda: self._move_cond_rule(entry, -1))
        btn_dn.clicked.connect(lambda: self._move_cond_rule(entry, 1))
        btn_rm.clicked.connect(lambda: self._remove_cond_rule(entry))

        self._cond_rows.append(entry)
        self._cond_rows_box.addWidget(card)

    def _move_cond_rule(self, entry: dict[str, Any], delta: int) -> None:
        """Move cond rule."""
        idx = self._cond_rows.index(entry)
        nxt = idx + delta
        if not (0 <= nxt < len(self._cond_rows)):
            return
        self._cond_rows[idx], self._cond_rows[nxt] = self._cond_rows[nxt], self._cond_rows[idx]
        for i, r in enumerate(self._cond_rows):
            r["lbl"].setText("IF" if i == 0 else "ELSE IF")
            self._cond_rows_box.removeWidget(r["widget"])
            self._cond_rows_box.addWidget(r["widget"])

    def _remove_cond_rule(self, entry: dict[str, Any]) -> None:
        """Remove cond rule."""
        if len(self._cond_rows) <= 1:
            return
        self._cond_rows.remove(entry)
        self._cond_rows_box.removeWidget(entry["widget"])
        entry["widget"].deleteLater()
        if self._cond_rows:
            self._cond_rows[0]["lbl"].setText("IF")

    def _build_switch_builder(self, all_cols: list[str]) -> None:
        """Build switch builder."""
        form = QFormLayout()
        form.setSpacing(6)
        self.cmb_sw_col = QComboBox()
        self.cmb_sw_col.addItems(all_cols)
        form.addRow("Source column", self.cmb_sw_col)
        self.options_layout.addLayout(form)

        row_btns = QHBoxLayout()
        btn_load = QPushButton("Load Distinct Values")
        btn_load.setProperty("kind", "primary")
        btn_add = QPushButton("+ Row")
        btn_add.setProperty("kind", "ghost")
        btn_rm = QPushButton("- Row")
        btn_rm.setProperty("kind", "ghost")
        row_btns.addWidget(btn_load)
        row_btns.addWidget(btn_add)
        row_btns.addWidget(btn_rm)
        self.options_layout.addLayout(row_btns)

        self.tbl_switch = QTableWidget(3, 2)
        self.tbl_switch.setHorizontalHeaderLabels(["Source Value", "Output Label"])
        self.tbl_switch.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tbl_switch.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.tbl_switch.verticalHeader().setDefaultSectionSize(34)
        self.tbl_switch.verticalHeader().setMinimumSectionSize(34)
        self.tbl_switch.setStyleSheet(
            "QTableWidget QLineEdit { padding: 1px 6px; margin: 0px; min-height: 20px; border-radius: 3px; }"
        )
        self.tbl_switch.setMinimumHeight(140)
        self.tbl_switch.setMaximumHeight(220)
        self.options_layout.addWidget(self.tbl_switch)

        btn_load.clicked.connect(lambda: self._populate_distinct_rows(self.cmb_sw_col.currentText(), self.tbl_switch, group_mode=False))
        btn_add.clicked.connect(lambda: self.tbl_switch.insertRow(self.tbl_switch.rowCount()))
        btn_rm.clicked.connect(lambda: self.tbl_switch.removeRow(self.tbl_switch.currentRow()) if self.tbl_switch.rowCount() > 1 and self.tbl_switch.currentRow() >= 0 else None)

        f2 = QFormLayout()
        self.cmb_sw_unmapped = QComboBox()
        self.cmb_sw_unmapped.addItems(["Map unmatched to label", "Set unmatched to null", "Keep original value"])
        self.txt_sw_other = QLineEdit("Other")
        self.chk_sw_ci = QCheckBox("Case-insensitive text matching")
        f2.addRow("Unmatched", self.cmb_sw_unmapped)
        f2.addRow("Default label", self.txt_sw_other)
        f2.addRow("", self.chk_sw_ci)
        self.options_layout.addLayout(f2)

    def _populate_distinct_rows(self, col: str, table: QTableWidget, *, group_mode: bool) -> None:
        """Populate distinct rows."""
        calc_df = self._calc_df()
        if calc_df is None or col not in calc_df.columns:
            return
        vals = (
            calc_df.select(pl.col(col).drop_nulls().unique().sort())
            .head(25)
            .to_series()
            .to_list()
        )
        table.setRowCount(max(1, len(vals)))
        for i, v in enumerate(vals):
            sv = str(v)
            if group_mode:
                table.setItem(i, 0, QTableWidgetItem(sv))
                table.setItem(i, 1, QTableWidgetItem(sv))
            else:
                table.setItem(i, 0, QTableWidgetItem(sv))
                table.setItem(i, 1, QTableWidgetItem(sv))

    def _build_format_text_builder(self, all_cols: list[str]) -> None:
        """Build format text builder."""
        form = QFormLayout()
        form.setSpacing(6)
        self.cmb_fmt_col = QComboBox()
        self.cmb_fmt_col.addItems(all_cols)
        form.addRow("Source column", self.cmb_fmt_col)

        self.cmb_fmt_mode = QComboBox()
        self.cmb_fmt_mode.addItems([
            "Plain text cast",
            "Zero-padded integer width",
            "Fixed decimal places",
            "Thousands separator",
            "Currency display",
            "Percentage (x100)",
            "Date / Time pattern",
        ])
        form.addRow("Format rule", self.cmb_fmt_mode)

        self.spin_fmt_dec = QSpinBox()
        self.spin_fmt_dec.setRange(0, 10)
        self.spin_fmt_dec.setValue(2)
        self.spin_fmt_width = QSpinBox()
        self.spin_fmt_width.setRange(1, 32)
        self.spin_fmt_width.setValue(2)
        self.txt_fmt_prefix = QLineEdit()
        self.txt_fmt_prefix.setPlaceholderText("Optional prefix (e.g. $ or WC-)")
        self.txt_fmt_suffix = QLineEdit()
        self.txt_fmt_suffix.setPlaceholderText("Optional suffix (e.g. % or km)")
        self.txt_fmt_date = QLineEdit("%Y-%m-%d")
        self.txt_fmt_null = QLineEdit("")
        self.txt_fmt_null.setPlaceholderText("Blank keeps null; or enter N/A")

        form.addRow("Decimal places", self.spin_fmt_dec)
        form.addRow("Zero-pad width", self.spin_fmt_width)
        form.addRow("Prefix", self.txt_fmt_prefix)
        form.addRow("Suffix", self.txt_fmt_suffix)
        form.addRow("Date format", self.txt_fmt_date)
        form.addRow("Null replacement", self.txt_fmt_null)
        self.options_layout.addLayout(form)

    def _build_binning_builder(self, cols: list[str]) -> None:
        """Build binning builder."""
        self.lbl_bin_hint = QLabel(
            "Group continuous numeric measures into equal-width, quantile, or custom intervals."
        )
        self.lbl_bin_hint.setWordWrap(True)
        self.lbl_bin_hint.setProperty("class", "muted")
        self.options_layout.addWidget(self.lbl_bin_hint)

        form = QFormLayout()
        form.setSpacing(6)
        self.cmb_bin_col = QComboBox()
        self.cmb_bin_col.addItems(cols)
        self.cmb_bin_col.currentTextChanged.connect(self._warn_if_code_bin)
        form.addRow("Numeric column", self.cmb_bin_col)

        self.cmb_bin_method = QComboBox()
        self.cmb_bin_method.addItems(["Equal Width", "Quantile (Equal Frequency)", "Custom Thresholds"])
        form.addRow("Method", self.cmb_bin_method)

        self.spin_bin_count = QSpinBox()
        self.spin_bin_count.setRange(2, 50)
        self.spin_bin_count.setValue(4)
        self.txt_bin_thresh = QLineEdit("0, 10, 20, 30, 45")
        self.txt_bin_thresh.setVisible(False)
        self.cmb_bin_method.currentTextChanged.connect(lambda t: (
            self.spin_bin_count.setVisible(t != "Custom Thresholds"),
            self.txt_bin_thresh.setVisible(t == "Custom Thresholds"),
        ))
        form.addRow("Number of bins", self.spin_bin_count)
        form.addRow("Thresholds (csv)", self.txt_bin_thresh)

        self.txt_bin_labels = QLineEdit()
        self.txt_bin_labels.setPlaceholderText("Optional comma labels (e.g. Cold, Cool, Warm, Hot)")
        form.addRow("Custom labels", self.txt_bin_labels)

        self.cmb_bin_inc = QComboBox()
        self.cmb_bin_inc.addItems(["[low, high) left-closed", "(low, high] right-closed"])
        form.addRow("Inclusivity", self.cmb_bin_inc)

        self.chk_bin_enum = QCheckBox("Preserve ordered bin category order (Enum)")
        self.chk_bin_enum.setChecked(True)
        form.addRow("", self.chk_bin_enum)
        self.options_layout.addLayout(form)
        self._warn_if_code_bin(self.cmb_bin_col.currentText())

    def _warn_if_code_bin(self, col: str) -> None:
        """Perform warn if code bin."""
        if not hasattr(self, "lbl_bin_hint"):
            return
        low = str(col or "").lower()
        if any(tok in low for tok in ("code", "_id", "zipcode", "postal", "pin", "fips")):
            self.lbl_bin_hint.setText(
                f"⚠ '{col}' looks like an identifier/code column. For discrete codes, "
                "prefer 'Map Values (SWITCH / Exact Lookup)' or 'Group / Recode Categories' instead of numeric bins."
            )
        else:
            self.lbl_bin_hint.setText(
                "Group continuous numeric measures into equal-width, quantile, or custom intervals."
            )

    def _build_group_recode_builder(self, all_cols: list[str]) -> None:
        """Build group recode builder."""
        form = QFormLayout()
        form.setSpacing(6)
        self.cmb_grp_col = QComboBox()
        self.cmb_grp_col.addItems(all_cols)
        form.addRow("Source column", self.cmb_grp_col)
        self.options_layout.addLayout(form)

        row_btns = QHBoxLayout()
        btn_load = QPushButton("Load Distinct Values")
        btn_load.setProperty("kind", "primary")
        btn_add = QPushButton("+ Group")
        btn_add.setProperty("kind", "ghost")
        btn_rm = QPushButton("- Group")
        btn_rm.setProperty("kind", "ghost")
        row_btns.addWidget(btn_load)
        row_btns.addWidget(btn_add)
        row_btns.addWidget(btn_rm)
        self.options_layout.addLayout(row_btns)

        grp_hint = QLabel(
            "Match source values on the left (e.g. 12, 1, 2 or Dec, Jan, Feb) and enter any Group Label on the right (text, symbols, or emoji)."
        )
        grp_hint.setWordWrap(True)
        grp_hint.setProperty("class", "muted")
        self.options_layout.addWidget(grp_hint)

        self.tbl_groups = QTableWidget(2, 2)
        self.tbl_groups.setHorizontalHeaderLabels(["Source Values (comma-separated)", "Group Label"])
        self.tbl_groups.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tbl_groups.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.tbl_groups.verticalHeader().setDefaultSectionSize(34)
        self.tbl_groups.verticalHeader().setMinimumSectionSize(34)
        self.tbl_groups.setStyleSheet(
            "QTableWidget QLineEdit { padding: 1px 6px; margin: 0px; min-height: 20px; border-radius: 3px; }"
        )
        self.tbl_groups.setMinimumHeight(140)
        self.tbl_groups.setMaximumHeight(220)
        self.options_layout.addWidget(self.tbl_groups)

        btn_load.clicked.connect(lambda: self._populate_distinct_rows(self.cmb_grp_col.currentText(), self.tbl_groups, group_mode=True))
        btn_add.clicked.connect(lambda: self.tbl_groups.insertRow(self.tbl_groups.rowCount()))
        btn_rm.clicked.connect(lambda: self.tbl_groups.removeRow(self.tbl_groups.currentRow()) if self.tbl_groups.rowCount() > 1 and self.tbl_groups.currentRow() >= 0 else None)

        f2 = QFormLayout()
        self.cmb_grp_unmapped = QComboBox()
        self.cmb_grp_unmapped.addItems(["Map remaining to label", "Set remaining to null", "Keep original value"])
        self.txt_grp_other = QLineEdit("Other")
        self.chk_grp_enum = QCheckBox("Preserve ordered group order (Enum)")
        f2.addRow("Remaining", self.cmb_grp_unmapped)
        f2.addRow("Other label", self.txt_grp_other)
        f2.addRow("", self.chk_grp_enum)
        self.options_layout.addLayout(f2)

    def _set_date_mode(self, mode: str) -> None:
        """Toggle between today and another column for date diff."""
        if mode == "today":
            self.rb_today.setChecked(True)
            self.rb_today.setProperty("kind", "primary")
            self.rb_another_col.setChecked(False)
            self.rb_another_col.setProperty("kind", "ghost")
        else:
            self.rb_another_col.setChecked(True)
            self.rb_another_col.setProperty("kind", "primary")
            self.rb_today.setChecked(False)
            self.rb_today.setProperty("kind", "ghost")
        if hasattr(self, "cmb_date_b"):
            self.cmb_date_b.setEnabled(mode != "today")

    def _populate_preview_table(self, df: pl.DataFrame, max_rows: int = 8) -> None:
        """Fill the right-hand preview table with ``df``."""
        cols = list(df.columns)
        self.table_preview.clear()
        self.table_preview.setColumnCount(len(cols))
        self.table_preview.setHorizontalHeaderLabels(cols)
        head = df.head(max_rows)
        n = head.height
        self.table_preview.setRowCount(n)
        # Read the values column by column rather than row by row: a row-wise
        # iteration would rebuild a dict per row, which is what made the
        # preview slow on a wide frame.
        column_values = {c: head.get_column(c).to_list() for c in cols}
        for r in range(n):
            for c, col in enumerate(cols):
                val = column_values[col][r]
                text = "" if val is None else str(val)
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignCenter)
                if len(cols) > 1 and c == len(cols) - 1:
                    from PySide6.QtGui import QColor
                    item.setBackground(QColor(16, 185, 129, 50))
                self.table_preview.setItem(r, c, item)
        # Row count just changed -> re-measure the index gutter.
        auto_fit_index_header(self.table_preview)
        # Column set just changed -> fit the columns to their (capped) content
        # instead of squeezing them. See resizable_table.py.
        fit_columns_to_content(self.table_preview, max_rows=n)

    def _validate_formula(self, formula: str) -> Optional[str]:
        """Validate *formula* against the expanded whitelisted grammar."""
        if not formula:
            return "Formula is empty."
        try:
            calc_df = self._calc_df()
            formula_to_node(formula, list(calc_df.columns) if calc_df is not None else [])
            return None
        except ValueError as exc:
            return str(exc)

    def _build_window_builder(self, all_cols: list[str]) -> None:
        """Guided builder for grouped aggregations, running totals, rank, and lag/lead."""
        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.cmb_win_func = QComboBox()
        self.cmb_win_func.addItems([
            "cumsum", "sum", "mean", "min", "max", "count",
            "pct_of_total", "grouped_zscore", "rank", "dense_rank",
            "row_number", "lag", "lead", "diff_prev", "pct_change",
        ])
        self.cmb_win_func.setFixedWidth(220)
        form.addRow("Window function", self.cmb_win_func)

        self.cmb_win_source = QComboBox()
        self.cmb_win_source.addItems(all_cols)
        self.cmb_win_source.setFixedWidth(220)
        form.addRow("Value column", self.cmb_win_source)

        self.cmb_win_part = QComboBox()
        self.cmb_win_part.addItems(["(None — whole dataset)"] + all_cols)
        self.cmb_win_part.setFixedWidth(220)
        form.addRow("Partition by (group)", self.cmb_win_part)

        self.cmb_win_order = QComboBox()
        self.cmb_win_order.addItems(["(Current row order)"] + all_cols)
        self.cmb_win_order.setFixedWidth(220)
        form.addRow("Order by", self.cmb_win_order)

        self.chk_win_desc = QCheckBox("Descending order")
        form.addRow("Sort direction", self.chk_win_desc)

        self.spin_win_offset = QSpinBox()
        self.spin_win_offset.setRange(1, 365)
        self.spin_win_offset.setValue(1)
        self.spin_win_offset.setFixedWidth(120)
        form.addRow("Lag / Lead offset", self.spin_win_offset)

        self.options_layout.addLayout(form)

    def _collect_transformation_spec(self, *, allow_replace: bool = False) -> TransformationSpec:
        """Build a typed ``TransformationSpec`` from current UI widgets."""
        if self._df is None:
            raise ValueError("No dataset loaded.")
        is_replace = (
            hasattr(self, "cmb_output_mode")
            and "Replace" in self.cmb_output_mode.currentText()
        )
        out_name = (
            self.cmb_replace_col.currentText().strip()
            if (is_replace and hasattr(self, "cmb_replace_col"))
            else self.txt_new_col.text().strip()
        )
        out_dtype_raw = (
            self.cmb_output_dtype.currentText().lower()
            if hasattr(self, "cmb_output_dtype")
            else "auto"
        )
        out_dtype = None if out_dtype_raw == "auto" else out_dtype_raw
        out_spec = OutputSpec(
            mode="replace_column" if is_replace else "new_column",
            name=out_name,
            dtype=out_dtype,
            replace_confirmed=bool(allow_replace),
        )
        calc_type = self.cmb_calc_type.currentText()

        if calc_type == "Custom formula (use col names)":
            raw = self.txt_formula.text().strip()
            if not raw:
                raise ValueError("Please enter a formula.")
            formula = _normalize_formula(raw)
            err = self._validate_formula(formula)
            if err:
                raise ValueError(err)
            calc_df = self._calc_df()
            node = formula_to_node(formula, list(calc_df.columns) if calc_df is not None else list(self._df.columns))
            if out_dtype:
                node = {"op": "cast", "expr": node, "dtype": out_dtype}
            return TransformationSpec(
                operation="formula",
                output=out_spec,
                params={"formula": formula},
                expr=node,
            )

        if calc_type in ("Column × Column", "Column ÷ Column", "Column + Column", "Column − Column"):
            return TransformationSpec(
                operation="column_arithmetic",
                output=out_spec,
                params={
                    "col_a": self.cmb_col_a.currentText(),
                    "col_b": self.cmb_col_b.currentText(),
                    "op": self._add_op,
                },
            )

        if calc_type == "Date Difference":
            use_today = not self.rb_another_col.isChecked()
            return TransformationSpec(
                operation="date_diff",
                output=out_spec,
                params={
                    "col_a": self.cmb_date_a.currentText(),
                    "col_b": None if use_today else self.cmb_date_b.currentText(),
                    "unit": self.cmb_diff_unit.currentText(),
                },
            )

        if calc_type == "Extract Date/Time Part":
            return TransformationSpec(
                operation="date_part",
                output=out_spec,
                params={
                    "col": self.cmb_date_src.currentText(),
                    "part": self.cmb_date_part.currentText(),
                },
            )

        if calc_type == "Moving Average":
            part_txt = self.cmb_ma_part.currentText() if hasattr(self, "cmb_ma_part") else ""
            ord_txt = self.cmb_ma_order.currentText() if hasattr(self, "cmb_ma_order") else ""
            return TransformationSpec(
                operation="moving_average",
                output=out_spec,
                params={
                    "col": self.cmb_ma_col.currentText(),
                    "window": self.spin_ma_window.value(),
                    "partition_by": [part_txt] if part_txt and not part_txt.startswith("None") else None,
                    "order_by": ord_txt if ord_txt and not ord_txt.startswith("None") else None,
                    "descending": bool(self.chk_ma_desc.isChecked()) if hasattr(self, "chk_ma_desc") else False,
                },
            )

        if calc_type == "Combine Columns (Concatenate)":
            sep_map = {
                "Space ( )": " ", "None": "", "Comma (, )": ", ",
                "Hyphen (-)": "-", "Underscore (_)": "_", "Slash (/)": "/", "Pipe ( | )": " | ",
            }
            sel_sep = self.cmb_concat_sep.currentText()
            sep = self.txt_concat_custom_sep.text() if sel_sep == "Custom…" else sep_map.get(sel_sep, " ")
            null_sel = self.cmb_concat_null.currentText().lower()
            null_pol = (
                "propagate" if "propagate" in null_sel
                else "empty" if "empty" in null_sel
                else "custom" if "custom" in null_sel
                else "ignore"
            )
            parts: list[dict[str, Any]] = []
            for entry in self._concat_rows:
                if entry["kind"] == "column":
                    fmt_lbl = entry["fmt"].currentText()
                    fmt_cfg = None
                    if fmt_lbl == "Zero-pad":
                        fmt_cfg = {"mode": "zero_pad", "width": entry["pad_w"].value()}
                    elif fmt_lbl == "Fixed 2dp":
                        fmt_cfg = {"mode": "fixed_decimals", "decimals": 2}
                    elif fmt_lbl.startswith("Date"):
                        fmt_cfg = {"mode": "date", "date_format": "%Y-%m-%d"}
                    parts.append({"kind": "column", "name": entry["cmb"].currentText(), "format": fmt_cfg})
                else:
                    parts.append({"kind": "literal", "value": entry["lit"].text()})
            return TransformationSpec(
                operation="concat",
                output=out_spec,
                params={
                    "parts": parts,
                    "separator": sep,
                    "null_policy": null_pol,
                    "null_replacement": self.txt_concat_null_repl.text(),
                    "trim_parts": self.chk_concat_trim.isChecked(),
                    "collapse_sep": self.chk_concat_collapse.isChecked(),
                },
            )

        if calc_type == "Conditional Rules (IF / ELSE IF / ELSE)":
            op_map = {
                "=": "eq", "!=": "ne", ">": "gt", ">=": "gte", "<": "lt", "<=": "lte",
                "between": "between", "contains": "contains", "starts_with": "starts_with",
                "ends_with": "ends_with", "in_list": "in", "is_null": "is_null",
                "not_null": "not_null", "regex": "regex",
            }

            def _lit_or_col(raw_val: str) -> dict[str, Any]:
                txt = str(raw_val or "").strip()
                if txt.startswith("`") and txt.endswith("`") and len(txt) > 2:
                    return {"op": "column", "name": txt[1:-1]}
                return {"op": "literal", "value": txt}

            branches: list[dict[str, Any]] = []
            for r in self._cond_rows:
                fn1 = op_map[r["op"].currentText()]
                w1: dict[str, Any] = {
                    "op": "comparison",
                    "func": fn1,
                    "left": {"op": "column", "name": r["col"].currentText()},
                    "right": {"op": "literal", "value": [x.strip() for x in r["val"].text().split(",")]} if fn1 == "in" else _lit_or_col(r["val"].text()),
                }
                if fn1 == "between":
                    w1["right2"] = _lit_or_col(r["val2"].text())
                comb_txt = r["comb"].currentText()
                if comb_txt != "Single condition":
                    fn2 = op_map[r["op2"].currentText()]
                    w2: dict[str, Any] = {
                        "op": "comparison",
                        "func": fn2,
                        "left": {"op": "column", "name": r["col2"].currentText()},
                        "right": {"op": "literal", "value": [x.strip() for x in r["val_c2"].text().split(",")]} if fn2 == "in" else _lit_or_col(r["val_c2"].text()),
                    }
                    when_node: dict[str, Any] = {
                        "op": "logical",
                        "func": "and" if "AND" in comb_txt else "or",
                        "args": [w1, w2],
                    }
                else:
                    when_node = w1

                avail_cols = list((self._calc_df() if self._calc_df() is not None else self._df).columns)
                tk = r["then_kind"].currentText()
                if tk == "Column":
                    then_node: dict[str, Any] = {"op": "column", "name": r["then_col"].currentText()}
                elif tk == "Formula":
                    raw_tf = _normalize_formula(r["then_formula"].text().strip())
                    if not raw_tf:
                        raise ValueError("Enter a formula for the THEN output (or switch THEN mode).")
                    then_node = formula_to_node(raw_tf, avail_cols)
                else:
                    raw_t = r["then_val"].text()
                    then_node = {"op": "literal", "value": _parse_smart_literal(raw_t)}
                branches.append({"when": when_node, "then": then_node})

            avail_cols = list((self._calc_df() if self._calc_df() is not None else self._df).columns)
            ek = self.cmb_else_kind.currentText()
            if ek == "Null":
                else_node: dict[str, Any] = {"op": "literal", "value": None}
            elif ek == "Column value":
                else_node = {"op": "column", "name": self.cmb_else_col.currentText()}
            elif ek == "Formula":
                raw_ef = _normalize_formula(self.txt_else_formula.text().strip())
                if not raw_ef:
                    raise ValueError("Enter a formula for the ELSE output (or switch ELSE mode).")
                else_node = formula_to_node(raw_ef, avail_cols)
            else:
                else_node = {"op": "literal", "value": _parse_smart_literal(self.txt_else_val.text())}

            return TransformationSpec(
                operation="conditional",
                output=out_spec,
                params={
                    "branches": branches,
                    "otherwise": else_node,
                    "output_dtype": out_dtype,
                },
            )

        if calc_type == "Map Values (SWITCH / Exact Lookup)":
            cases = []
            for row in range(self.tbl_switch.rowCount()):
                k_item = self.tbl_switch.item(row, 0)
                v_item = self.tbl_switch.item(row, 1)
                k = str(k_item.text() if k_item else "").strip()
                v = str(v_item.text() if v_item else "").strip()
                if k:
                    cases.append({"match": k, "then": {"op": "literal", "value": v or k}})
            unm = self.cmb_sw_unmapped.currentText().lower()
            oth = None if "null" in unm else (self.txt_sw_other.text() if "label" in unm else None)
            if "keep" in unm:
                # Forward via map_values with keep mode
                groups = [{"label": c["then"]["value"], "values": [c["match"]]} for c in cases]
                return TransformationSpec(
                    operation="map_values",
                    output=out_spec,
                    params={
                        "source": self.cmb_sw_col.currentText(),
                        "groups": groups,
                        "unmapped_mode": "keep",
                        "case_insensitive": self.chk_sw_ci.isChecked(),
                    },
                )
            return TransformationSpec(
                operation="switch",
                output=out_spec,
                params={
                    "source": self.cmb_sw_col.currentText(),
                    "cases": cases,
                    "otherwise": {"op": "literal", "value": oth},
                    "case_insensitive": self.chk_sw_ci.isChecked(),
                    "output_dtype": out_dtype,
                },
            )

        if calc_type == "Format Column as Text":
            mode_map = {
                "Plain text cast": "cast",
                "Zero-padded integer width": "zero_pad",
                "Fixed decimal places": "fixed_decimals",
                "Thousands separator": "thousands",
                "Currency display": "currency",
                "Percentage (x100)": "percent",
                "Date / Time pattern": "date",
            }
            null_txt = self.txt_fmt_null.text()
            return TransformationSpec(
                operation="format_text",
                output=out_spec,
                params={
                    "source": self.cmb_fmt_col.currentText(),
                    "mode": mode_map.get(self.cmb_fmt_mode.currentText(), "cast"),
                    "decimals": self.spin_fmt_dec.value(),
                    "width": self.spin_fmt_width.value(),
                    "prefix": self.txt_fmt_prefix.text(),
                    "suffix": self.txt_fmt_suffix.text(),
                    "date_format": self.txt_fmt_date.text().strip() or "%Y-%m-%d",
                    "null_text": null_txt if null_txt != "" else None,
                },
            )

        if calc_type == "Numeric Binning (Equal-Width / Quantile / Custom)":
            meth_lbl = self.cmb_bin_method.currentText()
            method = (
                "custom" if "Custom" in meth_lbl
                else "quantile" if "Quantile" in meth_lbl
                else "equal_width"
            )
            thresh: list[float] = []
            if method == "custom":
                try:
                    thresh = [float(x.strip()) for x in self.txt_bin_thresh.text().split(",") if x.strip()]
                except ValueError as exc:
                    raise ValueError(f"Thresholds must be comma-separated numbers: {exc}") from exc
            labels = [x.strip() for x in self.txt_bin_labels.text().split(",") if x.strip()]
            return TransformationSpec(
                operation="bucketize",
                output=out_spec,
                params={
                    "source": self.cmb_bin_col.currentText(),
                    "method": method,
                    "bins": self.spin_bin_count.value(),
                    "thresholds": thresh,
                    "labels": labels,
                    "inclusivity": "right" if self.cmb_bin_inc.currentIndex() == 1 else "left",
                    "ordered_categorical": self.chk_bin_enum.isChecked(),
                },
            )

        if calc_type == "Group / Recode Categories":
            groups = []
            for row in range(self.tbl_groups.rowCount()):
                vals_item = self.tbl_groups.item(row, 0)
                lbl_item = self.tbl_groups.item(row, 1)
                vals_raw = str(vals_item.text() if vals_item else "").strip()
                lbl = str(lbl_item.text() if lbl_item else "").strip()
                vals = [x.strip() for x in vals_raw.split(",") if x.strip()]
                if lbl and vals:
                    groups.append({"label": lbl, "values": vals})
            unm = self.cmb_grp_unmapped.currentText().lower()
            unmapped_mode = "null" if "null" in unm else ("keep" if "keep" in unm else "other")
            return TransformationSpec(
                operation="map_values",
                output=out_spec,
                params={
                    "source": self.cmb_grp_col.currentText(),
                    "groups": groups,
                    "unmapped_mode": unmapped_mode,
                    "other_label": self.txt_grp_other.text().strip() or "Other",
                    "ordered_categorical": self.chk_grp_enum.isChecked(),
                },
            )

        if calc_type == "Window / Grouped Calc (Rank, Running Total, Lag)":
            part_txt = self.cmb_win_part.currentText()
            order_txt = self.cmb_win_order.currentText()
            node = {
                "op": "window",
                "func": self.cmb_win_func.currentText(),
                "source": self.cmb_win_source.currentText(),
                "partition_by": [] if part_txt.startswith("(None") else [part_txt],
                "order_by": None if order_txt.startswith("(Current") else order_txt,
                "descending": bool(self.chk_win_desc.isChecked()),
                "offset": int(self.spin_win_offset.value()),
            }
            return TransformationSpec(
                operation="expression",
                output=out_spec,
                params={"node": node},
            )

        raise ValueError(f"Unsupported calculation type: {calc_type}")

    def _on_preview_add(self) -> None:
        """Preview the calculated column on a deterministic sample (off full-frame blocking)."""
        if self._df is None or self._df.height == 0:
            QMessageBox.warning(self, "No Data", "Please upload a dataset first.")
            return

        try:
            spec = self._collect_transformation_spec(allow_replace=True)
        except ValueError as exc:
            self._populate_preview_table(pl.DataFrame())
            self.lbl_preview_status.setText(f"❌ {exc}")
            QMessageBox.warning(self, "Invalid Input", str(exc))
            return

        if not spec.output.name:
            QMessageBox.warning(self, "Missing Name", "Please enter an output column name.")
            return

        calc_df = self._calc_df()
        res = preview_transformation(calc_df, spec, max_preview_rows=20_000, skip_name_collision=False)
        if not res.ok:
            # Allow previewing duplicate output names only if user intentionally plans to replace or check output,
            # while surfacing collision warning in status.
            if "already exists" in str(res.error or "") and spec.output.mode == "new_column":
                QMessageBox.warning(self, "Duplicate Column", res.error)
            else:
                QMessageBox.warning(self, "Preview Error", str(res.error))
            self._populate_preview_table(pl.DataFrame())
            self.lbl_preview_status.setText(f"❌ {res.error}")
            return

        preview_df = res.df
        _model, _active_tbl, _linked = self._active_model_context()
        if self._df is not None and calc_df is not self._df:
            base_cols = [c for c in self._df.columns if c in res.df.columns and c != res.output_name]
            ref_cols = _extract_referenced_columns(spec.to_dict(), set(res.df.columns))
            linked_refs = [
                c for c in ref_cols
                if c not in base_cols and c != res.output_name and c in res.df.columns
            ]
            keep_cols = base_cols + linked_refs
            if res.output_name in res.df.columns:
                keep_cols.append(res.output_name)
            if keep_cols:
                preview_df = res.df.select(keep_cols)

        self._populate_preview_table(preview_df, max_rows=8)
        summary = str(res.metadata.get("summary") or "")
        if summary:
            self.lbl_expr_summary.setText(f"Expression: {summary}")
            self.lbl_expr_summary.setVisible(True)

        scope_txt = (
            f"Sample preview ({res.sample_size:,} of {res.total_rows:,} rows)"
            if res.is_sampled
            else f"Full-data preview ({res.total_rows:,} rows)"
        )
        parts = [f"{scope_txt}"]
        if _active_tbl:
            parts.append(f"Target table: {_active_tbl}")
        parts.extend([
            f"Output '{res.output_name}' ({res.output_dtype})",
            f"Distinct: {res.distinct_count if res.distinct_count is not None else '?'}",
            f"Nulls after: {res.null_count_after:,}",
        ])
        if res.unmapped_count:
            parts.append(f"Unmapped: {res.unmapped_count:,}")
        if res.metadata.get("bin_stats"):
            bins_str = " | ".join(
                f"{b['label']}: {b['count']:,} ({b['pct']}%)"
                for b in res.metadata["bin_stats"][:6]
            )
            parts.append(f"\nBins: {bins_str}")
        if res.warnings:
            parts.append(f"\n⚠ {'; '.join(res.warnings)}")

        line_parts = [p for p in parts if not p.startswith("\n")]
        extra_lines = [p for p in parts if p.startswith("\n")]
        self.lbl_preview_status.setText(" · ".join(line_parts) + "".join(extra_lines))
        self._add_preview_rev = res.input_revision

    def _on_apply_add(self) -> None:
        """Validate and apply the calculated column operation in a background thread."""
        if self._df is None or self._df.height == 0:
            return

        try:
            spec = self._collect_transformation_spec(allow_replace=False)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Input", str(exc))
            return

        if not spec.output.name:
            return

        if spec.output.name in self._df.columns:
            if spec.output.mode == "new_column":
                QMessageBox.warning(
                    self,
                    "Duplicate Column",
                    f"A column named '{spec.output.name}' already exists. "
                    "Switch Output mode to 'Replace existing column' if you intend to overwrite it.",
                )
                return
            reply = QMessageBox.question(
                self,
                "Confirm Column Replacement",
                f"Replace existing column '{spec.output.name}' with computed values?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return
            spec.output.replace_confirmed = True

        try:
            validate_output_column_name(
                spec.output.name,
                self._df.columns,
                mode=spec.output.mode,
                allow_strip=False,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Output Name", str(exc))
            return

        base_snap = self._df
        include_related = bool(
            hasattr(self, "chk_include_related") and self.chk_include_related.isChecked()
        )
        _m_ctx, _t_ctx, _l_ctx = self._active_model_context() if include_related else (None, "", [])
        # Reuse cached enriched frame if already materialized; otherwise enrich inside background worker
        calc_snap = (
            self._related_df_cache[1]
            if (include_related and self._related_df_cache is not None and self._related_df_cache[1].height == base_snap.height)
            else (None if (include_related and _m_ctx is not None and _l_ctx) else base_snap)
        )
        calc_type = self.cmb_calc_type.currentText()
        self._last_added_col_name = spec.output.name
        self._last_added_spec_dict = spec.to_dict()
        self._last_added_calc_type = calc_type
        self._set_processing(True)
        self._worker = TransformWorker(
            self._compute_add_column,
            calc_type,
            spec.output.name,
            spec.to_dict(),
            calc_snap,
            base_snap,
            _m_ctx if calc_snap is None else None,
            _t_ctx if calc_snap is None else "",
        )
        self._worker.finished_ok.connect(self._on_add_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.progress.connect(self.progress.setValue)
        self._worker.start()

    def _compute_add_column(self, calc_type: str, new_col_name: str,
                            spec: Optional[dict] = None,
                            df: Optional[pl.DataFrame] = None,
                            base_df: Optional[pl.DataFrame] = None,
                            data_model: Any = None,
                            active_table: str = ""):
        """Compute the calculated column from pure captured spec (runs in background worker)."""
        if df is None:
            if data_model is not None and active_table and hasattr(data_model, "build_analysis_frame"):
                enriched = data_model.build_analysis_frame(
                    active_table, include_lookup_dims=True, qualify_linked_columns=True
                )
                if enriched is not None and (base_df is None or enriched.height == base_df.height):
                    df = enriched
                else:
                    raise ValueError(
                        "Related lookup columns could not be joined 1-to-1 onto the active table "
                        "(check for duplicate keys or 1:N cardinality)."
                    )
            else:
                df = base_df if base_df is not None else self._calc_df()
        if isinstance(spec, dict) and "operation" in spec and "output" in spec:
            res = apply_transformation(df, TransformationSpec.from_dict(spec))
            if not res.ok:
                raise ValueError(res.error or "Transformation failed.")
            if base_df is not None and base_df is not df and new_col_name in res.df.columns:
                return base_df.with_columns(res.df.get_column(new_col_name))
            return res.df
        if spec is None:
            spec = {"calc_type": calc_type}
            if calc_type == "Custom formula (use col names)":
                formula = _normalize_formula(self.txt_formula.text().strip())
                error = self._validate_formula(formula)
                if error:
                    raise ValueError(error)
                spec["formula"] = formula
            elif calc_type in ("Column × Column", "Column ÷ Column",
                              "Column + Column", "Column − Column"):
                spec["col_a"] = self.cmb_col_a.currentText()
                spec["col_b"] = self.cmb_col_b.currentText()
                spec["op"] = self._add_op
            elif calc_type == "Date Difference":
                spec["col_a"] = self.cmb_date_a.currentText()
                use_today = not self.rb_another_col.isChecked()
                spec["col_b"] = None if use_today else self.cmb_date_b.currentText()
                spec["unit"] = self.cmb_diff_unit.currentText()
            elif calc_type == "Extract Date/Time Part":
                spec["col"] = self.cmb_date_src.currentText()
                spec["part"] = self.cmb_date_part.currentText()
            elif calc_type == "Moving Average":
                spec["col"] = self.cmb_ma_col.currentText()
                spec["window"] = self.spin_ma_window.value()
            else:
                tspec = self._collect_transformation_spec(allow_replace=True)
                tspec.output.name = new_col_name
                res = apply_transformation(df, tspec)
                if not res.ok:
                    raise ValueError(res.error or "Transformation failed.")
                return res.df
        if calc_type == "Custom formula (use col names)":
            node = formula_to_node(spec["formula"], list(df.columns))
            res = apply_transformation(
                df,
                TransformationSpec(
                    operation="formula",
                    output=OutputSpec(mode="new_column", name=new_col_name),
                    params={"formula": spec["formula"]},
                    expr=node,
                ),
            )
            if not res.ok:
                raise ValueError(res.error or "Formula evaluation failed.")
            return res.df
        elif calc_type in ("Column × Column", "Column ÷ Column",
                          "Column + Column", "Column − Column"):
            result = add_column_op(df, spec["col_a"], spec["col_b"], spec["op"])
        elif calc_type == "Date Difference":
            result = date_diff_column(df, spec["col_a"], spec["col_b"], spec["unit"])
        elif calc_type == "Extract Date/Time Part":
            result = extract_date_part(df, spec["col"], spec["part"])
        elif calc_type == "Moving Average":
            result = moving_average_column(df, spec["col"], spec["window"])
        else:
            raise ValueError(f"Unsupported calculation type: {calc_type}")

        target_df = base_df if (base_df is not None and base_df is not df) else df
        return add_derived_column(target_df, new_col_name, result)

    def _commit_df(self, new_df: pl.DataFrame, step_type: str, label: str, params: dict) -> None:
        """Perform commit df."""
        if hasattr(self.bridge, "record_pipeline_step"):
            self.bridge.record_pipeline_step(step_type, label, params, new_df)
        else:
            self.bridge.set_df(new_df)

    def _on_add_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful add column operation."""
        col_name = getattr(self, "_last_added_col_name", "") or self.txt_new_col.text().strip()
        spec_dict = getattr(self, "_last_added_spec_dict", None)
        calc_label = getattr(self, "_last_added_calc_type", "Add column")
        if spec_dict:
            self._commit_df(new_df, "transformation_spec", f"{calc_label}: {col_name}", spec_dict)
        else:
            self._commit_df(
                new_df,
                "add_column_manual",
                f"{calc_label}: {col_name}",
                {"col": col_name, "calc_type": calc_label},
            )
        self.operation_applied.emit(f"Added column '{col_name}'")
        self._populate_preview_table(pl.DataFrame())
        self.lbl_preview_status.setText(
            "Column added. Click Preview Result again to see a new preview."
        )
        self._set_processing(False)

    # -- Slots: Remove Column ------------------------------------------------

    def _on_apply_remove(self) -> None:
        """Remove selected columns in a background thread."""
        if self._df is None or self._df.height == 0:
            return

        selected = [item.text() for item in self.list_remove.selectedItems()]
        if not selected:
            return

        rel_warnings: list[str] = []
        _rm_model, _rm_tbl, _ = self._active_model_context()
        if _rm_model is not None and _rm_tbl and hasattr(_rm_model, "relationships_using_column"):
            for col in selected:
                for rel in _rm_model.relationships_using_column(_rm_tbl, col):
                    rel_warnings.append(
                        f"• {rel.from_table}.{rel.from_col} ↔ {rel.to_table}.{rel.to_col}"
                    )
        metric_warnings = self._semantic_metrics_using_columns(selected)
        warn_suffix = ""
        if rel_warnings:
            warn_suffix += (
                "\n\n⚠ Warning: The following active Relationship Model link(s) use "
                "these column(s) as join keys and will break if removed:\n"
                + "\n".join(dict.fromkeys(rel_warnings))
            )
        if metric_warnings:
            warn_suffix += (
                "\n\n⚠ Warning: The following saved Semantic Metric(s) reference "
                "these column(s) and may need updating:\n"
                + "\n".join(f"• {m}" for m in metric_warnings)
            )
        reply = QMessageBox.question(
            self, "Confirm Removal",
            f"Remove {len(selected)} column(s)?\n{', '.join(selected)}{warn_suffix}",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self._last_removed_cols = list(selected)
        self._set_processing(True)
        self._worker = TransformWorker(self._compute_remove_column, selected)
        self._worker.finished_ok.connect(self._on_remove_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.progress.connect(self.progress.setValue)
        self._worker.start()

    def _compute_remove_column(self, selected: list[str]) -> pl.DataFrame:
        """Remove selected columns (runs in worker thread)."""
        new_df = self._df.clone()
        for col in selected:
            new_df = remove_column(new_df, col)
        return new_df

    def _on_remove_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful remove column operation."""
        cols = getattr(self, "_last_removed_cols", [])
        _rm_model, _rm_tbl, _ = self._active_model_context()
        if _rm_model is not None and _rm_tbl and hasattr(_rm_model, "remove_column_metadata"):
            cleaned = _rm_model.remove_column_metadata(_rm_tbl, cols)
            if cleaned > 0 and hasattr(self.bridge, "data_model_changed"):
                self.bridge.data_model_changed.emit(_rm_model)
        self._commit_df(new_df, "remove_columns", f"Remove column(s): {', '.join(cols)}", {"cols": cols})
        self.operation_applied.emit("Removed columns")
        self.chk_confirm_remove.setChecked(False)
        self._set_processing(False)

    # -- Slots: Rename Column ------------------------------------------------

    def _on_preview_rename(self) -> None:
        """Preview renaming the selected column and show impact in Preview & Impact."""
        if self._df is None or self._df.height == 0:
            QMessageBox.warning(self, "No Data", "Please upload a dataset first.")
            return
        old_name = self.cmb_rename_col.currentText()
        new_name = self.txt_rename.text().strip()
        if not old_name or not new_name:
            return
        if new_name == old_name:
            self._populate_preview_table(pl.DataFrame())
            self.lbl_preview_status.setText("⚠ New name is identical to the current column name.")
            return
        if new_name in self._df.columns:
            self._populate_preview_table(pl.DataFrame())
            self.lbl_preview_status.setText(f"❌ A column named '{new_name}' already exists.")
            QMessageBox.warning(self, "Duplicate Column",
                                f"A column named '{new_name}' already exists.")
            return

        sample = self._df.head(50)
        try:
            renamed_df = rename_column(sample, old_name, new_name)
        except Exception as exc:
            self._populate_preview_table(pl.DataFrame())
            self.lbl_preview_status.setText(f"❌ {exc}")
            return

        # Put the renamed column first in the preview table so the user sees it immediately
        cols = [new_name] + [c for c in renamed_df.columns if c != new_name]
        self._populate_preview_table(renamed_df.select(cols[:8]))

        impact_notes = []
        affected_metrics = self._semantic_metrics_using_columns([old_name])
        if affected_metrics:
            impact_notes.append(f"{len(affected_metrics)} metric(s): {', '.join(affected_metrics[:3])}")
        _model, _tbl, _ = self._active_model_context()
        if _model is not None and _tbl:
            rel_hits = [
                f"{r.from_table}.{r.from_col}->{r.to_table}.{r.to_col}"
                for r in (getattr(_model, "relationships", None) or [])
                if (getattr(r, "from_table", None) == _tbl and getattr(r, "from_col", None) == old_name)
                or (getattr(r, "to_table", None) == _tbl and getattr(r, "to_col", None) == old_name)
            ]
            if rel_hits:
                impact_notes.append(f"{len(rel_hits)} relationship(s) will auto-update")
        impact_suffix = f" | Impact: {'; '.join(impact_notes)}" if impact_notes else ""
        self.lbl_preview_status.setText(
            f"✓ Preview: '{old_name}' → '{new_name}' ({sample.height} sample rows){impact_suffix}"
        )

    def _on_apply_rename(self) -> None:
        """Rename selected column in a background thread."""
        if self._df is None or self._df.height == 0:
            return

        old_name = self.cmb_rename_col.currentText()
        new_name = self.txt_rename.text().strip()

        if not new_name:
            return

        if new_name in self._df.columns:
            QMessageBox.warning(self, "Duplicate Column",
                                f"A column named '{new_name}' already exists.")
            return

        affected_metrics = self._semantic_metrics_using_columns([old_name])
        if affected_metrics:
            reply = QMessageBox.question(
                self,
                "Confirm Rename",
                f"Rename '{old_name}' to '{new_name}'?\n\n"
                "⚠ The following saved Semantic Metric(s) reference this column "
                "and may need their formulas updated:\n"
                + "\n".join(f"• {m}" for m in affected_metrics),
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        self._last_rename_pair = (old_name, new_name)
        self._set_processing(True)
        self._worker = TransformWorker(rename_column, self._df, old_name, new_name)
        self._worker.finished_ok.connect(self._on_rename_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.progress.connect(self.progress.setValue)
        self._worker.start()

    def _on_rename_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful rename column operation."""
        old_name, new_name = getattr(self, "_last_rename_pair", ("", ""))
        _rn_model, _rn_tbl, _ = self._active_model_context()
        if _rn_model is not None and _rn_tbl and hasattr(_rn_model, "rename_column_in_relationships"):
            updated_rels = _rn_model.rename_column_in_relationships(_rn_tbl, old_name, new_name)
            if updated_rels > 0 and hasattr(self.bridge, "data_model_changed"):
                self.bridge.data_model_changed.emit(_rn_model)
        self._commit_df(new_df, "rename_column", f"Rename: {old_name} → {new_name}", {"old_name": old_name, "new_name": new_name})
        self.operation_applied.emit("Renamed column")
        self.txt_rename.clear()
        self.cmb_rename_col.clear()
        self.cmb_rename_col.addItems(new_df.columns)
        self._set_processing(False)

    def _semantic_metrics_using_columns(self, cols: list[str]) -> list[str]:
        """Return display names of saved Semantic Metrics referencing any column in *cols*."""
        catalog = getattr(self.bridge, "semantic_catalog", None)
        if catalog is None or not hasattr(catalog, "list_metrics") or not cols:
            return []
        hits: list[str] = []
        for m in catalog.list_metrics():
            formula = str(getattr(m, "formula", "") or "")
            if not formula:
                continue
            for col in cols:
                if col and (col in formula):
                    hits.append(str(getattr(m, "name", "") or formula[:40]))
                    break
        return hits

    # -- Worker helpers ------------------------------------------------------

    def _set_processing(self, processing: bool) -> None:
        """Enable/disable UI during background processing."""
        self.progress.setVisible(processing)
        self.btn_preview.setEnabled(not processing)
        self.btn_apply_add.setEnabled(not processing)
        self.btn_apply_remove.setEnabled(not processing)
        self.btn_apply_rename.setEnabled(not processing)
        self.tabs.setEnabled(not processing)

    def _on_worker_failed(self, error: str) -> None:
        """Handle worker failure."""
        self._set_processing(False)
        QMessageBox.critical(self, "Operation Failed", error)
        log.error("Worker failed: %s", error)
