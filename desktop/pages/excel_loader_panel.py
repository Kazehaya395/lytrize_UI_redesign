"""desktop/pages/excel_loader_panel.py -- Excel multi-sheet browser and table builder.

Replaces the Streamlit ``show_excel_loader()`` with a native Qt panel that:
  - Shows all sheets in an Excel file with shape/dtype summaries
  - Single sheet mode: select one sheet to analyse
  - Unified Table Builder mode: join multiple sheets via fact/dimension keys
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Optional

import pandas as pd
import polars as pl
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QListWidget, QListWidgetItem, QComboBox, QTableWidget, QTableWidgetItem,
    QHeaderView, QMessageBox, QRadioButton, QButtonGroup, QCheckBox,
    QLineEdit, QFormLayout, QProgressBar, QGroupBox,
)

from services.data_engine import (
    excel_sheet_columns,
    excel_sheet_names,
    read_excel_fast,
)
from services.dataset_composer import ComposeSource, compose_join, suggest_join_keys

log = logging.getLogger(__name__)


def _to_polars(df) -> pl.DataFrame:
    """Convert a pandas frame to Polars at the Excel boundary.

    Excel is the one format Polars cannot read, so pandas does the parsing
    and this is where the result is handed over to the Polars-native
    application. A frame that is already Polars passes straight through.
    """
    if df is None:
        return pl.DataFrame()
    if isinstance(df, pl.DataFrame):
        return df
    try:
        return pl.from_pandas(df, include_index=False)
    except Exception as exc:
        log.error("could not convert the Excel sheet to Polars: %s", exc)
        return pl.DataFrame()


class _LazySheets(Mapping):
    """``{sheet_name: DataFrame}`` that parses each sheet on first access.

    The panel's ``self._sheets[name]`` call sites are all "I need this sheet's
    rows now" -- selection, preview, merge. Only ONE sheet is normally wanted,
    so the mapping loads on ``__getitem__`` and memoises. ``in`` is answered
    from the known sheet-name list, which is why the merge path can still test
    ``dim_name not in self._sheets`` without triggering a read.
    """

    def __init__(self, names, loader):
        self._names = list(names)
        self._loader = loader
        self._cache: dict = {}

    def __getitem__(self, key):
        if key not in self._names:
            raise KeyError(key)
        if key not in self._cache:
            self._cache[key] = self._loader(key)
        return self._cache[key]

    def __iter__(self):
        return iter(self._names)

    def __len__(self):
        return len(self._names)

    def __contains__(self, key):
        return key in self._names

    def get(self, key, default=None):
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
    """Row count for *sheet_name* read straight from the xlsx XML.

    An .xlsx is a zip of XML and the worksheet part declares its extent in
    ``<dimension ref="A1:D5000"/>``, so the row count is available without
    parsing a single cell value. That is what makes the sheet list cheap to
    populate.

    Returns None for any workbook this cannot introspect (.xls, a missing or
    malformed dimension, a zip that is not a spreadsheet); the caller then
    omits the count rather than falling back to a full read. Every failure is
    non-fatal by design: a missing row count is not worth refusing to open
    the file over.
    """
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
                parts = [n for n in names
                         if n.startswith("xl/worksheets/sheet")
                         and n.endswith(".xml")]
                # Only unambiguous when the workbook has a single data sheet.
                if len(parts) != 1:
                    return None
                index = parts[0]
            with zf.open(index) as fh:
                head = fh.read(8192).decode("utf-8", "ignore")
        match = re.search(r'<dimension[^>]*ref="[A-Z]+\d+:([A-Z]+)(\d+)"', head)
        if not match:
            return None
        return int(match.group(2)) - 1          # dimension ref is 1-based
    except Exception as exc:
        log.debug("_xlsx_row_count failed for %r: %s", sheet_name, exc)
        return None


def _xlsx_sheet_part(zf, sheet_name: str, ElementTree) -> Optional[str]:
    """Zip path of *sheet_name*'s worksheet part, via workbook.xml + rels.

    ``ElementTree`` is passed in rather than imported so the caller keeps a
    single import of it inside its own ``try`` -- a local ``import`` here
    would be a fresh name binding that the two helpers do not share.
    """
    ns_r = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    try:
        wb = ElementTree.fromstring(zf.read("xl/workbook.xml"))
        rel_id = None
        for sheet in wb.iter():
            if sheet.tag.endswith("}sheet") and sheet.get("name") == sheet_name:
                rel_id = sheet.get(f"{ns_r}id")
                break
        if not rel_id:
            return None
        rels = ElementTree.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rels:
            if rel.get("Id") == rel_id:
                target = (rel.get("Target") or "").lstrip("/")
                return target if target.startswith("xl/") else "xl/" + target
    except Exception as exc:
        log.debug("_xlsx_sheet_part failed for %r: %s", sheet_name, exc)
    return None


class ExcelLoaderPanel(QWidget):
    """Excel multi-sheet loader panel.

    Emits ``sheet_selected`` when a single sheet is chosen.
    Emits ``merged_table_ready`` when a unified table is built.

    pandas is used INTERNALLY here, and only here, because it is the only
    reader that can parse ``.xlsx`` (Polars cannot). Everything that leaves
    this panel is converted to Polars at the boundary, so no pandas frame
    ever reaches the session.
    """

    sheet_selected = Signal(object, str)      # emits pl.DataFrame, sheet_name
    merged_table_ready = Signal(object, str)   # emits pl.DataFrame, description

    def __init__(self, bridge, parent=None) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self._file_path: Optional[str] = None
        self._excel = None
        # Swapped for a _LazySheets view in load_file(). A plain empty dict here
        # keeps every `in` / `[]` call safe before a file has been opened.
        self._sheets: Mapping[str, object] = {}
        self._sheet_names: list[str] = []
        self._col_cache: dict[str, list[str]] = {}
        self._shape_cache: dict[str, Optional[tuple[int, int]]] = {}
        self._merge_worker = None

        self._build_ui()
        self._connect_signals()

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        # -- Header --
        header = QLabel("📑 Excel Workbook Browser")
        header.setProperty("class", "sectionTitle")
        root.addWidget(header)

        # -- Sheet list --
        # Was stretch=1 with no height cap, so it silently expanded to
        # fill all available vertical space in the tab -- appropriate
        # for a widget with unbounded content, but this list only ever
        # shows a handful of sheet names (most real workbooks have 2-6
        # sheets), so it just became a large empty box below the actual
        # sheet entries. Capped height, no stretch, so the join-config
        # controls below (the actual interactive workflow) get the
        # extra room instead.
        self.list_sheets = QListWidget()
        # List styling handled by global _lists_qss
        self.list_sheets.setMaximumHeight(180)
        root.addWidget(self.list_sheets)

        # -- Mode selector --
        mode_group = QWidget()
        mode_layout = QVBoxLayout(mode_group)
        mode_layout.setContentsMargins(0, 0, 0, 0)

        self.rb_single = QRadioButton("📋 Use a single sheet for analysis")
        self.rb_single.setChecked(True)
        pass  # Radio styling handled by global QSS
        self.rb_unified = QRadioButton("🔗 Model multiple sheets (Table Join)")
        pass  # Radio styling handled by global QSS

        mode_layout.addWidget(self.rb_single)
        mode_layout.addWidget(self.rb_unified)
        root.addWidget(mode_group)

        # -- Single sheet controls --
        self.single_controls = QWidget()
        single_layout = QVBoxLayout(self.single_controls)
        single_layout.setContentsMargins(0, 0, 0, 0)

        single_layout.addWidget(QLabel("Select a sheet to analyse:"))
        self.cmb_single_sheet = QComboBox()
        single_layout.addWidget(self.cmb_single_sheet)

        self.lbl_sheet_info = QLabel("")
        self.lbl_sheet_info.setWordWrap(True)
        self.lbl_sheet_info.setProperty("class", "faint")
        self.lbl_sheet_info.setStyleSheet("font-size: 11px;")
        single_layout.addWidget(self.lbl_sheet_info)

        self.btn_use_sheet = QPushButton("✅ Use This Sheet →")
        self.btn_use_sheet.setProperty("kind", "success")
        single_layout.addWidget(self.btn_use_sheet)
        root.addWidget(self.single_controls)

        # -- Unified table builder controls --
        self.unified_controls = QWidget()
        self.unified_controls.setVisible(False)
        unified_layout = QVBoxLayout(self.unified_controls)
        unified_layout.setContentsMargins(0, 0, 0, 0)

        # Step 1: Fact table
        unified_layout.addWidget(QLabel("Step 1 — Choose your Fact table:"))
        self.cmb_fact = QComboBox()
        unified_layout.addWidget(self.cmb_fact)

        # Step 2: Dimension tables
        unified_layout.addWidget(QLabel("Step 2 — Choose Dimension tables to join:"))
        self.list_dims = QListWidget()
        self.list_dims.setSelectionMode(QListWidget.MultiSelection)
        self.list_dims.setMaximumHeight(100)
        unified_layout.addWidget(self.list_dims)

        # Step 3: Join configuration
        self.step3_group = QWidget()
        step3_layout = QVBoxLayout(self.step3_group)
        step3_layout.addWidget(QLabel("Step 3 — Map join keys:"))
        self.join_configs_layout = QVBoxLayout()
        step3_layout.addLayout(self.join_configs_layout)
        unified_layout.addWidget(self.step3_group)

        # Build button + busy bar
        self.merge_progress = QProgressBar()
        self.merge_progress.setRange(0, 0)
        self.merge_progress.setFixedHeight(4)
        self.merge_progress.setVisible(False)
        unified_layout.addWidget(self.merge_progress)

        self.btn_build_merged = QPushButton("🔗 Build Merged Table →")
        self.btn_build_merged.setProperty("kind", "primary")
        unified_layout.addWidget(self.btn_build_merged)
        root.addWidget(self.unified_controls)

        # -- Signal connections --
        self.rb_single.toggled.connect(self._on_mode_changed)
        self.rb_unified.toggled.connect(self._on_mode_changed)
        self.list_sheets.itemSelectionChanged.connect(self._on_sheet_selected)
        self.cmb_single_sheet.currentTextChanged.connect(self._on_single_sheet_changed)
        self.btn_use_sheet.clicked.connect(self._on_use_sheet)
        self.cmb_fact.currentTextChanged.connect(self._on_fact_changed)
        self.list_dims.itemSelectionChanged.connect(self._on_dims_changed)
        self.btn_build_merged.clicked.connect(
            lambda _checked=False: self._on_build_merged(async_mode=True)
        )

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        pass

    # -- Public API ---------------------------------------------------------

    def load_file(self, file_path: str) -> None:
        """Load an Excel workbook via Rust calamine (``fastexcel``), lazily."""
        self._file_path = file_path
        self._sheet_names = []
        self._col_cache = {}
        self._shape_cache = {}

        try:
            self._sheet_names = list(excel_sheet_names(file_path))
            self._excel = file_path
            # Lazy Polars sheet mapping backed by Rust fastexcel reader.
            self._sheets = _LazySheets(
                self._sheet_names,
                lambda name: read_excel_fast(file_path, name),
            )

            # Populate sheet list from header-only / zip extent probes (O(columns)).
            self.list_sheets.clear()
            for name in self._sheet_names:
                shape = self._peek_shape(name)
                if shape is None:
                    label = f"\U0001F4C4 {name}"
                else:
                    label = (f"\U0001F4C4 {name}\n"
                             f"   {shape[0]:,} rows × {shape[1]} cols")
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

            self.list_dims.blockSignals(True)
            self.list_dims.clear()
            for name in self._sheet_names:
                self.list_dims.addItem(QListWidgetItem(name))
            self.list_dims.blockSignals(False)

            if self._sheet_names:
                self._on_single_sheet_changed(self._sheet_names[0])

        except Exception as exc:
            QMessageBox.critical(self, "Load Error", f"Failed to read Excel file:\n{exc}")
            log.error("Failed to load Excel file: %s", exc)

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

    def _on_mode_changed(self, checked: bool) -> None:
        """Toggle between single sheet and unified table modes."""
        if self.rb_single.isChecked():
            self.single_controls.setVisible(True)
            self.unified_controls.setVisible(False)
        else:
            self.single_controls.setVisible(False)
            self.unified_controls.setVisible(True)
            self._on_fact_changed(self.cmb_fact.currentText())
            self._on_dims_changed()

    def _on_sheet_selected(self) -> None:
        """Handle sheet selection in the list."""
        item = self.list_sheets.currentItem()
        if not item:
            return
        sheet_name = item.data(Qt.UserRole)
        self.cmb_single_sheet.setCurrentText(sheet_name)
        self._on_single_sheet_changed(sheet_name)

    def _on_single_sheet_changed(self, text: str) -> None:
        """Update info label cleanly without eagerly reading giant sheets."""
        if not text or text not in self._sheets:
            self.lbl_sheet_info.setText("")
            return
        cache = getattr(self._sheets, "_cache", None)
        df = cache[text] if (isinstance(cache, dict) and text in cache) else None
        if df is not None:
            n_rows, n_cols = df.shape[0], df.shape[1]
            sample_df = df
        else:
            shape = self._peek_shape(text)
            try:
                sample_df = read_excel_fast(self._file_path, text, n_rows=50) if self._file_path else self._sheets[text]
            except Exception:
                sample_df = self._sheets[text]
            n_cols = sample_df.shape[1]
            n_rows = shape[0] if shape else sample_df.shape[0]
            shape_prefix = f"{n_rows:,} rows" if shape else f"{len(self._sheet_columns(text))} cols"

        if hasattr(sample_df, "schema") and not hasattr(sample_df, "select_dtypes"):
            n_num = sum(1 for dt in sample_df.schema.values() if dt.is_numeric())
            n_dt = sum(1 for dt in sample_df.schema.values()
                       if dt in (pl.Date, pl.Datetime, pl.Duration, pl.Time))
            n_cat = n_cols - n_num - n_dt
        else:
            n_num = len(sample_df.select_dtypes(include="number").columns)
            n_cat = len(sample_df.select_dtypes(include="object").columns)
            n_dt = len(sample_df.select_dtypes(include="datetime").columns)
        if df is not None:
            shape_text = f"{n_rows:,} rows × {n_cols} columns"
        else:
            shape = self._peek_shape(text)
            shape_text = (f"{shape[0]:,} rows × {n_cols} columns"
                          if shape else f"{n_cols} columns")
        self.lbl_sheet_info.setText(
            f"{shape_text}\n"
            f"🔢 {n_num} numeric  ·  🔤 {n_cat} text  ·  📅 {n_dt} datetime"
        )

    def _on_use_sheet(self) -> None:
        """Emit the selected single sheet."""
        sheet_name = self.cmb_single_sheet.currentText()
        if not sheet_name or sheet_name not in self._sheets:
            QMessageBox.warning(self, "No Sheet Selected", "Please select a sheet first.")
            return
        df = self._sheets[sheet_name]
        self.sheet_selected.emit(_to_polars(df), sheet_name)

    def _on_fact_changed(self, text: str) -> None:
        """Rebuild join configs when the fact table changes."""
        self._on_dims_changed()

    def _on_dims_changed(self) -> None:
        """Rebuild join configuration using fast header probes (zero full read)."""
        while self.join_configs_layout.count():
            item = self.join_configs_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        fact_name = self.cmb_fact.currentText()
        if not fact_name or fact_name not in self._sheets:
            return

        selected_dims = [item.text() for item in self.list_dims.selectedItems()]
        if not selected_dims:
            return

        fact_cols = self._sheet_columns(fact_name)

        for dim_name in selected_dims:
            if dim_name not in self._sheets:
                continue
            dim_cols = self._sheet_columns(dim_name)
            suggested_fact, suggested_dim = suggest_join_keys(fact_cols, dim_cols)

            group = QGroupBox(f"Join: {fact_name} ←→ {dim_name}")
            group.setProperty("dim_name", dim_name)
            layout = QFormLayout(group)

            # Row 0: Fact key
            cmb_fact_key = QComboBox()
            cmb_fact_key.addItems(fact_cols)
            if suggested_fact in fact_cols:
                cmb_fact_key.setCurrentText(suggested_fact)
            layout.addRow("Fact key:", cmb_fact_key)

            # Row 1: Dim key
            cmb_dim_key = QComboBox()
            cmb_dim_key.addItems(dim_cols)
            if suggested_dim in dim_cols:
                cmb_dim_key.setCurrentText(suggested_dim)
            layout.addRow("Dim key:", cmb_dim_key)

            # Row 2: Join type
            cmb_join = QComboBox()
            cmb_join.addItems(["left", "inner", "full"])
            layout.addRow("Join type:", cmb_join)

            # Row 3: Columns to import (always omits the active dim_key, NOT col[0])
            list_cols = QListWidget()
            list_cols.setSelectionMode(QListWidget.MultiSelection)

            def _populate_import_cols(_key=None, lw=list_cols,
                                      cmb=cmb_dim_key, cols=dim_cols):
                active_key = cmb.currentText()
                lw.clear()
                for col in cols:
                    if col != active_key:
                        it = QListWidgetItem(col)
                        lw.addItem(it)
                        it.setSelected(True)

            _populate_import_cols()
            cmb_dim_key.currentTextChanged.connect(_populate_import_cols)
            layout.addRow("Columns to import:", list_cols)

            # Row 4: Duplicate safety toggle
            chk_dedupe = QCheckBox("Deduplicate dimension keys (prevent row fan-out)")
            chk_dedupe.setChecked(True)
            layout.addRow("", chk_dedupe)

            self.join_configs_layout.addWidget(group)

    def _collect_join_specs(self) -> tuple[Any, list[dict]]:
        """Collect fact source and dimension join configs without forcing eager read."""
        fact_name = self.cmb_fact.currentText()
        cache = getattr(self._sheets, "_cache", None)
        if isinstance(cache, dict) and fact_name in cache:
            fact_source: Any = ComposeSource(name=fact_name, frame=cache[fact_name])
        elif self._file_path:
            fact_source = ComposeSource(
                name=fact_name, path=self._file_path, sheet_name=fact_name,
            )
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

            if isinstance(cache, dict) and dim_name in cache:
                dim_source: Any = ComposeSource(name=dim_name, frame=cache[dim_name])
            elif self._file_path:
                dim_source = ComposeSource(
                    name=dim_name, path=self._file_path, sheet_name=dim_name,
                )
            else:
                dim_source = ComposeSource(name=dim_name, frame=self._sheets[dim_name])

            fact_key = fact_key_w.currentText() if isinstance(fact_key_w, QComboBox) else ""
            dim_key = dim_key_w.currentText() if isinstance(dim_key_w, QComboBox) else ""
            join_type = join_type_w.currentText() if isinstance(join_type_w, QComboBox) else "left"
            selected_cols = (
                [cols_w.item(j).text() for j in range(cols_w.count())
                 if cols_w.item(j).isSelected()]
                if isinstance(cols_w, QListWidget) else []
            )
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

    def _on_build_merged(self, async_mode: bool = False) -> None:
        """Build the merged table from configured joins via Polars & fastexcel."""
        fact_name = self.cmb_fact.currentText()
        if not fact_name or fact_name not in self._sheets:
            QMessageBox.warning(self, "No Fact Table", "Please select a fact table.")
            return

        selected_dims = [item.text() for item in self.list_dims.selectedItems()]
        if not selected_dims:
            QMessageBox.warning(self, "No Dimensions", "Please select at least one dimension table.")
            return

        try:
            fact_source, join_configs = self._collect_join_specs()
            if async_mode:
                from desktop.workers import ExcelMergeWorker
                self.btn_build_merged.setEnabled(False)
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
        self.merge_progress.setVisible(False)
        self.btn_build_merged.setEnabled(True)
        self.btn_build_merged.setText("🔗 Build Merged Table →")
        self._merge_worker = None
        merged, log_lines = payload
        self._finish_merge_emit(merged, log_lines)

    def _on_merge_worker_failed(self, err: str) -> None:
        self.merge_progress.setVisible(False)
        self.btn_build_merged.setEnabled(True)
        self.btn_build_merged.setText("🔗 Build Merged Table →")
        self._merge_worker = None
        QMessageBox.critical(self, "Merge Failed", err)
        log.error("Failed to build merged table: %s", err)

    def _finish_merge_emit(self, merged: pl.DataFrame, log_lines: list[str]) -> None:
        summary = "\n".join(log_lines or [])
        QMessageBox.information(
            self, "Merge Complete",
            f"Merged table built:\n{summary}\n\n"
            f"Final shape: {merged.shape[0]:,} rows × {merged.shape[1]} columns",
        )
        self.merged_table_ready.emit(_to_polars(merged), summary)