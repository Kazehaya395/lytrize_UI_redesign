"""Data Table settings -- flat multi-column scorecard/table visual.

Subclasses ``MatrixTableSettings`` so it inherits the exact twelve table Layout
styling controls (font sizes, colors, row/header heights, alignment, number
format, striping, conditional heat coloring) and clean Typography tab, while
replacing the Generate tab with a multi-column picker, sort selector, row cap,
and totals-row toggle.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .base import (
    FlowGrid,
    GEN_W,
    HINT_GAP,
    cap_widget,
    hint_label,
    page_root,
    section_box,
)
from .matrix_table import MatrixTableSettings
from .statistical import NONE_SENTINEL

DATA_TABLE_SORT_DIRS = ["Ascending ↑", "Descending ↓"]


class DataTableSettings(MatrixTableSettings):
    """Generate + Layout + Typography settings for the Data Table visual."""

    supports_row_hierarchy = False

    def _build(self):
        super()._build()
        for attr in (
            "_dt_col_list",
            "_dt_sort_col",
            "_dt_sort_dir",
            "_dt_max_rows",
            "_dt_show_totals",
        ):
            if not hasattr(self, attr):
                setattr(self, attr, None)

    def build_generate(self):
        """Multi-column picker + Sort + Max rows + Totals toggle."""
        self._build()
        root, rl = page_root()
        rl.addWidget(hint_label(
            "Select columns to display side-by-side (supports text, numbers, scores, and badges). "
            "Works on both raw datasets and derived tables."
        ))
        flow = FlowGrid()

        cols = [str(c) for c in (self._all_cols or [])]
        # -- Columns multi-select checklist ---------------------------------
        col_box = QWidget()
        cbl = QVBoxLayout(col_box)
        cbl.setContentsMargins(0, 0, 0, 0)
        cbl.setSpacing(HINT_GAP)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(6)
        btn_all = QPushButton("All")
        btn_none = QPushButton("Clear")
        btn_all.setFixedHeight(24)
        btn_none.setFixedHeight(24)
        btn_all.clicked.connect(lambda: self._toggle_all_columns(True))
        btn_none.clicked.connect(lambda: self._toggle_all_columns(False))
        btn_row.addWidget(btn_all)
        btn_row.addWidget(btn_none)
        btn_row.addStretch()
        cbl.addLayout(btn_row)

        lst = QListWidget()
        lst.setMinimumWidth(220)
        lst.setMaximumHeight(170)
        lst.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        default_sel = cols[:12]
        for c in cols:
            it = QListWidgetItem(c)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(
                Qt.CheckState.Checked if c in default_sel else Qt.CheckState.Unchecked
            )
            lst.addItem(it)
        lst.itemChanged.connect(self._on_columns_changed)
        self._dt_col_list = lst
        cbl.addWidget(lst)
        flow.add_section(section_box(
            "Columns (drag to reorder)", col_box,
            "Checked columns appear left-to-right in the table"
        ))

        # -- Sort column & direction ----------------------------------------
        self._dt_sort_col = QComboBox()
        cap_widget(self._dt_sort_col, GEN_W)
        self._dt_sort_col.addItems([NONE_SENTINEL] + cols)
        self._dt_sort_col.currentTextChanged.connect(self._on_sort_col_changed)
        flow.add_section(self._single_section(
            "Sort by", self._dt_sort_col, "Optional column to sort rows"
        ))

        self._dt_sort_dir = QComboBox()
        cap_widget(self._dt_sort_dir, GEN_W)
        self._dt_sort_dir.addItems(DATA_TABLE_SORT_DIRS)
        self._dt_sort_dir.currentTextChanged.connect(self._on_sort_dir_changed)
        flow.add_section(self._single_section(
            "Sort order", self._dt_sort_dir, "Ascending or descending"
        ))

        # -- Max rows -------------------------------------------------------
        self._dt_max_rows = QSpinBox()
        cap_widget(self._dt_max_rows, GEN_W)
        self._dt_max_rows.setRange(1, 2000)
        self._dt_max_rows.setValue(200)
        self._dt_max_rows.valueChanged.connect(self._on_max_rows_changed)
        flow.add_section(self._single_section(
            "Max rows", self._dt_max_rows, "Maximum rows displayed in the visual"
        ))

        # -- Totals footer row ----------------------------------------------
        self._dt_show_totals = QCheckBox("Append Totals footer row")
        self._dt_show_totals.setChecked(False)
        self._dt_show_totals.toggled.connect(self._on_show_totals_changed)
        flow.add_section(self._single_section(
            "Summary row", self._dt_show_totals, "Sums numeric columns at the bottom"
        ))

        rl.addWidget(flow)
        rl.addStretch()
        self._sync_pending(emit=False)
        return root

    def _checked_columns(self) -> list[str]:
        if self._dt_col_list is None:
            return []
        out = []
        for i in range(self._dt_col_list.count()):
            it = self._dt_col_list.item(i)
            if it and it.checkState() == Qt.CheckState.Checked:
                out.append(it.text())
        return out

    def _toggle_all_columns(self, checked: bool) -> None:
        if self._dt_col_list is None:
            return
        self._dt_col_list.blockSignals(True)
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for i in range(self._dt_col_list.count()):
            it = self._dt_col_list.item(i)
            if it:
                it.setCheckState(state)
        self._dt_col_list.blockSignals(False)
        self._sync_pending(emit=True)

    def _sync_pending(self, *, emit: bool = True) -> None:
        self._pending["columns"] = self._checked_columns()
        self._pending["sort_col"] = (
            self._clean(self._dt_sort_col.currentText()) if self._dt_sort_col else None
        )
        self._pending["sort_dir"] = (
            self._dt_sort_dir.currentText() if self._dt_sort_dir else DATA_TABLE_SORT_DIRS[0]
        )
        self._pending["top_n_rows"] = (
            int(self._dt_max_rows.value()) if self._dt_max_rows else 200
        )
        self._pending["show_totals"] = (
            bool(self._dt_show_totals.isChecked()) if self._dt_show_totals else False
        )
        if emit:
            self._mark_dirty(emit=True)

    def _on_columns_changed(self, *_args) -> None:
        self._sync_pending(emit=True)

    def _on_sort_col_changed(self, text: str) -> None:
        self._pending["sort_col"] = self._clean(text)
        self._mark_dirty(emit=True)

    def _on_sort_dir_changed(self, text: str) -> None:
        self._pending["sort_dir"] = str(text)
        self._mark_dirty(emit=True)

    def _on_max_rows_changed(self, val: int) -> None:
        self._pending["top_n_rows"] = int(val or 200)
        self._mark_dirty(emit=True)

    def _on_show_totals_changed(self, checked: bool) -> None:
        self._pending["show_totals"] = bool(checked)
        self._mark_dirty(emit=True)

    def collect_values(self) -> dict:
        p = self._pending
        return {
            "x": [],
            "columns": list(p.get("columns") or self._checked_columns()),
            "sort_col": p.get("sort_col"),
            "sort_dir": p.get("sort_dir", DATA_TABLE_SORT_DIRS[0]),
            "top_n_rows": int(p.get("top_n_rows") or 200),
            "show_totals": bool(p.get("show_totals", False)),
        }

    def prefill(self, values: dict) -> None:
        v = values or {}
        if self._dt_col_list is not None and isinstance(v.get("columns"), (list, tuple)):
            wanted = [str(c) for c in v["columns"]]
            wanted_set = set(wanted)
            self._dt_col_list.blockSignals(True)
            for i in range(self._dt_col_list.count()):
                it = self._dt_col_list.item(i)
                if it:
                    it.setCheckState(
                        Qt.CheckState.Checked if it.text() in wanted_set else Qt.CheckState.Unchecked
                    )
            self._dt_col_list.blockSignals(False)
        if self._dt_sort_col is not None:
            sc = v.get("sort_col")
            idx = self._dt_sort_col.findText(str(sc)) if sc else 0
            self._dt_sort_col.setCurrentIndex(idx if idx >= 0 else 0)
        if self._dt_sort_dir is not None and v.get("sort_dir"):
            sd = str(v["sort_dir"]).lower()
            self._dt_sort_dir.setCurrentIndex(1 if sd.startswith("desc") or "↓" in sd else 0)
        if self._dt_max_rows is not None and v.get("top_n_rows"):
            self._dt_max_rows.setValue(max(1, min(2000, int(v["top_n_rows"]))))
        if self._dt_show_totals is not None and "show_totals" in v:
            self._dt_show_totals.setChecked(bool(v["show_totals"]))
        self._sync_pending(emit=False)
