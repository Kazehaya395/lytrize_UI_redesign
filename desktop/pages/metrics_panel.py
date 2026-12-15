"""desktop/pages/metrics_panel.py -- Reusable Semantic Metrics Studio panel.

Mounted inside Data Studio alongside Column Manager so users can define,
validate, preview, and manage relationship-aware, filter-context-aware
Metrics (e.g. ``SUM(Exited) / COUNT_ROWS() * 100`` or
``DIVIDE(SUM(Sales.Revenue), SUM(Targets.Target)) * 100``) without writing
DAX or modifying raw table rows.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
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

log = logging.getLogger(__name__)

_GUIDED_TEMPLATES: List[tuple[str, str]] = [
    ("sum", "Sum of Column — SUM(col)"),
    ("avg", "Average of Column — AVG(col)"),
    ("count_distinct", "Unique Count — COUNT_DISTINCT(col)"),
    ("ratio", "Ratio — DIVIDE(SUM(A), SUM(B))"),
    ("pct_ratio", "Percentage — DIVIDE(SUM(A), SUM(B))"),
    ("pct_rows", "Rate per Row (%) — DIVIDE(SUM(A), COUNT_ROWS())"),
    ("sum_if", "Conditional Sum — SUM_IF(col, cond_col == value)"),
    ("count_if", "Conditional Count — COUNT_IF(cond_col == value)"),
    ("pct_of_total", "% of Grand Total — DIVIDE(SUM(col), ALL(SUM(col)))"),
    ("pct_of_selected", "% of Filtered Total — DIVIDE(SUM(col), ALLSELECTED(SUM(col)))"),
    ("ytd", "Year-to-Date (YTD) — YTD(SUM(col), date_col)"),
    ("qtd", "Quarter-to-Date (QTD) — QTD(SUM(col), date_col)"),
    ("prev_year", "Previous Year (PY) — PREVIOUS_YEAR(SUM(col), date_col)"),
    ("yoy_pct", "YoY Growth (%) — (Current − PY) / PY"),
    ("rolling_avg", "Rolling Average — ROLLING_AVG(SUM(col), date_col, N)"),
]

_GUIDED_TOOLTIPS: Dict[str, str] = {
    "sum": "Total of a numeric column across the active filter context.",
    "avg": "Arithmetic mean of a numeric column.",
    "count_distinct": "Count of unique non-null values (e.g. unique customers).",
    "ratio": "Safe ratio of two aggregated sums — prevents the 'average of averages' error.",
    "pct_ratio": "Safe percentage ratio formatted automatically as %.",
    "pct_rows": "Share of total rows (e.g. churn rate or conversion rate).",
    "sum_if": "Sum only rows matching a condition (e.g. Region == 'North').",
    "count_if": "Count rows matching a condition.",
    "pct_of_total": "Share of Grand Total — ignores both chart grouping and active report slicers.",
    "pct_of_selected": "Share of Filtered Total — ignores chart grouping while respecting active report slicers.",
    "ytd": "Cumulative Year-to-Date total through the latest date in context.",
    "qtd": "Cumulative Quarter-to-Date total through the latest date in context.",
    "prev_year": "Same date window shifted back exactly 1 year.",
    "yoy_pct": "Year-over-Year growth percentage comparing current period to prior year.",
    "rolling_avg": "Trailing rolling average over the selected number of days/periods.",
}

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


class MetricsPanel(QWidget):
    """Create, preview, edit, and delete reusable Semantic Metrics."""

    metric_changed = Signal(str)  # status message for Data Studio toast/header

    def __init__(self, bridge, parent=None) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self._editing_id: str = ""
        self._available_columns: List[tuple[str, str]] = []  # (display_label, formula_token)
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
        title = QLabel("<b>📐 Semantic Metrics Studio</b>")
        subtitle = QLabel(
            "Define reusable, filter-aware calculations once and use them across any chart or KPI."
        )
        subtitle.setStyleSheet("color: palette(placeholderText); font-size: 11px;")
        header.addWidget(title)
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

        # Tab 1: Guided Builder
        guided_tab = QWidget()
        g_lay = QFormLayout(guided_tab)
        g_lay.setSpacing(6)
        self._cb_template = QComboBox()
        self._cb_template.setToolTip("Pick a calculation pattern — hover any option for a quick explanation.")
        for idx_t, (key, lbl) in enumerate(_GUIDED_TEMPLATES):
            self._cb_template.addItem(lbl, key)
            if key in _GUIDED_TOOLTIPS:
                self._cb_template.setItemData(idx_t, _GUIDED_TOOLTIPS[key], Qt.ToolTipRole)
        self._cb_template.currentIndexChanged.connect(self._sync_guided_fields)

        self._cb_col_a = QComboBox()
        self._cb_col_b = QComboBox()
        self._cb_cond_col = QComboBox()
        self._le_cond_val = QLineEdit()
        self._le_cond_val.setPlaceholderText('e.g. 1 or "France"')
        self._cb_date_col = QComboBox()
        self._cb_date_col.setToolTip(
            "Date column used for YTD, QTD, Previous Year, YoY, or Rolling calculations "
            "(or leave on your Calendar Date Table column)."
        )
        self._sp_periods = QSpinBox()
        self._sp_periods.setRange(1, 3650)
        self._sp_periods.setValue(30)
        self._sp_periods.setToolTip("Number of trailing days/periods included in the rolling window.")

        self._btn_apply_guided = QPushButton("Generate Formula ↓")
        self._btn_apply_guided.setToolTip("Populate the Formula Editor and run an instant preview.")
        self._btn_apply_guided.clicked.connect(self._apply_guided_template)

        g_lay.addRow("Calculation:", self._cb_template)
        self._lbl_col_a = QLabel("Column A:")
        g_lay.addRow(self._lbl_col_a, self._cb_col_a)
        self._lbl_col_b = QLabel("Column B:")
        g_lay.addRow(self._lbl_col_b, self._cb_col_b)
        self._lbl_cond_col = QLabel("Condition Col:")
        g_lay.addRow(self._lbl_cond_col, self._cb_cond_col)
        self._lbl_cond_val = QLabel("Equals Value:")
        g_lay.addRow(self._lbl_cond_val, self._le_cond_val)
        self._lbl_date_col = QLabel("Date Column:")
        g_lay.addRow(self._lbl_date_col, self._cb_date_col)
        self._lbl_periods = QLabel("Window (days):")
        g_lay.addRow(self._lbl_periods, self._sp_periods)
        g_lay.addRow("", self._btn_apply_guided)
        self._mode_tabs.addTab(guided_tab, "✨ Guided Builder")

        # Tab 2: Formula Editor
        formula_tab = QWidget()
        f_lay = QVBoxLayout(formula_tab)
        f_lay.setSpacing(6)

        insert_row = QHBoxLayout()
        self._cb_ins_col = QComboBox()
        self._cb_ins_col.setMinimumWidth(160)
        btn_ins_col = QPushButton("+ Col")
        btn_ins_col.clicked.connect(self._insert_column_token)

        self._cb_ins_metric = QComboBox()
        self._cb_ins_metric.setMinimumWidth(130)
        btn_ins_metric = QPushButton("+ Metric")
        btn_ins_metric.clicked.connect(self._insert_metric_token)

        self._cb_ins_fn = QComboBox()
        self._cb_ins_fn.setToolTip("Choose a function to insert — hover any item for syntax & usage guidance.")
        for idx_f, fn in enumerate(_INSERT_FUNCTIONS):
            self._cb_ins_fn.addItem(fn)
            fn_key = fn.split("(", 1)[0].strip().upper()
            doc = METRIC_FUNCTION_DOCS.get(fn_key)
            if doc:
                self._cb_ins_fn.setItemData(idx_f, doc, Qt.ToolTipRole)
        btn_ins_fn = QPushButton("+ Fn")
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
            "e.g. DIVIDE(SUM(Exited), COUNT_ROWS()) * 100\n"
            "or   DIVIDE(SUM(Sales.Revenue), SUM(Targets.Target)) * 100\n"
            "or   [Net Revenue] / ALL([Net Revenue]) * 100"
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
        self._sp_decimals.setRange(0, 6)
        self._sp_decimals.setValue(2)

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
        self._btn_preview = QPushButton("▶ Validate && Preview")
        self._btn_preview.clicked.connect(self._on_preview)
        self._btn_save = QPushButton("💾 Save Metric")
        self._btn_save.setStyleSheet("font-weight: 600;")
        self._btn_save.clicked.connect(self._on_save)
        action_row.addWidget(self._btn_preview)
        action_row.addWidget(self._btn_save)
        action_row.addStretch(1)
        right_lay.addLayout(action_row)

        self._lbl_preview = QLabel("Enter a formula and click Validate & Preview.")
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

        self._sync_guided_fields()

    # ── Data Sync ─────────────────────────────────────────────────────────

    def refresh(self) -> None:
        """Reload available columns (single-table or multi-table model) and saved metrics."""
        self._available_columns = self._collect_columns()
        for cb in (self._cb_col_a, self._cb_col_b, self._cb_cond_col, self._cb_date_col, self._cb_ins_col):
            prev = cb.currentData()
            cb.blockSignals(True)
            cb.clear()
            for disp, tok in self._available_columns:
                cb.addItem(disp, tok)
            if prev:
                idx = cb.findData(prev)
                if idx >= 0:
                    cb.setCurrentIndex(idx)
            cb.blockSignals(False)
        self._refresh_list()

    def _collect_columns(self) -> List[tuple[str, str]]:
        """Collect ``(display_label, formula_token)`` pairs from active model or df."""
        out: List[tuple[str, str]] = []
        model = getattr(self.bridge, "data_model", None)
        if model is not None and getattr(model, "tables", None):
            for tname, meta in model.tables.items():
                tlabel = model.display_name_for_table(tname) if hasattr(model, "display_name_for_table") else tname
                for col in (meta.columns or []):
                    _t_safe = bool(tname) and all(ch.isalnum() or ch == "_" for ch in tname) and not tname[0].isdigit()
                    _c_safe = bool(col) and all(ch.isalnum() or ch == "_" for ch in col) and not col[0].isdigit()
                    tok = f"{tname}.{col}" if (_t_safe and _c_safe) else f"`{tname}`.`{col}`"
                    out.append((f"{tlabel} › {col}", tok))
            return out
        df = getattr(self.bridge, "df", None)
        if df is not None and hasattr(df, "columns"):
            for col in df.columns:
                c = str(col)
                _c_safe = bool(c) and all(ch.isalnum() or ch == "_" for ch in c) and not c[0].isdigit()
                tok = c if _c_safe else f"`{c}`"
                out.append((c, tok))
        return out

    def _refresh_list(self) -> None:
        catalog = getattr(self.bridge, "semantic_catalog", None)
        metrics = catalog.list_metrics() if catalog is not None else []

        self._list.blockSignals(True)
        self._list.clear()
        for m in metrics:
            grain_tag = f"  [{m.grain_table}]" if m.grain_table else ""
            item = QListWidgetItem(f"📐 {m.name}{grain_tag}\n    {m.formula[:60]}")
            item.setData(Qt.UserRole, m.id)
            self._list.addItem(item)
            if m.id == self._editing_id:
                self._list.setCurrentItem(item)
        self._list.blockSignals(False)

        self._cb_ins_metric.blockSignals(True)
        self._cb_ins_metric.clear()
        for m in metrics:
            self._cb_ins_metric.addItem(f"[{m.name}]", f"[{m.name}]")
        self._cb_ins_metric.blockSignals(False)

    # ── Guided Builder Helpers ────────────────────────────────────────────

    def _sync_guided_fields(self) -> None:
        key = str(self._cb_template.currentData() or "sum")
        needs_b = key in {"ratio", "pct_ratio"}
        needs_cond = key in {"sum_if", "count_if"}
        needs_date = key in {"ytd", "qtd", "prev_year", "yoy_pct", "rolling_avg"}
        needs_periods = key == "rolling_avg"
        needs_a = key != "count_if"

        self._lbl_col_a.setVisible(needs_a)
        self._cb_col_a.setVisible(needs_a)
        self._lbl_col_b.setVisible(needs_b)
        self._cb_col_b.setVisible(needs_b)
        self._lbl_cond_col.setVisible(needs_cond)
        self._cb_cond_col.setVisible(needs_cond)
        self._lbl_cond_val.setVisible(needs_cond)
        self._le_cond_val.setVisible(needs_cond)
        self._lbl_date_col.setVisible(needs_date)
        self._cb_date_col.setVisible(needs_date)
        self._lbl_periods.setVisible(needs_periods)
        self._sp_periods.setVisible(needs_periods)
        if key in _GUIDED_TOOLTIPS:
            self._cb_template.setToolTip(_GUIDED_TOOLTIPS[key])

    def _apply_guided_template(self) -> None:
        key = str(self._cb_template.currentData() or "sum")
        a = str(self._cb_col_a.currentData() or "")
        b = str(self._cb_col_b.currentData() or "")
        cc = str(self._cb_cond_col.currentData() or "")
        cv = self._le_cond_val.text().strip()
        if cv and not (cv.startswith('"') or cv.startswith("'")):
            try:
                float(cv)
            except ValueError:
                cv = f'"{cv}"'

        formula = ""
        suggested_fmt = "auto"
        if key == "sum" and a:
            formula = f"SUM({a})"
        elif key == "avg" and a:
            formula = f"AVG({a})"
        elif key == "count_distinct" and a:
            formula = f"COUNT_DISTINCT({a})"
            suggested_fmt = "integer"
        elif key == "ratio" and a and b:
            formula = f"DIVIDE(SUM({a}), SUM({b}))"
        elif key == "pct_ratio" and a and b:
            formula = f"DIVIDE(SUM({a}), SUM({b}))"
            suggested_fmt = "percent"
        elif key == "pct_rows" and a:
            formula = f"DIVIDE(SUM({a}), COUNT_ROWS())"
            suggested_fmt = "percent"
        elif key == "sum_if" and a and cc and cv:
            formula = f"SUM_IF({a}, {cc} == {cv})"
        elif key == "count_if" and cc and cv:
            formula = f"COUNT_IF({cc} == {cv})"
            suggested_fmt = "integer"
        elif key == "pct_of_total" and a:
            formula = f"DIVIDE(SUM({a}), ALL(SUM({a})))"
            suggested_fmt = "percent"
        elif key == "pct_of_selected" and a:
            formula = f"DIVIDE(SUM({a}), ALLSELECTED(SUM({a})))"
            suggested_fmt = "percent"
        elif key == "ytd" and a:
            dt = str(self._cb_date_col.currentData() or "")
            formula = f"YTD(SUM({a}), {dt})" if dt else f"YTD(SUM({a}))"
        elif key == "qtd" and a:
            dt = str(self._cb_date_col.currentData() or "")
            formula = f"QTD(SUM({a}), {dt})" if dt else f"QTD(SUM({a}))"
        elif key == "prev_year" and a:
            dt = str(self._cb_date_col.currentData() or "")
            formula = f"PREVIOUS_YEAR(SUM({a}), {dt})" if dt else f"PREVIOUS_YEAR(SUM({a}))"
        elif key == "yoy_pct" and a:
            dt = str(self._cb_date_col.currentData() or "")
            py = f"PREVIOUS_YEAR(SUM({a}), {dt})" if dt else f"PREVIOUS_YEAR(SUM({a}))"
            formula = f"DIVIDE(SUM({a}) - {py}, {py})"
            suggested_fmt = "percent"
        elif key == "rolling_avg" and a:
            dt = str(self._cb_date_col.currentData() or "")
            days = int(self._sp_periods.value())
            if dt:
                formula = f"ROLLING_AVG(SUM({a}), {dt}, {days})"

        if not formula:
            self._lbl_preview.setText("Select the required columns/value for this template first.")
            return

        self._txt_formula.setPlainText(formula)
        idx = self._cb_fmt.findData(suggested_fmt)
        if idx >= 0:
            self._cb_fmt.setCurrentIndex(idx)
        self._mode_tabs.setCurrentIndex(1)
        self._on_preview()

    def _insert_text(self, text: str) -> None:
        if not text:
            return
        cursor = self._txt_formula.textCursor()
        cursor.insertText(text)
        self._txt_formula.setFocus()

    def _insert_column_token(self) -> None:
        self._insert_text(str(self._cb_ins_col.currentData() or ""))

    def _insert_metric_token(self) -> None:
        self._insert_text(str(self._cb_ins_metric.currentData() or ""))

    def _insert_fn_token(self) -> None:
        self._insert_text(str(self._cb_ins_fn.currentText() or ""))

    # ── CRUD & Live Validation ────────────────────────────────────────────

    def _on_new_metric(self) -> None:
        self._editing_id = ""
        self._list.clearSelection()
        self._le_name.clear()
        self._le_desc.clear()
        self._txt_formula.clear()
        self._cb_fmt.setCurrentIndex(0)
        self._cb_unit.setCurrentIndex(0)
        self._sp_decimals.setValue(2)
        self._le_prefix.clear()
        self._le_suffix.clear()
        self._lbl_preview.setText("Ready to create a new metric.")
        self._le_name.setFocus()

    def _on_select_metric(self, current: Optional[QListWidgetItem], _prev) -> None:
        if current is None:
            return
        mid = str(current.data(Qt.UserRole) or "")
        catalog = getattr(self.bridge, "semantic_catalog", None)
        m = catalog.get_metric(mid) if catalog is not None else None
        if m is None:
            return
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
        self._sp_decimals.setValue(2 if raw_dec == "auto" else int(raw_dec))
        self._le_prefix.setText(m.prefix)
        self._le_suffix.setText(m.suffix)
        self._mode_tabs.setCurrentIndex(1)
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
        reply = QMessageBox.question(
            self,
            "Delete Metric",
            f"Delete reusable metric '{m.name}'?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        catalog.remove_metric(mid)
        self._editing_id = ""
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
            "decimals": int(self._sp_decimals.value()),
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

    def _on_preview(self) -> Optional[MetricSpec]:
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

        source = getattr(self.bridge, "data_model", None) or getattr(self.bridge, "df", None)
        if source is None:
            self._lbl_preview.setText(f"✅ Valid formula · Grain: {grain_str}{deps_str}")
            return draft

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
            return None
        return draft

    def _on_save(self) -> None:
        if not self._le_name.text().strip():
            QMessageBox.warning(self, "Metric Name Required", "Please enter a name for this metric.")
            self._le_name.setFocus()
            return
        draft = self._on_preview()
        if draft is None:
            return
        catalog = getattr(self.bridge, "semantic_catalog", None)
        if catalog is None:
            return
        saved = catalog.add_metric(draft)
        self._editing_id = saved.id
        self.bridge.notify_semantic_catalog_changed()
        self._refresh_list()
        self.metric_changed.emit(f"Saved metric '{saved.name}'")
