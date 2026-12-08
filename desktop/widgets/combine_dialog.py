"""desktop/widgets/combine_dialog.py -- Multi-CSV / Multi-Dataset Combine & Merge dialog."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from services.data_engine import excel_sheet_names
from services.dataset_composer import (
    ComposeSource,
    compose_join,
    compose_union,
    inspect_source_schema,
    suggest_join_keys,
)

log = logging.getLogger(__name__)


class CombineDatasetsDialog(QDialog):
    """Combine multiple CSV/Parquet/Excel datasets via Union (append) or Join (merge)."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Combine / Merge Datasets")
        self.setMinimumSize(720, 560)
        self._sources: list[dict[str, Any]] = []  # [{"name": str, "path": str, "sheet_name": Any, "columns": list[str]}]
        self._join_rows: list[dict[str, Any]] = []
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = QLabel(
            "Combine CSV, Parquet, or Excel files from multiple departments into a single "
            "Polars/DuckDB analysis dataset (processed offline)."
        )
        intro.setWordWrap(True)
        intro.setProperty("class", "muted")
        root.addWidget(intro)

        # File picker bar + list
        file_bar = QHBoxLayout()
        self.btn_add_files = QPushButton("➕ Add Files (CSV / Parquet / Excel)…")
        self.btn_add_files.setProperty("kind", "primary")
        self.btn_add_files.clicked.connect(self._on_add_files)
        self.btn_remove_file = QPushButton("Remove Selected")
        self.btn_remove_file.clicked.connect(self._on_remove_selected)
        file_bar.addWidget(self.btn_add_files)
        file_bar.addWidget(self.btn_remove_file)
        file_bar.addStretch()
        root.addLayout(file_bar)

        self.list_files = QListWidget()
        self.list_files.setMaximumHeight(130)
        root.addWidget(self.list_files)

        # Mode tabs: Union vs Join
        self.tabs = QTabWidget()

        # Tab 0: Union / Append
        union_tab = QWidget()
        u_form = QFormLayout(union_tab)
        self.chk_source_col = QCheckBox("Tag each row with its source filename")
        self.chk_source_col.setChecked(True)
        self.txt_source_col = QLineEdit("_source_file")
        self.chk_source_col.toggled.connect(self.txt_source_col.setEnabled)
        self.chk_duckdb_union = QCheckBox(
            "Stream large CSVs via embedded DuckDB (out-of-core disk spill)"
        )
        self.chk_duckdb_union.setChecked(True)
        u_form.addRow(self.chk_source_col, self.txt_source_col)
        u_form.addRow("", self.chk_duckdb_union)
        union_hint = QLabel(
            "Rows are stacked cleanly even when column order differs; any columns "
            "unique to one file are preserved and null-filled elsewhere."
        )
        union_hint.setWordWrap(True)
        union_hint.setProperty("class", "faint")
        u_form.addRow(union_hint)
        self.tabs.addTab(union_tab, "📚 Append Rows (Union)")

        # Tab 1: Join / Star-Schema Merge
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
        self.tabs.addTab(join_tab, "🔗 Merge Columns (Join)")

        root.addWidget(self.tabs, stretch=1)

        # Schema preview strip
        prev_row = QHBoxLayout()
        self.btn_preview = QPushButton("🔍 Test & Preview Schema (50 rows)")
        self.btn_preview.clicked.connect(self._on_preview)
        self.lbl_preview = QLabel("Add 2+ files to combine or merge.")
        self.lbl_preview.setWordWrap(True)
        self.lbl_preview.setProperty("class", "faint")
        prev_row.addWidget(self.btn_preview)
        prev_row.addWidget(self.lbl_preview, stretch=1)
        root.addLayout(prev_row)

        # Accept / Cancel buttons
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel,
        )
        ok_btn = self.buttons.button(QDialogButtonBox.Ok)
        if ok_btn is not None:
            ok_btn.setText("Combine & Load Dataset →")
        self.buttons.accepted.connect(self._on_accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

    # -- Public helpers -----------------------------------------------------

    def add_source_path(self, path: str | Path, sheet_name: Any = None) -> dict[str, Any]:
        """Inspect file schema cheaply (header/few rows) and register it."""
        p = Path(path).expanduser().resolve()
        ext = p.suffix.lower()
        if ext in (".xlsx", ".xlsm", ".xlsb", ".xls") and sheet_name is None:
            sheets = excel_sheet_names(p)
            sheet_name = sheets[0] if sheets else 0
            if len(sheets) > 1 and self.isVisible():
                picked, ok = QInputDialog.getItem(
                    self, "Select Excel Sheet",
                    f"Choose sheet from {p.name}:", sheets, 0, False,
                )
                if ok and picked:
                    sheet_name = picked
        info = inspect_source_schema(
            ComposeSource(name=p.stem, path=p, sheet_name=sheet_name),
            sample_rows=5,
        )
        disp_name = p.stem if sheet_name is None else f"{p.stem}:{sheet_name}"
        entry = {
            "name": disp_name,
            "path": str(p),
            "sheet_name": sheet_name,
            "columns": list(info["columns"]),
            "dtypes": dict(info["dtypes"]),
        }
        self._sources.append(entry)
        self._refresh_source_widgets()
        return entry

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
            return {
                "mode": "join",
                "fact_source": fact_src,
                "join_configs": join_configs,
                "label": f"{fact_src.name}_merged",
            }
        src_col = (
            self.txt_source_col.text().strip() or "_source_file"
            if self.chk_source_col.isChecked() else None
        )
        return {
            "mode": "union",
            "sources": sources,
            "source_column": src_col,
            "use_duckdb": self.chk_duckdb_union.isChecked(),
            "label": f"combined_{len(sources)}_datasets",
        }

    # -- Slots --------------------------------------------------------------

    def _on_add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Select Datasets to Combine",
            str(Path.home()),
            "Data Files (*.csv *.tsv *.parquet *.xlsx *.xlsm *.xlsb);;CSV Files (*.csv *.tsv);;All Files (*)",
        )
        for fp in files:
            try:
                self.add_source_path(fp)
            except Exception as exc:
                QMessageBox.warning(self, "Could Not Read File", f"{Path(fp).name}:\n{exc}")

    def _on_remove_selected(self) -> None:
        row = self.list_files.currentRow()
        if 0 <= row < len(self._sources):
            self._sources.pop(row)
            self._refresh_source_widgets()

    def _refresh_source_widgets(self) -> None:
        self.list_files.clear()
        self.cmb_fact.blockSignals(True)
        cur_fact = self.cmb_fact.currentIndex()
        self.cmb_fact.clear()
        for s in self._sources:
            self.list_files.addItem(
                QListWidgetItem(
                    f"📄 {s['name']} — {len(s['columns'])} cols ({Path(s['path']).name})"
                )
            )
            self.cmb_fact.addItem(f"{s['name']} ({len(s['columns'])} cols)")
        if 0 <= cur_fact < self.cmb_fact.count():
            self.cmb_fact.setCurrentIndex(cur_fact)
        self.cmb_fact.blockSignals(False)
        self._rebuild_join_configs()

    def _rebuild_join_configs(self) -> None:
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

    def _on_preview(self) -> None:
        if len(self._sources) < 2:
            self.lbl_preview.setText("Select at least 2 datasets first.")
            return
        try:
            spec = self.compose_spec()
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
            head_cols = ", ".join(res.df.columns[:8])
            if len(res.df.columns) > 8:
                head_cols += f", … (+{len(res.df.columns) - 8} more)"
            self.lbl_preview.setText(
                f"Preview OK: {res.df.height} sampled rows × {res.df.width} cols [{head_cols}]"
            )
        except Exception as exc:
            self.lbl_preview.setText(f"Preview error: {exc}")

    def _on_accept(self) -> None:
        if len(self._sources) < 2:
            QMessageBox.warning(
                self, "Need More Files",
                "Please add at least 2 datasets to combine or merge.",
            )
            return
        self.accept()
