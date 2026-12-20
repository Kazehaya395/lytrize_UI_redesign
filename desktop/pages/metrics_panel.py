"""desktop/pages/metrics_panel.py -- Reusable Semantic Metrics Studio panel.

Mounted inside Data Studio alongside Column Manager so users can define,
validate, preview, and manage relationship-aware, filter-context-aware
Metrics (e.g. ``DIVIDE(SUM(Exited), COUNT_ROWS())``,
``CALCULATE(SUM(Sales.Revenue), Region == "North")``, or
``YTD([Overall Sale], Calendar.Date)``) without writing DAX or modifying
raw table rows.
"""
from __future__ import annotations

import logging
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from services.metric_engine import (
    AGG_FUNCTIONS,
    METRIC_FUNCTION_DOCS,
    MetricCompileError,
    SCALAR_FUNCTIONS,
    compile_metric,
)
from services.semantic_model import MetricSpec, format_scalar
from services.semantic_query_planner import evaluate_metric_scalar
from desktop.widgets.icon_registry import make_icon_title

log = logging.getLogger(__name__)

# Composable Guided Builder options
_BASE_AGG_OPTIONS: List[tuple[str, str]] = [
    ("SUM", "Sum — SUM(col)"),
    ("AVG", "Average — AVG(col)"),
    ("MEDIAN", "Median — MEDIAN(col)"),
    ("MIN", "Minimum — MIN(col)"),
    ("MAX", "Maximum — MAX(col)"),
    ("COUNT", "Count Non-Empty — COUNT(col)"),
    ("COUNT_DISTINCT", "Unique Count — COUNT_DISTINCT(col)"),
    ("COUNT_ROWS", "Total Row Count — COUNT_ROWS()"),
    ("METRIC", "Existing Saved Metric — [Metric]"),
]

_MODIFIER_OPTIONS: List[tuple[str, str]] = [
    ("none", "None — Direct Value"),
    ("ratio", "Ratio — Base ÷ Compare To"),
    ("pct_ratio", "Percentage (%) — Base ÷ Compare To"),
    ("pct_rows", "Rate per Row (%) — Base ÷ COUNT_ROWS()"),
    ("pct_of_total", "% of Grand Total — Base ÷ ALL(Base)"),
    ("pct_of_selected", "% of Filtered Total — Base ÷ ALLSELECTED(Base)"),
    ("ytd", "Year-to-Date (YTD)"),
    ("qtd", "Quarter-to-Date (QTD)"),
    ("mtd", "Month-to-Date (MTD)"),
    ("prev_year", "Previous Year (PY)"),
    ("yoy_pct", "YoY Growth (%) — (Base − PY) ÷ PY"),
    ("rolling_avg", "Rolling Average — trailing N days"),
    ("rolling_sum", "Rolling Sum — trailing N days"),
]

_MODIFIER_TOOLTIPS: Dict[str, str] = {
    "none": "Evaluate the base measure directly under the active filter context.",
    "ratio": "Safe ratio of two aggregated measures — avoids the 'average of averages' error.",
    "pct_ratio": "Safe percentage ratio formatted automatically as % (stored as 0..1).",
    "pct_rows": "Share of total rows formatted automatically as % (e.g. churn or conversion rate).",
    "pct_of_total": "Share of Grand Total — ignores both chart grouping and active report slicers.",
    "pct_of_selected": "Share of Filtered Total — ignores chart grouping while respecting active slicers.",
    "ytd": "Cumulative Year-to-Date total through the latest date in context.",
    "qtd": "Cumulative Quarter-to-Date total through the latest date in context.",
    "mtd": "Cumulative Month-to-Date total through the latest date in context.",
    "prev_year": "Same date window shifted back exactly 1 year.",
    "yoy_pct": "Year-over-Year growth percentage comparing current period to prior year.",
    "rolling_avg": "Trailing rolling average over the selected number of days/periods.",
    "rolling_sum": "Trailing rolling sum over the selected number of days/periods.",
}

_COMPARE_OPERATORS: List[str] = ["==", "!=", ">", ">=", "<", "<="]

_INSERT_FUNCTIONS: List[str] = [
    "SUM()",
    "AVG()",
    "COUNT_DISTINCT()",
    "COUNT_ROWS()",
    "COUNT()",
    "MIN()",
    "MAX()",
    "MEDIAN()",
    "DIVIDE(, )",
    "SUM_IF(, )",
    "AVG_IF(, )",
    "COUNT_IF()",
    "SUMX(, )",
    "AVERAGEX(, )",
    "CALCULATE(, )",
    "FILTER(, )",
    "ALL()",
    "ALLSELECTED()",
    "KEEPFILTERS()",
    "USERELATIONSHIP(, )",
    "YTD(, )",
    "QTD(, )",
    "MTD(, )",
    "PREVIOUS_YEAR(, )",
    "PREVIOUS_MONTH(, )",
    "ROLLING_AVG(, , 30)",
    "ROLLING_SUM(, , 30)",
    "RELATED()",
    "DISTINCTCOUNT()",
    "COUNTROWS()",
    "IF(, , )",
    "COALESCE(, 0)",
    "ROUND(, 2)",
    "ABS()",
]


class _MetricPreviewWorker(QThread):
    """Evaluate a compiled metric scalar off the Qt UI thread."""

    finished_ok = Signal(int, object)   # seq, scalar_val
    finished_err = Signal(int, str)     # seq, error_msg

    def __init__(self, seq: int, source: Any, formula: str, catalog: Any, parent=None) -> None:
        super().__init__(parent)
        self._seq = seq
        self._source = source
        self._formula = formula
        self._catalog = catalog

    def run(self) -> None:
        try:
            val = evaluate_metric_scalar(self._source, self._formula, catalog=self._catalog)
            self.finished_ok.emit(self._seq, val)
        except Exception as exc:
            self.finished_err.emit(self._seq, str(exc))


class MetricsPanel(QWidget):
    """Create, preview, edit, and delete reusable Semantic Metrics."""

    metric_changed = Signal(str)  # status message for Data Studio toast/header

    def __init__(self, bridge, parent=None) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self._editing_id: str = ""
        self._is_dirty: bool = False
        self._loading_metric: bool = False
        self._available_columns: List[tuple[str, str]] = []  # (display_label, formula_token)
        self._typed_columns: List[tuple[str, str, str]] = []  # (display_label, formula_token, kind)
        self._col_kind_map: Dict[str, str] = {}
        self._preview_seq: int = 0
        self._preview_worker: Optional[_MetricPreviewWorker] = None
        self._retired_workers: List[_MetricPreviewWorker] = []
        self._preview_meta: Dict[int, tuple[MetricSpec, str, str]] = {}
        self._build_ui()
        self.bridge.df_changed.connect(lambda _df: self.refresh())
        if hasattr(self.bridge, "data_model_changed"):
            self.bridge.data_model_changed.connect(lambda _m: self.refresh())
        if hasattr(self.bridge, "semantic_catalog_changed"):
            self.bridge.semantic_catalog_changed.connect(lambda _c: self._refresh_list())
        self.refresh()

    # ── UI Construction ───────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        header = QHBoxLayout()
        title_wrap, _title_lbl = make_icon_title(
            "studio.metrics",
            "Semantic Metrics Studio",
            icon_size=20,
            title_class="sectionTitle",
            spacing=8,
        )
        subtitle = QLabel(
            "Define reusable, filter-aware calculations once and use them across any chart or KPI."
        )
        subtitle.setStyleSheet("color: palette(placeholderText); font-size: 11px;")
        header.addWidget(title_wrap)
        header.addSpacing(8)
        header.addWidget(subtitle, 1)
        root.addLayout(header)

        splitter = QSplitter(Qt.Horizontal)

        # Left: Saved metrics list
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 4, 0)
        left_lay.setSpacing(6)

        btn_row = QHBoxLayout()
        self._btn_new = QPushButton("+ New Metric")
        self._btn_new.clicked.connect(self._on_new_metric)
        self._btn_dup = QPushButton("Duplicate")
        self._btn_dup.clicked.connect(self._on_duplicate_metric)
        self._btn_del = QPushButton("Delete")
        self._btn_del.clicked.connect(self._on_delete_metric)
        self._btn_pack = QToolButton()
        self._btn_pack.setText("Pack ▾")
        self._btn_pack.setPopupMode(QToolButton.InstantPopup)
        self._btn_pack.setToolTip(
            "Export or import reusable metrics as a lightweight .lysemantic.json pack "
            "(formulas & formatting only — zero raw data)."
        )
        pack_menu = QMenu(self._btn_pack)
        act_exp = pack_menu.addAction("Export Metrics Pack (.lysemantic.json)…")
        act_exp.setToolTip("Save current metrics as a shareable JSON pack for other workbooks.")
        act_exp.triggered.connect(self._on_export_pack)
        act_imp = pack_menu.addAction("Import Metrics Pack (.lysemantic.json)…")
        act_imp.setToolTip("Load standardized metrics from a .lysemantic.json pack into this session.")
        act_imp.triggered.connect(self._on_import_pack)
        self._btn_pack.setMenu(pack_menu)

        btn_row.addWidget(self._btn_new)
        btn_row.addWidget(self._btn_dup)
        btn_row.addWidget(self._btn_del)
        btn_row.addWidget(self._btn_pack)
        left_lay.addLayout(btn_row)

        self._list = QListWidget()
        self._list.setMinimumWidth(220)
        self._list.currentItemChanged.connect(self._on_select_metric)
        left_lay.addWidget(self._list, 1)

        splitter.addWidget(left)

        # Right: Editor + Format + Live Preview
        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(6, 0, 0, 0)
        right_lay.setSpacing(8)

        meta_form = QFormLayout()
        meta_form.setSpacing(6)
        self._le_name = QLineEdit()
        self._le_name.setPlaceholderText("e.g. Churn Rate % or Gross Margin %")
        self._le_desc = QLineEdit()
        self._le_desc.setPlaceholderText("Optional business definition shown in tooltips")
        meta_form.addRow("Metric Name:", self._le_name)
        meta_form.addRow("Description:", self._le_desc)
        right_lay.addLayout(meta_form)

        # Guided vs Formula tabs
        self._mode_tabs = QTabWidget()

        # Tab 1: Composable Guided Builder (Base + Optional Filter + Optional Modifier)
        guided_tab = QWidget()
        g_lay = QFormLayout(guided_tab)
        g_lay.setSpacing(6)

        self._cb_base_agg = QComboBox()
        self._cb_base_agg.setToolTip("Pick an aggregation or reuse an existing saved metric as your starting measure.")
        for key, lbl in _BASE_AGG_OPTIONS:
            self._cb_base_agg.addItem(lbl, key)
        self._cb_base_agg.currentIndexChanged.connect(self._sync_guided_fields)

        self._cb_col_a = QComboBox()
        self._cb_col_a.currentIndexChanged.connect(self._update_guided_preview)
        self._cb_base_metric = QComboBox()
        self._cb_base_metric.currentIndexChanged.connect(self._update_guided_preview)

        # Optional row filters (up to 2 AND conditions with operator picker)
        self._chk_filter = QCheckBox("Filter rows (optional WHERE condition)")
        self._chk_filter.toggled.connect(self._sync_guided_fields)

        self._cond1_wrap = QWidget()
        c1_lay = QHBoxLayout(self._cond1_wrap)
        c1_lay.setContentsMargins(0, 0, 0, 0)
        c1_lay.setSpacing(4)
        self._cb_cond_col = QComboBox()
        self._cb_cond_op = QComboBox()
        self._cb_cond_op.addItems(_COMPARE_OPERATORS)
        self._cb_cond_op.setMaximumWidth(64)
        self._le_cond_val = QLineEdit()
        self._le_cond_val.setPlaceholderText("Value (e.g. Wii or 100)")
        c1_lay.addWidget(self._cb_cond_col, 2)
        c1_lay.addWidget(self._cb_cond_op)
        c1_lay.addWidget(self._le_cond_val, 2)
        self._cb_cond_col.currentIndexChanged.connect(self._update_guided_preview)
        self._cb_cond_op.currentIndexChanged.connect(self._update_guided_preview)
        self._le_cond_val.textChanged.connect(self._update_guided_preview)

        self._chk_filter2 = QCheckBox("+ AND second condition")
        self._chk_filter2.toggled.connect(self._sync_guided_fields)

        self._cond2_wrap = QWidget()
        c2_lay = QHBoxLayout(self._cond2_wrap)
        c2_lay.setContentsMargins(0, 0, 0, 0)
        c2_lay.setSpacing(4)
        self._cb_cond2_col = QComboBox()
        self._cb_cond2_op = QComboBox()
        self._cb_cond2_op.addItems(_COMPARE_OPERATORS)
        self._cb_cond2_op.setMaximumWidth(64)
        self._le_cond2_val = QLineEdit()
        self._le_cond2_val.setPlaceholderText("Second value")
        c2_lay.addWidget(self._cb_cond2_col, 2)
        c2_lay.addWidget(self._cb_cond2_op)
        c2_lay.addWidget(self._le_cond2_val, 2)
        self._cb_cond2_col.currentIndexChanged.connect(self._update_guided_preview)
        self._cb_cond2_op.currentIndexChanged.connect(self._update_guided_preview)
        self._le_cond2_val.textChanged.connect(self._update_guided_preview)

        # Optional comparison / time intelligence modifier
        self._cb_modifier = QComboBox()
        self._cb_modifier.setToolTip("Optionally compare against another column/metric, total, or time period.")
        for idx_m, (key, lbl) in enumerate(_MODIFIER_OPTIONS):
            self._cb_modifier.addItem(lbl, key)
            if key in _MODIFIER_TOOLTIPS:
                self._cb_modifier.setItemData(idx_m, _MODIFIER_TOOLTIPS[key], Qt.ToolTipRole)
        self._cb_modifier.currentIndexChanged.connect(self._sync_guided_fields)

        self._denom_wrap = QWidget()
        d_lay = QHBoxLayout(self._denom_wrap)
        d_lay.setContentsMargins(0, 0, 0, 0)
        d_lay.setSpacing(4)
        self._cb_agg_b = QComboBox()
        for key, lbl in _BASE_AGG_OPTIONS:
            self._cb_agg_b.addItem(lbl.split("—", 1)[0].strip(), key)
        self._cb_agg_b.setMaximumWidth(140)
        self._cb_agg_b.currentIndexChanged.connect(self._sync_guided_fields)
        self._cb_col_b = QComboBox()
        self._cb_col_b.currentIndexChanged.connect(self._update_guided_preview)
        self._cb_metric_b = QComboBox()
        self._cb_metric_b.currentIndexChanged.connect(self._update_guided_preview)
        d_lay.addWidget(self._cb_agg_b)
        d_lay.addWidget(self._cb_col_b, 1)
        d_lay.addWidget(self._cb_metric_b, 1)

        self._cb_date_col = QComboBox()
        self._cb_date_col.setToolTip(
            "Date column used for YTD, QTD, MTD, Previous Year, YoY, or Rolling calculations "
            "(or leave on your Calendar Date Table column)."
        )
        self._cb_date_col.currentIndexChanged.connect(self._update_guided_preview)

        self._sp_periods = QSpinBox()
        self._sp_periods.setRange(1, 3650)
        self._sp_periods.setValue(30)
        self._sp_periods.setToolTip("Number of trailing days/periods included in the rolling window.")
        self._sp_periods.valueChanged.connect(self._update_guided_preview)

        # Live formula preview right inside Guided Builder
        self._lbl_guided_formula = QLabel("")
        self._lbl_guided_formula.setWordWrap(True)
        self._lbl_guided_formula.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._lbl_guided_formula.setStyleSheet(
            "font-family: monospace; font-size: 11.5px; padding: 5px 8px; "
            "border: 1px solid palette(mid); border-radius: 5px; background: palette(base);"
        )

        self._btn_apply_guided = QPushButton("Apply to Formula Editor & Preview ↓")
        self._btn_apply_guided.setToolTip("Send this generated formula to the Formula Editor and run an instant preview.")
        self._btn_apply_guided.clicked.connect(self._apply_guided_template)

        g_lay.addRow("Base Calculation:", self._cb_base_agg)
        self._lbl_col_a = QLabel("Column:")
        g_lay.addRow(self._lbl_col_a, self._cb_col_a)
        self._lbl_base_metric = QLabel("Base Metric:")
        g_lay.addRow(self._lbl_base_metric, self._cb_base_metric)
        g_lay.addRow("", self._chk_filter)
        self._lbl_cond1 = QLabel("Where:")
        g_lay.addRow(self._lbl_cond1, self._cond1_wrap)
        g_lay.addRow("", self._chk_filter2)
        self._lbl_cond2 = QLabel("And:")
        g_lay.addRow(self._lbl_cond2, self._cond2_wrap)
        g_lay.addRow("Comparison / Time:", self._cb_modifier)
        self._lbl_denom = QLabel("Divide By:")
        g_lay.addRow(self._lbl_denom, self._denom_wrap)
        self._lbl_date_col = QLabel("Date Column:")
        g_lay.addRow(self._lbl_date_col, self._cb_date_col)
        self._lbl_periods = QLabel("Window (days):")
        g_lay.addRow(self._lbl_periods, self._sp_periods)
        g_lay.addRow("Generated Formula:", self._lbl_guided_formula)
        g_lay.addRow("", self._btn_apply_guided)
        self._mode_tabs.addTab(guided_tab, "Guided Builder")

        # Tab 2: Formula Editor
        formula_tab = QWidget()
        f_lay = QVBoxLayout(formula_tab)
        f_lay.setSpacing(6)

        insert_row = QHBoxLayout()
        self._cb_ins_col = QComboBox()
        self._cb_ins_col.setMinimumWidth(160)
        self._cb_ins_col.setToolTip("Pick any column to insert at the cursor position in the formula.")
        btn_ins_col = QPushButton("+ Col")
        btn_ins_col.setToolTip("Insert the chosen column at the cursor.")
        btn_ins_col.clicked.connect(self._insert_column_token)

        self._cb_ins_metric = QComboBox()
        self._cb_ins_metric.setMinimumWidth(130)
        self._cb_ins_metric.setToolTip("Pick a saved metric to reference at the cursor position.")
        btn_ins_metric = QPushButton("+ Metric")
        btn_ins_metric.setToolTip("Insert the chosen saved metric at the cursor.")
        btn_ins_metric.clicked.connect(self._insert_metric_token)

        self._cb_ins_fn = QComboBox()
        self._cb_ins_fn.setToolTip("Choose a function to insert — hover any item for syntax & usage guidance.")
        self._cb_ins_fn.addItem("— Insert function —", "")
        for fn in _INSERT_FUNCTIONS:
            self._cb_ins_fn.addItem(fn, fn)
            fn_key = fn.split("(", 1)[0].strip().upper()
            doc = METRIC_FUNCTION_DOCS.get(fn_key)
            if doc:
                self._cb_ins_fn.setItemData(self._cb_ins_fn.count() - 1, doc, Qt.ToolTipRole)
        btn_ins_fn = QPushButton("+ Fn")
        btn_ins_fn.setToolTip("Insert the chosen function with cursor placed inside parentheses.")
        btn_ins_fn.clicked.connect(self._insert_fn_token)

        insert_row.addWidget(self._cb_ins_col, 2)
        insert_row.addWidget(btn_ins_col)
        insert_row.addWidget(self._cb_ins_metric, 1)
        insert_row.addWidget(btn_ins_metric)
        insert_row.addWidget(self._cb_ins_fn, 1)
        insert_row.addWidget(btn_ins_fn)
        f_lay.addLayout(insert_row)

        self._txt_formula = QPlainTextEdit()
        self._txt_formula.setPlaceholderText(
            "e.g. DIVIDE(SUM(Exited), COUNT_ROWS())   (choose Format: Percent (%) — no * 100 needed)\n"
            "or   CALCULATE(SUM(Sales.Revenue), Region == \"North\")\n"
            "or   DIVIDE([Net Revenue], ALL([Net Revenue]))"
        )
        self._txt_formula.setMinimumHeight(80)
        self._txt_formula.setMaximumHeight(130)
        f_lay.addWidget(self._txt_formula)
        self._mode_tabs.addTab(formula_tab, "ƒx Formula Editor")

        right_lay.addWidget(self._mode_tabs)

        # Formatting defaults
        fmt_box = QGroupBox("Default Formatting")
        fmt_row = QHBoxLayout(fmt_box)
        fmt_row.setSpacing(8)

        self._cb_fmt = QComboBox()
        for code, lbl in (
            ("auto", "Auto"),
            ("number", "Number"),
            ("percent", "Percent (%)"),
            ("currency", "Currency"),
            ("integer", "Integer"),
        ):
            self._cb_fmt.addItem(lbl, code)

        self._cb_unit = QComboBox()
        for code, lbl in (
            ("auto", "Auto"),
            ("none", "None"),
            ("thousands", "K"),
            ("millions", "M"),
            ("billions", "B"),
            ("trillions", "T"),
        ):
            self._cb_unit.addItem(lbl, code)

        self._sp_decimals = QSpinBox()
        self._sp_decimals.setRange(-1, 6)
        self._sp_decimals.setSpecialValueText("Auto")
        self._sp_decimals.setValue(-1)

        self._le_prefix = QLineEdit()
        self._le_prefix.setPlaceholderText("Prefix (e.g. $, €)")
        self._le_prefix.setMaximumWidth(80)

        self._le_suffix = QLineEdit()
        self._le_suffix.setPlaceholderText("Suffix (e.g. %)")
        self._le_suffix.setMaximumWidth(80)

        fmt_row.addWidget(QLabel("Format:"))
        fmt_row.addWidget(self._cb_fmt)
        fmt_row.addWidget(QLabel("Unit:"))
        fmt_row.addWidget(self._cb_unit)
        fmt_row.addWidget(QLabel("Decimals:"))
        fmt_row.addWidget(self._sp_decimals)
        fmt_row.addWidget(self._le_prefix)
        fmt_row.addWidget(self._le_suffix)
        right_lay.addWidget(fmt_box)

        # Validation / Preview + Save actions
        action_row = QHBoxLayout()
        self._btn_preview = QPushButton("Validate && Preview")
        self._btn_preview.clicked.connect(self._on_preview)
        self._btn_save = QPushButton("Save Metric")
        self._btn_save.setProperty("kind", "primary")
        self._btn_save.clicked.connect(self._on_save)
        action_row.addWidget(self._btn_preview)
        action_row.addWidget(self._btn_save)
        action_row.addStretch(1)
        right_lay.addLayout(action_row)

        self._lbl_preview = QLabel("Build a metric in Guided Builder or enter a formula, then click Validate & Preview.")
        self._lbl_preview.setWordWrap(True)
        self._lbl_preview.setStyleSheet(
            "padding: 6px 8px; border: 1px solid palette(mid); border-radius: 6px; font-size: 12px;"
        )
        right_lay.addWidget(self._lbl_preview)
        right_lay.addStretch(1)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

        for _sig in (
            self._le_name.textChanged,
            self._le_desc.textChanged,
            self._txt_formula.textChanged,
            self._cb_fmt.currentIndexChanged,
            self._cb_unit.currentIndexChanged,
            self._sp_decimals.valueChanged,
            self._le_prefix.textChanged,
            self._le_suffix.textChanged,
        ):
            _sig.connect(self._mark_dirty)
        self._sync_guided_fields()

    # ── Data Sync ─────────────────────────────────────────────────────────

    @staticmethod
    def _classify_dtype(dtype: Any, col_name: str = "") -> str:
        """Classify a column dtype as 'numeric', 'temporal', or 'other'."""
        if dtype is not None:
            if hasattr(dtype, "is_numeric") and dtype.is_numeric():
                return "numeric"
            if hasattr(dtype, "is_temporal") and dtype.is_temporal():
                return "temporal"
            dt_low = str(dtype).lower()
            if any(k in dt_low for k in ("date", "time", "datetime")):
                return "temporal"
            if any(k in dt_low for k in ("int", "uint", "float", "decimal")):
                return "numeric"
        low = (col_name or "").lower()
        if any(k in low for k in ("date", "timestamp", "_dt", "month", "year")):
            return "temporal"
        return "other"

    @staticmethod
    def _populate_prioritized_combo(
        cb: QComboBox,
        typed_cols: List[tuple[str, str, str]],
        preferred_kind: Optional[str] = None,
        placeholder: Optional[str] = None,
    ) -> None:
        """Populate *cb*, grouping *preferred_kind* columns first with optional placeholder."""
        prev = cb.currentData()
        cb.blockSignals(True)
        cb.clear()
        if placeholder:
            cb.addItem(placeholder, "")
        if preferred_kind:
            preferred = [(d, t) for d, t, k in typed_cols if k == preferred_kind]
            rest = [(d, t) for d, t, k in typed_cols if k != preferred_kind]
            if preferred:
                for disp, tok in preferred:
                    cb.addItem(disp, tok)
                if rest:
                    cb.insertSeparator(cb.count())
                    for disp, tok in rest:
                        cb.addItem(disp, tok)
            else:
                for disp, tok, _k in typed_cols:
                    cb.addItem(disp, tok)
        else:
            for disp, tok, _k in typed_cols:
                cb.addItem(disp, tok)
        if prev:
            idx = cb.findData(prev)
            if idx >= 0:
                cb.setCurrentIndex(idx)
        cb.blockSignals(False)

    def refresh(self) -> None:
        """Reload available columns (single-table or multi-table model) and saved metrics."""
        self._typed_columns = self._collect_typed_columns()
        self._available_columns = [(d, t) for d, t, _k in self._typed_columns]
        self._col_kind_map = {tok: kind for _d, tok, kind in self._typed_columns}
        self._populate_prioritized_combo(self._cb_col_a, self._typed_columns, "numeric")
        self._populate_prioritized_combo(self._cb_col_b, self._typed_columns, "numeric")
        self._populate_prioritized_combo(self._cb_date_col, self._typed_columns, "temporal")
        self._populate_prioritized_combo(self._cb_cond_col, self._typed_columns, None)
        self._populate_prioritized_combo(self._cb_cond2_col, self._typed_columns, None)
        self._populate_prioritized_combo(
            self._cb_ins_col, self._typed_columns, None, placeholder="— Insert column —"
        )
        self._refresh_list()
        self._update_guided_preview()

    def _collect_typed_columns(self) -> List[tuple[str, str, str]]:
        """Collect ``(display_label, formula_token, kind)`` from active model or df."""
        out: List[tuple[str, str, str]] = []
        model = getattr(self.bridge, "data_model", None)
        if model is not None and getattr(model, "tables", None):
            for tname, meta in model.tables.items():
                tlabel = model.display_name_for_table(tname) if hasattr(model, "display_name_for_table") else tname
                schema: Dict[str, Any] = {}
                try:
                    fr = model.get_frame(tname) if hasattr(model, "get_frame") else None
                    if fr is not None and hasattr(fr, "schema"):
                        schema = dict(fr.schema)
                except Exception:
                    schema = {}
                for col in (meta.columns or []):
                    _t_safe = bool(tname) and all(ch.isalnum() or ch == "_" for ch in tname) and not tname[0].isdigit()
                    _c_safe = bool(col) and all(ch.isalnum() or ch == "_" for ch in col) and not col[0].isdigit()
                    tok = f"{tname}.{col}" if (_t_safe and _c_safe) else f"`{tname}`.`{col}`"
                    kind = self._classify_dtype(schema.get(col), str(col))
                    out.append((f"{tlabel} › {col}", tok, kind))
            return out
        df = getattr(self.bridge, "df", None)
        if df is not None and hasattr(df, "columns"):
            schema = dict(getattr(df, "schema", {}) or {})
            for col in df.columns:
                c = str(col)
                _c_safe = bool(c) and all(ch.isalnum() or ch == "_" for ch in c) and not c[0].isdigit()
                tok = c if _c_safe else f"`{c}`"
                kind = self._classify_dtype(schema.get(c), c)
                out.append((c, tok, kind))
        return out

    def _collect_columns(self) -> List[tuple[str, str]]:
        """Collect ``(display_label, formula_token)`` pairs from active model or df."""
        return [(d, t) for d, t, _k in self._collect_typed_columns()]

    def _refresh_list(self) -> None:
        catalog = getattr(self.bridge, "semantic_catalog", None)
        metrics = catalog.list_metrics() if catalog is not None else []

        self._list.blockSignals(True)
        self._list.clear()
        for m in metrics:
            grain_tag = f"  [{m.grain_table}]" if m.grain_table else ""
            item = QListWidgetItem(f"{m.name}{grain_tag}\n    {m.formula[:60]}")
            item.setData(Qt.UserRole, m.id)
            self._list.addItem(item)
            if m.id == self._editing_id:
                self._list.setCurrentItem(item)
        self._list.blockSignals(False)

        for cb, ph in (
            (self._cb_ins_metric, "— Insert metric —"),
            (self._cb_base_metric, None),
            (self._cb_metric_b, None),
        ):
            prev = cb.currentData()
            cb.blockSignals(True)
            cb.clear()
            if ph:
                cb.addItem(ph, "")
            for m in metrics:
                cb.addItem(f"[{m.name}]", f"[{m.name}]")
            if prev:
                idx = cb.findData(prev)
                if idx >= 0:
                    cb.setCurrentIndex(idx)
            cb.blockSignals(False)

    # ── Guided Builder Helpers ────────────────────────────────────────────

    def _format_condition_literal(self, col_tok: str, raw_val: str) -> str:
        """Quote condition literals using the column's actual Polars dtype."""
        cv = (raw_val or "").strip()
        if not cv:
            return ""
        if (cv.startswith('"') and cv.endswith('"') and len(cv) >= 2) or (
            cv.startswith("'") and cv.endswith("'") and len(cv) >= 2
        ):
            inner = cv[1:-1].replace("\\", "\\\\").replace('"', '\\"')
            return f'"{inner}"'
        col_kind = self._col_kind_map.get(col_tok, "other")
        if col_kind == "numeric":
            try:
                num = float(cv)
                if math.isfinite(num):
                    return cv
            except ValueError:
                pass
        escaped = cv.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    def _sync_guided_fields(self) -> None:
        base_agg = str(self._cb_base_agg.currentData() or "SUM")
        mod = str(self._cb_modifier.currentData() or "none")
        agg_b = str(self._cb_agg_b.currentData() or "SUM")

        use_base_metric = base_agg == "METRIC"
        use_base_col = base_agg not in {"COUNT_ROWS", "METRIC"}
        self._lbl_col_a.setVisible(use_base_col)
        self._cb_col_a.setVisible(use_base_col)
        self._lbl_base_metric.setVisible(use_base_metric)
        self._cb_base_metric.setVisible(use_base_metric)

        show_f1 = self._chk_filter.isChecked()
        show_f2 = show_f1 and self._chk_filter2.isChecked()
        self._lbl_cond1.setVisible(show_f1)
        self._cond1_wrap.setVisible(show_f1)
        self._chk_filter2.setVisible(show_f1)
        self._lbl_cond2.setVisible(show_f2)
        self._cond2_wrap.setVisible(show_f2)

        needs_denom = mod in {"ratio", "pct_ratio"}
        needs_date = mod in {"ytd", "qtd", "mtd", "prev_year", "yoy_pct", "rolling_avg", "rolling_sum"}
        needs_periods = mod in {"rolling_avg", "rolling_sum"}

        self._lbl_denom.setVisible(needs_denom)
        self._denom_wrap.setVisible(needs_denom)
        self._cb_col_b.setVisible(needs_denom and agg_b not in {"COUNT_ROWS", "METRIC"})
        self._cb_metric_b.setVisible(needs_denom and agg_b == "METRIC")

        self._lbl_date_col.setVisible(needs_date)
        self._cb_date_col.setVisible(needs_date)
        self._lbl_periods.setVisible(needs_periods)
        self._sp_periods.setVisible(needs_periods)
        if mod in _MODIFIER_TOOLTIPS:
            self._cb_modifier.setToolTip(_MODIFIER_TOOLTIPS[mod])
        self._update_guided_preview()

    def _compose_guided_formula(self) -> tuple[str, str]:
        """Compose ``(formula, suggested_format)`` from the current Guided Builder controls."""
        base_agg = str(self._cb_base_agg.currentData() or "SUM")
        mod = str(self._cb_modifier.currentData() or "none")
        suggested_fmt = "auto"

        # 1. Base expression
        if base_agg == "COUNT_ROWS":
            base_expr = "COUNT_ROWS()"
            suggested_fmt = "integer"
        elif base_agg == "METRIC":
            base_expr = str(self._cb_base_metric.currentData() or "").strip()
        else:
            col_a = str(self._cb_col_a.currentData() or "").strip()
            base_expr = f"{base_agg}({col_a})" if col_a else ""
            if base_agg in {"COUNT", "COUNT_DISTINCT"}:
                suggested_fmt = "integer"
        if not base_expr:
            return "", suggested_fmt

        # 2. Optional WHERE filter(s)
        conds: List[str] = []
        if self._chk_filter.isChecked():
            c1_col = str(self._cb_cond_col.currentData() or "").strip()
            c1_op = self._cb_cond_op.currentText().strip() or "=="
            c1_lit = self._format_condition_literal(c1_col, self._le_cond_val.text())
            if c1_col and c1_lit:
                conds.append(f"{c1_col} {c1_op} {c1_lit}")
            if self._chk_filter2.isChecked():
                c2_col = str(self._cb_cond2_col.currentData() or "").strip()
                c2_op = self._cb_cond2_op.currentText().strip() or "=="
                c2_lit = self._format_condition_literal(c2_col, self._le_cond2_val.text())
                if c2_col and c2_lit:
                    conds.append(f"{c2_col} {c2_op} {c2_lit}")
        if conds:
            base_expr = f"CALCULATE({base_expr}, {', '.join(conds)})"

        # 3. Optional comparison / time intelligence modifier
        if mod == "none":
            return base_expr, suggested_fmt
        if mod in {"ratio", "pct_ratio"}:
            agg_b = str(self._cb_agg_b.currentData() or "SUM")
            if agg_b == "COUNT_ROWS":
                denom_expr = "COUNT_ROWS()"
            elif agg_b == "METRIC":
                denom_expr = str(self._cb_metric_b.currentData() or "").strip()
            else:
                col_b = str(self._cb_col_b.currentData() or "").strip()
                denom_expr = f"{agg_b}({col_b})" if col_b else ""
            if not denom_expr:
                return "", suggested_fmt
            return f"DIVIDE({base_expr}, {denom_expr})", ("percent" if mod == "pct_ratio" else "number")
        if mod == "pct_rows":
            return f"DIVIDE({base_expr}, COUNT_ROWS())", "percent"
        if mod == "pct_of_total":
            return f"DIVIDE({base_expr}, ALL({base_expr}))", "percent"
        if mod == "pct_of_selected":
            return f"DIVIDE({base_expr}, ALLSELECTED({base_expr}))", "percent"

        dt = str(self._cb_date_col.currentData() or "").strip()
        if mod == "ytd":
            return (f"YTD({base_expr}, {dt})" if dt else f"YTD({base_expr})"), suggested_fmt
        if mod == "qtd":
            return (f"QTD({base_expr}, {dt})" if dt else f"QTD({base_expr})"), suggested_fmt
        if mod == "mtd":
            return (f"MTD({base_expr}, {dt})" if dt else f"MTD({base_expr})"), suggested_fmt
        if mod == "prev_year":
            return (f"PREVIOUS_YEAR({base_expr}, {dt})" if dt else f"PREVIOUS_YEAR({base_expr})"), suggested_fmt
        if mod == "yoy_pct":
            py = f"PREVIOUS_YEAR({base_expr}, {dt})" if dt else f"PREVIOUS_YEAR({base_expr})"
            return f"DIVIDE({base_expr} - {py}, {py})", "percent"
        if mod in {"rolling_avg", "rolling_sum"}:
            if not dt:
                return "", suggested_fmt
            fn = "ROLLING_AVG" if mod == "rolling_avg" else "ROLLING_SUM"
            days = int(self._sp_periods.value())
            return f"{fn}({base_expr}, {dt}, {days})", suggested_fmt
        return base_expr, suggested_fmt

    def _update_guided_preview(self) -> None:
        formula, _fmt = self._compose_guided_formula()
        if formula:
            self._lbl_guided_formula.setText(formula)
        else:
            self._lbl_guided_formula.setText("(Select required column / metric / date column above)")

    def _apply_guided_template(self) -> None:
        formula, suggested_fmt = self._compose_guided_formula()
        if not formula:
            self._lbl_preview.setText("Select the required column, metric, or date column in Guided Builder first.")
            return

        existing = self._txt_formula.toPlainText().strip()
        if existing and existing != formula:
            reply = QMessageBox.question(
                self,
                "Replace Formula",
                "Replace the existing formula in the Formula Editor with the Guided Builder formula?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if reply != QMessageBox.Yes:
                return

        self._txt_formula.setPlainText(formula)
        idx = self._cb_fmt.findData(suggested_fmt)
        if idx >= 0:
            self._cb_fmt.setCurrentIndex(idx)
        # Keep the fx toolbar insert pickers on their clear placeholder labels so they never look like a wrong column
        self._cb_ins_col.setCurrentIndex(0)
        self._cb_ins_metric.setCurrentIndex(0)
        self._cb_ins_fn.setCurrentIndex(0)
        self._mode_tabs.setCurrentIndex(1)
        self._on_preview()

    def _insert_text(self, text: str, cursor_back: int = 0) -> None:
        if not text:
            return
        cursor = self._txt_formula.textCursor()
        cursor.insertText(text)
        if cursor_back > 0:
            cursor.movePosition(QTextCursor.MoveOperation.Left, QTextCursor.MoveMode.MoveAnchor, cursor_back)
            self._txt_formula.setTextCursor(cursor)
        self._txt_formula.setFocus()

    def _insert_column_token(self) -> None:
        tok = str(self._cb_ins_col.currentData() or "")
        if not tok:
            return
        self._insert_text(tok)
        self._cb_ins_col.setCurrentIndex(0)

    def _insert_metric_token(self) -> None:
        tok = str(self._cb_ins_metric.currentData() or "")
        if not tok:
            return
        self._insert_text(tok)
        self._cb_ins_metric.setCurrentIndex(0)

    def _insert_fn_token(self) -> None:
        fn = str(self._cb_ins_fn.currentData() or "")
        if not fn:
            return
        # Place cursor inside opening paren so the user can type arguments immediately
        open_idx = fn.find("(")
        back = (len(fn) - open_idx - 1) if open_idx >= 0 else 0
        self._insert_text(fn, cursor_back=back)
        self._cb_ins_fn.setCurrentIndex(0)

    # ── CRUD & Live Validation ────────────────────────────────────────────

    def _mark_dirty(self, *_args) -> None:
        if not self._loading_metric:
            self._is_dirty = True

    def _confirm_discard_unsaved(self) -> bool:
        if not self._is_dirty:
            return True
        reply = QMessageBox.question(
            self,
            "Unsaved Changes",
            "You have unsaved changes to the current metric. Discard them?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return reply == QMessageBox.Yes

    def _on_new_metric(self) -> None:
        if not self._confirm_discard_unsaved():
            return
        self._loading_metric = True
        try:
            self._editing_id = ""
            self._list.blockSignals(True)
            self._list.clearSelection()
            self._list.setCurrentRow(-1)
            self._list.blockSignals(False)
            self._le_name.clear()
            self._le_desc.clear()
            self._txt_formula.clear()
            self._cb_fmt.setCurrentIndex(0)
            self._cb_unit.setCurrentIndex(0)
            self._sp_decimals.setValue(-1)
            self._le_prefix.clear()
            self._le_suffix.clear()
            self._lbl_preview.setText("Ready to create a new metric.")
        finally:
            self._loading_metric = False
            self._is_dirty = False
        self._le_name.setFocus()

    def _on_select_metric(self, current: Optional[QListWidgetItem], prev: Optional[QListWidgetItem]) -> None:
        if current is None or current is prev:
            return
        if not self._confirm_discard_unsaved():
            self._list.blockSignals(True)
            self._list.setCurrentItem(prev)
            self._list.blockSignals(False)
            return
        mid = str(current.data(Qt.UserRole) or "")
        catalog = getattr(self.bridge, "semantic_catalog", None)
        m = catalog.get_metric(mid) if catalog is not None else None
        if m is None:
            return
        self._loading_metric = True
        try:
            self._editing_id = m.id
            self._le_name.setText(m.name)
            self._le_desc.setText(m.description)
            self._txt_formula.setPlainText(m.formula)
            norm_fmt = m.normalized_format_type() if hasattr(m, "normalized_format_type") else m.number_format
            norm_unit = m.normalized_units() if hasattr(m, "normalized_units") else m.unit
            for cb, val in ((self._cb_fmt, norm_fmt), (self._cb_unit, norm_unit)):
                idx = cb.findData(val)
                if idx >= 0:
                    cb.setCurrentIndex(idx)
            raw_dec = m.normalized_decimals() if hasattr(m, "normalized_decimals") else m.decimals
            self._sp_decimals.setValue(-1 if raw_dec == "auto" else int(raw_dec))
            self._le_prefix.setText(m.prefix)
            self._le_suffix.setText(m.suffix)
            self._cb_ins_col.setCurrentIndex(0)
            self._cb_ins_metric.setCurrentIndex(0)
            self._cb_ins_fn.setCurrentIndex(0)
            self._mode_tabs.setCurrentIndex(1)
        finally:
            self._loading_metric = False
            self._is_dirty = False
        self._on_preview()

    def _on_duplicate_metric(self) -> None:
        item = self._list.currentItem()
        if item is None:
            return
        mid = str(item.data(Qt.UserRole) or "")
        catalog = getattr(self.bridge, "semantic_catalog", None)
        m = catalog.get_metric(mid) if catalog is not None else None
        if m is None:
            return
        clone = MetricSpec(
            name=f"{m.name} (Copy)",
            formula=m.formula,
            description=m.description,
            number_format=m.number_format,
            decimals=m.decimals,
            unit=m.unit,
            prefix=m.prefix,
            suffix=m.suffix,
            grain_table=m.grain_table,
            folder=m.folder,
        )
        catalog.add_metric(clone)
        self._editing_id = clone.id
        self.bridge.notify_semantic_catalog_changed()
        self.metric_changed.emit(f"Duplicated metric '{clone.name}'")

    def _on_delete_metric(self) -> None:
        item = self._list.currentItem()
        if item is None:
            return
        mid = str(item.data(Qt.UserRole) or "")
        catalog = getattr(self.bridge, "semantic_catalog", None)
        m = catalog.get_metric(mid) if catalog is not None else None
        if m is None:
            return
        warnings_list: List[str] = []
        ref_pat = re.compile(r"\[" + re.escape(m.name) + r"\]", re.IGNORECASE)
        dep_metrics = [
            other.name
            for other in catalog.list_metrics()
            if other.id != mid and ref_pat.search(other.formula or "")
        ]
        if dep_metrics:
            warnings_list.append("Dependent metric(s): " + ", ".join(dep_metrics[:5]))
        if hasattr(self.bridge, "get"):
            kpis = list(self.bridge.get("kpis", []) or [])
            dep_kpis = [
                str(k.get("title") or k.get("label") or "KPI")
                for k in kpis
                if isinstance(k, dict)
                and (
                    str(k.get("metric_id") or "") == mid
                    or str((k.get("_recipe") or {}).get("metric_id") or "") == mid
                )
            ]
            if dep_kpis:
                warnings_list.append("KPI card(s): " + ", ".join(dep_kpis[:5]))
            charts = list(self.bridge.get("charts", []) or [])
            dep_charts: List[str] = []
            for entry in charts:
                if isinstance(entry, (list, tuple)) and len(entry) >= 3:
                    c_title = str(entry[1] or "Chart")
                    if mid in str(entry[2]):
                        dep_charts.append(c_title)
            if dep_charts:
                warnings_list.append("Chart(s): " + ", ".join(dep_charts[:5]))

        msg = f"Delete reusable metric '{m.name}'?"
        if warnings_list:
            msg += "\n\nWarning — this metric is currently referenced by:\n• " + "\n• ".join(warnings_list)
            msg += "\n\nDeleting it may break those definitions."
        reply = QMessageBox.question(
            self,
            "Delete Metric",
            msg,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        catalog.remove_metric(mid)
        self._editing_id = ""
        self._is_dirty = False
        self._on_new_metric()
        self.bridge.notify_semantic_catalog_changed()
        self.metric_changed.emit(f"Deleted metric '{m.name}'")

    def _on_export_pack(self) -> None:
        catalog = getattr(self.bridge, "semantic_catalog", None)
        if catalog is None or catalog.is_empty():
            QMessageBox.information(self, "Export Metrics Pack", "Define at least one metric before exporting.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Semantic Metrics Pack",
            "metrics_pack.lysemantic.json",
            "Lytrize Semantic Pack (*.lysemantic.json);;JSON Files (*.json)",
        )
        if not path:
            return
        try:
            catalog.export_pack_file(path)
            self.metric_changed.emit(f"Exported {len(catalog)} metric(s) to {Path(path).name}")
        except Exception as exc:
            QMessageBox.warning(self, "Export Failed", str(exc))

    def _on_import_pack(self) -> None:
        catalog = getattr(self.bridge, "semantic_catalog", None)
        if catalog is None:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import Semantic Metrics Pack",
            "",
            "Lytrize Semantic Pack (*.lysemantic.json *.json);;All Files (*)",
        )
        if not path:
            return
        try:
            count, warnings = catalog.import_pack_file(path, merge=True)
            self.bridge.notify_semantic_catalog_changed()
            self._refresh_list()
            note = f" ({len(warnings)} skipped)" if warnings else ""
            self.metric_changed.emit(f"Imported {count} metric(s){note}")
        except Exception as exc:
            QMessageBox.warning(self, "Import Failed", str(exc))

    def _build_draft_spec(self) -> MetricSpec:
        name = self._le_name.text().strip() or "Untitled Metric"
        formula = self._txt_formula.toPlainText().strip()
        kwargs: Dict[str, Any] = {
            "name": name,
            "formula": formula,
            "description": self._le_desc.text().strip(),
            "number_format": str(self._cb_fmt.currentData() or "auto"),
            "decimals": "auto" if self._sp_decimals.value() < 0 else int(self._sp_decimals.value()),
            "unit": str(self._cb_unit.currentData() or "auto"),
            "prefix": self._le_prefix.text(),
            "suffix": self._le_suffix.text(),
        }
        if self._editing_id:
            kwargs["id"] = self._editing_id
        return MetricSpec(**kwargs)

    def _schema_info(self):
        model = getattr(self.bridge, "data_model", None)
        if model is not None and getattr(model, "tables", None):
            table_cols = {t: list(meta.columns or []) for t, meta in model.tables.items()}
            aliases = {
                meta.display_name: t
                for t, meta in model.tables.items()
                if (getattr(meta, "display_name", "") or "").strip()
            }
            return table_cols, model.default_table, aliases
        df = getattr(self.bridge, "df", None)
        cols = [str(c) for c in df.columns] if df is not None and hasattr(df, "columns") else []
        return {"__default__": cols}, "__default__", {}

    def _detach_preview_worker(self) -> None:
        w = self._preview_worker
        self._preview_worker = None
        if w is None:
            return
        try:
            w.finished_ok.disconnect()
            w.finished_err.disconnect()
        except Exception:
            pass
        if w.isRunning():
            self._retired_workers.append(w)
            w.finished.connect(lambda _w=w: self._retired_workers.remove(_w) if _w in self._retired_workers else None)

    def _compile_draft(self) -> Optional[tuple[MetricSpec, str, str]]:
        draft = self._build_draft_spec()
        if not draft.formula:
            self._lbl_preview.setText("Enter a formula to validate and preview.")
            return None
        catalog = getattr(self.bridge, "semantic_catalog", None)
        table_cols, default_table, aliases = self._schema_info()
        try:
            compiled = compile_metric(
                draft.formula,
                catalog=catalog,
                table_columns=table_cols,
                default_table=default_table,
                table_aliases=aliases,
                metric_id=draft.id,
                metric_name=draft.name,
            )
        except MetricCompileError as exc:
            self._lbl_preview.setText(f"⚠️ Formula error: {exc}")
            return None

        grains = sorted(compiled.grain_tables - {"__default__"})
        draft.grain_table = grains[0] if len(grains) == 1 else ""
        grain_str = ", ".join(grains) if grains else "Single Table"
        deps_str = (
            f" · Depends on: {', '.join(compiled.referenced_metrics)}"
            if compiled.referenced_metrics
            else ""
        )
        return draft, grain_str, deps_str

    def _on_preview(self) -> Optional[MetricSpec]:
        res = self._compile_draft()
        if res is None:
            return None
        draft, grain_str, deps_str = res

        source = getattr(self.bridge, "data_model", None) or getattr(self.bridge, "df", None)
        if source is None:
            self._lbl_preview.setText(f"✅ Valid formula · Grain: {grain_str}{deps_str}")
            return draft

        self._detach_preview_worker()
        self._preview_seq += 1
        seq = self._preview_seq
        self._preview_meta[seq] = (draft, grain_str, deps_str)
        self._lbl_preview.setText(f"⏳ Valid syntax · Evaluating preview… · Grain: {grain_str}{deps_str}")

        catalog = getattr(self.bridge, "semantic_catalog", None)
        worker = _MetricPreviewWorker(seq, source, draft.formula, catalog, self)
        worker.finished_ok.connect(self._on_preview_worker_ok)
        worker.finished_err.connect(self._on_preview_worker_err)
        self._preview_worker = worker
        worker.start()
        return draft

    def _on_preview_worker_ok(self, seq: int, val: Any) -> None:
        meta = self._preview_meta.pop(seq, None)
        if seq != self._preview_seq or meta is None:
            return
        draft, grain_str, deps_str = meta
        formatted = format_scalar(
            val,
            fmt=draft.number_format,
            decimals=draft.decimals,
            unit=draft.unit,
            prefix=draft.prefix,
            suffix=draft.suffix,
        )
        self._lbl_preview.setText(
            f"✅ Valid · Preview Value: <b>{formatted}</b> · Grain: {grain_str}{deps_str}"
        )

    def _on_preview_worker_err(self, seq: int, err: str) -> None:
        self._preview_meta.pop(seq, None)
        if seq != self._preview_seq:
            return
        self._lbl_preview.setText(f"⚠️ Valid syntax, evaluation error: {err}")

    def closeEvent(self, event) -> None:  # noqa: N802
        self._detach_preview_worker()
        super().closeEvent(event)

    def _on_save(self) -> None:
        raw_name = self._le_name.text().strip()
        if not raw_name:
            QMessageBox.warning(self, "Metric Name Required", "Please enter a name for this metric.")
            self._le_name.setFocus()
            return
        catalog = getattr(self.bridge, "semantic_catalog", None)
        if catalog is None:
            return
        name_norm = raw_name.lower()
        for existing in catalog.list_metrics():
            if existing.id != self._editing_id and (existing.name or "").strip().lower() == name_norm:
                QMessageBox.warning(
                    self,
                    "Duplicate Metric Name",
                    f"A metric named '{existing.name}' already exists. Please choose a unique name.",
                )
                self._le_name.setFocus()
                return
        res = self._compile_draft()
        if res is None:
            return
        draft, grain_str, deps_str = res
        source = getattr(self.bridge, "data_model", None) or getattr(self.bridge, "df", None)
        if source is not None:
            try:
                val = evaluate_metric_scalar(source, draft.formula, catalog=catalog)
                formatted = format_scalar(
                    val,
                    fmt=draft.number_format,
                    decimals=draft.decimals,
                    unit=draft.unit,
                    prefix=draft.prefix,
                    suffix=draft.suffix,
                )
                self._lbl_preview.setText(
                    f"✅ Valid · Preview Value: <b>{formatted}</b> · Grain: {grain_str}{deps_str}"
                )
            except Exception as exc:
                self._lbl_preview.setText(f"⚠️ Valid syntax, evaluation error: {exc}")
                return
        saved = catalog.add_metric(draft)
        self._editing_id = saved.id
        self._is_dirty = False
        self.bridge.notify_semantic_catalog_changed()
        self._refresh_list()
        self.metric_changed.emit(f"Saved metric '{saved.name}'")
