"""desktop/pages/excel_loader_panel.py -- Excel multi-sheet browser and table builder.

Two-column workspace matching Column Manager / Data Cleaner / Dtype Transformer:
  - Left: compact sheet list + Single Sheet or Multi-Sheet Join settings
  - Right: live Preview & Impact table (50-row sample) before applying changes
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Optional

import polars as pl
from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from desktop.widgets.icon_registry import make_icon_title
from desktop.widgets.resizable_table import apply_table_defaults, fit_columns_to_content
from desktop.widgets.table_index_header import auto_fit_index_header
from services.data_engine import (
    excel_sheet_columns,
    excel_sheet_names,
    read_excel_fast,
)
from services.dataset_composer import ComposeSource, compose_join, suggest_join_keys

log = logging.getLogger(__name__)


def _to_polars(df) -> pl.DataFrame:
    """Convert a pandas frame to Polars at the Excel boundary."""
    if df is None:
        return pl.DataFrame()
    if isinstance(df, pl.DataFrame):
        return df
    try:
        return pl.from_pandas(df, include_index=False)
    except Exception as exc:
        log.error("could not convert the Excel sheet to Polars: %s", exc)
        return pl.DataFrame()


def _flex_field(widget: QWidget, min_w: int = 160, max_w: int = 520) -> None:
    """Allow input controls to grow with the resizable settings pane cleanly."""
    widget.setMinimumWidth(min_w)
    widget.setMaximumWidth(max_w)
    widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)


class CheckableComboBox(QComboBox):
    """Compact QComboBox with checkable multi-select items in its dropdown."""

    selection_changed = Signal()

    def __init__(self, placeholder: str = "Select…", parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._placeholder = placeholder
        self._model = QStandardItemModel(self)
        self.setModel(self._model)
        self.setEditable(True)
        self.lineEdit().setReadOnly(True)
        self.lineEdit().setPlaceholderText(placeholder)
        self.lineEdit().installEventFilter(self)
        self.view().viewport().installEventFilter(self)
        self._model.itemChanged.connect(self._on_item_changed)
        self._update_display_text()

    def eventFilter(self, obj, event):  # noqa: N802
        """Intercept and filter Qt events."""
        if obj is self.lineEdit() and event.type() == QEvent.MouseButtonRelease:
            self.showPopup()
            return True
        if obj is self.view().viewport() and event.type() == QEvent.MouseButtonRelease:
            idx = self.view().indexAt(event.pos())
            if idx.isValid():
                item = self._model.itemFromIndex(idx)
                if item is not None and item.isEnabled():
                    new_state = (
                        Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked
                    )
                    item.setCheckState(new_state)
                    return True
        return super().eventFilter(obj, event)

    def _on_item_changed(self, _item: QStandardItem) -> None:
        """Handle the item changed event."""
        self._update_display_text()
        self.selection_changed.emit()

    def _update_display_text(self) -> None:
        """Update display text."""
        selected = self.selected_items()
        total = self._model.rowCount()
        if not selected:
            self.lineEdit().setText("")
            self.lineEdit().setPlaceholderText(self._placeholder)
        elif len(selected) == total and total > 1:
            self.lineEdit().setText(f"All {total} selected ({', '.join(selected[:2])}{'…' if total > 2 else ''})")
        elif len(selected) <= 2:
            self.lineEdit().setText(", ".join(selected))
        else:
            self.lineEdit().setText(f"{len(selected)} selected ({', '.join(selected[:2])}…)")

    def set_items(self, items: list[str], *, checked: Optional[set[str]] = None, check_all: bool = False) -> None:
        """Set items."""
        self._model.blockSignals(True)
        self._model.clear()
        for name in items:
            it = QStandardItem(str(name))
            it.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            is_chk = check_all or (checked is not None and name in checked)
            it.setData(Qt.Checked if is_chk else Qt.Unchecked, Qt.CheckStateRole)
            self._model.appendRow(it)
        self._model.blockSignals(False)
        self._update_display_text()

    def selected_items(self) -> list[str]:
        """Perform selected items."""
        out: list[str] = []
        for r in range(self._model.rowCount()):
            it = self._model.item(r)
            if it is not None and it.checkState() == Qt.Checked:
                out.append(it.text())
        return out


class _LazySheets(Mapping):
    """``{sheet_name: DataFrame}`` that parses each sheet on first access."""

    def __init__(self, names, loader):
        """Initialize the instance and its state."""
        self._names = list(names)
        self._loader = loader
        self._cache: dict = {}

    def __getitem__(self, key):
        """Implement Python `getitem` behavior."""
        if key not in self._names:
            raise KeyError(key)
        if key not in self._cache:
            self._cache[key] = self._loader(key)
        return self._cache[key]

    def __iter__(self):
        """Implement Python `iter` behavior."""
        return iter(self._names)

    def __len__(self):
        """Implement Python `len` behavior."""
        return len(self._names)

    def __contains__(self, key):
        """Implement Python `contains` behavior."""
        return key in self._names

    def get(self, key, default=None):
        """Return the widget."""
        if key not in self._names:
            return default
        try:
            return self[key]
        except Exception as exc:
            log.debug("_LazySheets.get failed for %r: %s", key, exc)
            return default

    def loaded(self) -> list:
        """Names actually parsed so far -- used by tests and diagnostics."""
        return list(self._cache)


def _xlsx_row_count(file_path: Optional[str], sheet_name: str) -> Optional[int]:
    """Row count for *sheet_name* read straight from the xlsx XML."""
    if not file_path or not sheet_name:
        return None
    try:
        import re
        import zipfile
        from xml.etree import ElementTree

        with zipfile.ZipFile(file_path) as zf:
            names = zf.namelist()
            index = _xlsx_sheet_part(zf, sheet_name, ElementTree)
            if index is None or index not in names:
                parts = [
                    n for n in names
                    if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
                ]
                if len(parts) != 1:
                    return None
                index = parts[0]
            with zf.open(index) as fh:
                head = fh.read(8192).decode("utf-8", "ignore")
        match = re.search(r'<dimension[^>]*ref="[A-Z]+\d+:([A-Z]+)(\d+)"', head)
        if not match:
            return None
        return int(match.group(2)) - 1
    except Exception as exc:
        log.debug("_xlsx_row_count failed for %r: %s", sheet_name, exc)
        return None


def _xlsx_sheet_part(zf, sheet_name: str, ElementTree) -> Optional[str]:
    """Zip path of *sheet_name*'s worksheet part, via workbook.xml + rels."""
    ns_r = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    _MAX_XML_BYTES = 10 * 1024 * 1024
    def _safe_read_xml(member: str) -> bytes:
        info = zf.getinfo(member)
        if info.file_size > _MAX_XML_BYTES:
            raise ValueError(f"XLSX XML part {member!r} exceeds 10 MB safety limit")
        with zf.open(info) as fh:
            raw = fh.read(_MAX_XML_BYTES + 1)
        if len(raw) > _MAX_XML_BYTES:
            raise ValueError(f"XLSX XML part {member!r} exceeded decompressed size limit")
        return raw

    try:
        wb = ElementTree.fromstring(_safe_read_xml("xl/workbook.xml"))
        rel_id = None
        for sheet in wb.iter():
            if sheet.tag.endswith("}sheet") and sheet.get("name") == sheet_name:
                rel_id = sheet.get(f"{ns_r}id")
                break
        if not rel_id:
            return None
        rels = ElementTree.fromstring(_safe_read_xml("xl/_rels/workbook.xml.rels"))
        for rel in rels:
            if rel.get("Id") == rel_id:
                target = (rel.get("Target") or "").lstrip("/")
                return target if target.startswith("xl/") else "xl/" + target
    except Exception as exc:
        log.debug("_xlsx_sheet_part failed for %r: %s", sheet_name, exc)
    return None


class ExcelLoaderPanel(QWidget):
    """Excel multi-sheet loader panel with 2-column Settings + Preview layout."""

    sheet_selected = Signal(object, str)      # emits pl.DataFrame, sheet_name
    merged_table_ready = Signal(object, str)  # emits pl.DataFrame, description
    settings_width_changed = Signal(int)

    def __init__(self, bridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge
        self._file_path: Optional[str] = None
        self._excel = None
        self._sheets: Mapping[str, object] = {}
        self._sheet_names: list[str] = []
        self._col_cache: dict[str, list[str]] = {}
        self._shape_cache: dict[str, Optional[tuple[int, int]]] = {}
        self._sample_cache: dict[str, pl.DataFrame] = {}
        self._merge_worker = None
        self._syncing_splitter = False

        self._build_ui()
        self._connect_signals()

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

        # Left: scrollable settings pane
        left = QFrame()
        left.setObjectName("cm_settings")
        left.setMinimumWidth(360)
        left_outer = QVBoxLayout(left)
        left_outer.setContentsMargins(4, 4, 4, 4)
        left_outer.setSpacing(8)

        header_wrap, _header_lbl = make_icon_title(
            "studio.excel_sheets",
            "Excel Workbook Browser",
            icon_size=20,
            title_class="sectionTitle",
            spacing=8,
        )
        left_outer.addWidget(header_wrap)

        settings_scroll = QScrollArea()
        settings_scroll.setWidgetResizable(True)
        settings_scroll.setFrameShape(QFrame.NoFrame)
        settings_inner = QWidget()
        settings_lay = QVBoxLayout(settings_inner)
        settings_lay.setContentsMargins(2, 2, 6, 4)
        settings_lay.setSpacing(10)

        # Compact sheet list
        lbl_sheets = QLabel("Sheets in workbook:")
        lbl_sheets.setProperty("class", "muted")
        settings_lay.addWidget(lbl_sheets)

        self.list_sheets = QListWidget()
        self.list_sheets.setMaximumHeight(96)
        settings_lay.addWidget(self.list_sheets)

        # Mode selector (horizontal compact radios)
        mode_row = QHBoxLayout()
        mode_row.setSpacing(14)
        self.rb_single = QRadioButton("Single Sheet")
        self.rb_single.setProperty("accentLabel", True)
        self.rb_single.setChecked(True)
        self.rb_unified = QRadioButton("Model Multiple Sheets (Join)")
        self.rb_unified.setProperty("accentLabel", True)
        mode_row.addWidget(self.rb_single)
        mode_row.addWidget(self.rb_unified)
        mode_row.addStretch()
        settings_lay.addLayout(mode_row)

        # -- Single sheet controls --
        self.single_controls = QWidget()
        single_layout = QVBoxLayout(self.single_controls)
        single_layout.setContentsMargins(0, 2, 0, 0)
        single_layout.setSpacing(8)

        single_form = QFormLayout()
        single_form.setContentsMargins(0, 0, 0, 0)
        single_form.setSpacing(8)
        self.cmb_single_sheet = QComboBox()
        _flex_field(self.cmb_single_sheet)
        single_form.addRow("Sheet:", self.cmb_single_sheet)
        single_layout.addLayout(single_form)

        self.lbl_sheet_info = QLabel("")
        self.lbl_sheet_info.setWordWrap(True)
        self.lbl_sheet_info.setProperty("class", "faint")
        self.lbl_sheet_info.setStyleSheet("font-size: 11px;")
        single_layout.addWidget(self.lbl_sheet_info)

        single_btn_row = QHBoxLayout()
        single_btn_row.setSpacing(8)
        self.btn_preview_sheet = QPushButton("Preview Sheet")
        self.btn_preview_sheet.setProperty("kind", "secondary")
        self.btn_use_sheet = QPushButton("Use This Sheet →")
        self.btn_use_sheet.setProperty("kind", "primary")
        single_btn_row.addWidget(self.btn_preview_sheet)
        single_btn_row.addWidget(self.btn_use_sheet)
        single_btn_row.addStretch()
        single_layout.addLayout(single_btn_row)

        settings_lay.addWidget(self.single_controls)

        # -- Unified table builder controls --
        self.unified_controls = QWidget()
        self.unified_controls.setVisible(False)
        unified_layout = QVBoxLayout(self.unified_controls)
        unified_layout.setContentsMargins(0, 2, 0, 0)
        unified_layout.setSpacing(8)

        join_form = QFormLayout()
        join_form.setContentsMargins(0, 0, 0, 0)
        join_form.setSpacing(8)

        self.cmb_fact = QComboBox()
        _flex_field(self.cmb_fact)
        join_form.addRow("Step 1 — Fact table:", self.cmb_fact)

        self.cmb_dims = CheckableComboBox("Select dimension sheet(s)…")
        _flex_field(self.cmb_dims)
        join_form.addRow("Step 2 — Dimensions:", self.cmb_dims)
        unified_layout.addLayout(join_form)

        # Step 3: Join configuration
        self.step3_group = QWidget()
        step3_layout = QVBoxLayout(self.step3_group)
        step3_layout.setContentsMargins(0, 4, 0, 0)
        step3_layout.setSpacing(6)
        lbl_step3 = QLabel("Step 3 — Map join keys:")
        lbl_step3.setProperty("class", "muted")
        step3_layout.addWidget(lbl_step3)
        self.join_configs_layout = QVBoxLayout()
        self.join_configs_layout.setSpacing(8)
        step3_layout.addLayout(self.join_configs_layout)
        unified_layout.addWidget(self.step3_group)

        self.merge_progress = QProgressBar()
        self.merge_progress.setRange(0, 0)
        self.merge_progress.setFixedHeight(4)
        self.merge_progress.setVisible(False)
        unified_layout.addWidget(self.merge_progress)

        merge_btn_row = QHBoxLayout()
        merge_btn_row.setSpacing(8)
        self.btn_preview_merge = QPushButton("Preview Merge")
        self.btn_preview_merge.setProperty("kind", "secondary")
        self.btn_build_merged = QPushButton("Build Merged Table →")
        self.btn_build_merged.setProperty("kind", "primary")
        merge_btn_row.addWidget(self.btn_preview_merge)
        merge_btn_row.addWidget(self.btn_build_merged)
        merge_btn_row.addStretch()
        unified_layout.addLayout(merge_btn_row)

        settings_lay.addWidget(self.unified_controls)
        settings_lay.addStretch(1)

        settings_scroll.setWidget(settings_inner)
        left_outer.addWidget(settings_scroll, stretch=1)
        self.body_splitter.addWidget(left)

        # Right: scrollable preview & impact panel (matches ColumnManagerPanel)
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
        prev_inner.setMinimumSize(300, 200)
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
        self.table_preview.setMinimumHeight(180)
        prev_inner_lay.addWidget(self.table_preview, stretch=1)

        self.lbl_preview_status = QLabel("Click 'Preview Sheet' or 'Preview Merge' to inspect rows here.")
        self.lbl_preview_status.setWordWrap(True)
        self.lbl_preview_status.setProperty("class", "muted")
        prev_inner_lay.addWidget(self.lbl_preview_status)

        self.preview_scroll.setWidget(prev_inner)
        right_lay.addWidget(self.preview_scroll, stretch=1)

        self.body_splitter.addWidget(right)
        self.body_splitter.setStretchFactor(0, 0)
        self.body_splitter.setStretchFactor(1, 1)
        self.body_splitter.setSizes([520, 740])
        self.body_splitter.splitterMoved.connect(self._on_body_splitter_moved)
        root.addWidget(self.body_splitter, stretch=1)

        # -- Signal connections --
        self.rb_single.toggled.connect(self._on_mode_changed)
        self.list_sheets.itemSelectionChanged.connect(self._on_sheet_selected)
        self.cmb_single_sheet.currentTextChanged.connect(self._on_single_sheet_changed)
        self.btn_preview_sheet.clicked.connect(self._on_preview_single_sheet)
        self.btn_use_sheet.clicked.connect(self._on_use_sheet)
        self.cmb_fact.currentTextChanged.connect(self._on_fact_changed)
        self.cmb_dims.selection_changed.connect(self._on_dims_changed)
        self.btn_preview_merge.clicked.connect(self._on_preview_merge)
        self.btn_build_merged.clicked.connect(
            lambda _checked=False: self._on_build_merged(async_mode=True)
        )

    def _connect_signals(self) -> None:
        """Connect signals."""
        pass

    # -- Splitter sync (matches ColumnManagerPanel) -------------------------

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
        sizes = self.body_splitter.sizes()
        total = sum(sizes) if sizes else 0
        if total <= 0:
            return
        left_w = max(360, min(width, max(360, total - 240)))
        right_w = max(240, total - left_w)
        self._syncing_splitter = True
        try:
            self.body_splitter.setSizes([left_w, right_w])
        finally:
            self._syncing_splitter = False

    # -- Preview helpers ----------------------------------------------------

    def _clear_preview_table(self, status: str) -> None:
        """Clear preview table."""
        self.lbl_expr_summary.setVisible(False)
        self.lbl_expr_summary.setText("")
        self.table_preview.clear()
        self.table_preview.setColumnCount(0)
        self.table_preview.setRowCount(0)
        self.lbl_preview_status.setText(status)

    def _populate_preview_table(
        self,
        df: pl.DataFrame,
        *,
        summary: str = "",
        status: str = "",
        max_rows: int = 50,
    ) -> None:
        """Populate preview table."""
        pdf = _to_polars(df)
        if summary:
            self.lbl_expr_summary.setText(summary)
            self.lbl_expr_summary.setVisible(True)
        else:
            self.lbl_expr_summary.setVisible(False)

        sample = pdf.head(max_rows)
        cols = [str(c) for c in sample.columns]
        self.table_preview.clear()
        self.table_preview.setColumnCount(len(cols))
        self.table_preview.setHorizontalHeaderLabels(cols)
        self.table_preview.setRowCount(sample.height)

        for r_idx, row in enumerate(sample.iter_rows()):
            for c_idx, val in enumerate(row):
                txt = "" if val is None else str(val)
                item = QTableWidgetItem(txt)
                self.table_preview.setItem(r_idx, c_idx, item)

        fit_columns_to_content(self.table_preview)
        auto_fit_index_header(self.table_preview)
        if status:
            self.lbl_preview_status.setText(status)

    def notify_applied(self, message: str) -> None:
        """Show confirmation in the right-hand preview status after applying."""
        self.lbl_preview_status.setText(message)

    # -- Public API ---------------------------------------------------------

    def load_file(self, file_path: str) -> None:
        """Load an Excel workbook via Rust calamine (``fastexcel``), lazily."""
        self._file_path = file_path
        self._sheet_names = []
        self._col_cache = {}
        self._shape_cache = {}
        self._sample_cache = {}

        try:
            self._sheet_names = list(excel_sheet_names(file_path))
            self._excel = file_path
            self._sheets = _LazySheets(
                self._sheet_names,
                lambda name: read_excel_fast(file_path, name),
            )

            self.list_sheets.clear()
            for name in self._sheet_names:
                shape = self._peek_shape(name)
                if shape is None:
                    label = name
                else:
                    label = f"{name} — {shape[0]:,} rows × {shape[1]} cols"
                item = QListWidgetItem(label)
                item.setData(Qt.UserRole, name)
                self.list_sheets.addItem(item)

            self.cmb_single_sheet.blockSignals(True)
            self.cmb_single_sheet.clear()
            self.cmb_single_sheet.addItems(self._sheet_names)
            self.cmb_single_sheet.blockSignals(False)

            self.cmb_fact.blockSignals(True)
            self.cmb_fact.clear()
            self.cmb_fact.addItems(self._sheet_names)
            self.cmb_fact.blockSignals(False)

            self._refresh_dim_choices()

            if self._sheet_names:
                self.list_sheets.setCurrentRow(0)
                self._on_single_sheet_changed(self._sheet_names[0])

        except Exception as exc:
            QMessageBox.critical(self, "Load Error", f"Failed to read Excel file:\n{exc}")
            log.error("Failed to load Excel file: %s", exc)

    def _refresh_dim_choices(self) -> None:
        """Populate Step 2 Dimensions dropdown excluding the currently selected Fact table."""
        fact_name = self.cmb_fact.currentText()
        prev_selected = set(self.cmb_dims.selected_items())
        candidates = [n for n in self._sheet_names if n != fact_name]
        kept = prev_selected & set(candidates)
        if not kept and len(candidates) == 1:
            kept = {candidates[0]}
        self.cmb_dims.set_items(candidates, checked=kept)

    def _sheet_columns(self, name: str) -> list[str]:
        """Return *name*'s column headers without reading row data."""
        if name in self._col_cache:
            return self._col_cache[name]
        cache = getattr(self._sheets, "_cache", None)
        if isinstance(cache, dict) and name in cache:
            cols = [str(c) for c in cache[name].columns]
            self._col_cache[name] = cols
            return cols
        if self._file_path and name in self._sheet_names:
            try:
                cols = list(excel_sheet_columns(self._file_path, name))
                self._col_cache[name] = cols
                return cols
            except Exception:
                pass
        df = self._sheets[name]
        cols = [str(c) for c in df.columns]
        self._col_cache[name] = cols
        return cols

    def _peek_shape(self, name: str) -> Optional[tuple[int, int]]:
        """``(rows, cols)`` for *name* without parsing its cells."""
        if name in self._shape_cache:
            return self._shape_cache[name]
        try:
            cols = self._sheet_columns(name)
            width = len(cols)
            rows = _xlsx_row_count(self._file_path, name)
            res = (rows, width) if (rows is not None and width > 0) else None
            self._shape_cache[name] = res
            return res
        except Exception as exc:
            log.debug("_peek_shape failed for %r: %s", name, exc)
            self._shape_cache[name] = None
            return None

    # -- Slots --------------------------------------------------------------

    def _on_mode_changed(self, _checked: bool) -> None:
        """Toggle between single sheet and unified table modes."""
        if self.rb_single.isChecked():
            self.single_controls.setVisible(True)
            self.unified_controls.setVisible(False)
            self._on_single_sheet_changed(self.cmb_single_sheet.currentText())
        else:
            self.single_controls.setVisible(False)
            self.unified_controls.setVisible(True)
            self._refresh_dim_choices()
            self._on_dims_changed()
            # Preview table in Join mode stays empty until 'Preview Merge' is clicked.
            self._clear_preview_table(
                "Configure Fact, Dimension(s), and Join keys on the left, then click 'Preview Merge' to preview."
            )

    def _on_sheet_selected(self) -> None:
        """Handle sheet selection in the list."""
        item = self.list_sheets.currentItem()
        if not item:
            return
        sheet_name = item.data(Qt.UserRole)
        self.cmb_single_sheet.setCurrentText(sheet_name)

    def _on_single_sheet_changed(self, text: str) -> None:
        """Update info label and populate right-hand 50-row preview in Single Sheet mode."""
        if not text or text not in self._sheets:
            self.lbl_sheet_info.setText("")
            return
        cache = getattr(self._sheets, "_cache", None)
        df = cache[text] if (isinstance(cache, dict) and text in cache) else None
        if df is not None:
            n_rows, n_cols = df.shape[0], df.shape[1]
            sample_df = _to_polars(df).head(50)
        else:
            shape = self._peek_shape(text)
            cached_sample = self._sample_cache.get(text)
            if cached_sample is not None:
                sample_df = cached_sample
            else:
                try:
                    raw_sample = (
                        read_excel_fast(self._file_path, text, n_rows=50)
                        if self._file_path
                        else self._sheets[text]
                    )
                except Exception:
                    raw_sample = self._sheets[text]
                sample_df = _to_polars(raw_sample).head(50)
                self._sample_cache[text] = sample_df
            n_cols = sample_df.shape[1]
            n_rows = shape[0] if shape else sample_df.shape[0]

        n_num = sum(1 for dt in sample_df.schema.values() if dt.is_numeric())
        n_dt = sum(
            1 for dt in sample_df.schema.values()
            if dt in (pl.Date, pl.Datetime, pl.Duration, pl.Time)
        )
        n_cat = max(0, n_cols - n_num - n_dt)

        if df is not None:
            shape_text = f"{n_rows:,} rows × {n_cols} columns"
        else:
            shape = self._peek_shape(text)
            shape_text = (
                f"{shape[0]:,} rows × {n_cols} columns"
                if shape else f"{n_cols} columns"
            )
        self.lbl_sheet_info.setText(
            f"{shape_text}  ·  {n_num} numeric  ·  {n_cat} text  ·  {n_dt} datetime"
        )
        if self.rb_single.isChecked():
            self._populate_preview_table(
                sample_df,
                summary=f"Previewing sheet '{text}' — {shape_text}",
                status=f"Showing {min(50, sample_df.height)} sample rows from '{text}'. Click 'Use This Sheet →' to apply.",
            )

    def _on_preview_single_sheet(self) -> None:
        """Handle the preview single sheet event."""
        sheet_name = self.cmb_single_sheet.currentText()
        if not sheet_name or sheet_name not in self._sheets:
            QMessageBox.warning(self, "No Sheet Selected", "Please select a sheet first.")
            return
        self._on_single_sheet_changed(sheet_name)

    def _on_use_sheet(self) -> None:
        """Emit the selected single sheet."""
        sheet_name = self.cmb_single_sheet.currentText()
        if not sheet_name or sheet_name not in self._sheets:
            QMessageBox.warning(self, "No Sheet Selected", "Please select a sheet first.")
            return
        df = _to_polars(self._sheets[sheet_name])
        self._populate_preview_table(
            df,
            summary=f"Active sheet: '{sheet_name}' — {df.height:,} rows × {df.width} columns",
            status=f"Applied sheet '{sheet_name}' ({df.height:,} rows × {df.width} cols) and recorded in Applied Steps.",
        )
        self.sheet_selected.emit(df, sheet_name)

    def _on_fact_changed(self, _text: str) -> None:
        """Rebuild dimension choices and join configs when the fact table changes."""
        self._refresh_dim_choices()
        self._on_dims_changed()

    def _on_dims_changed(self) -> None:
        """Rebuild join configuration using compact dropdowns (zero full read)."""
        while self.join_configs_layout.count():
            item = self.join_configs_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        fact_name = self.cmb_fact.currentText()
        if not fact_name or fact_name not in self._sheets:
            return

        selected_dims = self.cmb_dims.selected_items()
        if not selected_dims:
            return

        fact_cols = self._sheet_columns(fact_name)

        for dim_name in selected_dims:
            if dim_name not in self._sheets or dim_name == fact_name:
                continue
            dim_cols = self._sheet_columns(dim_name)
            suggested_fact, suggested_dim = suggest_join_keys(fact_cols, dim_cols)

            group = QGroupBox(f"Join: {fact_name} ←→ {dim_name}")
            group.setProperty("dim_name", dim_name)
            layout = QFormLayout(group)
            layout.setSpacing(6)

            cmb_fact_key = QComboBox()
            cmb_fact_key.addItems(fact_cols)
            if suggested_fact in fact_cols:
                cmb_fact_key.setCurrentText(suggested_fact)
            _flex_field(cmb_fact_key)
            layout.addRow("Fact key:", cmb_fact_key)

            cmb_dim_key = QComboBox()
            cmb_dim_key.addItems(dim_cols)
            if suggested_dim in dim_cols:
                cmb_dim_key.setCurrentText(suggested_dim)
            _flex_field(cmb_dim_key)
            layout.addRow("Dim key:", cmb_dim_key)

            cmb_join = QComboBox()
            cmb_join.addItems(["left", "inner", "full"])
            _flex_field(cmb_join)
            layout.addRow("Join type:", cmb_join)

            cmb_cols = CheckableComboBox("Select columns to bring…")
            _flex_field(cmb_cols)

            def _populate_import_cols(_key=None, cc=cmb_cols, cmb=cmb_dim_key, cols=dim_cols):
                active_key = cmb.currentText()
                bringable = [col for col in cols if col != active_key]
                cc.set_items(bringable, check_all=True)

            _populate_import_cols()
            cmb_dim_key.currentTextChanged.connect(_populate_import_cols)
            layout.addRow("Columns:", cmb_cols)

            chk_dedupe = QCheckBox("Deduplicate dimension keys (prevent row fan-out)")
            chk_dedupe.setChecked(True)
            layout.addRow("", chk_dedupe)

            self.join_configs_layout.addWidget(group)

    def _collect_join_specs(self, *, sample_rows: Optional[int] = None) -> tuple[Any, list[dict]]:
        """Collect fact source and dimension join configs."""
        fact_name = self.cmb_fact.currentText()
        cache = getattr(self._sheets, "_cache", None)
        if sample_rows is not None and self._file_path:
            fact_sample = _to_polars(read_excel_fast(self._file_path, fact_name, n_rows=sample_rows))
            fact_source: Any = ComposeSource(name=fact_name, frame=fact_sample)
        elif isinstance(cache, dict) and fact_name in cache:
            fact_source = ComposeSource(name=fact_name, frame=cache[fact_name])
        elif self._file_path:
            fact_source = ComposeSource(name=fact_name, path=self._file_path, sheet_name=fact_name)
        else:
            fact_source = ComposeSource(name=fact_name, frame=self._sheets[fact_name])

        join_configs: list[dict] = []
        for i in range(self.join_configs_layout.count()):
            group = self.join_configs_layout.itemAt(i).widget()
            if not isinstance(group, QGroupBox):
                continue
            layout = group.layout()
            if not isinstance(layout, QFormLayout):
                continue
            fact_key_w = layout.itemAt(0, QFormLayout.FieldRole).widget()
            dim_key_w = layout.itemAt(1, QFormLayout.FieldRole).widget()
            join_type_w = layout.itemAt(2, QFormLayout.FieldRole).widget()
            cols_w = layout.itemAt(3, QFormLayout.FieldRole).widget()
            dedupe_item = layout.itemAt(4, QFormLayout.FieldRole)
            dedupe_w = dedupe_item.widget() if dedupe_item is not None else None

            dim_name = group.property("dim_name")
            if not dim_name or dim_name not in self._sheets:
                continue

            if sample_rows is not None and self._file_path:
                dim_sample = _to_polars(read_excel_fast(self._file_path, dim_name, n_rows=sample_rows))
                dim_source: Any = ComposeSource(name=dim_name, frame=dim_sample)
            elif isinstance(cache, dict) and dim_name in cache:
                dim_source = ComposeSource(name=dim_name, frame=cache[dim_name])
            elif self._file_path:
                dim_source = ComposeSource(name=dim_name, path=self._file_path, sheet_name=dim_name)
            else:
                dim_source = ComposeSource(name=dim_name, frame=self._sheets[dim_name])

            fact_key = fact_key_w.currentText() if isinstance(fact_key_w, QComboBox) else ""
            dim_key = dim_key_w.currentText() if isinstance(dim_key_w, QComboBox) else ""
            join_type = join_type_w.currentText() if isinstance(join_type_w, QComboBox) else "left"
            if isinstance(cols_w, CheckableComboBox):
                selected_cols = cols_w.selected_items()
            elif isinstance(cols_w, QListWidget):
                selected_cols = [
                    cols_w.item(j).text() for j in range(cols_w.count()) if cols_w.item(j).isSelected()
                ]
            else:
                selected_cols = []
            dedupe_dim = bool(dedupe_w.isChecked()) if isinstance(dedupe_w, QCheckBox) else False
            join_configs.append({
                "dim_source": dim_source,
                "dim_name": dim_name,
                "fact_key": fact_key,
                "dim_key": dim_key,
                "join_type": join_type,
                "cols_to_bring": selected_cols,
                "dedupe_dim": dedupe_dim,
            })
        return fact_source, join_configs

    def _on_preview_merge(self) -> None:
        """Preview a 50-row sample of the configured multi-sheet join."""
        fact_name = self.cmb_fact.currentText()
        if not fact_name or fact_name not in self._sheets:
            QMessageBox.warning(self, "No Fact Table", "Please select a fact table.")
            return
        selected_dims = self.cmb_dims.selected_items()
        if not selected_dims:
            QMessageBox.warning(self, "No Dimensions", "Please select at least one dimension table.")
            return
        try:
            fact_source, join_configs = self._collect_join_specs(sample_rows=50)
            res = compose_join(fact_source, join_configs)
            summary = " · ".join(res.log_lines or [f"{fact_name} ←→ {', '.join(selected_dims)}"])
            self._populate_preview_table(
                res.df,
                summary=f"Sample Join Preview: {summary}",
                status=f"Previewing {res.df.height} sampled rows × {res.df.width} columns. Click 'Build Merged Table →' to apply.",
            )
        except Exception as exc:
            QMessageBox.warning(self, "Merge Preview Failed", str(exc))

    def _on_build_merged(self, async_mode: bool = False) -> None:
        """Build the merged table from configured joins via Polars & fastexcel."""
        fact_name = self.cmb_fact.currentText()
        if not fact_name or fact_name not in self._sheets:
            QMessageBox.warning(self, "No Fact Table", "Please select a fact table.")
            return

        selected_dims = self.cmb_dims.selected_items()
        if not selected_dims:
            QMessageBox.warning(self, "No Dimensions", "Please select at least one dimension table.")
            return

        try:
            fact_source, join_configs = self._collect_join_specs()
            if async_mode:
                from desktop.workers import ExcelMergeWorker
                self.btn_build_merged.setEnabled(False)
                self.btn_preview_merge.setEnabled(False)
                self.btn_build_merged.setText("⏳ Joining sheets…")
                self.merge_progress.setVisible(True)
                worker = ExcelMergeWorker(fact_source, join_configs, parent=self)
                worker.finished_ok.connect(self._on_merge_worker_ok)
                worker.failed.connect(self._on_merge_worker_failed)
                worker.finished.connect(worker.deleteLater)
                self._merge_worker = worker
                worker.start()
                return

            res = compose_join(fact_source, join_configs)
            self._finish_merge_emit(res.df, res.log_lines)
        except Exception as exc:
            QMessageBox.critical(self, "Merge Failed", str(exc))
            log.error("Failed to build merged table: %s", exc)

    def _on_merge_worker_ok(self, payload: tuple) -> None:
        """Handle the merge worker ok event."""
        self.merge_progress.setVisible(False)
        self.btn_build_merged.setEnabled(True)
        self.btn_preview_merge.setEnabled(True)
        self.btn_build_merged.setText("Build Merged Table →")
        self._merge_worker = None
        merged, log_lines = payload
        self._finish_merge_emit(merged, log_lines)

    def _on_merge_worker_failed(self, err: str) -> None:
        """Handle the merge worker failed event."""
        self.merge_progress.setVisible(False)
        self.btn_build_merged.setEnabled(True)
        self.btn_preview_merge.setEnabled(True)
        self.btn_build_merged.setText("Build Merged Table →")
        self._merge_worker = None
        QMessageBox.critical(self, "Merge Failed", err)
        log.error("Failed to build merged table: %s", err)

    def _finish_merge_emit(self, merged: pl.DataFrame, log_lines: list[str]) -> None:
        """Perform finish merge emit."""
        summary = "\n".join(log_lines or [])
        polars_df = _to_polars(merged)
        self._populate_preview_table(
            polars_df,
            summary=f"Merged Table: {polars_df.height:,} rows × {polars_df.width} columns",
            status=f"Merged table applied ({polars_df.height:,} rows × {polars_df.width} cols) and recorded in Applied Steps.",
        )
        self.merged_table_ready.emit(polars_df, summary)