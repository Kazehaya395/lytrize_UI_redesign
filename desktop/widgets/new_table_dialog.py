"""desktop/widgets/new_table_dialog.py -- executive New / Derived Table Builder.

Supports creating (or editing) derived tables from either a single imported
dataset or multi-table ``RelationshipModel`` tables across 6 modes:
  1. Summarize & Score (pre-filter, Group By, standard + conditional aggs,
     chained post-agg formulas with table-wide macros, hide intermediate cols)
  2. Distinct / Lookup Table (VALUES / DISTINCT)
  3. Filter & Computed Subset (FILTER / SELECTCOLUMNS + sequential formulas)
  4. Relational Join / Union
  5. Date / Calendar Table (CALENDARAUTO)
  6. Read-Only SQL Query (Polars SQLContext SELECT)
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from desktop.widgets.code_completer import (
    SchemaCodeCompleter,
    build_sql_starter_snippet,
    suggest_sql_completions,
)
from desktop.widgets.dataframe_model import DataFrameModel
from desktop.widgets.resizable_table import ResizableTableView
from services.derived_table_service import (
    preview_derived_table,
    validate_derived_recipe,
)

log = logging.getLogger(__name__)

_FILTER_OPS = [
    "==", "!=", ">", ">=", "<", "<=",
    "in", "not_in", "contains", "not_contains", "between",
    "is_not_null", "is_null",
]
_AGG_OPS = [
    "sum", "avg", "median", "min", "max",
    "count", "count_distinct", "stddev", "first", "last",
    "count_if", "sum_if", "avg_if", "pct_if",
]


class _DerivedTablePreviewWorker(QThread):
    """Run derived-table recipe preview off the Qt main thread."""

    preview_ready = Signal(object, int)   # (polars.DataFrame, total_rows)
    preview_failed = Signal(str)

    def __init__(self, model: Any, recipe: dict, limit: int = 100, parent=None) -> None:
        super().__init__(parent)
        self._model = model
        self._recipe = dict(recipe)
        self._limit = int(limit)

    def run(self) -> None:
        try:
            df, total = preview_derived_table(self._model, self._recipe, limit=self._limit)
            self.preview_ready.emit(df, int(total))
        except Exception as exc:
            self.preview_failed.emit(str(exc))



class _UniqueValuesPickerDialog(QDialog):
    """Searchable multi-select dialog for picking unique values of a column."""

    def __init__(
        self,
        column_name: str,
        values: List[str],
        selected: Optional[List[str]] = None,
        *,
        truncated: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._values = list(values)
        self._selected_set = {str(v) for v in (selected or []) if str(v)}
        self.setWindowTitle(f"Select Values — {column_name}")
        self.resize(420, 480)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        self.search = QLineEdit()
        self.search.setPlaceholderText(f"Search {len(self._values):,} unique values...")
        self.search.textChanged.connect(self._apply_search)
        lay.addWidget(self.search)

        ctrl = QHBoxLayout()
        btn_all = QPushButton("Select Visible")
        btn_clr = QPushButton("Clear All")
        btn_all.clicked.connect(lambda: self._toggle_visible(True))
        btn_clr.clicked.connect(lambda: self._toggle_visible(False))
        ctrl.addWidget(btn_all)
        ctrl.addWidget(btn_clr)
        ctrl.addStretch()
        self.lbl_count = QLabel("")
        ctrl.addWidget(self.lbl_count)
        lay.addLayout(ctrl)

        self.list_widget = QListWidget()
        for val in self._values:
            it = QListWidgetItem(val)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(
                Qt.CheckState.Checked if val in self._selected_set else Qt.CheckState.Unchecked
            )
            self.list_widget.addItem(it)
        self.list_widget.itemChanged.connect(self._update_count)
        lay.addWidget(self.list_widget, 1)

        if truncated:
            note = QLabel("Showing first 500 sorted unique values.")
            note.setStyleSheet("font-size: 11px; color: gray;")
            lay.addWidget(note)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)
        self._update_count()

    def _apply_search(self, query: str) -> None:
        q = query.strip().lower()
        for i in range(self.list_widget.count()):
            it = self.list_widget.item(i)
            it.setHidden(bool(q) and q not in it.text().lower())

    def _toggle_visible(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.list_widget.blockSignals(True)
        for i in range(self.list_widget.count()):
            it = self.list_widget.item(i)
            if not it.isHidden():
                it.setCheckState(state)
        self.list_widget.blockSignals(False)
        self._update_count()

    def _update_count(self, *_args) -> None:
        n = len(self.selected_values())
        self.lbl_count.setText(f"{n} selected")

    def selected_values(self) -> List[str]:
        out: List[str] = []
        for i in range(self.list_widget.count()):
            it = self.list_widget.item(i)
            if it and it.checkState() == Qt.CheckState.Checked:
                out.append(it.text())
        return out


class _FilterValueCell(QWidget):
    """Inline filter value editor with a one-click unique-values picker button."""

    def __init__(self, on_pick_callback, parent=None) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(2, 4, 2, 4)
        lay.setSpacing(3)
        self.edit = QLineEdit()
        self.edit.setMinimumHeight(26)
        self.edit.setMinimumWidth(48)
        self.edit.setPlaceholderText("Value…")
        self.btn_pick = QPushButton("Pick")
        self.btn_pick.setMinimumHeight(26)
        self.btn_pick.setFixedWidth(44)
        self.btn_pick.setToolTip("Choose from unique values in the selected column")
        self.btn_pick.clicked.connect(on_pick_callback)
        lay.addWidget(self.edit, 1)
        lay.addWidget(self.btn_pick)

    def text(self) -> str:
        return self.edit.text().strip()

    def setText(self, value: str) -> None:
        self.edit.setText(str(value or ""))


class NewTableDialog(QDialog):
    """Guided + SQL dialog for creating or editing a derived ModelTable."""

    def __init__(
        self,
        model: Any,
        *,
        default_source_table: str = "",
        existing_name: str = "",
        existing_recipe: Optional[dict] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._model = model
        self._existing_name = str(existing_name or "").strip()
        self._existing_recipe = dict(existing_recipe or {}) if isinstance(existing_recipe, dict) else {}
        self._table_names: List[str] = list(getattr(model, "tables", {}).keys())
        self._default_source = (
            default_source_table
            if default_source_table in self._table_names
            else (self._table_names[0] if self._table_names else "")
        )
        self._preview_worker: Optional[_DerivedTablePreviewWorker] = None
        self._unique_cache: Dict[Tuple[str, str], Tuple[List[str], bool]] = {}
        self._result_name: str = ""
        self._result_recipe: Dict[str, Any] = {}
        self._result_role: str = "fact"
        self._result_auto_link: bool = True

        self.setWindowTitle(
            f"Edit Derived Table — {self._existing_name}"
            if self._existing_name
            else "New Derived Table"
        )
        self.setMinimumSize(960, 680)
        self.resize(1280, 820)
        self._build_ui()
        if self._existing_recipe:
            self._load_existing_recipe(self._existing_recipe)

    # -- Public result accessors --------------------------------------------

    @property
    def result_table_name(self) -> str:
        return self._result_name

    @property
    def result_recipe(self) -> Dict[str, Any]:
        return dict(self._result_recipe)

    @property
    def result_role(self) -> str:
        return self._result_role

    @property
    def result_auto_link(self) -> bool:
        return self._result_auto_link

    # -- Helpers ------------------------------------------------------------

    def _columns_for(self, table_name: str) -> List[str]:
        if not table_name or table_name not in self._model.tables:
            return []
        meta = self._model.tables[table_name]
        if getattr(meta, "columns", None):
            return list(meta.columns)
        try:
            df = self._model.get_frame(table_name)
            return list(df.columns) if df is not None else []
        except Exception:
            return []

    def _unique_values_for(self, table_name: str, column_name: str, limit: int = 500) -> Tuple[List[str], bool]:
        """Return ``(sorted_unique_strings, was_truncated)`` for *column_name* in *table_name*."""
        key = (str(table_name), str(column_name))
        if key in self._unique_cache:
            return self._unique_cache[key]
        if not table_name or table_name not in self._model.tables or not column_name:
            return [], False
        try:
            frame = self._model.get_frame(table_name)
            if frame is None:
                return [], False
            # Handle Polars LazyFrame / DataFrame or Pandas DataFrame cleanly
            if hasattr(frame, "select") and hasattr(frame, "collect"):
                import polars as pl
                # Bound lazy scan before unique().sort() so high-cardinality lazy frames cannot stall the UI thread.
                s = (
                    frame.select(pl.col(column_name))
                    .head(50_000)
                    .select(pl.col(column_name).drop_nulls().cast(pl.String).unique().sort())
                    .limit(limit + 1)
                    .collect()
                    .to_series()
                    .to_list()
                )
            elif hasattr(frame, "columns") and hasattr(frame, "to_series"):
                import polars as pl
                s = (
                    frame.head(50_000)
                    .select(pl.col(column_name).drop_nulls().cast(pl.String).unique().sort())
                    .head(limit + 1)
                    .to_series()
                    .to_list()
                )
            else:
                # Pandas fallback (bounded to 50k rows to keep UI responsive)
                vals = sorted({str(v) for v in frame[column_name].head(50_000).dropna().unique().tolist()})
                s = vals[: limit + 1]
            truncated = len(s) > limit
            result = ([str(v) for v in s[:limit]], truncated)
            self._unique_cache[key] = result
            return result
        except Exception as exc:
            log.warning("Failed to load unique values for %s.%s: %s", table_name, column_name, exc)
            return [], False

    # -- UI Construction ----------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # Header: Table name + Source table + Role + Auto-link (single panoramic top bar)
        top_bar = QHBoxLayout()
        top_bar.setSpacing(10)
        top_bar.addWidget(QLabel("Table name:"))
        self.ed_name = QLineEdit(self._existing_name or "New_Summary_Table")
        self.ed_name.setMinimumWidth(200)
        if self._existing_name:
            self.ed_name.setReadOnly(True)
        top_bar.addWidget(self.ed_name, 1)

        top_bar.addWidget(QLabel("Source table:"))
        self.cmb_top_source = QComboBox()
        self.cmb_top_source.setMinimumWidth(200)
        self.cmb_top_source.addItems(self._table_names)
        if self._default_source:
            self.cmb_top_source.setCurrentText(self._default_source)
        top_bar.addWidget(self.cmb_top_source, 1)

        # Alias shared source selector across Summarize, Distinct, and Filter & Computed tabs
        self.sum_source = self.cmb_top_source
        self.dist_source = self.cmb_top_source
        self.fp_source = self.cmb_top_source

        top_bar.addWidget(QLabel("Role:"))
        self.cmb_role = QComboBox()
        self.cmb_role.addItems(["fact", "dim"])
        top_bar.addWidget(self.cmb_role)

        self.chk_auto_link = QCheckBox("Auto-link to source table")
        self.chk_auto_link.setChecked(True)
        self.chk_auto_link.setToolTip(
            "Automatically create a relationship on the shared key column so dashboard slicers cross-filter this table."
        )
        top_bar.addWidget(self.chk_auto_link)
        root.addLayout(top_bar)

        # Vertical splitter: builder tabs (top) + live preview (bottom)
        splitter = QSplitter(Qt.Orientation.Vertical)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_summarize_tab(), "Summarize && Score")
        self.tabs.addTab(self._build_distinct_tab(), "Distinct / Lookup")
        self.tabs.addTab(self._build_filter_project_tab(), "Filter && Computed")
        self.tabs.addTab(self._build_relational_tab(), "Relational / Union")
        self.tabs.addTab(self._build_calendar_tab(), "Calendar Table")
        self.tabs.addTab(self._build_sql_tab(), "SQL Query (Read-Only)")
        splitter.addWidget(self.tabs)

        self.cmb_top_source.currentTextChanged.connect(self._on_top_source_changed)

        # Preview area (internal-title card — no clipped QGroupBox border title)
        prev_box, p_lay = self._make_section_card("Live Preview (first 100 rows)")
        p_ctrl = QHBoxLayout()
        p_ctrl.setSpacing(10)
        self.btn_preview = QPushButton("Run Preview")
        self.btn_preview.clicked.connect(self._on_run_preview)
        p_ctrl.addWidget(self.btn_preview)
        self.lbl_preview_status = QLabel("Configure the table above and click Run Preview.")
        p_ctrl.addWidget(self.lbl_preview_status, 1)
        p_lay.addLayout(p_ctrl)

        self.preview_table = ResizableTableView()
        self.preview_table.setMinimumHeight(150)
        p_lay.addWidget(self.preview_table, 1)
        splitter.addWidget(prev_box)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([440, 260])
        root.addWidget(splitter, 1)

        # Footer buttons
        btns = QDialogButtonBox()
        self.btn_ok = btns.addButton(
            "Save Changes" if self._existing_name else "Create Table",
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        btns.addButton(QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

    def _on_top_source_changed(self, table_name: str) -> None:
        """Keep Group By and Distinct column lists synced with the top Source table combo."""
        if hasattr(self, "sum_group_list"):
            self._refresh_summarize_columns(table_name)
        if hasattr(self, "dist_col_list"):
            self._refresh_distinct_cols(table_name)

    def _wrap_scroll(self, widget: QWidget) -> QScrollArea:
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QScrollArea.Shape.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        sc.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        sc.setWidget(widget)
        return sc

    def _make_section_card(
        self,
        title: str,
        subtitle: str = "",
        *,
        tooltip: str = "",
    ) -> Tuple[QFrame, QVBoxLayout]:
        """Create a clean bordered card with an internal title (never clips border)."""
        card = QFrame()
        card.setObjectName("new_table_section_card")
        card.setFrameShape(QFrame.Shape.StyledPanel)
        card.setStyleSheet(
            "QFrame#new_table_section_card {"
            "  border: 1px solid rgba(128, 128, 128, 0.25);"
            "  border-radius: 8px;"
            "}"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)
        hdr_row = QHBoxLayout()
        hdr_row.setContentsMargins(0, 0, 0, 0)
        hdr_row.setSpacing(6)
        hdr = QLabel(title)
        hdr.setStyleSheet("font-weight: 600; font-size: 12px; border: none; background: transparent;")
        hdr_row.addWidget(hdr, 1)
        if tooltip:
            badge = QLabel("ⓘ")
            badge.setToolTip(tooltip)
            badge.setCursor(Qt.CursorShape.WhatsThisCursor)
            badge.setStyleSheet(
                "font-size: 12px; font-weight: 600; opacity: 0.75; border: none; background: transparent;"
            )
            hdr_row.addWidget(badge)
        lay.addLayout(hdr_row)
        if subtitle:
            sub = QLabel(subtitle)
            sub.setProperty("class", "muted")
            sub.setStyleSheet("font-size: 11px; border: none; background: transparent;")
            sub.setWordWrap(True)
            lay.addWidget(sub)
        return card, lay

    def _configure_editor_table(
        self,
        tbl: QTableWidget,
        *,
        min_height: int = 210,
        row_height: int = 42,
        col_widths: Optional[List[Tuple[int, Any, Optional[int]]]] = None,
        header_tooltips: Optional[List[str]] = None,
    ) -> None:
        """Give editor tables compact, unclipped headers and comfortable row heights."""
        tbl.setMinimumHeight(min_height)
        tbl.setAlternatingRowColors(True)
        vh = tbl.verticalHeader()
        vh.setVisible(False)
        vh.setDefaultSectionSize(row_height)
        vh.setMinimumSectionSize(row_height)
        hh = tbl.horizontalHeader()
        hh.setFixedHeight(28)
        hh.setMinimumSectionSize(52)
        hh.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        hh.setTextElideMode(Qt.TextElideMode.ElideRight)
        hh.setStretchLastSection(True)
        hh.setStyleSheet(
            "QHeaderView::section {"
            "  font-size: 11px;"
            "  font-weight: 600;"
            "  padding: 3px 5px;"
            "}"
        )
        tbl.setStyleSheet(
            "QTableWidget QLineEdit {"
            "  padding: 2px 5px;"
            "  margin: 0px;"
            "  font-size: 12px;"
            "  min-height: 22px;"
            "  max-height: 30px;"
            "}"
            "QTableWidget QComboBox {"
            "  padding: 2px 20px 2px 6px;"
            "  margin: 0px;"
            "  font-size: 12px;"
            "  min-height: 22px;"
            "  max-height: 30px;"
            "}"
            "QTableWidget QComboBox::drop-down {"
            "  width: 18px;"
            "}"
            "QTableWidget QPushButton {"
            "  padding: 2px 6px;"
            "  margin: 0px;"
            "  font-size: 11px;"
            "  min-height: 22px;"
            "  max-height: 30px;"
            "}"
        )
        if header_tooltips:
            for idx, tip in enumerate(header_tooltips):
                item = tbl.horizontalHeaderItem(idx)
                if item is not None and tip:
                    item.setToolTip(tip)
        if col_widths:
            for col_idx, mode, width in col_widths:
                hh.setSectionResizeMode(col_idx, mode)
                if width is not None:
                    tbl.setColumnWidth(col_idx, width)
        else:
            hh.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)

    # -- Tab 1: Summarize & Score -------------------------------------------

    def _build_summarize_tab(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(10)

        # Panoramic 4-column horizontal splitter (tall side-by-side panes, drag-resizable)
        self.sum_panes_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.sum_panes_splitter.setChildrenCollapsible(False)

        # 1. Group By (Grain)
        gb_box, gb_lay = self._make_section_card(
            "1. Group By (Grain)",
            tooltip="Check one or more columns to define the grouping level of your summary table.",
        )
        gb_box.setMinimumWidth(155)
        self.sum_group_list = QListWidget()
        self.sum_group_list.setMinimumHeight(210)
        gb_lay.addWidget(self.sum_group_list, 1)
        self.sum_panes_splitter.addWidget(gb_box)

        # 2. Pre-Aggregation Filters (Optional)
        flt_box, flt_lay = self._make_section_card(
            "2. Pre-Aggregation Filters (Optional)",
            tooltip="Filter source rows before aggregating. Use comma-separated values for 'in' or 'between'.",
        )
        flt_box.setMinimumWidth(290)
        self.sum_filters = QTableWidget(0, 3)
        self.sum_filters.setHorizontalHeaderLabels(["Column", "Op", "Value"])
        self._configure_editor_table(
            self.sum_filters,
            min_height=210,
            row_height=42,
            col_widths=[
                (0, QHeaderView.ResizeMode.Interactive, 96),
                (1, QHeaderView.ResizeMode.Fixed, 74),
                (2, QHeaderView.ResizeMode.Stretch, None),
            ],
            header_tooltips=[
                "Source column to filter",
                "Comparison operator (==, !=, >, <, in, between, etc.)",
                "Filter value (comma-separated for 'in' / 'between', or click Pick)",
            ],
        )
        flt_lay.addWidget(self.sum_filters, 1)
        flt_btns = QHBoxLayout()
        flt_btns.setSpacing(6)
        b_add_f = QPushButton("+ Filter")
        b_del_f = QPushButton("Remove")
        b_add_f.clicked.connect(lambda: self._add_filter_row(self.sum_filters, self.sum_source.currentText()))
        b_del_f.clicked.connect(lambda: self._remove_selected_row(self.sum_filters))
        flt_btns.addWidget(b_add_f)
        flt_btns.addWidget(b_del_f)
        flt_btns.addStretch()
        flt_lay.addLayout(flt_btns)
        self.sum_panes_splitter.addWidget(flt_box)

        # 3. Aggregations (standard + conditional)
        agg_box, agg_lay = self._make_section_card(
            "3. Aggregations",
            tooltip="Standard & Conditional: sum, avg, min, max, count, count_if, sum_if, avg_if, pct_if.",
        )
        agg_box.setMinimumWidth(320)
        self.sum_aggs = QTableWidget(0, 4)
        self.sum_aggs.setHorizontalHeaderLabels(["Name", "Column", "Agg", "Condition"])
        self._configure_editor_table(
            self.sum_aggs,
            min_height=210,
            row_height=42,
            col_widths=[
                (0, QHeaderView.ResizeMode.Interactive, 76),
                (1, QHeaderView.ResizeMode.Interactive, 130),
                (2, QHeaderView.ResizeMode.Fixed, 108),
                (3, QHeaderView.ResizeMode.Stretch, None),
            ],
            header_tooltips=[
                "Output metric column name",
                "Source column to aggregate",
                "Aggregation function (sum, avg, min, max, count, *_if)",
                "Condition for *_if (e.g. >559, >= 100, == 'Berlin', or full formula)",
            ],
        )
        agg_lay.addWidget(self.sum_aggs, 1)
        agg_btns = QHBoxLayout()
        agg_btns.setSpacing(6)
        b_add_a = QPushButton("+ Aggregation")
        b_del_a = QPushButton("Remove")
        b_add_a.clicked.connect(self._add_agg_row)
        b_del_a.clicked.connect(lambda: self._remove_selected_row(self.sum_aggs))
        agg_btns.addWidget(b_add_a)
        agg_btns.addWidget(b_del_a)
        agg_btns.addStretch()
        agg_lay.addLayout(agg_btns)
        self.sum_panes_splitter.addWidget(agg_box)

        # 4. Chained Post-Agg Formulas
        post_box, post_lay = self._make_section_card(
            "4. Chained Post-Agg Formulas",
            tooltip="Supports IF, SWITCH, CLAMP, ROUND, MIN_MAX_SCALE, COL_MIN/MAX, PCT_OF_TOTAL, and RANK.",
        )
        post_box.setMinimumWidth(290)
        self.sum_post = QTableWidget(0, 2)
        self.sum_post.setHorizontalHeaderLabels(["Column", "Formula"])
        self._configure_editor_table(
            self.sum_post,
            min_height=210,
            row_height=42,
            col_widths=[
                (0, QHeaderView.ResizeMode.Interactive, 102),
                (1, QHeaderView.ResizeMode.Stretch, None),
            ],
            header_tooltips=[
                "New calculated column name",
                "Post-aggregation formula (can reference earlier columns)",
            ],
        )
        post_lay.addWidget(self.sum_post, 1)
        post_btns = QHBoxLayout()
        post_btns.setSpacing(6)
        b_add_p = QPushButton("+ Calculated Column")
        b_del_p = QPushButton("Remove")
        b_add_p.clicked.connect(lambda: self._add_formula_row(self.sum_post))
        b_del_p.clicked.connect(lambda: self._remove_selected_row(self.sum_post))
        post_btns.addWidget(b_add_p)
        post_btns.addWidget(b_del_p)
        post_btns.addStretch()
        post_lay.addLayout(post_btns)
        self.sum_panes_splitter.addWidget(post_box)

        self.sum_panes_splitter.setStretchFactor(0, 1)
        self.sum_panes_splitter.setStretchFactor(1, 3)
        self.sum_panes_splitter.setStretchFactor(2, 3)
        self.sum_panes_splitter.setStretchFactor(3, 3)
        self.sum_panes_splitter.setSizes([165, 315, 420, 280])
        lay.addWidget(self.sum_panes_splitter, 1)

        # Single compact output options row directly under the 4 panes
        out_row = QHBoxLayout()
        out_row.setSpacing(10)
        out_row.addWidget(QLabel("Keep only columns (blank = all):"))
        self.sum_out_cols = QLineEdit()
        self.sum_out_cols.setPlaceholderText(
            "e.g. city, Generation Capacity Score, Reliability Score, Investment Viability Score"
        )
        out_row.addWidget(self.sum_out_cols, 2)
        out_row.addWidget(QLabel("Sort by:"))
        self.sum_sort_by = QLineEdit()
        self.sum_sort_by.setPlaceholderText("Column name")
        out_row.addWidget(self.sum_sort_by, 1)
        self.sum_sort_desc = QCheckBox("Desc")
        out_row.addWidget(self.sum_sort_desc)
        out_row.addWidget(QLabel("Limit:"))
        self.sum_limit = QSpinBox()
        self.sum_limit.setRange(0, 1000000)
        self.sum_limit.setSpecialValueText("All")
        self.sum_limit.setMinimumWidth(96)
        out_row.addWidget(self.sum_limit)
        lay.addLayout(out_row)

        self._refresh_summarize_columns(self.sum_source.currentText())
        return self._wrap_scroll(inner)

    def _refresh_summarize_columns(self, table_name: str) -> None:
        self.sum_group_list.clear()
        for col in self._columns_for(table_name):
            it = QListWidgetItem(col)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            self.sum_group_list.addItem(it)

    def _add_filter_row(self, tbl: QTableWidget, source_table: str) -> None:
        r = tbl.rowCount()
        tbl.insertRow(r)
        tbl.setRowHeight(r, 42)
        cb_col = QComboBox()
        cb_col.setMinimumHeight(26)
        cb_col.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        cb_col.setMinimumContentsLength(5)
        cb_col.addItems(self._columns_for(source_table))
        cb_col.view().setMinimumWidth(220)
        cb_col.setToolTip(cb_col.currentText())
        cb_col.currentTextChanged.connect(cb_col.setToolTip)
        cb_op = QComboBox()
        cb_op.setMinimumHeight(26)
        cb_op.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        cb_op.setMinimumContentsLength(3)
        cb_op.addItems(_FILTER_OPS)
        val_cell = _FilterValueCell(
            lambda _checked=False, c=cb_col, o=cb_op, st=source_table: None
        )
        # Re-bind callback with val_cell reference
        val_cell.btn_pick.clicked.disconnect()
        val_cell.btn_pick.clicked.connect(
            lambda _checked=False, c=cb_col, o=cb_op, vc=val_cell, st=source_table: self._open_value_picker(st, c, o, vc)
        )
        tbl.setCellWidget(r, 0, cb_col)
        tbl.setCellWidget(r, 1, cb_op)
        tbl.setCellWidget(r, 2, val_cell)

    def _open_value_picker(
        self,
        source_table: str,
        cb_col: QComboBox,
        cb_op: QComboBox,
        val_cell: _FilterValueCell,
    ) -> None:
        col = cb_col.currentText().strip()
        if not col:
            return
        values, truncated = self._unique_values_for(source_table, col, limit=500)
        if not values:
            QMessageBox.information(self, "Pick Values", f"No non-null values found in '{col}'.")
            return
        existing = [s.strip() for s in val_cell.text().split(",") if s.strip()]
        dlg = _UniqueValuesPickerDialog(col, values, existing, truncated=truncated, parent=self)
        if dlg.exec() != QDialog.Accepted:
            return
        chosen = dlg.selected_values()
        val_cell.setText(", ".join(chosen))
        # Automatically upgrade == / != to in / not_in when multiple values are selected
        if len(chosen) >= 2:
            cur_op = cb_op.currentText()
            if cur_op == "==":
                cb_op.setCurrentText("in")
            elif cur_op == "!=":
                cb_op.setCurrentText("not_in")

    def _add_agg_row(self) -> None:
        r = self.sum_aggs.rowCount()
        self.sum_aggs.insertRow(r)
        self.sum_aggs.setRowHeight(r, 42)
        cols = [""] + self._columns_for(self.sum_source.currentText())
        cb_col = QComboBox()
        cb_col.setMinimumHeight(26)
        cb_col.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        cb_col.setMinimumContentsLength(5)
        cb_col.addItems(cols)
        cb_col.view().setMinimumWidth(220)
        cb_col.setToolTip(cb_col.currentText())
        cb_col.currentTextChanged.connect(cb_col.setToolTip)
        cb_agg = QComboBox()
        cb_agg.setMinimumHeight(26)
        cb_agg.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        cb_agg.setMinimumContentsLength(7)
        cb_agg.addItems(_AGG_OPS)
        cb_agg.view().setMinimumWidth(135)
        cb_agg.setToolTip(cb_agg.currentText())
        cb_agg.currentTextChanged.connect(cb_agg.setToolTip)
        self.sum_aggs.setItem(r, 0, QTableWidgetItem(f"metric_{r + 1}"))
        self.sum_aggs.setCellWidget(r, 1, cb_col)
        self.sum_aggs.setCellWidget(r, 2, cb_agg)
        self.sum_aggs.setItem(r, 3, QTableWidgetItem(""))

    def _add_formula_row(self, tbl: QTableWidget) -> None:
        r = tbl.rowCount()
        tbl.insertRow(r)
        tbl.setRowHeight(r, 42)
        tbl.setItem(r, 0, QTableWidgetItem(f"calc_{r + 1}"))
        tbl.setItem(r, 1, QTableWidgetItem(""))

    def _remove_selected_row(self, tbl: QTableWidget) -> None:
        row = tbl.currentRow()
        if row >= 0:
            tbl.removeRow(row)

    # -- Tab 2: Distinct / Lookup -------------------------------------------

    def _build_distinct_tab(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(12)

        src_card, src_lay = self._make_section_card(
            "1. Key & Lookup Columns",
            tooltip="Select the key column (first checked) and any optional lookup attributes to include.",
        )
        self.dist_col_list = QListWidget()
        self.dist_col_list.setMinimumHeight(220)
        src_lay.addWidget(self.dist_col_list, 1)
        lay.addWidget(src_card, 1)

        opt_card, opt_lay = self._make_section_card("2. Deduplication Options")
        self.dist_unique_first = QCheckBox("Deduplicate on first checked key column (1 row per key)")
        self.dist_unique_first.setChecked(True)
        opt_lay.addWidget(self.dist_unique_first)

        self.dist_drop_nulls = QCheckBox("Drop rows where key column is null")
        self.dist_drop_nulls.setChecked(True)
        opt_lay.addWidget(self.dist_drop_nulls)
        lay.addWidget(opt_card)
        self._refresh_distinct_cols(self.dist_source.currentText())
        return self._wrap_scroll(inner)

    def _refresh_distinct_cols(self, table_name: str) -> None:
        self.dist_col_list.clear()
        for col in self._columns_for(table_name):
            it = QListWidgetItem(col)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            self.dist_col_list.addItem(it)

    # -- Tab 3: Filter & Computed -------------------------------------------

    def _build_filter_project_tab(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(10)

        self.fp_panes_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.fp_panes_splitter.setChildrenCollapsible(False)

        f_box, fl = self._make_section_card(
            "1. Row Filters",
            tooltip="Filter rows using exact matches, comparisons, or comma-separated 'in' / 'between' lists.",
        )
        f_box.setMinimumWidth(340)
        self.fp_filters = QTableWidget(0, 3)
        self.fp_filters.setHorizontalHeaderLabels(["Column", "Op", "Value"])
        self._configure_editor_table(
            self.fp_filters,
            min_height=210,
            row_height=42,
            col_widths=[
                (0, QHeaderView.ResizeMode.Interactive, 130),
                (1, QHeaderView.ResizeMode.Fixed, 74),
                (2, QHeaderView.ResizeMode.Stretch, None),
            ],
            header_tooltips=[
                "Column to filter",
                "Comparison operator",
                "Filter value (comma-separated for 'in' / 'between', or click Pick)",
            ],
        )
        fl.addWidget(self.fp_filters, 1)
        fb = QHBoxLayout()
        fb.setSpacing(6)
        ba = QPushButton("+ Filter")
        bd = QPushButton("Remove")
        ba.clicked.connect(lambda: self._add_filter_row(self.fp_filters, self.fp_source.currentText()))
        bd.clicked.connect(lambda: self._remove_selected_row(self.fp_filters))
        fb.addWidget(ba)
        fb.addWidget(bd)
        fb.addStretch()
        fl.addLayout(fb)
        self.fp_panes_splitter.addWidget(f_box)

        c_box, cl = self._make_section_card(
            "2. Computed Columns",
            tooltip="Supports IF, SWITCH, ROUND, DIVIDE, and RELATED(Table.Col).",
        )
        c_box.setMinimumWidth(340)
        self.fp_computed = QTableWidget(0, 2)
        self.fp_computed.setHorizontalHeaderLabels(["Column", "Formula"])
        self._configure_editor_table(
            self.fp_computed,
            min_height=210,
            row_height=42,
            col_widths=[
                (0, QHeaderView.ResizeMode.Interactive, 140),
                (1, QHeaderView.ResizeMode.Stretch, None),
            ],
            header_tooltips=[
                "New computed column name",
                "Row-level formula (supports IF, SWITCH, ROUND, DIVIDE, RELATED(Table.Col))",
            ],
        )
        cl.addWidget(self.fp_computed, 1)
        cb = QHBoxLayout()
        cb.setSpacing(6)
        bc_a = QPushButton("+ Computed Column")
        bc_d = QPushButton("Remove")
        bc_a.clicked.connect(lambda: self._add_formula_row(self.fp_computed))
        bc_d.clicked.connect(lambda: self._remove_selected_row(self.fp_computed))
        cb.addWidget(bc_a)
        cb.addWidget(bc_d)
        cb.addStretch()
        cl.addLayout(cb)
        self.fp_panes_splitter.addWidget(c_box)

        self.fp_panes_splitter.setStretchFactor(0, 1)
        self.fp_panes_splitter.setStretchFactor(1, 1)
        lay.addWidget(self.fp_panes_splitter, 1)

        out_r = QHBoxLayout()
        out_r.setSpacing(10)
        out_r.addWidget(QLabel("Keep columns (blank = all):"))
        self.fp_out_cols = QLineEdit()
        self.fp_out_cols.setPlaceholderText("Comma-separated column names")
        out_r.addWidget(self.fp_out_cols, 1)
        lay.addLayout(out_r)
        return self._wrap_scroll(inner)

    # -- Tab 4: Relational / Union ------------------------------------------

    def _build_relational_tab(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(14)

        card, card_lay = self._make_section_card(
            "Join or Union Configuration",
            "Combine two tables from the active model using existing relationships, custom keys, or vertical union.",
        )
        form = QFormLayout()
        form.setVerticalSpacing(10)
        form.setHorizontalSpacing(14)
        self.rel_op = QComboBox()
        self.rel_op.addItems(["Join (via Relationships or Keys)", "Union / Append Tables"])
        form.addRow("Operation:", self.rel_op)

        self.rel_left = QComboBox()
        self.rel_left.addItems(self._table_names)
        form.addRow("Primary / Left table:", self.rel_left)

        self.rel_right = QComboBox()
        self.rel_right.addItems(self._table_names)
        if len(self._table_names) >= 2:
            self.rel_right.setCurrentIndex(1)
        form.addRow("Secondary / Right table:", self.rel_right)

        self.rel_how = QComboBox()
        self.rel_how.addItems(["left", "inner", "full"])
        form.addRow("Join type:", self.rel_how)

        self.rel_left_key = QLineEdit()
        self.rel_left_key.setPlaceholderText("Leave blank to use active RelationshipModel links")
        form.addRow("Left key (optional):", self.rel_left_key)

        self.rel_right_key = QLineEdit()
        self.rel_right_key.setPlaceholderText("Leave blank to use active RelationshipModel links")
        form.addRow("Right key (optional):", self.rel_right_key)

        self.rel_dedup = QCheckBox("Deduplicate rows (Union mode)")
        form.addRow("", self.rel_dedup)
        card_lay.addLayout(form)
        lay.addWidget(card)
        lay.addStretch(1)
        return self._wrap_scroll(inner)

    # -- Tab 5: Calendar Table ----------------------------------------------

    def _build_calendar_tab(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(14)

        card, card_lay = self._make_section_card(
            "Calendar Date Range",
            "Generate a continuous date dimension table automatically from an existing date column or explicit start/end bounds.",
        )
        form = QFormLayout()
        form.setVerticalSpacing(10)
        form.setHorizontalSpacing(14)
        self.cal_source = QComboBox()
        self.cal_source.addItems([""] + self._table_names)
        if self._default_source:
            self.cal_source.setCurrentText(self._default_source)
        self.cal_source.currentTextChanged.connect(self._refresh_cal_cols)
        form.addRow("Infer range from table:", self.cal_source)

        self.cal_date_col = QComboBox()
        form.addRow("Date column:", self.cal_date_col)

        self.cal_start = QLineEdit()
        self.cal_start.setPlaceholderText("YYYY-MM-DD (optional override)")
        form.addRow("Start date:", self.cal_start)

        self.cal_end = QLineEdit()
        self.cal_end.setPlaceholderText("YYYY-MM-DD (optional override)")
        form.addRow("End date:", self.cal_end)
        card_lay.addLayout(form)
        lay.addWidget(card)
        lay.addStretch(1)
        self._refresh_cal_cols(self.cal_source.currentText())
        return self._wrap_scroll(inner)

    def _refresh_cal_cols(self, table_name: str) -> None:
        self.cal_date_col.clear()
        self.cal_date_col.addItem("")
        if table_name:
            self.cal_date_col.addItems(self._columns_for(table_name))

    # -- Tab 6: Read-Only SQL -----------------------------------------------

    def _sql_table_columns(self) -> Dict[str, List[tuple[str, str]]]:
        """Return ``{table_name: [(col, dtype_str), ...]}`` for SQL autocomplete & starters."""
        out: Dict[str, List[tuple[str, str]]] = {}
        for tname in self._table_names:
            cols: List[tuple[str, str]] = []
            try:
                fr = self._model.get_frame(tname) if hasattr(self._model, "get_frame") else None
                if fr is not None and hasattr(fr, "schema"):
                    for c, dt in fr.schema.items():
                        cs = str(c or "").strip()
                        if cs:
                            cols.append((cs, str(dt)))
                elif tname in self._model.tables:
                    for c in (self._model.tables[tname].columns or []):
                        cs = str(c or "").strip()
                        if cs:
                            cols.append((cs, ""))
            except Exception:
                pass
            out[tname] = cols
        return out

    def _provide_sql_completions(self, text_before_cursor: str):
        return suggest_sql_completions(
            text_before_cursor,
            tables=self._table_names,
            table_columns=self._sql_table_columns(),
        )

    def _insert_sql_starter(self, kind: str) -> None:
        default_tbl = self._default_source or (self._table_names[0] if self._table_names else "Dataset")
        cols = self._sql_table_columns().get(default_tbl, [])
        self.sql_editor.setPlainText(build_sql_starter_snippet(kind, default_tbl, cols))
        self.sql_editor.setFocus()

    def _build_sql_tab(self) -> QWidget:
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(12)

        avail = ", ".join(self._table_names) or "(no tables)"
        card, card_lay = self._make_section_card(
            "Read-Only Polars SQL Query",
            f"Run SELECT / WITH ... SELECT queries across active tables: {avail}",
        )

        starter_row = QHBoxLayout()
        starter_row.setSpacing(6)
        starter_lbl = QLabel("Quick Starters:")
        starter_lbl.setProperty("class", "muted")
        starter_row.addWidget(starter_lbl)
        for label, kind in (
            ("Group && Sum", "group_sum"),
            ("Top 20", "top_n"),
            ("Filter Rows", "filter"),
            ("Distinct Values", "distinct"),
        ):
            btn = QPushButton(label)
            btn.setProperty("kind", "ghost")
            btn.clicked.connect(lambda _chk=False, k=kind: self._insert_sql_starter(k))
            starter_row.addWidget(btn)
        starter_row.addStretch(1)
        tip_lbl = QLabel("Type or press Ctrl+Space for table & column suggestions")
        tip_lbl.setProperty("class", "muted")
        starter_row.addWidget(tip_lbl)
        card_lay.addLayout(starter_row)

        self.sql_editor = QPlainTextEdit()
        self.sql_editor.setMinimumHeight(240)
        default_tbl = self._default_source or "Dataset"
        self.sql_editor.setPlaceholderText(
            f"SELECT *\nFROM {default_tbl}\nLIMIT 100\n"
            "-- Tip: start typing a table or column name (or press Ctrl+Space)"
        )
        self._sql_completer = (
            SchemaCodeCompleter(
                self.sql_editor,
                self._provide_sql_completions,
                mode="sql",
                parent=self.sql_editor,
            )
            if SchemaCodeCompleter is not None
            else None
        )
        card_lay.addWidget(self.sql_editor, 1)
        lay.addWidget(card, 1)
        return self._wrap_scroll(inner)

    # -- Recipe Assembly & Loading ------------------------------------------

    def _collect_filters(self, tbl: QTableWidget) -> List[dict]:
        out: List[dict] = []
        for r in range(tbl.rowCount()):
            cb_c = tbl.cellWidget(r, 0)
            cb_o = tbl.cellWidget(r, 1)
            w_v = tbl.cellWidget(r, 2)
            it_v = tbl.item(r, 2)
            col = cb_c.currentText() if isinstance(cb_c, QComboBox) else ""
            op = cb_o.currentText() if isinstance(cb_o, QComboBox) else "=="
            if isinstance(w_v, _FilterValueCell):
                val = w_v.text()
            else:
                val = it_v.text().strip() if it_v else ""
            if col:
                out.append({"column": col, "op": op, "value": val})
        return out

    def _collect_formulas(self, tbl: QTableWidget) -> List[dict]:
        out: List[dict] = []
        for r in range(tbl.rowCount()):
            n = tbl.item(r, 0).text().strip() if tbl.item(r, 0) else ""
            f = tbl.item(r, 1).text().strip() if tbl.item(r, 1) else ""
            if n and f:
                out.append({"name": n, "formula": f})
        return out

    def _build_recipe(self) -> Dict[str, Any]:
        idx = self.tabs.currentIndex()
        if idx == 0:
            group_by = [
                self.sum_group_list.item(i).text()
                for i in range(self.sum_group_list.count())
                if self.sum_group_list.item(i).checkState() == Qt.CheckState.Checked
            ]
            aggs = []
            for r in range(self.sum_aggs.rowCount()):
                name = self.sum_aggs.item(r, 0).text().strip() if self.sum_aggs.item(r, 0) else ""
                cb_c = self.sum_aggs.cellWidget(r, 1)
                cb_a = self.sum_aggs.cellWidget(r, 2)
                cond = self.sum_aggs.item(r, 3).text().strip() if self.sum_aggs.item(r, 3) else ""
                col = cb_c.currentText() if isinstance(cb_c, QComboBox) else ""
                op = cb_a.currentText() if isinstance(cb_a, QComboBox) else "sum"
                aggs.append({"name": name, "column": col, "agg": op, "condition": cond})
            out_cols = [s.strip() for s in self.sum_out_cols.text().split(",") if s.strip()]
            return {
                "mode": "summarize",
                "source_table": self.sum_source.currentText(),
                "filters": self._collect_filters(self.sum_filters),
                "group_by": group_by,
                "aggregations": aggs,
                "post_columns": self._collect_formulas(self.sum_post),
                "output_columns": out_cols,
                "sort_by": self.sum_sort_by.text().strip(),
                "sort_desc": self.sum_sort_desc.isChecked(),
                "limit": int(self.sum_limit.value()) or None,
            }
        if idx == 1:
            cols = [
                self.dist_col_list.item(i).text()
                for i in range(self.dist_col_list.count())
                if self.dist_col_list.item(i).checkState() == Qt.CheckState.Checked
            ]
            return {
                "mode": "distinct",
                "source_table": self.dist_source.currentText(),
                "columns": cols,
                "unique_on_first_column": self.dist_unique_first.isChecked(),
                "drop_nulls": self.dist_drop_nulls.isChecked(),
            }
        if idx == 2:
            out_cols = [s.strip() for s in self.fp_out_cols.text().split(",") if s.strip()]
            return {
                "mode": "filter_project",
                "source_table": self.fp_source.currentText(),
                "filters": self._collect_filters(self.fp_filters),
                "computed_columns": self._collect_formulas(self.fp_computed),
                "output_columns": out_cols,
            }
        if idx == 3:
            is_union = self.rel_op.currentIndex() == 1
            if is_union:
                return {
                    "mode": "union",
                    "tables": [self.rel_left.currentText(), self.rel_right.currentText()],
                    "deduplicate": self.rel_dedup.isChecked(),
                }
            return {
                "mode": "join",
                "left_table": self.rel_left.currentText(),
                "right_table": self.rel_right.currentText(),
                "how": self.rel_how.currentText(),
                "left_key": self.rel_left_key.text().strip(),
                "right_key": self.rel_right_key.text().strip(),
            }
        if idx == 4:
            return {
                "mode": "calendar",
                "table_name": self.ed_name.text().strip() or "Calendar",
                "source_table": self.cal_source.currentText(),
                "date_column": self.cal_date_col.currentText(),
                "start_date": self.cal_start.text().strip() or None,
                "end_date": self.cal_end.text().strip() or None,
            }
        return {
            "mode": "sql",
            "sql": self.sql_editor.toPlainText().strip(),
        }

    def _load_existing_recipe(self, recipe: dict) -> None:
        mode = str(recipe.get("mode") or "summarize").lower()
        tab_map = {
            "summarize": 0,
            "distinct": 1,
            "filter_project": 2,
            "join": 3,
            "union": 3,
            "calendar": 4,
            "sql": 5,
        }
        self.tabs.setCurrentIndex(tab_map.get(mode, 0))
        def _populate_filter_table(tbl: QTableWidget, source_tbl: str, flts: list) -> None:
            for flt in (flts or []):
                self._add_filter_row(tbl, source_tbl)
                r = tbl.rowCount() - 1
                tbl.cellWidget(r, 0).setCurrentText(str(flt.get("column") or ""))
                tbl.cellWidget(r, 1).setCurrentText(str(flt.get("op") or "=="))
                val = flt.get("value")
                v_str = ", ".join(map(str, val)) if isinstance(val, list) else str(val or "")
                w_v = tbl.cellWidget(r, 2)
                if isinstance(w_v, _FilterValueCell):
                    w_v.setText(v_str)
                else:
                    tbl.setItem(r, 2, QTableWidgetItem(v_str))

        if mode == "summarize":
            if recipe.get("source_table"):
                self.sum_source.setCurrentText(str(recipe["source_table"]))
            self._refresh_summarize_columns(self.sum_source.currentText())
            gb_set = set(recipe.get("group_by") or [])
            for i in range(self.sum_group_list.count()):
                it = self.sum_group_list.item(i)
                it.setCheckState(
                    Qt.CheckState.Checked if it.text() in gb_set else Qt.CheckState.Unchecked
                )
            _populate_filter_table(self.sum_filters, self.sum_source.currentText(), recipe.get("filters") or [])
            for agg in (recipe.get("aggregations") or []):
                self._add_agg_row()
                r = self.sum_aggs.rowCount() - 1
                self.sum_aggs.setItem(r, 0, QTableWidgetItem(str(agg.get("name") or "")))
                self.sum_aggs.cellWidget(r, 1).setCurrentText(str(agg.get("column") or ""))
                self.sum_aggs.cellWidget(r, 2).setCurrentText(str(agg.get("agg") or "sum"))
                self.sum_aggs.setItem(r, 3, QTableWidgetItem(str(agg.get("condition") or "")))
            for pc in (recipe.get("post_columns") or []):
                self._add_formula_row(self.sum_post)
                r = self.sum_post.rowCount() - 1
                self.sum_post.setItem(r, 0, QTableWidgetItem(str(pc.get("name") or "")))
                self.sum_post.setItem(r, 1, QTableWidgetItem(str(pc.get("formula") or "")))
            if recipe.get("output_columns"):
                self.sum_out_cols.setText(", ".join(str(c) for c in recipe["output_columns"]))
            if recipe.get("sort_by"):
                self.sum_sort_by.setText(str(recipe["sort_by"]))
            self.sum_sort_desc.setChecked(bool(recipe.get("sort_desc", False)))
            if recipe.get("limit"):
                self.sum_limit.setValue(int(recipe["limit"]))
        elif mode == "distinct":
            if recipe.get("source_table"):
                self.dist_source.setCurrentText(str(recipe["source_table"]))
            self._refresh_distinct_cols(self.dist_source.currentText())
            col_set = set(recipe.get("columns") or [])
            for i in range(self.dist_col_list.count()):
                it = self.dist_col_list.item(i)
                it.setCheckState(
                    Qt.CheckState.Checked if it.text() in col_set else Qt.CheckState.Unchecked
                )
            self.dist_unique_first.setChecked(bool(recipe.get("unique_on_first_column", True)))
            self.dist_drop_nulls.setChecked(bool(recipe.get("drop_nulls", True)))
        elif mode == "filter_project":
            if recipe.get("source_table"):
                self.fp_source.setCurrentText(str(recipe["source_table"]))
            _populate_filter_table(self.fp_filters, self.fp_source.currentText(), recipe.get("filters") or [])
            for cc in (recipe.get("computed_columns") or []):
                self._add_formula_row(self.fp_computed)
                r = self.fp_computed.rowCount() - 1
                self.fp_computed.setItem(r, 0, QTableWidgetItem(str(cc.get("name") or "")))
                self.fp_computed.setItem(r, 1, QTableWidgetItem(str(cc.get("formula") or "")))
            if recipe.get("output_columns"):
                self.fp_out_cols.setText(", ".join(str(c) for c in recipe["output_columns"]))
        elif mode == "join":
            self.rel_op.setCurrentIndex(0)
            if recipe.get("left_table"):
                self.rel_left.setCurrentText(str(recipe["left_table"]))
            if recipe.get("right_table"):
                self.rel_right.setCurrentText(str(recipe["right_table"]))
            if recipe.get("how"):
                self.rel_how.setCurrentText(str(recipe["how"]))
            self.rel_left_key.setText(str(recipe.get("left_key") or ""))
            self.rel_right_key.setText(str(recipe.get("right_key") or ""))
        elif mode == "union":
            self.rel_op.setCurrentIndex(1)
            tables = list(recipe.get("tables") or [])
            if len(tables) >= 1:
                self.rel_left.setCurrentText(str(tables[0]))
            if len(tables) >= 2:
                self.rel_right.setCurrentText(str(tables[1]))
            self.rel_dedup.setChecked(bool(recipe.get("deduplicate", False)))
        elif mode == "calendar":
            self.cal_source.setCurrentText(str(recipe.get("source_table") or ""))
            self._refresh_cal_cols(self.cal_source.currentText())
            if recipe.get("date_column"):
                self.cal_date_col.setCurrentText(str(recipe["date_column"]))
            self.cal_start.setText(str(recipe.get("start_date") or ""))
            self.cal_end.setText(str(recipe.get("end_date") or ""))
        elif mode == "sql":
            self.sql_editor.setPlainText(str(recipe.get("sql") or ""))

    # -- Preview & Accept ---------------------------------------------------

    def _on_run_preview(self) -> None:
        try:
            recipe = validate_derived_recipe(self._build_recipe())
        except Exception as exc:
            self.lbl_preview_status.setText(f"Validation error: {exc}")
            return
        self.btn_preview.setEnabled(False)
        self.lbl_preview_status.setText("Computing preview...")
        self._detach_preview_worker()
        worker = _DerivedTablePreviewWorker(self._model, recipe, limit=100, parent=None)
        self._preview_worker = worker
        worker.preview_ready.connect(lambda df, n, w=worker: self._on_preview_ready(df, n, w))
        worker.preview_failed.connect(lambda err, w=worker: self._on_preview_failed(err, w))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _detach_preview_worker(self) -> None:
        w = getattr(self, "_preview_worker", None)
        self._preview_worker = None
        if w is not None:
            try:
                w.preview_ready.disconnect()
            except Exception:
                pass
            try:
                w.preview_failed.disconnect()
            except Exception:
                pass
            from desktop.workers import retire_worker
            retire_worker(w)

    def done(self, result: int) -> None:
        self._detach_preview_worker()
        super().done(result)

    def _on_preview_ready(self, df: Any, total_rows: int, worker: Any = None) -> None:
        if worker is not None and worker is not self._preview_worker:
            return
        self.btn_preview.setEnabled(True)
        self._preview_worker = None
        try:
            self.preview_table.setModel(DataFrameModel(df))
            self.lbl_preview_status.setText(
                f"Preview ready: showing {df.height:,} of {total_rows:,} rows × {len(df.columns)} columns."
            )
        except Exception as exc:
            self.lbl_preview_status.setText(f"Preview render error: {exc}")

    def _on_preview_failed(self, err: str, worker: Any = None) -> None:
        if worker is not None and worker is not self._preview_worker:
            return
        self.btn_preview.setEnabled(True)
        self._preview_worker = None
        self.lbl_preview_status.setText(f"Preview failed: {err}")

    def _on_accept(self) -> None:
        name = self.ed_name.text().strip()
        if not name:
            QMessageBox.warning(self, "New Table", "Please enter a table name.")
            return
        tables = getattr(self._model, "tables", None) or {}
        existing_meta = tables.get(name)
        if existing_meta is None:
            for t_key, t_meta in tables.items():
                if str(t_key).lower() == name.lower():
                    existing_meta = t_meta
                    break
        if existing_meta is not None and not getattr(existing_meta, "is_derived", False):
            QMessageBox.warning(
                self,
                "Reserved Source Table Name",
                f"'{name}' is an existing source table and cannot be overwritten by a derived table.\n\n"
                "Please choose a different table name.",
            )
            self.ed_name.setFocus()
            return
        editing_orig = str(getattr(self, "_existing_name", "") or "").strip()
        if existing_meta is not None and getattr(existing_meta, "is_derived", False):
            if not editing_orig or name.lower() != editing_orig.lower():
                ans = QMessageBox.question(
                    self,
                    "Overwrite Derived Table?",
                    f"A derived table named '{name}' already exists.\n\n"
                    "Do you want to overwrite its definition?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                if ans != QMessageBox.Yes:
                    self.ed_name.setFocus()
                    return
        try:
            recipe = validate_derived_recipe(self._build_recipe())
        except Exception as exc:
            QMessageBox.warning(self, "Invalid Recipe", str(exc))
            return
        self._result_name = name
        self._result_recipe = recipe
        self._result_role = self.cmb_role.currentText()
        self._result_auto_link = self.chk_auto_link.isChecked()
        self.accept()
