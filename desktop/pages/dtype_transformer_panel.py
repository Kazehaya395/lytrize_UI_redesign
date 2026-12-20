"""desktop/pages/dtype_transformer_panel.py -- Data type transformer widget.

Replaces the Streamlit ``show_dtype_transformer()`` with a native Qt panel that:
  - Shows current dtypes for all columns
  - Allows selecting a column and target dtype
  - Preview conversion with success rate and sample before/after
  - Apply transformation
"""

from __future__ import annotations

import logging
from typing import Optional

import polars as pl
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QTableWidget, QTableWidgetItem, QHeaderView,
    QMessageBox, QFrame, QSizePolicy, QLineEdit, QRadioButton,
    QSplitter, QScrollArea,
)

from services.transform_service import preview_dtype_conversion, apply_dtype_conversion
from services.transformation_models import (
    frame_revision_token,
    sample_frame_deterministic,
    validate_output_column_name,
)
from desktop.workers import TransformWorker
from desktop.widgets.icon_registry import make_icon_title
from desktop.widgets.table_index_header import auto_fit_index_header
from desktop.widgets.resizable_table import apply_table_defaults, fit_columns_to_content

log = logging.getLogger(__name__)


class DtypeTransformerPanel(QWidget):
    """Data type transformer panel.

    Emits ``operation_applied`` when a dtype conversion succeeds.
    """

    operation_applied = Signal(str)  # emits success message
    settings_width_changed = Signal(int)

    def __init__(self, bridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge
        self._df: Optional[pl.DataFrame] = None
        self._worker = None
        self._syncing_splitter = False
        self._preview_new_nulls: int = 0

        self._build_ui()
        self._connect_signals()

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        # -- Header --
        header_wrap, _header_lbl = make_icon_title(
            "studio.dtype_transformer",
            "Data Type Inspector & Transformer",
            icon_size=20,
            title_class="sectionTitle",
            spacing=8,
        )
        root.addWidget(header_wrap)

        # -- Current dtypes table --
        self.table_dtypes = QTableWidget()
        self.table_dtypes.setColumnCount(3)
        self.table_dtypes.setHorizontalHeaderLabels(["Column", "Current Dtype", "Sample Value"])
        self.table_dtypes.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table_dtypes.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table_dtypes.setSelectionBehavior(QAbstractItemView.SelectRows)
        # Table styling handled by global _tables_qss
        # The dtypes table is this panel's main content: NO max-height cap.
        # It sits in the body row (stretch=3, below) so it covers ALL of the
        # panel's leftover space instead of leaving dead gaps (UI issues:
        # "table should cover the whole area" / "taking unnecessary space").
        # The panel lives inside a resizable QScrollArea (upload_page), so a
        # tall table can never inflate the splitter pane -- it simply scrolls.
        self.table_dtypes.setMinimumHeight(120)
        # Roomier, centered row-index gutter (UI issue: index numbers were
        # cramped against the first column) and centered cell values.
        # Sized to the rows actually displayed rather than a hard-coded 36px
        # (too wide for a 10-row preview, too narrow -- clipping the numbers
        # -- for a 4+ digit index). See desktop/widgets/table_index_header.py.
        auto_fit_index_header(self.table_dtypes)

        # -- Body: wide dtypes table (left) + resizable transform controls (right) --
        body_splitter = QSplitter(Qt.Horizontal)
        body_splitter.setHandleWidth(7)
        body_splitter.setChildrenCollapsible(False)
        self._body_splitter = body_splitter
        self.table_dtypes.setMinimumWidth(260)
        body_splitter.addWidget(self.table_dtypes)

        # -- Transform controls (right-hand side panel) --
        side_frame = QFrame()
        side_frame.setObjectName("config_panel")
        side_layout = QVBoxLayout(side_frame)
        side_layout.setContentsMargins(12, 12, 12, 12)
        side_layout.setSpacing(8)
        side_frame.setMinimumWidth(280)
        side_frame.setMaximumWidth(900)

        side_layout.addWidget(QLabel("Select column to transform:"))
        self.cmb_col = QComboBox()
        side_layout.addWidget(self.cmb_col)

        side_layout.addWidget(QLabel("Convert to:"))
        self.cmb_target_dtype = QComboBox()
        self.cmb_target_dtype.addItems([
            "object", "string", "int64", "float64", "bool", "category",
            "datetime64[ns]", "date", "time", "timedelta64[ns]",
        ])
        # Combo styling handled by global QSS
        side_layout.addWidget(self.cmb_target_dtype)

        side_layout.addWidget(QLabel("Output destination:"))
        self.rb_replace_col = QRadioButton("Replace selected column")
        self.rb_new_col = QRadioButton("Create new column")
        self.rb_replace_col.setChecked(True)
        side_layout.addWidget(self.rb_replace_col)
        side_layout.addWidget(self.rb_new_col)
        self.txt_new_col = QLineEdit()
        self.txt_new_col.setPlaceholderText("New column name (e.g. col_text)")
        self.txt_new_col.setVisible(False)
        side_layout.addWidget(self.txt_new_col)
        self.rb_new_col.toggled.connect(self._on_output_mode_toggled)
        self.txt_new_col.textChanged.connect(lambda _t: self._clear_preview())

        side_layout.addStretch(1)
        body_splitter.addWidget(side_frame)
        body_splitter.setStretchFactor(0, 3)
        body_splitter.setStretchFactor(1, 2)
        body_splitter.setSizes([560, 440])
        body_splitter.splitterMoved.connect(self._on_splitter_moved)
        root.addWidget(body_splitter, 1)

        # -- Preview result area (spans the full width below the body) --
        controls = QFrame()
        controls.setObjectName("config_panel")
        ctrl_layout = QVBoxLayout(controls)
        ctrl_layout.setContentsMargins(12, 12, 12, 12)
        ctrl_layout.setSpacing(8)

        # Keep the preview area compact: the body row above takes stretch=1,
        # so leftover vertical space never gets smeared into inflated gaps
        # between these rows.
        controls.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)

        # Preview result area
        preview_header_row = QHBoxLayout()
        self.lbl_preview_title = QLabel("")
        self.lbl_preview_title.setProperty("class", "cardSub")
        self.lbl_preview_title.setVisible(False)
        preview_header_row.addWidget(self.lbl_preview_title)
        preview_header_row.addStretch()
        # A close control so a large preview doesn't permanently squeeze the
        # panel -- the user can dismiss the result without losing anything.
        self.btn_clear_preview = QPushButton("Clear Preview")
        self.btn_clear_preview.setVisible(False)
        # Highlighted accent style so the user can spot the dismiss control
        # at a glance (UI issue: the old dark-grey style was nearly invisible
        # against the panel background).
        self.btn_clear_preview.setProperty("kind", "primary")
        preview_header_row.addWidget(self.btn_clear_preview)
        ctrl_layout.addLayout(preview_header_row)

        self.lbl_preview_stats = QLabel("")
        self.lbl_preview_stats.setWordWrap(True)
        self.lbl_preview_stats.setProperty("class", "faint")
        self.lbl_preview_stats.setStyleSheet("font-size: 11px;")
        self.lbl_preview_stats.setVisible(False)
        ctrl_layout.addWidget(self.lbl_preview_stats)

        self.table_preview = QTableWidget()
        self.table_preview.setColumnCount(2)
        self.table_preview.setHorizontalHeaderLabels(["Before", "After"])
        # Readable, scrollable columns instead of Stretch (see resizable_table.py).
        apply_table_defaults(self.table_preview)
        # Explicit min AND max so the preview can never balloon the whole
        # pane -- it scrolls internally instead of forcing the transform
        # controls to shrink out of usability.
        self.table_preview.setMinimumHeight(80)
        self.table_preview.setMaximumHeight(180)
        # Row-index gutter sized to the rows actually shown (the old fixed
        # 36px clipped a 4+ digit index). See table_index_header.py.
        auto_fit_index_header(self.table_preview)
        self.table_preview.setVisible(False)
        ctrl_layout.addWidget(self.table_preview)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.btn_preview = QPushButton("Preview Conversion")
        self.btn_preview.setProperty("kind", "primary")
        self.btn_apply = QPushButton("Apply Transformation")
        self.btn_apply.setEnabled(False)
        self.btn_apply.setProperty("kind", "success")
        btn_row.addWidget(self.btn_preview)
        btn_row.addWidget(self.btn_apply)
        ctrl_layout.addLayout(btn_row)

        root.addWidget(controls)

        # -- Signal connections --
        self.btn_preview.clicked.connect(self._on_preview)
        self.btn_apply.clicked.connect(self._on_apply)
        self.btn_clear_preview.clicked.connect(self._clear_preview)
        self.cmb_col.currentTextChanged.connect(self._on_col_changed)
        self.table_dtypes.cellClicked.connect(self._on_dtype_row_clicked)

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        """Handle the splitter moved event."""
        if self._syncing_splitter:
            return
        sizes = self._body_splitter.sizes()
        if len(sizes) >= 2 and sizes[1] > 0:
            self.settings_width_changed.emit(int(sizes[1]))

    def set_settings_width(self, width: int) -> None:
        """Apply synchronized settings-pane width cleanly without re-emitting."""
        if width <= 0:
            return
        self._pending_settings_width = int(width)
        total = sum(self._body_splitter.sizes()) or max(self.width(), width + 320)
        right_w = max(280, min(width, max(320, total - 240)))
        left_w = max(240, total - right_w)
        self._syncing_splitter = True
        try:
            self._body_splitter.setSizes([left_w, right_w])
        finally:
            self._syncing_splitter = False

    def showEvent(self, event) -> None:
        """Handle widget show initialization."""
        super().showEvent(event)
        pending = getattr(self, "_pending_settings_width", None)
        if pending:
            self.set_settings_width(pending)

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        # Changing the target dtype invalidates any shown preview (it was
        # computed for the previous target), so dismiss it.
        """Connect signals."""
        self.cmb_target_dtype.currentTextChanged.connect(self._on_target_changed)

    def _on_target_changed(self, _text: str) -> None:
        """Stale-preview guard for the 'Convert to' combo."""
        self._clear_preview()

    def _on_output_mode_toggled(self, create_new: bool) -> None:
        """Handle the output mode toggled event."""
        self.txt_new_col.setVisible(bool(create_new))
        if create_new and not self.txt_new_col.text().strip():
            col = self.cmb_col.currentText()
            if col:
                self.txt_new_col.setText(f"{col}_converted")
        self._clear_preview()

    # -- Public API ---------------------------------------------------------

    def set_dataframe(self, df: Any) -> None:
        """Load a DataFrame and populate dtype table."""
        if df is not None and not isinstance(df, pl.DataFrame):
            df = pl.from_pandas(df)
        self._df = df
        if df is None or df.is_empty():
            self.table_dtypes.setRowCount(0)
            self.cmb_col.clear()
            return

        # Populate dtype table (values centered per UI feedback)
        self.table_dtypes.setRowCount(len(df.columns))
        for i, col in enumerate(df.columns):
            non_null = df[col].drop_nulls().head(1)
            sample_val = str(non_null.item(0)) if len(non_null) > 0 else ""
            values = (col, str(df[col].dtype), sample_val)
            for j, val in enumerate(values):
                item = QTableWidgetItem(val)
                item.setTextAlignment(Qt.AlignCenter)
                self.table_dtypes.setItem(i, j, item)

        # Populate column dropdown
        self.cmb_col.clear()
        self.cmb_col.addItems(df.columns)

    # -- Slots --------------------------------------------------------------

    def _on_col_changed(self, text: str) -> None:
        """Update target dtype default when column changes."""
        # Stale preview guard: the old banner/before-after table described a
        # different column -- drop it so it can't be mistaken for the
        # current selection's result.
        self._clear_preview()
        if self._df is None or not text:
            return
        current_dtype = str(self._df[text].dtype)
        dt_low = current_dtype.lower()
        # Try to set a sensible default target
        if "int" in dt_low or "uint" in dt_low:
            idx = self.cmb_target_dtype.findText("int64")
        elif "float" in dt_low or "decimal" in dt_low:
            idx = self.cmb_target_dtype.findText("float64")
        elif "datetime" in dt_low or dt_low == "date":
            idx = self.cmb_target_dtype.findText("datetime64[ns]")
        elif "bool" in dt_low:
            idx = self.cmb_target_dtype.findText("bool")
        elif "categor" in dt_low:
            idx = self.cmb_target_dtype.findText("category")
        else:
            idx = self.cmb_target_dtype.findText("string")
        if idx >= 0:
            self.cmb_target_dtype.setCurrentIndex(idx)

    def _on_dtype_row_clicked(self, row: int, _col: int) -> None:
        """Select the clicked column in the transform dropdown."""
        item = self.table_dtypes.item(row, 0)
        if item is None:
            return
        idx = self.cmb_col.findText(item.text())
        if idx >= 0 and idx != self.cmb_col.currentIndex():
            self.cmb_col.setCurrentIndex(idx)

    def _clear_preview(self) -> None:
        """Dismiss the preview result, returning the panel to a compact state."""
        for widget in (self.lbl_preview_title, self.lbl_preview_stats, self.table_preview,
                       self.btn_clear_preview):
            widget.setVisible(False)
        self._preview_new_nulls = 0
        self.btn_apply.setEnabled(False)

    def _nonsense_conversion(self, current_dtype: str, target: str) -> str:
        """Return a warning string if the requested conversion is nonsensical.

        Converting time/datetime/timedelta values into numeric-targets
        produces garbage silently (e.g. a naive ``astype(float)`` of a
        datetime object), so we pre-screen and refuse with a clear message.
        """
        dt_low = str(current_dtype or "").lower()
        source_is_temporal = (
            dt_low == "date"
            or any(k in dt_low for k in ("datetime", "timedelta", "duration", "time"))
        )
        if source_is_temporal and target in ("int64", "float64"):
            return (
                f"Converting {current_dtype} to {target} is not meaningful. "
                "Use 'datetime64[ns]' → 'date'/'time'/'timedelta64[ns]', or "
                "extract a part first."
            )
        return ""

    def _on_preview(self) -> None:
        """Preview the dtype conversion."""
        if self._df is None:
            return
        col = self.cmb_col.currentText()
        target = self.cmb_target_dtype.currentText()
        if not col or not target:
            return

        try:
            # Refuse nonsensical temporal → numeric conversions up front so
            # the preview can't silently suggest garbage values.
            guard = self._nonsense_conversion(str(self._df[col].dtype), target)
            if guard:
                QMessageBox.warning(self, "Unsupported Conversion", guard)
                self._clear_preview()
                return

            sample_df, is_sampled, total_rows = sample_frame_deterministic(self._df, 20_000)
            sample_series = sample_df[col]
            result = preview_dtype_conversion(sample_series, target)
            if "error" in result:
                QMessageBox.warning(self, "Preview Error", result["error"])
                return

            pct = result["pct"]
            new_nulls = result["new_nulls"]
            total = result["total"]
            success = result["success"]

            # Update preview labels
            self.lbl_preview_title.setVisible(True)
            if pct == 100:
                color = "#10b981"
                icon = "✅"
            elif pct >= 80:
                color = "#f59e0b"
                icon = "⚠️"
            else:
                color = "#ef4444"
                icon = "❌"

            scope_label = (
                f"Sample preview ({total:,} of {total_rows:,} rows)"
                if is_sampled
                else f"Full data ({total:,} rows)"
            )
            self.lbl_preview_title.setText(
                f"{icon} {pct}% success rate — {success:,} of {total:,} values will convert cleanly [{scope_label}]"
            )
            self.lbl_preview_title.setStyleSheet(
                f"font-size: 13px; font-weight: 600; color: {color};"
            )

            null_msg = (
                f"⚠️ {new_nulls:,} value(s) in {scope_label.lower()} will become null (unconvertible → null)"
                if new_nulls
                else "No new null values will be introduced."
            )
            dest_name = (
                self.txt_new_col.text().strip()
                if self.rb_new_col.isChecked()
                else col
            )
            self.lbl_preview_stats.setText(
                f"{null_msg}\nOutput: '{dest_name}' ({result['dtype_after']})"
            )
            self.lbl_preview_stats.setVisible(True)

            # Fill preview table
            before_vals = result["sample_df"]["Before"].head(10).to_list()
            after_vals = result["sample_df"]["After"].head(10).to_list()
            self.table_preview.setRowCount(len(before_vals))
            for i in range(len(before_vals)):
                for j, val in enumerate((str(before_vals[i]),
                                         str(after_vals[i]))):
                    item = QTableWidgetItem(val)
                    item.setTextAlignment(Qt.AlignCenter)
                    self.table_preview.setItem(i, j, item)
            self.table_preview.setVisible(True)
            self.btn_clear_preview.setVisible(True)
            fit_columns_to_content(self.table_preview)

            self._preview_rev = frame_revision_token(self._df)
            self._preview_new_nulls = int(new_nulls)
            self.btn_apply.setEnabled(True)
            if new_nulls > 0:
                action_note = (
                    f"Apply will write '{dest_name}' with the flagged values set to null."
                    if self.rb_new_col.isChecked()
                    else "Apply will permanently replace the flagged values with null."
                )
                self.lbl_preview_stats.setText(
                    self.lbl_preview_stats.text() + f"\n\n{action_note}"
                )

        except Exception as exc:
            QMessageBox.critical(self, "Preview Error", str(exc))
            log.error("Preview conversion failed: %s", exc)

    def _on_apply(self) -> None:
        """Apply the dtype conversion in a background thread."""
        if self._df is None:
            return
        if getattr(self, "_preview_rev", None) not in (None, frame_revision_token(self._df)):
            QMessageBox.warning(self, "Stale Preview", "Data changed since preview. Please run Preview again.")
            self._clear_preview()
            return
        col = self.cmb_col.currentText()
        target = self.cmb_target_dtype.currentText()
        if not col or not target:
            return
        create_new = bool(self.rb_new_col.isChecked())
        out_col = self.txt_new_col.text().strip() if create_new else col
        if create_new:
            try:
                out_col = validate_output_column_name(
                    out_col, self._df.columns, mode="new_column", allow_strip=False
                )
            except ValueError as exc:
                QMessageBox.warning(self, "Invalid Output Column", str(exc))
                return

        if getattr(self, "_preview_new_nulls", 0) > 0:
            dest_desc = (
                f"new column '{out_col}'"
                if create_new
                else f"column '{col}' in place"
            )
            reply = QMessageBox.question(
                self,
                "Confirm Lossy Conversion",
                f"Preview detected {self._preview_new_nulls:,} value(s) that could not be converted "
                f"to '{target}' and will become Null in {dest_desc}.\n\nProceed with conversion?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        self.btn_apply.setEnabled(False)
        self.btn_preview.setEnabled(False)
        self._pending_col, self._pending_target, self._pending_out = col, target, out_col
        self._worker = TransformWorker(
            lambda df, c, t, oc, rep: apply_dtype_conversion(
                df, c, t, output_col=oc, allow_replace=rep
            ),
            self._df,
            col,
            target,
            out_col,
            not create_new,
        )
        self._worker.finished_ok.connect(self._on_apply_finished)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.start()

    def _on_apply_finished(self, new_df: pl.DataFrame) -> None:
        """Handle successful dtype conversion."""
        src_col = getattr(self, "_pending_col", "?")
        target = getattr(self, "_pending_target", "?")
        out_col = getattr(self, "_pending_out", src_col)
        if hasattr(self.bridge, "record_pipeline_step"):
            self.bridge.record_pipeline_step(
                "dtype_convert",
                f"Type: {src_col} → {target}" + (f" ({out_col})" if out_col != src_col else ""),
                {"col": src_col, "target": target, "output_col": out_col, "allow_replace": out_col == src_col},
                new_df,
            )
        else:
            self.bridge.set_df(new_df)
        self.operation_applied.emit(
            f"✅ Converted '{src_col}' → '{out_col}' ({target})")
        # The applied result is now the live data (dtype table re-syncs via
        # df_changed); the old preview described pre-conversion values, so
        # dismiss it rather than leaving a stale before/after on screen.
        self._clear_preview()
        self.btn_apply.setEnabled(False)
        self.btn_preview.setEnabled(True)
        self.set_dataframe(new_df)

    def _on_worker_failed(self, error: str) -> None:
        """Handle worker failure."""
        self.btn_apply.setEnabled(True)
        self.btn_preview.setEnabled(True)
        QMessageBox.critical(self, "Conversion Failed", error)
        log.error("Worker failed: %s", error)