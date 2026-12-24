"""Data Table settings -- flat multi-column scorecard/table visual.

Subclasses ``MatrixTableSettings`` so it inherits the exact twelve table Layout
styling controls (font sizes, colors, row/header heights, alignment, number
format, striping, conditional heat coloring) and clean Typography tab, while
replacing the Generate tab with a compact multi-select column dropdown, sort
selector, row cap, and totals-row toggle.
"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QSpinBox,
)

from .base import (
    FlowGrid,
    GEN_W,
    cap_widget,
    hint_label,
    multi_select_combo,
    page_root,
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
            "_dt_col_combo",
            "_dt_sort_col",
            "_dt_sort_dir",
            "_dt_max_rows",
            "_dt_show_totals",
        ):
            if not hasattr(self, attr):
                setattr(self, attr, None)

    def build_generate(self):
        """Multi-column dropdown + Sort + Max rows + Totals toggle."""
        self._build()
        root, rl = page_root()
        rl.addWidget(hint_label(
            "Select columns to display side-by-side (supports text, numbers, scores, and badges). "
            "Works on both raw datasets and derived tables."
        ))
        flow = FlowGrid()

        cols = [str(c) for c in (self._all_cols or [])]
        # -- Columns compact multi-select dropdown --------------------------
        self._dt_col_combo = multi_select_combo(cols)
        cap_widget(self._dt_col_combo, GEN_W)
        default_sel = cols[:12]
        self._dt_col_combo.set_selection(default_sel)
        self._dt_col_combo.selection_changed.connect(self._on_columns_changed)
        flow.add_section(self._single_section(
            "Columns", self._dt_col_combo,
            "Choose columns to display in the table",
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
        self._dt_sort_dir.setEnabled(False)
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
        if self._dt_col_combo is None:
            return []
        return list(self._dt_col_combo.current_selected())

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
        cleaned = self._clean(text)
        self._pending["sort_col"] = cleaned
        if getattr(self, "_dt_sort_dir", None) is not None:
            try:
                self._dt_sort_dir.setEnabled(bool(cleaned))
            except RuntimeError:
                pass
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
        _prev_suppress = getattr(self, '_suppress', False)
        self._suppress = True
        try:
            v = values or {}
            if self._dt_col_combo is not None and isinstance(v.get("columns"), (list, tuple)):
                existing_set = set(str(c) for c in (self._all_cols or []))
                wanted = [str(c) for c in v["columns"] if str(c) in existing_set]
                self._dt_col_combo.set_selection(wanted)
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
        finally:
            self._suppress = _prev_suppress
