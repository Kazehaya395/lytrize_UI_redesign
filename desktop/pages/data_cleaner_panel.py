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

import polars as pl
from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QListWidget, QListWidgetItem, QComboBox, QLineEdit, QMessageBox,
    QTabWidget, QCheckBox, QSpinBox, QDoubleSpinBox, QRadioButton,
    QButtonGroup, QTableWidget, QTableWidgetItem, QHeaderView,
    QProgressBar, QFrame, QGroupBox, QGridLayout, QSplitter, QScrollArea,
)

from services.transform_service import (
    text_clean_preview, find_replace_preview,
    validate_column, validate_replace_failures_with_nan, validate_flag_column,
    numeric_clean, numeric_clean_with_report, apply_column_update,
    standardize_missing_tokens, detect_duplicates, deduplicate_frame,
    drop_rows_with_missing, split_column_all_parts,
    SEMANTIC_VALIDATION_RULES, validate_semantic_column,
    VALIDATION_PATTERNS,
)
from services.data_profiler import profile_column
from services.transformation_models import (
    frame_revision_token,
    sample_frame_deterministic,
    series_quality_counts,
    validate_output_column_name,
)
from desktop.workers import TransformWorker
from desktop.widgets.icon_registry import get_icon, make_icon_title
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
    "Forward fill Null & NaN": "fillna_ffill",
    "Backward fill Null & NaN": "fillna_bfill",
    "Fill Null only with median": "fill_null_median",
    "Fill Null only with mean": "fill_null_mean",
    "Fill Null only with custom value": "fill_null_value",
    "Fill IEEE NaN only with median": "fill_nan_median",
    "Fill IEEE NaN only with mean": "fill_nan_mean",
    "Fill IEEE NaN only with custom value": "fill_nan_value",
    "Convert IEEE NaN to Null": "nan_to_null",
    "Replace +/-Infinity with Null": "inf_to_null",
    "Cap +/-Infinity to finite range": "inf_to_cap",
    "Cap outliers (IQR) to bounds": "iqr_cap",
    "Replace outliers (IQR) with Null": "iqr_null",
    "Cap outliers (Z-score) to bounds": "zscore_cap",
    "Replace outliers (Z-score) with Null": "zscore_null",
    "Cap outliers (MAD robust) to bounds": "mad_cap",
    "Replace outliers (MAD robust) with Null": "mad_null",
    "Cap to percentile bounds (Winsorize)": "pct_cap",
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

SIDE_PANEL_MAX_WIDTH = 900
# Preview tables must always show at least MIN_PREVIEW_ROWS rows and grow
# with the available space (header ~30px + 5 rows x ~34px each).
MIN_PREVIEW_ROWS = 5
PREVIEW_MIN_HEIGHT = 205

# Table styling handled by global _tables_qss


def make_side_panel():
    """Resizable controls panel, styled like the Dtype side panel."""
    frame = QFrame()
    frame.setObjectName("config_panel")
    frame.setMinimumWidth(280)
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
    settings_width_changed = Signal(int)

    def __init__(self, bridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge
        self._df: Optional[pl.DataFrame] = None
        self._preview_df: Optional[pl.DataFrame] = None
        self._tab_splitters: list[QSplitter] = []
        self._syncing_splitters = False
        self._apply_states = {
            "text": False, "find": False, "validate": False,
            "string": False, "numeric": False,
        }

        self._build_ui()
        self._connect_signals()
        self._worker = None

    def _attach_tab_splitter(self, tab: QWidget, left_widget: QWidget, side_frame: QFrame) -> QSplitter:
        """Mount preview/profile on left and settings on right inside a synced horizontal splitter."""
        root_lay = QHBoxLayout(tab)
        root_lay.setContentsMargins(8, 8, 8, 8)
        root_lay.setSpacing(0)
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(7)
        splitter.setChildrenCollapsible(False)
        left_widget.setMinimumWidth(240)
        splitter.addWidget(left_widget)
        splitter.addWidget(side_frame)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([560, 440])
        splitter.splitterMoved.connect(lambda _p, _i, sp=splitter: self._on_tab_splitter_moved(sp))
        self._tab_splitters.append(splitter)
        root_lay.addWidget(splitter, 1)
        return splitter

    def _on_tab_splitter_moved(self, source: QSplitter) -> None:
        """Handle the tab splitter moved event."""
        if self._syncing_splitters:
            return
        sizes = source.sizes()
        if len(sizes) >= 2 and sizes[1] > 0:
            self.set_settings_width(int(sizes[1]), _source=source)
            self.settings_width_changed.emit(int(sizes[1]))

    def set_settings_width(self, width: int, *, _source: Optional[QSplitter] = None) -> None:
        """Sync settings pane width across all Data Cleaner tabs without recursion."""
        if width <= 0:
            return
        self._pending_settings_width = int(width)
        self._syncing_splitters = True
        try:
            for sp in self._tab_splitters:
                if sp is _source:
                    continue
                total = sum(sp.sizes()) or max(self.width(), width + 320)
                right_w = max(280, min(width, max(320, total - 240)))
                left_w = max(240, total - right_w)
                sp.setSizes([left_w, right_w])
        finally:
            self._syncing_splitters = False

    def showEvent(self, event) -> None:
        """Handle widget show initialization."""
        super().showEvent(event)
        pending = getattr(self, "_pending_settings_width", None)
        if pending:
            self.set_settings_width(pending)

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # -- Header --
        header_wrap, _header_lbl = make_icon_title(
            "studio.data_cleaner",
            "Data Cleaning & Validation",
            icon_size=20,
            title_class="sectionTitle",
            spacing=8,
        )
        root.addWidget(header_wrap)

        # -- Tabs --
        self.tabs = QTabWidget()
        self.tabs.setIconSize(QSize(18, 18))
        # Tab styling handled by global _tabs_qss

        self.tab_text = QWidget()
        self._build_text_tab()
        self.tabs.addTab(self.tab_text, get_icon("cleaner.text_clean"), "Text Clean")

        self.tab_find = QWidget()
        self._build_find_tab()
        self.tabs.addTab(self.tab_find, get_icon("cleaner.find_replace"), "Find && Replace")

        self.tab_validate = QWidget()
        self._build_validate_tab()
        self.tabs.addTab(self.tab_validate, get_icon("cleaner.validate"), "Validate")

        self.tab_string = QWidget()
        self._build_string_tab()
        self.tabs.addTab(self.tab_string, get_icon("cleaner.string_ops"), "String Ops")

        self.tab_numeric = QWidget()
        self._build_numeric_tab()
        self.tabs.addTab(self.tab_numeric, get_icon("cleaner.numeric_clean"), "Numeric Clean")

        self.tab_profile = QWidget()
        self._build_profile_tab()
        self.tabs.addTab(self.tab_profile, get_icon("cleaner.profile"), "Profile")

        self.tab_dups = QWidget()
        self._build_duplicates_tab()
        self.tabs.addTab(self.tab_dups, get_icon("cleaner.duplicates_rows"), "Duplicates && Rows")

        root.addWidget(self.tabs, stretch=1)

        # Centered row-index gutters on every preview table, sized to the
        # rows actually displayed (the old fixed 36px was arbitrary: too
        # wide for a 10-row preview, too narrow for a 4+ digit index).
        # Re-fitted on every fill in _fill_preview_table / _show_failures.
        for tbl in (self.table_text_preview, self.table_find_preview,
                    self.table_failures, self.table_str_preview,
                    self.table_num_preview, self.table_prof_top,
                    self.table_prof_hist, self.table_dup_preview):
            auto_fit_index_header(tbl)

        # Cap input-bar widths on every static tab (see INPUT_MAX_WIDTH).
        cap_input_widths(self.tabs)

    def _build_text_tab(self) -> None:
        """Build text tab."""
        self.table_text_preview = make_preview_table(["Before", "After"])
        side, side_layout = make_side_panel()
        self._attach_tab_splitter(self.tab_text, self.table_text_preview, side)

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
        """Build find tab."""
        self.table_find_preview = make_preview_table(["Before", "After"])
        side, side_layout = make_side_panel()
        self._attach_tab_splitter(self.tab_find, self.table_find_preview, side)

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
        """Build validate tab."""
        self.table_failures = make_preview_table(["Failing Values"])
        side, side_layout = make_side_panel()
        self._attach_tab_splitter(self.tab_validate, self.table_failures, side)

        side_layout.addWidget(QLabel("Column to validate:"))
        self.cmb_val_col = QComboBox()
        side_layout.addWidget(self.cmb_val_col)

        side_layout.addWidget(QLabel("Validation rule:"))
        self.cmb_val_pattern = QComboBox()
        # Mirrors backend/services/transform_service.VALIDATION_PATTERNS +
        # SEMANTIC_VALIDATION_RULES (single source of truth).
        self.cmb_val_pattern.addItems(
            list(VALIDATION_PATTERNS.keys())
            + list(SEMANTIC_VALIDATION_RULES)
            + ["Custom regex…"]
        )
        side_layout.addWidget(self.cmb_val_pattern)

        self.txt_val_custom = QLineEdit()
        self.txt_val_custom.setPlaceholderText(r"e.g. ^\\d{4}-\\d{2}-\\d{2}$")
        self.txt_val_custom.setVisible(False)
        side_layout.addWidget(self.txt_val_custom)

        self.val_param_box = QWidget()
        vp_layout = QHBoxLayout(self.val_param_box)
        vp_layout.setContentsMargins(0, 0, 0, 0)
        vp_layout.setSpacing(6)
        self.txt_val_min = QLineEdit()
        self.txt_val_min.setPlaceholderText("Min (optional)")
        self.txt_val_max = QLineEdit()
        self.txt_val_max.setPlaceholderText("Max (optional)")
        self.txt_val_allowed = QLineEdit()
        self.txt_val_allowed.setPlaceholderText("Allowed values, comma-separated")
        vp_layout.addWidget(self.txt_val_min)
        vp_layout.addWidget(self.txt_val_max)
        vp_layout.addWidget(self.txt_val_allowed)
        self.val_param_box.setVisible(False)
        side_layout.addWidget(self.val_param_box)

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
        from PySide6.QtCore import QTimer as _QTimer
        self._val_debounce_timer = _QTimer(self)
        self._val_debounce_timer.setSingleShot(True)
        self._val_debounce_timer.setInterval(250)
        self._val_debounce_timer.timeout.connect(self._run_validation)
        self.txt_val_custom.textChanged.connect(lambda _t: self._val_debounce_timer.start())
        self.txt_val_min.textChanged.connect(lambda _t: self._val_debounce_timer.start())
        self.txt_val_max.textChanged.connect(lambda _t: self._val_debounce_timer.start())
        self.txt_val_allowed.textChanged.connect(lambda _t: self._val_debounce_timer.start())

    def _build_string_tab(self) -> None:
        """Build string tab."""
        self.table_str_preview = make_preview_table(["Before", "After"])
        side, side_layout = make_side_panel()
        self._attach_tab_splitter(self.tab_string, self.table_str_preview, side)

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
        """Build numeric tab."""
        self.table_num_preview = make_preview_table(["Before", "After"])
        side, side_layout = make_side_panel()
        self._attach_tab_splitter(self.tab_numeric, self.table_num_preview, side)

        side_layout.addWidget(QLabel("Column:"))
        self.cmb_num_col = QComboBox()
        side_layout.addWidget(self.cmb_num_col)

        side_layout.addWidget(QLabel("Operation:"))
        self.cmb_num_op = QComboBox()
        self.cmb_num_op.addItems(list(NUMERIC_CLEAN_OP_KEYS.keys()))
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

    def _build_profile_tab(self) -> None:
        """Tab 5: Column & dataset data-quality profiling + missing token standardization."""
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(8)

        self.lbl_prof_overview = QLabel("Load a dataset to view quality & distribution metrics.")
        self.lbl_prof_overview.setWordWrap(True)
        self.lbl_prof_overview.setProperty("class", "cardSub")
        left_lay.addWidget(self.lbl_prof_overview)

        tables_row = QHBoxLayout()
        tables_row.setSpacing(10)
        self.table_prof_top = make_preview_table(["Unique Value", "Count", "Share %"])
        self.table_prof_hist = make_preview_table(["Range / Bucket", "Count"])
        tables_row.addWidget(self.table_prof_top, 3)
        tables_row.addWidget(self.table_prof_hist, 2)
        left_lay.addLayout(tables_row, 1)

        side, side_inner_lay = make_side_panel()
        prof_scroll = QScrollArea()
        prof_scroll.setWidgetResizable(True)
        prof_scroll.setFrameShape(QFrame.NoFrame)
        prof_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        prof_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        prof_inner = QWidget()
        side_layout = QVBoxLayout(prof_inner)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(6)
        prof_scroll.setWidget(prof_inner)
        side_inner_lay.addWidget(prof_scroll, 1)
        self._attach_tab_splitter(self.tab_profile, left, side)

        side_layout.addWidget(QLabel("Column to profile:"))
        self.cmb_prof_col = QComboBox()
        self.cmb_prof_col.currentTextChanged.connect(self._refresh_profile)
        side_layout.addWidget(self.cmb_prof_col)

        side_layout.addWidget(QLabel("Profiling scope:"))
        self.cmb_prof_scope = QComboBox()
        self.cmb_prof_scope.addItems(["Sample (20k rows)", "Entire dataset"])
        self.cmb_prof_scope.currentTextChanged.connect(self._refresh_profile)
        side_layout.addWidget(self.cmb_prof_scope)

        self.lbl_prof_quality = QLabel("")
        self.lbl_prof_quality.setWordWrap(True)
        self.lbl_prof_quality.setProperty("class", "muted")
        side_layout.addWidget(self.lbl_prof_quality)

        self.lbl_prof_stats = QLabel("")
        self.lbl_prof_stats.setWordWrap(True)
        self.lbl_prof_stats.setProperty("class", "muted")
        side_layout.addWidget(self.lbl_prof_stats)

        self.btn_prof_refresh = QPushButton("🔄 Refresh Profile")
        self.btn_prof_refresh.clicked.connect(self._refresh_profile)
        side_layout.addWidget(self.btn_prof_refresh)

        self.btn_prof_std_null = QPushButton("🧹 Standardize Missing Tokens → Null")
        self.btn_prof_std_null.setToolTip(
            "Converts empty strings, whitespace, 'N/A', 'NA', 'null', 'None', '-' to true Null in this column."
        )
        self.btn_prof_std_null.clicked.connect(self._on_standardize_missing_clicked)
        side_layout.addWidget(self.btn_prof_std_null)
        side_layout.addStretch(1)

    def _build_duplicates_tab(self) -> None:
        """Tab 6: Duplicate row detection/removal & drop rows with missing values."""
        self.table_dup_preview = make_preview_table(["Key / Sample Row", "Status"])
        side, side_layout = make_side_panel()
        self._attach_tab_splitter(self.tab_dups, self.table_dup_preview, side)

        side_layout.addWidget(QLabel("Columns for duplicate / missing check (empty = all):"))
        self.list_dup_cols = QListWidget()
        self.list_dup_cols.setSelectionMode(QListWidget.MultiSelection)
        self.list_dup_cols.setMaximumHeight(130)
        side_layout.addWidget(self.list_dup_cols)

        dup_grp = QGroupBox("Duplicate Rows")
        dup_lay = QVBoxLayout(dup_grp)
        dup_lay.setSpacing(4)
        self.rb_dup_first = QRadioButton("Keep first occurrence (remove extras)")
        self.rb_dup_first.setChecked(True)
        self.rb_dup_last = QRadioButton("Keep last occurrence (remove extras)")
        self.rb_dup_flag = QRadioButton("Flag duplicates (_is_duplicate column)")
        self.rb_dup_drop_all = QRadioButton("Drop ALL rows involved in duplicates")
        for rb in (self.rb_dup_first, self.rb_dup_last, self.rb_dup_flag, self.rb_dup_drop_all):
            dup_lay.addWidget(rb)
        side_layout.addWidget(dup_grp)

        self.lbl_dup_summary = QLabel("Click 'Scan Duplicates' to inspect.")
        self.lbl_dup_summary.setWordWrap(True)
        self.lbl_dup_summary.setProperty("class", "muted")
        side_layout.addWidget(self.lbl_dup_summary)

        dup_btns = QHBoxLayout()
        self.btn_dup_scan = QPushButton("🔎 Scan Duplicates")
        self.btn_dup_apply = QPushButton("✅ Apply Duplicate Action")
        self.btn_dup_apply.setEnabled(False)
        self.btn_dup_scan.clicked.connect(self._on_dup_scan)
        self.btn_dup_apply.clicked.connect(self._on_dup_apply)
        dup_btns.addWidget(self.btn_dup_scan)
        dup_btns.addWidget(self.btn_dup_apply)
        side_layout.addLayout(dup_btns)

        miss_grp = QGroupBox("Missing Rows Cleanup")
        miss_lay = QVBoxLayout(miss_grp)
        miss_lay.setSpacing(4)
        self.cmb_miss_how = QComboBox()
        self.cmb_miss_how.addItems(["Any selected column is Null", "All selected columns are Null"])
        miss_lay.addWidget(self.cmb_miss_how)
        self.btn_miss_drop = QPushButton("🗑️ Drop Rows with Missing Values…")
        self.btn_miss_drop.clicked.connect(self._on_drop_missing_clicked)
        miss_lay.addWidget(self.btn_miss_drop)
        side_layout.addWidget(miss_grp)
        side_layout.addStretch(1)

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        # Changing the source column invalidates any previous preview in the
        # String Ops / Numeric Clean tabs (Issue 11: a stale "N values will
        # change" label with an enabled Apply button let users apply an
        # operation whose parameters no longer matched the preview).
        """Connect signals."""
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
            self.cmb_prof_col.clear()
            self.list_dup_cols.clear()
            return

        cols = df.columns
        num_cols = [c for c in cols if df[c].dtype.is_numeric()] or cols
        for cmb in (self.cmb_text_col, self.cmb_find_col, self.cmb_val_col,
                    self.cmb_str_col, self.cmb_prof_col):
            cmb.clear()
            cmb.addItems(cols)
        self.cmb_num_col.clear()
        self.cmb_num_col.addItems(num_cols)
        self.list_dup_cols.clear()
        self.list_dup_cols.addItems(cols)
        self._refresh_profile()

    # -- Slots: Text Clean --------------------------------------------------

    def _preview_slice(self) -> tuple[pl.DataFrame, bool]:
        """Return a deterministic sample up to 20k rows for responsive GUI previews."""
        df = self._df
        if df is None:
            return None, False
        sliced, sampled, _total = sample_frame_deterministic(df, 20_000)
        return sliced, sampled

    def _on_text_preview(self) -> None:
        """Handle the text preview event."""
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
            scope_txt = (
                f" (Sample preview: {prev_df.height:,} of {self._df.height:,} rows)"
                if sampled
                else f" (Full data: {self._df.height:,} rows)"
            )
            self.lbl_text_preview.setText(f"{n_changed:,} values will change{scope_txt}")
            self._fill_preview_table(self.table_text_preview, src_series, result)
            can_apply = n_changed > 0 or (sampled and any(ops.values()))
            self.btn_text_apply.setEnabled(can_apply)
            self._apply_states["text"] = can_apply
        except Exception as exc:
            QMessageBox.critical(self, "Preview Error", str(exc))

    def _on_text_apply(self) -> None:
        """Handle the text apply event."""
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
        self._retire_active_worker()
        self._set_processing(True, "text")
        df_snap = self._df
        self._worker = TransformWorker(self._compute_text_clean, df_snap, col, ops)
        self._worker.finished_ok.connect(self._on_text_clean_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _compute_text_clean(self, df_snap: pl.DataFrame, col: str, ops: dict):
        """Compute text clean (runs in worker thread on immutable snapshot)."""
        src_series = df_snap[col].cast(pl.String)
        result = text_clean_preview(src_series, ops)
        return apply_column_update(df_snap, col, result)

    def _on_text_clean_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful text clean."""
        col = getattr(self, "_last_text_col", "") or self.cmb_text_col.currentText()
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
        self._commit_df(new_df, "text_clean", f"Text Clean: {col}", {"col": col, "ops": ops})
        self.operation_applied.emit(f"✅ Cleaned column '{col}'")
        self.btn_text_apply.setEnabled(False)
        self._apply_states["text"] = False
        self._set_processing(False, "text")

    # -- Slots: Find & Replace ----------------------------------------------

    def _on_find_preview(self) -> None:
        """Handle the find preview event."""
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
            scope_txt = (
                f" (Sample preview: {prev_df.height:,} of {self._df.height:,} rows)"
                if sampled
                else f" (Full data: {self._df.height:,} rows)"
            )
            self.lbl_find_preview.setText(f"{n_changed:,} values will change{scope_txt}")
            self._fill_preview_table(self.table_find_preview, src_series, result)
            can_apply = n_changed > 0 or sampled
            self.btn_find_apply.setEnabled(can_apply)
            self._apply_states["find"] = can_apply
        except (re.error, ValueError) as e:
            # re.error: malformed regex; ValueError: e.g. pandas rejecting
            # flags with regex=False (pre-guard backend). Show a friendly
            # message instead of a silent dead preview.
            QMessageBox.warning(self, "Invalid Regex", str(e))

    def _on_find_apply(self) -> None:
        """Handle the find apply event."""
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
        df_snap = self._df
        self._retire_active_worker()
        self._set_processing(True, "find")
        self._worker = TransformWorker(self._compute_find_replace, col, find, replace, use_regex, ci, df_snap)
        self._worker.finished_ok.connect(self._on_find_replace_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _compute_find_replace(self, col: str, find: str, replace: str, use_regex: bool, ci: bool,
                              df: Optional[pl.DataFrame] = None):
        """Compute find/replace using a main-thread DataFrame snapshot."""
        base_df = self._df if df is None else df
        src_series = base_df[col].cast(pl.String)
        result = find_replace_preview(src_series, find, replace, use_regex, ci)
        return apply_column_update(base_df, col, result)

    def _on_find_replace_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful find/replace."""
        col = getattr(self, "_last_find_col", "") or self.cmb_find_col.currentText()
        self._commit_df(
            new_df,
            "find_replace",
            f"Find & Replace: {col}",
            {
                "col": col,
                "find": self.txt_find.text(),
                "replace": self.txt_replace.text(),
                "use_regex": self.chk_find_regex.isChecked(),
                "ci": self.chk_find_ci.isChecked(),
            },
        )
        self.operation_applied.emit(f"✅ Find & replace applied to '{col}'")
        self.btn_find_apply.setEnabled(False)
        self._apply_states["find"] = False
        self._set_processing(False, "find")

    # -- Slots: Validate ----------------------------------------------------

    def _on_validate_col_changed(self, text: str) -> None:
        """Handle the validate col changed event."""
        self._run_validation()

    def _on_validate_pattern_changed(self, text: str) -> None:
        """Handle the validate pattern changed event."""
        self.txt_val_custom.setVisible(text == "Custom regex…")
        needs_range = text in ("Numeric Range", "String Length")
        needs_allowed = "Allowed Values" in text
        self.val_param_box.setVisible(needs_range or needs_allowed)
        self.txt_val_min.setVisible(needs_range)
        self.txt_val_max.setVisible(needs_range)
        self.txt_val_allowed.setVisible(needs_allowed)
        self._run_validation()

    def _parse_val_params(self) -> tuple[Optional[float], Optional[float], Optional[list[str]]]:
        """Parse val params."""
        min_v: Optional[float] = None
        max_v: Optional[float] = None
        if self.txt_val_min.text().strip():
            try:
                min_v = float(self.txt_val_min.text().strip())
            except ValueError:
                min_v = None
        if self.txt_val_max.text().strip():
            try:
                max_v = float(self.txt_val_max.text().strip())
            except ValueError:
                max_v = None
        allowed_raw = self.txt_val_allowed.text().strip()
        allowed = [v.strip() for v in allowed_raw.split(",") if v.strip()] if allowed_raw else None
        return min_v, max_v, allowed

    def _on_val_apply(self) -> None:
        """Handle the val apply event."""
        if self._df is None:
            return
        col = self.cmb_val_col.currentText()
        pattern_name = self.cmb_val_pattern.currentText()
        is_semantic = pattern_name in SEMANTIC_VALIDATION_RULES
        pattern = self.txt_val_custom.text() if pattern_name == "Custom regex…" else VALIDATION_PATTERNS.get(pattern_name, "")
        min_v, max_v, allowed = self._parse_val_params()

        action = "none"
        if self.rb_val_nan.isChecked():
            action = "nan"
        elif self.rb_val_flag.isChecked():
            action = "flag"

        if action == "flag":
            flag_target = f"_valid_{col}"
            if flag_target in self._df.columns:
                reply = QMessageBox.question(
                    self,
                    "Column Already Exists",
                    f"Validation flag column '{flag_target}' already exists.\n\nReplace existing column?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                if reply != QMessageBox.Yes:
                    return

        self._last_val_meta = {
            "col": col,
            "rule": pattern_name,
            "is_semantic": is_semantic,
            "pattern": pattern,
            "action": action,
            "min_val": min_v,
            "max_val": max_v,
            "allowed": allowed,
        }
        self._retire_active_worker()
        self._set_processing(True, "validate")
        df_snap = self._df
        self._worker = TransformWorker(
            self._compute_validate, df_snap, col, pattern_name if is_semantic else pattern, action,
            is_semantic, min_v, max_v, allowed,
        )
        self._worker.finished_ok.connect(self._on_validate_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _compute_validate(
        self,
        df_snap: pl.DataFrame,
        col: str,
        pattern: str,
        action: str,
        is_semantic: bool = False,
        min_val: Optional[float] = None,
        max_val: Optional[float] = None,
        allowed: Optional[list[str]] = None,
    ):
        """Compute validation action (runs in worker thread on immutable snapshot)."""
        if is_semantic:
            result = validate_semantic_column(
                df_snap, col, pattern, min_val=min_val, max_val=max_val, allowed=allowed
            )
            if action == "nan":
                return validate_replace_failures_with_nan(df_snap, col, result["fail_index"])
            if action == "flag":
                flag_target = f"_valid_{col}"
                fail_set = set(result.get("fail_index") or [])
                mask = [
                    (False if i in fail_set else (df_snap[col][i] is not None))
                    for i in range(df_snap.height)
                ]
                flag_series = pl.Series(flag_target, mask).cast(pl.Boolean)
                return df_snap.with_columns(flag_series)
            return df_snap

        result = validate_column(self._df, col, pattern)
        if action == "nan":
            return validate_replace_failures_with_nan(self._df, col, result["fail_index"])
        elif action == "flag":
            flag_target = f"_valid_{col}"
            return validate_flag_column(
                self._df, col, pattern, allow_replace=(flag_target in self._df.columns)
            )
        return self._df

    def _on_validate_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful validation action."""
        meta = getattr(self, "_last_val_meta", {})
        col = meta.get("col") or self.cmb_val_col.currentText()
        action = meta.get("action", "none")
        if action != "none":
            self._commit_df(new_df, "validate", f"Validate ({meta.get('rule', '')}): {col}", meta)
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
        """Run validation."""
        if self._df is None:
            return
        col = self.cmb_val_col.currentText()
        pattern_name = self.cmb_val_pattern.currentText()
        is_semantic = pattern_name in SEMANTIC_VALIDATION_RULES
        pattern = self.txt_val_custom.text() if pattern_name == "Custom regex…" else VALIDATION_PATTERNS.get(pattern_name, "")
        if not is_semantic and not pattern:
            return
        if not col or col not in self._df.columns:
            return
        try:
            prev_df, sampled = self._preview_slice()
            if is_semantic:
                min_v, max_v, allowed = self._parse_val_params()
                result = validate_semantic_column(
                    prev_df, col, pattern_name, min_val=min_v, max_val=max_v, allowed=allowed
                )
            else:
                result = validate_column(prev_df, col, pattern)
            suffix = f" ({prev_df.height:,}/{self._df.height:,} sample)" if sampled else ""
            self.lbl_pass.setText(f"✅ Pass{suffix}: {result['n_pass']:,}")
            self.lbl_fail.setText(f"❌ Fail{suffix}: {result['n_fail']:,}")
            self.lbl_null.setText(f"⬜ Null{suffix}: {result['n_null']:,}")
            can_apply = result['n_fail'] > 0 or sampled
            self.btn_val_apply.setEnabled(can_apply)
            self._apply_states["validate"] = can_apply

            fail_rows = result.get("fail_rows")
            if fail_rows is None and result.get("fail_index"):
                fail_idx = result["fail_index"][:20]
                fail_rows = prev_df[fail_idx].select(pl.col(col))
            if fail_rows is None:
                fail_rows = pl.DataFrame()
            shown = fail_rows.head(20)
            self.table_failures.setRowCount(shown.height)
            column_name = shown.columns[0] if shown.columns else None
            if column_name is not None:
                for i, value in enumerate(shown.get_column(column_name).to_list()):
                    item = QTableWidgetItem("" if value is None else str(value))
                    item.setTextAlignment(Qt.AlignCenter)
                    self.table_failures.setItem(i, 0, item)
            auto_fit_index_header(self.table_failures)
        except re.error as exc:
            self.table_failures.setRowCount(1)
            err_item = QTableWidgetItem(f"Invalid regex: {exc}")
            err_item.setTextAlignment(Qt.AlignCenter)
            self.table_failures.setItem(0, 0, err_item)
        except (KeyError, ValueError):
            pass

    # -- Slots: String Ops --------------------------------------------------

    def _on_str_op_changed(self, text: str) -> None:
        """Handle the str op changed event."""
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
            self.str_op_part.addItems(["First part", "Second part", "All parts (multiple columns)"])
            self.str_op_part.currentTextChanged.connect(self._on_split_part_changed)
            self.str_options_layout.addWidget(self.str_op_part)

            self.str_op_maxparts_lbl = QLabel("Max parts (columns):")
            self.str_op_maxparts = QSpinBox()
            self.str_op_maxparts.setRange(2, 20)
            self.str_op_maxparts.setValue(4)
            self.str_op_maxparts.valueChanged.connect(self._reset_string_preview)
            self.str_op_maxparts_lbl.setVisible(False)
            self.str_op_maxparts.setVisible(False)
            self.str_options_layout.addWidget(self.str_op_maxparts_lbl)
            self.str_options_layout.addWidget(self.str_op_maxparts)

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
        """Handle the str preview event."""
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
                if not delim:
                    QMessageBox.warning(self, "Invalid Delimiter", "Split delimiter cannot be empty.")
                    self._reset_string_preview()
                    return
                part_mode = self.str_op_part.currentText()
                if "All parts" in part_mode:
                    prefix = self.str_op_newcol.text().strip() or None
                    max_p = self.str_op_maxparts.value() if hasattr(self, "str_op_maxparts") else 4
                    split_df, created_cols = split_column_all_parts(
                        prev_df, col, delim, prefix=prefix, max_parts=max_p, allow_replace=True
                    )
                    new_series = split_df[created_cols[0]] if created_cols else series.clone()
                    new_col_name = ", ".join(created_cols)
                    scope_txt = (
                        f" (Sample preview: {prev_df.height:,} of {self._df.height:,} rows)"
                        if sampled
                        else f" (Full data: {self._df.height:,} rows)"
                    )
                    self.lbl_str_preview.setText(
                        f"Will create {len(created_cols)} column(s): {new_col_name}{scope_txt}"
                    )
                    self._fill_preview_table(self.table_str_preview, series.head(20), new_series.head(20))
                    self._str_preview_rev = frame_revision_token(self._df)
                    self.btn_str_apply.setEnabled(bool(created_cols))
                    self._apply_states["string"] = bool(created_cols)
                    return
                part_idx = 0 if "First" in part_mode else 1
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
                if not pattern:
                    QMessageBox.warning(self, "Missing Pattern", "Regex pattern cannot be empty.")
                    self._reset_string_preview()
                    return
                try:
                    re.compile(pattern)
                except re.error as exc:
                    QMessageBox.warning(self, "Invalid Regex", f"Invalid regex pattern: {exc}")
                    self._reset_string_preview()
                    return
                group_idx = 1 if "(" in pattern and ")" in pattern else 0
                new_series = series.str.extract(pattern, group_idx)
                new_col_name = self.str_op_recol.text().strip()

            if isinstance(new_series, pl.Expr):
                new_series = prev_df.select(new_series).to_series()

            n_changed = count_changed_values(series, new_series)
            scope_txt = (
                f" (Sample preview: {prev_df.height:,} of {self._df.height:,} rows)"
                if sampled
                else f" (Full data: {self._df.height:,} rows)"
            )
            warn_col = ""
            if new_col_name and new_col_name in self._df.columns:
                warn_col = f" — Warning: '{new_col_name}' already exists (Apply will ask before replacing)"
            self.lbl_str_preview.setText(
                f"{n_changed:,} values will change{scope_txt} → {new_col_name or col}{warn_col}"
            )
            self._fill_preview_table(self.table_str_preview, series.head(20), new_series.head(20))
            can_apply = n_changed > 0 or sampled
            self._str_preview_rev = frame_revision_token(self._df)
            self.btn_str_apply.setEnabled(can_apply)
            self._apply_states["string"] = can_apply
        except Exception as exc:
            QMessageBox.critical(self, "Preview Error", str(exc))

    def _on_str_apply(self) -> None:
        """Handle the str apply event."""
        if self._df is None:
            return
        if getattr(self, "_str_preview_rev", None) not in (None, frame_revision_token(self._df)):
            QMessageBox.warning(self, "Stale Preview", "Data changed since preview. Please click Preview again.")
            self._reset_string_preview()
            return
        col = self.cmb_str_col.currentText()
        op = self.cmb_str_op.currentText()
        df_snap = self._df
        spec: dict = {"op": op, "allow_replace": False}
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
            delim = self.str_op_delim.text()
            if not delim:
                QMessageBox.warning(self, "Invalid Delimiter", "Split delimiter cannot be empty.")
                return
            spec["delim"] = delim
            spec["part"] = self.str_op_part.currentText()
            spec["new_col_name"] = self.str_op_newcol.text().strip()
            if "All parts" in spec["part"]:
                spec["max_parts"] = self.str_op_maxparts.value() if hasattr(self, "str_op_maxparts") else 4
                prefix = spec["new_col_name"] or f"{col}_part"
                expected = [f"{prefix}_{i}" for i in range(1, spec["max_parts"] + 1)]
                collisions = [c for c in expected if c in df_snap.columns]
                if collisions:
                    reply = QMessageBox.question(
                        self,
                        "Columns Already Exist",
                        f"Columns {', '.join(collisions)} already exist.\n\nReplace existing columns?",
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No,
                    )
                    if reply != QMessageBox.Yes:
                        return
                    spec["allow_replace"] = True
                self._last_str_spec = (col, op, spec)
                self._set_processing(True, "string")
                self._worker = TransformWorker(self._compute_str_op, col, op, spec, df_snap)
                self._worker.finished_ok.connect(self._on_str_op_finished)
                self._worker.failed.connect(self._on_worker_failed)
                self._worker.finished.connect(self._worker.deleteLater)
                self._worker.start()
                return
        elif op == OP_CONCAT:
            spec["col2"] = self.str_op_col2.currentText()
            spec["sep"] = self.str_op_sep.text()
            spec["new_col_name"] = self.str_op_concatcol.text().strip()
        elif op == OP_REGEX_EXTRACT:
            spec["pattern"] = self.str_op_re.text().strip()
            spec["new_col_name"] = self.str_op_recol.text().strip()

        target_new = spec.get("new_col_name")
        if target_new:
            if target_new in df_snap.columns:
                reply = QMessageBox.question(
                    self,
                    "Column Already Exists",
                    f"Column '{target_new}' already exists in this dataset.\n\nReplace existing column?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                if reply != QMessageBox.Yes:
                    return
                spec["allow_replace"] = True
            try:
                validate_output_column_name(
                    target_new,
                    df_snap.columns,
                    mode="replace_column" if spec["allow_replace"] else "new_column",
                    allow_strip=True,
                )
            except ValueError as exc:
                QMessageBox.warning(self, "Invalid Column Name", str(exc))
                return

        self._last_str_spec = (col, op, spec)
        self._str_pending_allow_replace = bool(spec.get("allow_replace", False))
        self._set_processing(True, "string")
        self._worker = TransformWorker(self._compute_str_op, col, op, spec, df_snap)
        self._worker.finished_ok.connect(self._on_str_op_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _on_split_part_changed(self, part_text: str) -> None:
        """Handle the split part changed event."""
        is_all = "All parts" in part_text
        if hasattr(self, "str_op_maxparts"):
            self.str_op_maxparts.setVisible(is_all)
            self.str_op_maxparts_lbl.setVisible(is_all)
        if hasattr(self, "str_op_newcol"):
            self.str_op_newcol.setPlaceholderText(
                "Column prefix (defaults to <col>_part)" if is_all else "New column name"
            )
        self._reset_string_preview()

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
            if "All parts" in spec["part"]:
                out_df, created_cols = split_column_all_parts(
                    df,
                    col,
                    delim,
                    prefix=spec.get("new_col_name") or None,
                    max_parts=int(spec.get("max_parts", 4)),
                    allow_replace=bool(spec.get("allow_replace", False)),
                )
                return out_df, created_cols, col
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
            try:
                group_idx = 1 if re.compile(pattern).groups > 0 else 0
            except re.error:
                group_idx = 0
            new_series = series.str.extract(pattern, group_idx)
            new_col_name = spec["new_col_name"]

        if isinstance(new_series, pl.Expr):
            new_series = df.select(new_series).to_series()

        return new_series, new_col_name, col

    def _on_str_op_finished(self, result_tuple) -> None:
        """Handle successful string operation."""
        new_series_or_df, new_col_name, col = result_tuple
        last_col, last_op, last_spec = getattr(self, "_last_str_spec", (col, self.cmb_str_op.currentText(), {}))
        if isinstance(new_series_or_df, pl.DataFrame):
            created = new_col_name if isinstance(new_col_name, list) else []
            self._commit_df(
                new_series_or_df,
                "string_split_all",
                f"Split {last_col} into {len(created)} parts",
                {"col": last_col, "spec": last_spec},
            )
            self.operation_applied.emit(f"✅ Split '{col}' into {len(created)} columns")
            self.btn_str_apply.setEnabled(False)
            self._apply_states["string"] = False
            self._set_processing(False, "string")
            return
        new_series = new_series_or_df
        if new_col_name:
            allow_rep = getattr(self, "_str_pending_allow_replace", False)
            try:
                clean_name = validate_output_column_name(
                    new_col_name,
                    self._df.columns,
                    mode="replace_column" if (allow_rep and new_col_name in self._df.columns) else "new_column",
                    allow_strip=True,
                )
            except ValueError as exc:
                self._set_processing(False, "string")
                QMessageBox.warning(self, "Column Collision", str(exc))
                return
            new_df = self._df.with_columns(new_series.alias(clean_name))
            self._commit_df(new_df, "string_op", f"{last_op}: {last_col} → {clean_name}", {"col": last_col, "op": last_op, "spec": last_spec})
            self.operation_applied.emit(f"✅ Created column '{clean_name}'")
        else:
            new_df = apply_column_update(self._df, col, new_series)
            self._commit_df(new_df, "string_op", f"{last_op}: {last_col}", {"col": last_col, "op": last_op, "spec": last_spec})
            self.operation_applied.emit(f"✅ Applied to '{col}'")
        self.btn_str_apply.setEnabled(False)
        self._apply_states["string"] = False
        self._set_processing(False, "string")

    # -- Slots: Numeric Clean -----------------------------------------------

    def _numeric_op_key(self, display_name: str) -> str:
        """Map a combo display name to the backend 'numeric_clean' op key."""
        return NUMERIC_CLEAN_OP_KEYS.get(display_name, "")

    def _on_num_op_changed(self, text: str) -> None:
        """Handle the num op changed event."""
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
        elif "(IQR)" in text:
            self.num_iqr = QDoubleSpinBox()
            self.num_iqr.setRange(1.0, 5.0)
            self.num_iqr.setSingleStep(0.1)
            self.num_iqr.setValue(1.5)
            self.num_iqr.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("IQR multiplier:"))
            self.num_options_layout.addWidget(self.num_iqr)
        elif "(Z-score)" in text:
            self.num_z = QDoubleSpinBox()
            self.num_z.setRange(1.0, 10.0)
            self.num_z.setSingleStep(0.5)
            self.num_z.setValue(3.0)
            self.num_z.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("Z-score threshold:"))
            self.num_options_layout.addWidget(self.num_z)
        elif "(MAD" in text:
            self.num_mad = QDoubleSpinBox()
            self.num_mad.setRange(1.0, 10.0)
            self.num_mad.setSingleStep(0.5)
            self.num_mad.setValue(3.5)
            self.num_mad.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("MAD threshold:"))
            self.num_options_layout.addWidget(self.num_mad)
        elif "percentile" in text:
            self.num_pct_low = QDoubleSpinBox()
            self.num_pct_low.setRange(0.0, 25.0)
            self.num_pct_low.setSingleStep(0.5)
            self.num_pct_low.setValue(1.0)
            self.num_pct_low.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("Lower percentile %:"))
            self.num_options_layout.addWidget(self.num_pct_low)
            self.num_pct_high = QDoubleSpinBox()
            self.num_pct_high.setRange(75.0, 100.0)
            self.num_pct_high.setSingleStep(0.5)
            self.num_pct_high.setValue(99.0)
            self.num_pct_high.valueChanged.connect(self._reset_numeric_preview)
            self.num_options_layout.addWidget(QLabel("Upper percentile %:"))
            self.num_options_layout.addWidget(self.num_pct_high)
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
        """Handle the num preview event."""
        if self._df is None:
            return
        col = self.cmb_num_col.currentText()
        op = self.cmb_num_op.currentText()
        kwargs = {}
        if "Clamp" in op:
            kwargs["min"] = self.num_min.value()
            kwargs["max"] = self.num_max.value()
        elif "(IQR)" in op:
            kwargs["iqr_multiplier"] = self.num_iqr.value()
        elif "(Z-score)" in op:
            kwargs["z_threshold"] = self.num_z.value()
        elif "(MAD" in op:
            kwargs["mad_threshold"] = self.num_mad.value()
        elif "percentile" in op:
            kwargs["lower_pct"] = self.num_pct_low.value()
            kwargs["upper_pct"] = self.num_pct_high.value()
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
            result, op_warnings, q_before, q_after = numeric_clean_with_report(series, op_key, **kwargs)
            if op_key == "round" and int(kwargs.get("decimals", 0) or 0) > 8:
                n_changed = count_changed_values(series, result)
            else:
                n_changed = count_changed_values(series.round(8), result.round(8))
            scope_txt = (
                f" (Sample preview: {prev_df.height:,} of {self._df.height:,} rows)"
                if sampled
                else f" (Full data: {self._df.height:,} rows)"
            )
            full_q = series_quality_counts(self._df[col].cast(pl.Float64, strict=False))
            qual_note = (
                f" · Full col: {full_q['null_count']:,} null, "
                f"{full_q['nan_count']:,} NaN, {full_q['inf_count']:,} +/-inf"
            )
            warn_note = f" · ⚠ {'; '.join(op_warnings)}" if op_warnings else ""
            self.lbl_num_preview.setText(
                f"{n_changed:,} values will change{scope_txt}{qual_note}{warn_note}"
            )
            self._fill_preview_table(self.table_num_preview,
                                     series.head(20).cast(pl.String),
                                     result.head(20).round(4).cast(pl.String))
            can_apply = n_changed > 0 or sampled
            self._num_preview_rev = frame_revision_token(self._df)
            self.btn_num_apply.setEnabled(can_apply)
            self._apply_states["numeric"] = can_apply
        except Exception as exc:
            QMessageBox.critical(self, "Preview Error", str(exc))

    def _on_num_apply(self) -> None:
        """Handle the num apply event."""
        if self._df is None:
            return
        if getattr(self, "_num_preview_rev", None) not in (None, frame_revision_token(self._df)):
            QMessageBox.warning(self, "Stale Preview", "Data changed since preview. Please click Preview again.")
            self._reset_numeric_preview()
            return
        col = self.cmb_num_col.currentText()
        self._last_num_col = col
        op = self.cmb_num_op.currentText()
        kwargs = {}
        if "Clamp" in op:
            kwargs["min"] = self.num_min.value()
            kwargs["max"] = self.num_max.value()
        elif "(IQR)" in op:
            kwargs["iqr_multiplier"] = self.num_iqr.value()
        elif "(Z-score)" in op:
            kwargs["z_threshold"] = self.num_z.value()
        elif "(MAD" in op:
            kwargs["mad_threshold"] = self.num_mad.value()
        elif "percentile" in op:
            kwargs["lower_pct"] = self.num_pct_low.value()
            kwargs["upper_pct"] = self.num_pct_high.value()
        elif "Round" in op:
            kwargs["decimals"] = self.num_decimals.value()
        elif "custom value" in op:
            kwargs["value"] = self.num_fill.value()

        op_key = self._numeric_op_key(op)
        if not op_key:
            return
        self._last_num_meta = {"col": col, "op_key": op_key, "op_label": op, "kwargs": dict(kwargs)}
        df_snap = self._df
        self._set_processing(True, "numeric")
        self._worker = TransformWorker(self._compute_numeric_clean, col, op_key, kwargs, df_snap)
        self._worker.finished_ok.connect(self._on_numeric_clean_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.finished.connect(self._worker.deleteLater)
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
        meta = getattr(self, "_last_num_meta", {})
        col = getattr(self, "_last_num_col", "") or self.cmb_num_col.currentText()
        self._commit_df(
            new_df,
            "numeric_clean",
            f"{meta.get('op_label', 'Numeric clean')}: {col}",
            {"col": col, "op_key": meta.get("op_key", ""), "kwargs": meta.get("kwargs", {})},
        )
        self.operation_applied.emit(f"✅ Numeric clean applied to '{col}'")
        self.btn_num_apply.setEnabled(False)
        self._apply_states["numeric"] = False
        self._set_processing(False, "numeric")

    # -- Slots: Profile & Duplicates / Missing Rows -------------------------

    def _commit_df(self, new_df: pl.DataFrame, step_type: str, label: str, params: dict) -> None:
        """Apply DataFrame update through pipeline recorder when available."""
        if hasattr(self.bridge, "record_pipeline_step"):
            self.bridge.record_pipeline_step(step_type, label, params, new_df)
        else:
            self.bridge.set_df(new_df)

    def _refresh_profile(self, *_args) -> None:
        """Recompute quality, distribution, and histogram profile for selected column."""
        if self._df is None or self._df.height == 0:
            return
        col = self.cmb_prof_col.currentText()
        if not col or col not in self._df.columns:
            return
        entire = self.cmb_prof_scope.currentIndex() == 1
        sample_max = None if entire else 20_000
        try:
            p = profile_column(self._df, col, sample_max=sample_max)
        except Exception as exc:
            self.lbl_prof_overview.setText(f"Profile error: {exc}")
            return

        scope_lbl = "Entire dataset" if not p.get("is_sampled") else f"Sample {p['analyzed_rows']:,} / {p['total_rows']:,} rows"
        self.lbl_prof_overview.setText(
            f"Dataset: {self._df.height:,} rows × {self._df.width} cols · Scope: {scope_lbl}"
        )
        q = p["quality"]
        self.lbl_prof_quality.setText(
            f"Type: {p['dtype']}\n"
            f"Valid: {q['valid']:,} ({q['valid_pct']:.1f}%) · Null: {q['null']:,}\n"
            f"NaN: {q['nan']:,} · +/-Inf: {q['inf']:,}\n"
            f"Empty '': {q['empty_string']:,} · Whitespace: {q['whitespace_only']:,}"
        )
        d = p["distribution"]
        st = p["stats"]
        top_vals = d.get("top_values", [])
        uniq_scope = (
            f"all {len(top_vals):,} unique"
            if d.get("is_complete_unique")
            else f"top {len(top_vals):,} of {d['distinct_count']:,}"
        )
        stat_lines = [
            f"Distinct: {d['distinct_count']:,} ({uniq_scope}) · Rare (1x): {d['rare_count']:,}"
        ]
        if st:
            if "min" in st:
                stat_lines.append(f"Min: {st['min']} · Median: {st.get('median', '')} · Mean: {st.get('mean', '')} · Max: {st['max']}")
            elif "min_len" in st:
                stat_lines.append(f"Length min: {st['min_len']} · avg: {st['avg_len']} · max: {st['max_len']}")
        self.lbl_prof_stats.setText("\n".join(stat_lines))

        self.table_prof_top.setRowCount(len(top_vals))
        for i, row in enumerate(top_vals):
            for j, val in enumerate((row["value"], f"{row['count']:,}", f"{row['pct']:.2f}%")):
                item = QTableWidgetItem(str(val))
                item.setTextAlignment(Qt.AlignCenter)
                self.table_prof_top.setItem(i, j, item)

        hist = p.get("histogram", [])
        self.table_prof_hist.setRowCount(len(hist))
        for i, row in enumerate(hist):
            for j, val in enumerate((row.get("range", ""), f"{row['count']:,}")):
                item = QTableWidgetItem(str(val))
                item.setTextAlignment(Qt.AlignCenter)
                self.table_prof_hist.setItem(i, j, item)

        auto_fit_index_header(self.table_prof_top)
        auto_fit_index_header(self.table_prof_hist)
        fit_columns_to_content(self.table_prof_top)
        fit_columns_to_content(self.table_prof_hist)

    def _on_standardize_missing_clicked(self) -> None:
        """Convert missing string tokens ('N/A', 'null', '', '-', etc.) to true Null."""
        if self._df is None:
            return
        col = self.cmb_prof_col.currentText()
        if not col or col not in self._df.columns:
            return
        dt = self._df[col].dtype
        if dt in (pl.String, pl.Utf8):
            norm_tokens = ("", "na", "n/a", "null", "none", "nan", "-")
            cleaned = pl.col(col).str.strip_chars().str.to_lowercase()
            n_converted = int(
                self._df.select((pl.col(col).is_not_null() & cleaned.is_in(norm_tokens)).sum()).item() or 0
            )
        elif dt in (pl.Float32, pl.Float64):
            n_converted = int(
                self._df.select(pl.col(col).is_nan().fill_null(False).sum()).item() or 0
            )
        else:
            n_converted = 0
        if n_converted == 0:
            QMessageBox.information(self, "No Missing Tokens", f"No missing-value tokens found in '{col}'.")
            return
        reply = QMessageBox.question(
            self,
            "Standardize Missing Values",
            f"Found {n_converted:,} missing-token value(s) in '{col}' (e.g. 'N/A', 'null', '', '-').\n\nConvert them to true Null?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return
        new_df = standardize_missing_tokens(self._df, col)
        self._commit_df(new_df, "standardize_missing", f"Standardize Nulls: {col}", {"col": col})
        self.operation_applied.emit(f"✅ Standardized {n_converted:,} missing token(s) in '{col}'")

    def _selected_dup_subset(self) -> Optional[list[str]]:
        """Perform selected dup subset."""
        items = self.list_dup_cols.selectedItems()
        return [it.text() for it in items] if items else None

    def _on_dup_scan(self) -> None:
        """Scan exact or subset duplicates without modifying the DataFrame."""
        if self._df is None:
            return
        subset = self._selected_dup_subset()
        report = detect_duplicates(self._df, subset=subset)
        keys = report.get("keys") or list(self._df.columns)
        scope_desc = f"columns {subset}" if subset else "all columns"
        self.lbl_dup_summary.setText(
            f"Scanned {report['rows_total']:,} rows ({scope_desc}):\n"
            f"• Duplicate groups: {report['duplicate_groups']:,} ({report['flagged_rows']:,} rows)\n"
            f"• Extra rows removable (keep first/last): {report['extra_rows']:,}"
        )
        sample_df = (
            self._df.filter(pl.struct(keys).is_duplicated()).head(20)
            if report["flagged_rows"] > 0
            else self._df.head(0)
        )
        self.table_dup_preview.setRowCount(sample_df.height)
        key_cols = keys[:3]
        for i in range(sample_df.height):
            preview_txt = " | ".join(f"{c}={sample_df[c][i]}" for c in key_cols if c in sample_df.columns)
            for j, val in enumerate((preview_txt, "Duplicate")):
                item = QTableWidgetItem(val)
                item.setTextAlignment(Qt.AlignCenter)
                self.table_dup_preview.setItem(i, j, item)
        auto_fit_index_header(self.table_dup_preview)
        fit_columns_to_content(self.table_dup_preview)
        self.btn_dup_apply.setEnabled(report["flagged_rows"] > 0)

    def _on_dup_apply(self) -> None:
        """Apply duplicate flag or row removal after confirmation."""
        if self._df is None:
            return
        subset = self._selected_dup_subset()
        if self.rb_dup_flag.isChecked():
            flag_col = "_is_duplicate"
            allow_rep = False
            if flag_col in self._df.columns:
                reply = QMessageBox.question(
                    self, "Column Exists", f"Column '{flag_col}' already exists. Replace it?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                if reply != QMessageBox.Yes:
                    return
                allow_rep = True
            new_df, info = deduplicate_frame(self._df, subset=subset, action="flag", flag_col=flag_col, allow_replace=allow_rep)
            self._commit_df(
                new_df, "deduplicate", f"Flag duplicates ({info['flagged_rows']:,})",
                {"subset": subset, "action": "flag", "flag_col": flag_col},
            )
            self.operation_applied.emit(f"✅ Flagged {info['flagged_rows']:,} duplicate rows")
            return

        keep_mode = "last" if self.rb_dup_last.isChecked() else ("none" if self.rb_dup_drop_all.isChecked() else "first")
        stats = detect_duplicates(self._df, subset=subset)
        n_rm = int(stats["flagged_rows"]) if keep_mode == "none" else int(stats["extra_rows"])
        n_remaining = max(0, self._df.height - n_rm)
        if n_rm == 0:
            QMessageBox.information(self, "No Duplicates", "No duplicate rows found to remove.")
            return
        reply = QMessageBox.question(
            self,
            "Confirm Row Removal",
            f"This will permanently remove {n_rm:,} duplicate row(s) (keeping {n_remaining:,} rows).\n\nProceed?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        new_df, _info = deduplicate_frame(self._df, subset=subset, keep=keep_mode, action="remove")
        self._commit_df(
            new_df, "deduplicate", f"Remove duplicates ({keep_mode}, -{n_rm:,})",
            {"subset": subset, "keep": keep_mode, "action": "remove"},
        )
        self.operation_applied.emit(f"✅ Removed {n_rm:,} duplicate row(s)")
        self.btn_dup_apply.setEnabled(False)

    def _on_drop_missing_clicked(self) -> None:
        """Drop rows with Nulls in selected/all columns after confirmation."""
        if self._df is None:
            return
        subset = self._selected_dup_subset()
        how = "all" if self.cmb_miss_how.currentIndex() == 1 else "any"
        target_cols = [c for c in (subset or self._df.columns) if c in self._df.columns]
        if not target_cols:
            n_dropped = 0
        else:
            checks = [
                (pl.col(c).is_null() | pl.col(c).is_nan().fill_null(False))
                if self._df[c].dtype in (pl.Float32, pl.Float64)
                else pl.col(c).is_null()
                for c in target_cols
            ]
            bad = checks[0]
            for chk in checks[1:]:
                bad = (bad & chk) if how == "all" else (bad | chk)
            n_dropped = int(self._df.select(bad.sum()).item() or 0)
        n_remaining = max(0, self._df.height - n_dropped)
        if n_dropped == 0:
            QMessageBox.information(self, "No Missing Rows", "No matching rows with missing values found.")
            return
        reply = QMessageBox.question(
            self,
            "Confirm Drop Missing Rows",
            f"This will permanently drop {n_dropped:,} row(s) where {how} selected column(s) are Null "
            f"(leaving {n_remaining:,} rows).\n\nProceed?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        new_df, n_dropped = drop_rows_with_missing(self._df, cols=subset, how=how)
        self._commit_df(
            new_df, "drop_missing_rows", f"Drop missing rows ({how}, -{n_dropped:,})",
            {"cols": subset, "how": how},
        )
        self.operation_applied.emit(f"✅ Dropped {n_dropped:,} row(s) with missing values")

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

    def _retire_active_worker(self) -> None:
        """Detach and stop any previous worker cleanly before launching a new one."""
        prev = getattr(self, "_worker", None)
        if prev is None:
            return
        try:
            prev.finished_ok.disconnect()
            prev.failed.disconnect()
        except Exception:
            pass
        if prev.isRunning():
            try:
                prev.requestInterruption()
                prev.quit()
            except Exception:
                pass
            if prev.isRunning():
                retiring = getattr(self, "_retiring_workers", None)
                if retiring is None:
                    retiring = []
                    self._retiring_workers = retiring
                retiring.append(prev)
                def _drop_retired(w=prev) -> None:
                    try:
                        retiring.remove(w)
                    except ValueError:
                        pass
                try:
                    prev.finished.connect(_drop_retired)
                    if not prev.isRunning():
                        _drop_retired()
                except Exception:
                    pass
        self._worker = None

    def cancel_workers(self) -> None:
        """Cancel any active data cleaner background worker (called on shutdown)."""
        self._retire_active_worker()

    def _on_worker_failed(self, error: str) -> None:
        """Handle worker failure."""
        self._set_processing(False)
        QMessageBox.critical(self, "Operation Failed", error)
        log.error("Worker failed: %s", error)


# Validation patterns live in services.transform_service.VALIDATION_PATTERNS
# (single source of truth, imported at the top of this module). The panel no
# longer keeps its own copy so a label/pattern can never drift between the UI
# and the backend.