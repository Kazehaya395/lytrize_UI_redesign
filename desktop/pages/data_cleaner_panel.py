"""desktop/pages/data_cleaner_panel.py -- Data cleaning and validation widget.

Replaces the Streamlit ``show_data_cleaner()`` with a native Qt panel that:
  - Text Clean: strip, case, remove HTML/unicode/special chars
  - Find & Replace: with regex support and live preview
  - Validate: regex pattern validation with pass/fail metrics
  - String Ops: trim, pad, substring, split, concatenate, regex extract
  - Numeric Clean: clamp, IQR outlier fill, round, min-max, z-score, fill NaN
"""

from __future__ import annotations

import logging
import re
from typing import Optional

import numpy as np
import polars as pl
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QListWidget, QListWidgetItem, QComboBox, QLineEdit, QMessageBox,
    QTabWidget, QCheckBox, QSpinBox, QDoubleSpinBox, QRadioButton,
    QButtonGroup, QTableWidget, QTableWidgetItem, QHeaderView,
    QProgressBar, QFrame, QGroupBox, QGridLayout,
)

from services.transform_service import (
    text_clean_preview, find_replace_preview,
    validate_column, validate_replace_failures_with_nan, validate_flag_column,
    numeric_clean, apply_column_update, VALIDATION_PATTERNS,
)
from desktop.workers import TransformWorker
from desktop.widgets.table_index_header import auto_fit_index_header
from desktop.widgets.resizable_table import apply_table_defaults, fit_columns_to_content

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Single source of truth for String Ops display names and their option labels.
# The option-builder / preview / apply all key off these constants so a label
# typo can never desync the dynamic option widgets from the handlers again.
# ---------------------------------------------------------------------------
OP_TRIM = "Trim to fixed length"
OP_PAD = "Pad to fixed length (left / right)"
OP_SUBSTRING = "Extract substring (start, end)"
OP_SPLIT = "Split column into two (by delimiter)"
OP_CONCAT = "Concatenate two columns"
OP_REGEX_EXTRACT = "Extract with regex capture group"

# Numeric Clean display-name → backend op-key. Frontend combos show the
# human label; the backend `numeric_clean()` accepts the compact keys.
NUMERIC_CLEAN_OP_KEYS = {
    "Clamp to min/max range": "clamp",
    "Fill outliers (IQR) with median": "iqr_median",
    "Fill outliers (IQR) with mean": "iqr_mean",
    "Round to N decimal places": "round",
    "Scale to 0-1 (min-max)": "minmax",
    "Z-score standardisation": "zscore",
    "Fill NaN with median": "fillna_median",
    "Fill NaN with mean": "fillna_mean",
    "Fill NaN with custom value": "fillna_value",
}


def count_changed_values(before: pl.Series, after: pl.Series) -> int:
    """Count values that genuinely differ, treating null == null as unchanged.

    A naive ``(before != after).sum()`` counts null-vs-null pairs as changes
    (null != null is True), which inflated the "N values will change" labels
    and could enable Apply even when nothing would actually change. String
    rendering plus an explicit both-null mask keeps the count honest (Issue
    14: reliable operation reporting).
    """
    before_s = before.cast(pl.Utf8)
    after_s = after.cast(pl.Utf8)
    equal = (before_s == after_s).fill_null(False)
    both_null = before.is_null() & after.is_null()
    return int((~(equal | both_null)).sum())


# UI issue: input bars stretched across the full window width look bad on
# wide monitors ('too width & long selection bar & text bar') -- cap every
# combo / text field / spin box to a sensible width (left-aligned).
INPUT_MAX_WIDTH = 300


def cap_input_widths(widget) -> None:
    """Cap the width of every combo / text field / spin box under *widget*."""
    # PySide6 findChildren does not accept a tuple of types (PyQt-ism) --
    # query one type at a time.
    for cls in (QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox):
        for w in widget.findChildren(cls):
            w.setMaximumWidth(INPUT_MAX_WIDTH)

SIDE_PANEL_MAX_WIDTH = 440
# Preview tables must always show at least MIN_PREVIEW_ROWS rows and grow
# with the available space (header ~30px + 5 rows x ~34px each).
MIN_PREVIEW_ROWS = 5
PREVIEW_MIN_HEIGHT = 205

# Table styling handled by global _tables_qss


def make_side_panel():
    """Compact right-hand controls panel, styled like the Dtype side panel.

    Uses the Lytrize theme's card/surface colours (lighter than the page so
    the settings read as a distinct, readable card on HQ/high-DPI monitors).
    """
    frame = QFrame()
    frame.setObjectName("config_panel")
    frame.setMaximumWidth(SIDE_PANEL_MAX_WIDTH)
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(12, 12, 12, 12)
    lay.setSpacing(8)
    return frame, lay


def make_preview_table(headers):
    """Preview table: at least MIN_PREVIEW_ROWS visible rows, fills the space.

    Themed with the Lytrize accent header + tinted row-index gutter for
    high readability on HQ / high-DPI outputs.
    """
    tbl = QTableWidget()
    tbl.setColumnCount(len(headers))
    tbl.setHorizontalHeaderLabels(list(headers))
    # Readable, scrollable columns instead of Stretch (see resizable_table.py):
    # Stretch force-fit every column to viewport/N, squeezing wide datasets to
    # ~30px cells with no horizontal scrollbar.
    apply_table_defaults(tbl)
    tbl.setMinimumHeight(PREVIEW_MIN_HEIGHT)
    return tbl


class DataCleanerPanel(QWidget):
    """Data cleaning panel with 5 tabs.

    Emits ``operation_applied`` when a cleaning operation succeeds.
    """

    operation_applied = Signal(str)  # emits success message

    def __init__(self, bridge, parent=None) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self._df: Optional[pl.DataFrame] = None
        self._preview_df: Optional[pl.DataFrame] = None
        self._apply_states = {
            "text": False, "find": False, "validate": False,
            "string": False, "numeric": False,
        }

        self._build_ui()
        self._connect_signals()
        self._worker = None

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # -- Header --
        header = QLabel("🧹 Data Cleaning & Validation")
        header.setProperty("class", "sectionTitle")
        root.addWidget(header)

        # -- Tabs --
        self.tabs = QTabWidget()
        # Tab styling handled by global _tabs_qss

        self.tab_text = QWidget()
        self._build_text_tab()
        self.tabs.addTab(self.tab_text, "🔤 Text Clean")

        self.tab_find = QWidget()
        self._build_find_tab()
        self.tabs.addTab(self.tab_find, "🔄 Find & Replace")

        self.tab_validate = QWidget()
        self._build_validate_tab()
        self.tabs.addTab(self.tab_validate, "✅ Validate")

        self.tab_string = QWidget()
        self._build_string_tab()
        self.tabs.addTab(self.tab_string, "✂️ String Ops")

        self.tab_numeric = QWidget()
        self._build_numeric_tab()
        self.tabs.addTab(self.tab_numeric, "🔢 Numeric Clean")

        root.addWidget(self.tabs, stretch=1)

        # Centered row-index gutters on every preview table, sized to the
        # rows actually displayed (the old fixed 36px was arbitrary: too
        # wide for a 10-row preview, too narrow for a 4+ digit index).
        # Re-fitted on every fill in _fill_preview_table / _show_failures.
        for tbl in (self.table_text_preview, self.table_find_preview,
                    self.table_failures, self.table_str_preview,
                    self.table_num_preview):
            auto_fit_index_header(tbl)

        # Cap input-bar widths on every static tab (see INPUT_MAX_WIDTH).
        cap_input_widths(self.tabs)

    def _build_text_tab(self) -> None:
        # Body row: preview table on the LEFT (stretch=3), compact controls
        # panel on the RIGHT -- mirrors the Dtype Transformer layout.
        layout = QHBoxLayout(self.tab_text)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self.table_text_preview = make_preview_table(["Before", "After"])
        layout.addWidget(self.table_text_preview, 3)

        side, side_layout = make_side_panel()
        layout.addWidget(side)

        side_layout.addWidget(QLabel("Column to clean:"))
        self.cmb_text_col = QComboBox()
        side_layout.addWidget(self.cmb_text_col)

        ops_group = QGroupBox("Select operations to apply (applied in order):")
        ops_grid = QGridLayout(ops_group)
        ops_grid.setHorizontalSpacing(10)
        ops_grid.setVerticalSpacing(4)
        self.chk_strip = QCheckBox("Strip whitespace")
        self.chk_strip.setChecked(True)
        self.chk_lower = QCheckBox("Lowercase")
        self.chk_upper = QCheckBox("Uppercase")
        self.chk_title = QCheckBox("Title Case")
        self.chk_rmspec = QCheckBox("Remove special chars")
        self.chk_alphanum = QCheckBox("Alphanumeric only")
        self.chk_rmdigits = QCheckBox("Remove digits")
        self.chk_rmspaces = QCheckBox("Collapse spaces")
        self.chk_rmhtml = QCheckBox("Strip HTML tags")
        self.chk_unicode = QCheckBox("Normalise unicode")
        self.chk_rmnl = QCheckBox("Remove newlines")
        self.chk_emptyna = QCheckBox("Empty → NaN")
        checks = [
            self.chk_strip, self.chk_lower, self.chk_upper,
            self.chk_title, self.chk_rmspec, self.chk_alphanum,
            self.chk_rmdigits, self.chk_rmspaces, self.chk_rmhtml,
            self.chk_unicode, self.chk_rmnl, self.chk_emptyna,
        ]
        for i, chk in enumerate(checks):
            ops_grid.addWidget(chk, i // 2, i % 2)
        ops_grid.setColumnStretch(0, 1)
        ops_grid.setColumnStretch(1, 1)
        side_layout.addWidget(ops_group)

        self.lbl_text_preview = QLabel("")
        self.lbl_text_preview.setWordWrap(True)
        self.lbl_text_preview.setProperty("class", "muted")
        side_layout.addWidget(self.lbl_text_preview)
        side_layout.addStretch(1)

        btn_row = QHBoxLayout()
        self.btn_text_preview = QPushButton("🔎 Preview")
        self.btn_text_apply = QPushButton("✅ Apply Text Clean")
        self.btn_text_apply.setEnabled(False)
        btn_row.addWidget(self.btn_text_preview)
        btn_row.addWidget(self.btn_text_apply)
        side_layout.addLayout(btn_row)

        self.btn_text_preview.clicked.connect(self._on_text_preview)
        self.btn_text_apply.clicked.connect(self._on_text_apply)

    def _build_find_tab(self) -> None:
        layout = QHBoxLayout(self.tab_find)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self.table_find_preview = make_preview_table(["Before", "After"])
        layout.addWidget(self.table_find_preview, 3)

        side, side_layout = make_side_panel()
        layout.addWidget(side)

        side_layout.addWidget(QLabel("Column:"))
        self.cmb_find_col = QComboBox()
        side_layout.addWidget(self.cmb_find_col)

        side_layout.addWidget(QLabel("Find:"))
        self.txt_find = QLineEdit()
        self.txt_find.setPlaceholderText("e.g. N/A  or  ^\\\\d+$")
        side_layout.addWidget(self.txt_find)

        side_layout.addWidget(QLabel("Replace with:"))
        self.txt_replace = QLineEdit()
        self.txt_replace.setPlaceholderText("Leave blank to delete")
        side_layout.addWidget(self.txt_replace)

        opts_row = QHBoxLayout()
        self.chk_find_regex = QCheckBox("Use regex")
        self.chk_find_ci = QCheckBox("Case-insensitive")
        opts_row.addWidget(self.chk_find_regex)
        opts_row.addWidget(self.chk_find_ci)
        side_layout.addLayout(opts_row)

        self.lbl_find_preview = QLabel("")
        self.lbl_find_preview.setWordWrap(True)
        self.lbl_find_preview.setProperty("class", "muted")
        side_layout.addWidget(self.lbl_find_preview)
        side_layout.addStretch(1)

        btn_row = QHBoxLayout()
        self.btn_find_preview = QPushButton("🔎 Preview")
        self.btn_find_apply = QPushButton("✅ Apply Find & Replace")
        self.btn_find_apply.setEnabled(False)
        btn_row.addWidget(self.btn_find_preview)
        btn_row.addWidget(self.btn_find_apply)
        side_layout.addLayout(btn_row)

        self.txt_find.textChanged.connect(
            lambda text: self.btn_find_apply.setEnabled(bool(text.strip()))
        )
        self.btn_find_preview.clicked.connect(self._on_find_preview)
        self.btn_find_apply.clicked.connect(self._on_find_apply)

    def _build_validate_tab(self) -> None:
        layout = QHBoxLayout(self.tab_validate)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self.table_failures = make_preview_table(["Failing Values"])
        layout.addWidget(self.table_failures, 3)

        side, side_layout = make_side_panel()
        layout.addWidget(side)

        side_layout.addWidget(QLabel("Column to validate:"))
        self.cmb_val_col = QComboBox()
        side_layout.addWidget(self.cmb_val_col)

        side_layout.addWidget(QLabel("Validation rule:"))
        self.cmb_val_pattern = QComboBox()
        # Mirrors backend/services/transform_service.VALIDATION_PATTERNS
        # (single source of truth) so new rules appear automatically.
        self.cmb_val_pattern.addItems(
            list(VALIDATION_PATTERNS.keys()) + ["Custom regex…"]
        )
        side_layout.addWidget(self.cmb_val_pattern)

        self.txt_val_custom = QLineEdit()
        self.txt_val_custom.setPlaceholderText(r"e.g. ^\\d{4}-\\d{2}-\\d{2}$")
        self.txt_val_custom.setVisible(False)
        side_layout.addWidget(self.txt_val_custom)

        self.cmb_val_pattern.currentTextChanged.connect(
            lambda text: self.txt_val_custom.setVisible(text == "Custom regex…")
        )

        metrics_row = QHBoxLayout()
        self.lbl_pass = QLabel("✅ Pass: 0")
        self.lbl_fail = QLabel("❌ Fail: 0")
        self.lbl_null = QLabel("⬜ Null: 0")
        for lbl in (self.lbl_pass, self.lbl_fail, self.lbl_null):
            lbl.setProperty("class", "cardSub")
            metrics_row.addWidget(lbl)
        side_layout.addLayout(metrics_row)

        side_layout.addWidget(QLabel("Action on failing rows:"))
        self.rb_val_none = QRadioButton("None — just report")
        self.rb_val_none.setChecked(True)
        self.rb_val_nan = QRadioButton("Replace failing values with NaN")
        self.rb_val_flag = QRadioButton("Flag: add boolean column _valid_<col>")
        for rb in (self.rb_val_none, self.rb_val_nan, self.rb_val_flag):
            # Radio styling handled by global QSS
            side_layout.addWidget(rb)
        side_layout.addStretch(1)

        btn_row = QHBoxLayout()
        self.btn_val_apply = QPushButton("✅ Apply Validation")
        self.btn_val_apply.setEnabled(False)
        btn_row.addWidget(self.btn_val_apply)
        side_layout.addLayout(btn_row)

        self.btn_val_apply.clicked.connect(self._on_val_apply)
        self.cmb_val_col.currentTextChanged.connect(self._on_validate_col_changed)
        self.cmb_val_pattern.currentTextChanged.connect(self._on_validate_pattern_changed)
        self.txt_val_custom.textChanged.connect(lambda _t: self._run_validation())

    def _build_string_tab(self) -> None:
        layout = QHBoxLayout(self.tab_string)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self.table_str_preview = make_preview_table(["Before", "After"])
        layout.addWidget(self.table_str_preview, 3)

        side, side_layout = make_side_panel()
        layout.addWidget(side)

        side_layout.addWidget(QLabel("Operation:"))
        self.cmb_str_op = QComboBox()
        self.cmb_str_op.addItems([
            OP_TRIM,
            OP_PAD,
            OP_SUBSTRING,
            OP_SPLIT,
            OP_CONCAT,
            OP_REGEX_EXTRACT,
        ])
        side_layout.addWidget(self.cmb_str_op)

        side_layout.addWidget(QLabel("Source column:"))
        self.cmb_str_col = QComboBox()
        side_layout.addWidget(self.cmb_str_col)

        # Dynamic options (rebuilt by _on_str_op_changed)
        self.str_options = QWidget()
        self.str_options_layout = QVBoxLayout(self.str_options)
        side_layout.addWidget(self.str_options)

        self.lbl_str_preview = QLabel("")
        self.lbl_str_preview.setWordWrap(True)
        self.lbl_str_preview.setProperty("class", "muted")
        side_layout.addWidget(self.lbl_str_preview)
        side_layout.addStretch(1)

        btn_row = QHBoxLayout()
        self.btn_str_preview = QPushButton("🔎 Preview")
        self.btn_str_apply = QPushButton("✅ Apply")
        self.btn_str_apply.setEnabled(False)
        btn_row.addWidget(self.btn_str_preview)
        btn_row.addWidget(self.btn_str_apply)
        side_layout.addLayout(btn_row)

        self.cmb_str_op.currentTextChanged.connect(self._on_str_op_changed)
        self.btn_str_preview.clicked.connect(self._on_str_preview)
        self.btn_str_apply.clicked.connect(self._on_str_apply)
        self._on_str_op_changed(self.cmb_str_op.currentText())

    def _build_numeric_tab(self) -> None:
        layout = QHBoxLayout(self.tab_numeric)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self.table_num_preview = make_preview_table(["Before", "After"])
        layout.addWidget(self.table_num_preview, 3)

        side, side_layout = make_side_panel()
        layout.addWidget(side)

        side_layout.addWidget(QLabel("Column:"))
        self.cmb_num_col = QComboBox()
        side_layout.addWidget(self.cmb_num_col)

        side_layout.addWidget(QLabel("Operation:"))
        self.cmb_num_op = QComboBox()
        self.cmb_num_op.addItems([
            "Clamp to min/max range",
            "Fill outliers (IQR) with median",
            "Fill outliers (IQR) with mean",
            "Round to N decimal places",
            "Scale to 0-1 (min-max)",
            "Z-score standardisation",
            "Fill NaN with median",
            "Fill NaN with mean",
            "Fill NaN with custom value",
        ])
        side_layout.addWidget(self.cmb_num_op)

        # Dynamic options (rebuilt by _on_num_op_changed)
        self.num_options = QWidget()
        self.num_options_layout = QVBoxLayout(self.num_options)
        side_layout.addWidget(self.num_options)

        self.lbl_num_preview = QLabel("")
        self.lbl_num_preview.setWordWrap(True)
        self.lbl_num_preview.setProperty("class", "muted")
        side_layout.addWidget(self.lbl_num_preview)
        side_layout.addStretch(1)

        btn_row = QHBoxLayout()
        self.btn_num_preview = QPushButton("🔎 Preview")
        self.btn_num_apply = QPushButton("✅ Apply Numeric Clean")
        self.btn_num_apply.setEnabled(False)
        btn_row.addWidget(self.btn_num_preview)
        btn_row.addWidget(self.btn_num_apply)
        side_layout.addLayout(btn_row)

        self.cmb_num_op.currentTextChanged.connect(self._on_num_op_changed)
        self.btn_num_preview.clicked.connect(self._on_num_preview)
        self.btn_num_apply.clicked.connect(self._on_num_apply)
        self._on_num_op_changed(self.cmb_num_op.currentText())

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        # Changing the source column invalidates any previous preview in the
        # String Ops / Numeric Clean tabs (Issue 11: a stale "N values will
        # change" label with an enabled Apply button let users apply an
        # operation whose parameters no longer matched the preview).
        self.cmb_str_col.currentTextChanged.connect(self._reset_string_preview)
        self.cmb_num_col.currentTextChanged.connect(self._reset_numeric_preview)

    # -- Public API ---------------------------------------------------------

    def set_dataframe(self, df: Any) -> None:
        """Load a DataFrame and populate column dropdowns."""
        if df is not None and not isinstance(df, pl.DataFrame):
            df = pl.from_pandas(df)
        self._df = df
        if df is None or df.height == 0:
            self.cmb_text_col.clear()
            self.cmb_find_col.clear()
            self.cmb_val_col.clear()
            self.cmb_str_col.clear()
            self.cmb_num_col.clear()
            return

        cols = df.columns
        num_cols = [c for c in cols if df[c].dtype.is_numeric()] or cols
        for cmb in (self.cmb_text_col, self.cmb_find_col, self.cmb_val_col,
                    self.cmb_str_col):
            cmb.clear()
            cmb.addItems(cols)
        self.cmb_num_col.clear()
        self.cmb_num_col.addItems(num_cols)

    # -- Slots: Text Clean --------------------------------------------------

    def _preview_slice(self) -> tuple[pl.DataFrame, bool]:
        """Return a uniform sample up to 20k rows for responsive GUI previews."""
        df = self._df
        if df is None or df.height <= 20_000:
            return df, False
        step = max(1, df.height // 20_000)
        return df.gather_every(step).head(20_000), True

    def _on_text_preview(self) -> None:
        if self._df is None:
            return
        col = self.cmb_text_col.currentText()
        ops = {
            "strip": self.chk_strip.isChecked(),
            "lower": self.chk_lower.isChecked(),
            "upper": self.chk_upper.isChecked(),
            "title": self.chk_title.isChecked(),
            "rm_html": self.chk_rmhtml.isChecked(),
            "unicode": self.chk_unicode.isChecked(),
            "rm_newlines": self.chk_rmnl.isChecked(),
            "rm_special": self.chk_rmspec.isChecked(),
            "alphanumeric": self.chk_alphanum.isChecked(),
            "rm_digits": self.chk_rmdigits.isChecked(),
            "collapse_spaces": self.chk_rmspaces.isChecked(),
            "empty_to_na": self.chk_emptyna.isChecked(),
        }
        try:
            prev_df, sampled = self._preview_slice()
            src_series = prev_df[col].cast(pl.String)
            result = text_clean_preview(src_series, ops)
            n_changed = count_changed_values(src_series, result)
            suffix = f" (in {prev_df.height:,}-row sample)" if sampled else ""
            self.lbl_text_preview.setText(f"{n_changed:,} values will change{suffix}")
            self._fill_preview_table(self.table_text_preview, src_series, result)
            can_apply = n_changed > 0 or (sampled and any(ops.values()))
            self.btn_text_apply.setEnabled(can_apply)
            self._apply_states["text"] = can_apply
        except Exception as exc:
            QMessageBox.critical(self, "Preview Error", str(exc))

    def _on_text_apply(self) -> None:
        if self._df is None:
            return
        col = self.cmb_text_col.currentText()
        self._last_text_col = col
        ops = {
            "strip": self.chk_strip.isChecked(),
            "lower": self.chk_lower.isChecked(),
            "upper": self.chk_upper.isChecked(),
            "title": self.chk_title.isChecked(),
            "rm_html": self.chk_rmhtml.isChecked(),
            "unicode": self.chk_unicode.isChecked(),
            "rm_newlines": self.chk_rmnl.isChecked(),
            "rm_special": self.chk_rmspec.isChecked(),
            "alphanumeric": self.chk_alphanum.isChecked(),
            "rm_digits": self.chk_rmdigits.isChecked(),
            "collapse_spaces": self.chk_rmspaces.isChecked(),
            "empty_to_na": self.chk_emptyna.isChecked(),
        }
        self._set_processing(True, "text")
        self._worker = TransformWorker(self._compute_text_clean, col, ops)
        self._worker.finished_ok.connect(self._on_text_clean_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.start()

    def _compute_text_clean(self, col: str, ops: dict):
        """Compute text clean (runs in worker thread)."""
        src_series = self._df[col].cast(pl.String)
        result = text_clean_preview(src_series, ops)
        return apply_column_update(self._df, col, result)

    def _on_text_clean_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful text clean."""
        col = getattr(self, "_last_text_col", "") or self.cmb_text_col.currentText()
        self.bridge.set_df(new_df)
        self.operation_applied.emit(f"✅ Cleaned column '{col}'")
        self.btn_text_apply.setEnabled(False)
        self._apply_states["text"] = False
        self._set_processing(False, "text")

    # -- Slots: Find & Replace ----------------------------------------------

    def _on_find_preview(self) -> None:
        if self._df is None:
            return
        col = self.cmb_find_col.currentText()
        find = self.txt_find.text()
        if not find:
            return
        replace = self.txt_replace.text()
        use_regex = self.chk_find_regex.isChecked()
        ci = self.chk_find_ci.isChecked()
        try:
            prev_df, sampled = self._preview_slice()
            src_series = prev_df[col].cast(pl.String)
            result = find_replace_preview(src_series, find, replace, use_regex, ci)
            n_changed = count_changed_values(src_series, result)
            suffix = f" (in {prev_df.height:,}-row sample)" if sampled else ""
            self.lbl_find_preview.setText(f"{n_changed:,} values will change{suffix}")
            self._fill_preview_table(self.table_find_preview, src_series, result)
            self.btn_find_apply.setEnabled(n_changed > 0 or sampled)
            self._apply_states["find"] = n_changed > 0
        except (re.error, ValueError) as e:
            # re.error: malformed regex; ValueError: e.g. pandas rejecting
            # flags with regex=False (pre-guard backend). Show a friendly
            # message instead of a silent dead preview.
            QMessageBox.warning(self, "Invalid Regex", str(e))

    def _on_find_apply(self) -> None:
        if self._df is None:
            return
        col = self.cmb_find_col.currentText()
        self._last_find_col = col
        find = self.txt_find.text()
        if not find:
            # Mirrors the preview guard (and the backend guard) -- an empty
            # find is a no-op: str.replace("", X) would insert X between
            # every character and corrupt the whole column.
            return
        replace = self.txt_replace.text()
        use_regex = self.chk_find_regex.isChecked()
        ci = self.chk_find_ci.isChecked()
        self._set_processing(True, "find")
        self._worker = TransformWorker(self._compute_find_replace, col, find, replace, use_regex, ci)
        self._worker.finished_ok.connect(self._on_find_replace_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.start()

    def _compute_find_replace(self, col: str, find: str, replace: str, use_regex: bool, ci: bool):
        """Compute find/replace (runs in worker thread)."""
        src_series = self._df[col].cast(pl.String)
        result = find_replace_preview(src_series, find, replace, use_regex, ci)
        return apply_column_update(self._df, col, result)

    def _on_find_replace_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful find/replace."""
        col = getattr(self, "_last_find_col", "") or self.cmb_find_col.currentText()
        self.bridge.set_df(new_df)
        self.operation_applied.emit(f"✅ Find & replace applied to '{col}'")
        self.btn_find_apply.setEnabled(False)
        self._apply_states["find"] = False
        self._set_processing(False, "find")

    # -- Slots: Validate ----------------------------------------------------

    def _on_validate_col_changed(self, text: str) -> None:
        self._run_validation()

    def _on_validate_pattern_changed(self, text: str) -> None:
        self.txt_val_custom.setVisible(text == "Custom regex…")
        self._run_validation()

    def _on_val_apply(self) -> None:
        if self._df is None:
            return
        col = self.cmb_val_col.currentText()
        pattern_name = self.cmb_val_pattern.currentText()
        pattern = self.txt_val_custom.text() if pattern_name == "Custom regex…" else VALIDATION_PATTERNS.get(pattern_name, "")

        action = "none"
        if self.rb_val_nan.isChecked():
            action = "nan"
        elif self.rb_val_flag.isChecked():
            action = "flag"

        self._set_processing(True, "validate")
        self._worker = TransformWorker(self._compute_validate, col, pattern, action)
        self._worker.finished_ok.connect(self._on_validate_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.start()

    def _compute_validate(self, col: str, pattern: str, action: str):
        """Compute validation action (runs in worker thread)."""
        result = validate_column(self._df, col, pattern)
        if action == "nan":
            return validate_replace_failures_with_nan(self._df, col, result["fail_index"])
        elif action == "flag":
            return validate_flag_column(self._df, col, pattern)
        return self._df

    def _on_validate_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful validation action."""
        col = self.cmb_val_col.currentText()
        self.bridge.set_df(new_df)
        if self.rb_val_none.isChecked():
            action_text = f"Validated '{col}' — no changes applied"
        elif self.rb_val_nan.isChecked():
            action_text = "Set invalid values to NaN"
        else:
            action_text = f"Added flag column '_valid_{col}'"
        self.operation_applied.emit(f"✅ {action_text}")
        self._apply_states["validate"] = False
        self._set_processing(False, "validate")

    def _run_validation(self) -> None:
        if self._df is None:
            return
        col = self.cmb_val_col.currentText()
        pattern_name = self.cmb_val_pattern.currentText()
        pattern = self.txt_val_custom.text() if pattern_name == "Custom regex…" else VALIDATION_PATTERNS.get(pattern_name, "")
        if not pattern:
            return
        # Guard against the transient empty-string state QComboBox fires
        # from .clear() while set_dataframe() is repopulating the combo
        # (currentTextChanged('') fires before .addItems() runs). Without
        # this, every dataframe refresh -- every rename, remove, or dtype
        # change -- threw an uncaught KeyError here.
        if not col or col not in self._df.columns:
            return
        try:
            prev_df, sampled = self._preview_slice()
            result = validate_column(prev_df, col, pattern)
            suffix = " (sample)" if sampled else ""
            self.lbl_pass.setText(f"✅ Pass{suffix}: {result['n_pass']:,}")
            self.lbl_fail.setText(f"❌ Fail{suffix}: {result['n_fail']:,}")
            self.lbl_null.setText(f"⬜ Null{suffix}: {result['n_null']:,}")
            can_apply = result['n_fail'] > 0 or sampled
            self.btn_val_apply.setEnabled(can_apply)
            self._apply_states["validate"] = can_apply

            # Show failing rows
            fail_rows = result.get("fail_rows", pl.DataFrame())
            shown = fail_rows.head(20)
            self.table_failures.setRowCount(shown.height)
            column_name = shown.columns[0] if shown.columns else None
            if column_name is not None:
                for i, value in enumerate(shown.get_column(column_name).to_list()):
                    item = QTableWidgetItem("" if value is None else str(value))
                    item.setTextAlignment(Qt.AlignCenter)
                    self.table_failures.setItem(i, 0, item)
            # Row count just changed -> re-measure the index gutter.
            auto_fit_index_header(self.table_failures)
        except (re.error, KeyError):
            pass

    # -- Slots: String Ops --------------------------------------------------

    def _on_str_op_changed(self, text: str) -> None:
        while self.str_options_layout.count():
            item = self.str_options_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        # Inputs changed -> any previous preview is stale. Reset the preview
        # label/table and disable Apply so it can never act on parameters
        # different from what the preview showed (the old Streamlit app
        # recomputed the preview live on every widget change).
        self._reset_string_preview()

        if text == OP_TRIM:
            self.str_op_length = QSpinBox()
            self.str_op_length.setRange(1, 1000)
            self.str_op_length.setValue(50)
            self.str_op_length.valueChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(QLabel("Max characters:"))
            self.str_options_layout.addWidget(self.str_op_length)

            self.str_op_side = QComboBox()
            self.str_op_side.addItems(["Left (start)", "Right (end)"])
            self.str_op_side.currentTextChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(self.str_op_side)

        elif text == OP_PAD:
            self.str_op_padlen = QSpinBox()
            self.str_op_padlen.setRange(1, 200)
            self.str_op_padlen.setValue(10)
            self.str_op_padlen.valueChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(QLabel("Target length:"))
            self.str_options_layout.addWidget(self.str_op_padlen)

            self.str_op_padchar = QLineEdit()
            self.str_op_padchar.setText("0")
            self.str_op_padchar.setMaxLength(1)
            self.str_op_padchar.textChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(QLabel("Pad character:"))
            self.str_options_layout.addWidget(self.str_op_padchar)

            self.str_op_padside = QComboBox()
            self.str_op_padside.addItems(["Left", "Right"])
            self.str_op_padside.currentTextChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(self.str_op_padside)

        elif text == OP_SUBSTRING:
            self.str_op_start = QSpinBox()
            self.str_op_start.setRange(0, 999)
            self.str_op_start.setValue(0)
            self.str_op_start.valueChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(QLabel("Start (0-based):"))
            self.str_options_layout.addWidget(self.str_op_start)

            self.str_op_end = QSpinBox()
            self.str_op_end.setRange(0, 999)
            self.str_op_end.setValue(0)
            self.str_op_end.valueChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(QLabel("End (0 = end of string):"))
            self.str_options_layout.addWidget(self.str_op_end)

        elif text == OP_SPLIT:
            self.str_op_delim = QLineEdit()
            self.str_op_delim.setText(",")
            self.str_op_delim.textChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(QLabel("Delimiter:"))
            self.str_options_layout.addWidget(self.str_op_delim)

            self.str_op_part = QComboBox()
            self.str_op_part.addItems(["First part", "Second part"])
            self.str_op_part.currentTextChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(self.str_op_part)

            self.str_op_newcol = QLineEdit()
            self.str_op_newcol.setPlaceholderText("New column name")
            self.str_op_newcol.textChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(self.str_op_newcol)

        elif text == OP_CONCAT:
            self.str_op_col2 = QComboBox()
            if self._df is not None and not self._df.is_empty():
                self.str_op_col2.addItems(self._df.columns)
            self.str_op_col2.currentTextChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(QLabel("Second column:"))
            self.str_options_layout.addWidget(self.str_op_col2)

            self.str_op_sep = QLineEdit()
            self.str_op_sep.setText(" ")
            self.str_op_sep.textChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(QLabel("Separator:"))
            self.str_options_layout.addWidget(self.str_op_sep)

            self.str_op_concatcol = QLineEdit()
            self.str_op_concatcol.setPlaceholderText("New column name")
            self.str_op_concatcol.textChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(self.str_op_concatcol)

        elif text == OP_REGEX_EXTRACT:
            self.str_op_re = QLineEdit()
            self.str_op_re.setPlaceholderText(r"e.g. (\d{4}) to extract 4-digit year")
            self.str_op_re.textChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(self.str_op_re)

            self.str_op_recol = QLineEdit()
            self.str_op_recol.setPlaceholderText("New column name")
            self.str_op_recol.textChanged.connect(self._reset_string_preview)
            self.str_options_layout.addWidget(self.str_op_recol)

        # Cap the freshly built dynamic option widgets too.
        cap_input_widths(self.tabs)

    def _on_str_preview(self) -> None:
        if self._df is None:
            return
        col = self.cmb_str_col.currentText()
        op = self.cmb_str_op.currentText()
        prev_df, sampled = self._preview_slice()
        series = prev_df[col].cast(pl.String)
        new_series = series.clone()
        new_col_name = None

        try:
            if op == OP_TRIM:
                length = self.str_op_length.value()
                side = self.str_op_side.currentText()
                new_series = series.str.slice(0, length) if "Left" in side else series.str.slice(-length)

            elif op == OP_PAD:
                length = self.str_op_padlen.value()
                char = (self.str_op_padchar.text() or " ")[0]
                side = self.str_op_padside.currentText()
                if side == "Right":
                    new_series = series.str.pad_end(length, fill_char=char)
                else:
                    new_series = series.str.pad_start(length, fill_char=char)

            elif op == OP_SUBSTRING:
                start = self.str_op_start.value()
                end = self.str_op_end.value()
                length = end - start if end > start else None
                new_series = series.str.slice(start, length)

            elif op == OP_SPLIT:
                delim = self.str_op_delim.text()
                part_idx = 0 if "First" in self.str_op_part.currentText() else 1
                new_series = series.str.split(delim).list.get(part_idx, null_on_oob=True)
                new_col_name = self.str_op_newcol.text().strip()

            elif op == OP_CONCAT:
                col2 = self.str_op_col2.currentText()
                sep = self.str_op_sep.text()
                new_series = prev_df.select(
                    pl.concat_str([pl.col(col).cast(pl.String), pl.col(col2).cast(pl.String)],
                                  separator=sep)
                ).to_series()
                new_col_name = self.str_op_concatcol.text().strip()

            elif op == OP_REGEX_EXTRACT:
                pattern = self.str_op_re.text().strip()
                group_idx = 1 if "(" in pattern and ")" in pattern else 0
                new_series = series.str.extract(pattern, group_idx)
                new_col_name = self.str_op_recol.text().strip()

            if isinstance(new_series, pl.Expr):
                new_series = prev_df.select(new_series).to_series()

            n_changed = count_changed_values(series, new_series)
            suffix = f" (in {prev_df.height:,}-row sample)" if sampled else ""
            self.lbl_str_preview.setText(f"{n_changed:,} values will change{suffix} → {new_col_name or col}")
            self._fill_preview_table(self.table_str_preview, series.head(20), new_series.head(20))
            can_apply = n_changed > 0 or sampled
            self.btn_str_apply.setEnabled(can_apply)
            self._apply_states["string"] = can_apply
        except Exception as exc:
            QMessageBox.critical(self, "Preview Error", str(exc))

    def _on_str_apply(self) -> None:
        if self._df is None:
            return
        col = self.cmb_str_col.currentText()
        op = self.cmb_str_op.currentText()
        df_snap = self._df
        spec: dict = {"op": op}
        if op == OP_TRIM:
            spec["length"] = self.str_op_length.value()
            spec["side"] = self.str_op_side.currentText()
        elif op == OP_PAD:
            spec["length"] = self.str_op_padlen.value()
            spec["char"] = (self.str_op_padchar.text() or " ")[0]
            spec["side"] = self.str_op_padside.currentText()
        elif op == OP_SUBSTRING:
            spec["start"] = self.str_op_start.value()
            spec["end"] = self.str_op_end.value()
        elif op == OP_SPLIT:
            spec["delim"] = self.str_op_delim.text()
            spec["part"] = self.str_op_part.currentText()
            spec["new_col_name"] = self.str_op_newcol.text().strip()
        elif op == OP_CONCAT:
            spec["col2"] = self.str_op_col2.currentText()
            spec["sep"] = self.str_op_sep.text()
            spec["new_col_name"] = self.str_op_concatcol.text().strip()
        elif op == OP_REGEX_EXTRACT:
            spec["pattern"] = self.str_op_re.text().strip()
            spec["new_col_name"] = self.str_op_recol.text().strip()

        self._set_processing(True, "string")
        self._worker = TransformWorker(self._compute_str_op, col, op, spec, df_snap)
        self._worker.finished_ok.connect(self._on_str_op_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.start()

    def _compute_str_op(self, col: str, op: str,
                        spec: Optional[dict] = None,
                        df: Optional[pl.DataFrame] = None):
        """Compute string operation using pure values captured on the GUI thread
        (with fallback for direct synchronous unit-test callers)."""
        if df is None:
            df = self._df
        if spec is None:
            spec = {"op": op}
            if op == OP_TRIM:
                spec["length"] = self.str_op_length.value()
                spec["side"] = self.str_op_side.currentText()
            elif op == OP_PAD:
                spec["length"] = self.str_op_padlen.value()
                spec["char"] = (self.str_op_padchar.text() or " ")[0]
            elif op == OP_SUBSTRING:
                spec["start"] = self.str_op_start.value()
                spec["end"] = self.str_op_end.value()
            elif op == OP_SPLIT:
                spec["delim"] = self.str_op_delim.text()
                spec["part"] = self.str_op_part.currentText()
                spec["new_col_name"] = self.str_op_newcol.text().strip()
            elif op == OP_CONCAT:
                spec["col2"] = self.str_op_col2.currentText()
                spec["sep"] = self.str_op_sep.text()
                spec["new_col_name"] = self.str_op_concatcol.text().strip()
            elif op == OP_REGEX_EXTRACT:
                spec["pattern"] = self.str_op_re.text().strip()
                spec["new_col_name"] = self.str_op_recol.text().strip()
            if op == OP_PAD and "side" not in spec:
                spec["side"] = self.str_op_padside.currentText()

        series = df[col].cast(pl.String)
        new_series = series.clone()
        new_col_name = None

        if op == OP_TRIM:
            length = spec["length"]
            side = spec["side"]
            new_series = series.str.slice(0, length) if "Left" in side else series.str.slice(-length)
        elif op == OP_PAD:
            length = spec["length"]
            char = spec["char"]
            side = spec["side"]
            if side == "Right":
                new_series = series.str.pad_end(length, fill_char=char)
            else:
                new_series = series.str.pad_start(length, fill_char=char)
        elif op == OP_SUBSTRING:
            start = spec["start"]
            end = spec["end"]
            length = end - start if end > start else None
            new_series = series.str.slice(start, length)
        elif op == OP_SPLIT:
            delim = spec["delim"]
            part_idx = 0 if "First" in spec["part"] else 1
            new_series = series.str.split(delim).list.get(part_idx, null_on_oob=True)
            new_col_name = spec["new_col_name"]
        elif op == OP_CONCAT:
            col2 = spec["col2"]
            sep = spec["sep"]
            new_series = df.select(
                pl.concat_str([pl.col(col).cast(pl.String), pl.col(col2).cast(pl.String)], separator=sep)
            ).to_series()
            new_col_name = spec["new_col_name"]
        elif op == OP_REGEX_EXTRACT:
            pattern = spec["pattern"]
            group_idx = 1 if "(" in pattern and ")" in pattern else 0
            new_series = series.str.extract(pattern, group_idx)
            new_col_name = spec["new_col_name"]

        if isinstance(new_series, pl.Expr):
            new_series = df.select(new_series).to_series()

        return new_series, new_col_name, col

    def _on_str_op_finished(self, result_tuple) -> None:
        """Handle successful string operation."""
        new_series, new_col_name, col = result_tuple
        if new_col_name:
            new_df = self._df.with_columns(new_series.alias(new_col_name))
            self.bridge.set_df(new_df)
            self.operation_applied.emit(f"✅ Created column '{new_col_name}'")
        else:
            new_df = apply_column_update(self._df, col, new_series)
            self.bridge.set_df(new_df)
            self.operation_applied.emit(f"✅ Applied to '{col}'")
        self.btn_str_apply.setEnabled(False)
        self._apply_states["string"] = False
        self._set_processing(False, "string")

    # -- Slots: Numeric Clean -----------------------------------------------

    def _numeric_op_key(self, display_name: str) -> str:
        """Map a combo display name to the backend 'numeric_clean' op key."""
        return NUMERIC_CLEAN_OP_KEYS.get(display_name, "")

    def _on_num_op_changed(self, text: str) -> None:
        while self.num_options_layout.count():
            item = self.num_options_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        # Inputs changed -> any previous preview is stale (Issue 11/14: the
        # Apply button must never act on parameters the user never previewed).
        self._reset_numeric_preview()

        if "Clamp" in text:
            self.num_min = QDoubleSpinBox()
            self.num_min.setRange(-1e9, 1e9)
            self.num_min.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("Min:"))
            self.num_options_layout.addWidget(self.num_min)
            self.num_max = QDoubleSpinBox()
            self.num_max.setRange(-1e9, 1e9)
            self.num_max.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("Max:"))
            self.num_options_layout.addWidget(self.num_max)
        elif "outliers" in text:
            self.num_iqr = QDoubleSpinBox()
            self.num_iqr.setRange(1.0, 3.0)
            self.num_iqr.setSingleStep(0.1)
            self.num_iqr.setValue(1.5)
            self.num_iqr.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("IQR multiplier:"))
            self.num_options_layout.addWidget(self.num_iqr)
        elif "Round" in text:
            self.num_decimals = QSpinBox()
            self.num_decimals.setRange(0, 10)
            self.num_decimals.setValue(2)
            self.num_decimals.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("Decimal places:"))
            self.num_options_layout.addWidget(self.num_decimals)
        elif "custom value" in text:
            self.num_fill = QDoubleSpinBox()
            self.num_fill.setRange(-1e9, 1e9)
            self.num_fill.setValue(0.0)
            self.num_fill.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("Fill value:"))
            self.num_options_layout.addWidget(self.num_fill)

        # Cap the freshly built dynamic option widgets too.
        cap_input_widths(self.tabs)

    def _on_num_preview(self) -> None:
        if self._df is None:
            return
        col = self.cmb_num_col.currentText()
        op = self.cmb_num_op.currentText()
        kwargs = {}
        if "Clamp" in op:
            kwargs["min"] = self.num_min.value()
            kwargs["max"] = self.num_max.value()
        elif "outliers" in op:
            kwargs["iqr_multiplier"] = self.num_iqr.value()
        elif "Round" in op:
            kwargs["decimals"] = self.num_decimals.value()
        elif "custom value" in op:
            kwargs["value"] = self.num_fill.value()

        op_key = self._numeric_op_key(op)
        if not op_key:
            QMessageBox.critical(self, "Preview Error",
                                 f"Unsupported numeric operation: {op}")
            return

        try:
            prev_df, sampled = self._preview_slice()
            series = prev_df[col].cast(pl.Float64, strict=False)
            result = numeric_clean(series, op_key, **kwargs)
            n_changed = count_changed_values(series.round(8), result.round(8))
            suffix = f" (in {prev_df.height:,}-row sample)" if sampled else ""
            self.lbl_num_preview.setText(f"{n_changed:,} values will change{suffix}")
            self._fill_preview_table(self.table_num_preview,
                                     series.head(20).cast(pl.String),
                                     result.head(20).round(4).cast(pl.String))
            can_apply = n_changed > 0 or sampled
            self.btn_num_apply.setEnabled(can_apply)
            self._apply_states["numeric"] = can_apply
        except Exception as exc:
            QMessageBox.critical(self, "Preview Error", str(exc))

    def _on_num_apply(self) -> None:
        if self._df is None:
            return
        col = self.cmb_num_col.currentText()
        self._last_num_col = col
        op = self.cmb_num_op.currentText()
        kwargs = {}
        if "Clamp" in op:
            kwargs["min"] = self.num_min.value()
            kwargs["max"] = self.num_max.value()
        elif "outliers" in op:
            kwargs["iqr_multiplier"] = self.num_iqr.value()
        elif "Round" in op:
            kwargs["decimals"] = self.num_decimals.value()
        elif "custom value" in op:
            kwargs["value"] = self.num_fill.value()

        op_key = self._numeric_op_key(op)
        if not op_key:
            return
        df_snap = self._df
        self._set_processing(True, "numeric")
        self._worker = TransformWorker(self._compute_numeric_clean, col, op_key, kwargs, df_snap)
        self._worker.finished_ok.connect(self._on_numeric_clean_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.start()

    def _compute_numeric_clean(self, col: str, op_key: str,
                               kwargs: Optional[dict] = None,
                               df: Optional[pl.DataFrame] = None):
        """Compute numeric clean using pure values captured on the GUI thread
        (with fallback for direct synchronous unit-test callers)."""
        if df is None:
            df = self._df
        series = df[col].cast(pl.Float64, strict=False)
        result = numeric_clean(series, op_key, **(kwargs or {}))
        return apply_column_update(df, col, result)

    def _on_numeric_clean_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful numeric clean."""
        col = getattr(self, "_last_num_col", "") or self.cmb_num_col.currentText()
        self.bridge.set_df(new_df)
        self.operation_applied.emit(f"✅ Numeric clean applied to '{col}'")
        self.btn_num_apply.setEnabled(False)
        self._apply_states["numeric"] = False
        self._set_processing(False, "numeric")

    # -- Helpers ------------------------------------------------------------

    def _reset_string_preview(self, *_args) -> None:
        """Clear the String-Ops preview so Apply can never run on stale inputs.

        Connected to the operation combo, the source-column combo and every
        dynamic option widget. After any input change the user must run a
        fresh Preview, mirroring the old Streamlit live-preview behaviour
        where the shown preview always reflected the current parameters.
        """
        self.lbl_str_preview.setText("")
        self.table_str_preview.setRowCount(0)
        self.btn_str_apply.setEnabled(False)
        self._apply_states["string"] = False

    def _reset_numeric_preview(self, *_args) -> None:
        """Clear the Numeric Clean preview (same rationale as String Ops)."""
        self.lbl_num_preview.setText("")
        self.table_num_preview.setRowCount(0)
        self.btn_num_apply.setEnabled(False)
        self._apply_states["numeric"] = False

    def _fill_preview_table(self, table: QTableWidget, before: pl.Series, after: pl.Series) -> None:
        """Fill a preview table with before/after values (centered cells)."""
        rows = min(len(before), 20)
        table.setRowCount(rows)
        before_vals = before.head(rows).to_list()
        after_vals = after.head(rows).to_list()
        for i in range(rows):
            for j, val in enumerate((str(before_vals[i]), str(after_vals[i]))):
                item = QTableWidgetItem(val)
                item.setTextAlignment(Qt.AlignCenter)
                table.setItem(i, j, item)
        # Row count just changed -> re-measure the index gutter.
        auto_fit_index_header(table)
        # Content set changed -> fit the columns to their (capped) content
        # instead of squeezing them. See resizable_table.py.
        fit_columns_to_content(table)

    # -- Worker helpers ------------------------------------------------------

    def _set_processing(self, processing: bool, tab: str = "") -> None:
        """Enable/disable UI during background processing.

        During processing all apply buttons and the tabs are disabled.
        When re-enabling (processing=False) each apply button is restored
        to its individual "preview just ran" state rather than being
        blindly re-enabled, so a tab the user never previewed stays
        disabled instead of becoming unexpectedly enabled.
        """
        if processing:
            self.tabs.setEnabled(False)
            self.btn_text_apply.setEnabled(False)
            self.btn_find_apply.setEnabled(False)
            self.btn_val_apply.setEnabled(False)
            self.btn_str_apply.setEnabled(False)
            self.btn_num_apply.setEnabled(False)
            return

        self.btn_text_apply.setEnabled(self._apply_states["text"])
        self.btn_find_apply.setEnabled(self._apply_states["find"])
        self.btn_val_apply.setEnabled(self._apply_states["validate"])
        self.btn_str_apply.setEnabled(self._apply_states["string"])
        self.btn_num_apply.setEnabled(self._apply_states["numeric"])
        self.tabs.setEnabled(True)

    def _on_worker_failed(self, error: str) -> None:
        """Handle worker failure."""
        self._set_processing(False)
        QMessageBox.critical(self, "Operation Failed", error)
        log.error("Worker failed: %s", error)


# Validation patterns live in services.transform_service.VALIDATION_PATTERNS
# (single source of truth, imported at the top of this module). The panel no
# longer keeps its own copy so a label/pattern can never drift between the UI
# and the backend.