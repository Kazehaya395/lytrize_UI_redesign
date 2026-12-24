"""desktop/pages/descriptive_overview_panel.py -- Data Studio Descriptive Overview tab.

Displays a fully loaded native table of summary statistics across all columns
(Numeric, Categorical, Date/Time) right between Column Classification and
Column Manager so users inspect data health and distributions before cleaning
and transformation.

Features:
- Multi-table / relational table toggle synced with Data Studio's active model
- Real-time sync with Column Classification changes (drag/drop & confirm)
- Auto-managed decimals and compact units (no manual formatting clutter)
- Role filter (All / Numeric / Categorical / Date/Time)
- Off-UI-thread Polars computation with generation-token cancellation
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from PySide6.QtCore import Qt, QThread, Signal, QAbstractTableModel, QModelIndex, QSortFilterProxyModel
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
    QTableView, QHeaderView, QAbstractItemView,
)

from desktop.widgets.resizable_table import apply_table_defaults

log = logging.getLogger(__name__)


class _DescriptiveOverviewWorker(QThread):
    """Compute descriptive overview stats off the UI thread."""

    finished_ok = Signal(int, dict)
    failed = Signal(int, str)

    def __init__(self, token: int, df: Any, classification: Optional[dict], parent=None) -> None:
        super().__init__(parent)
        self._token = int(token)
        self._df = df
        self._classification = dict(classification) if isinstance(classification, dict) else None

    def run(self) -> None:
        try:
            from modules.analysis.descriptive import compute_descriptive_overview
            result = compute_descriptive_overview(self._df, classification=self._classification)
            self.finished_ok.emit(self._token, result)
        except Exception as exc:
            log.debug("DescriptiveOverviewWorker failed", exc_info=True)
            self.failed.emit(self._token, str(exc))


class _DescriptiveTableModel(QAbstractTableModel):
    """Lightweight read-only Qt table model with raw numeric sorting."""

    _RIGHT_ALIGN_COLS = {3, 4, 5, 6, 7, 8, 9, 10, 11, 12}

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._headers: list[str] = []
        self._rows: list[list[str]] = []
        self._sort_values: list[list[Any]] = []

    def update_data(self, headers: list[str], rows: list[list[str]], sort_values: list[list[Any]]) -> None:
        self.beginResetModel()
        self._headers = list(headers or [])
        self._rows = list(rows or [])
        self._sort_values = list(sort_values or [])
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._headers)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole) -> Any:
        if orientation == Qt.Horizontal and 0 <= section < len(self._headers):
            hdr = self._headers[section]
            if role == Qt.DisplayRole:
                return "Top Value (Count)" if hdr == "Top Value" else hdr
            if role == Qt.ToolTipRole and hdr == "Top Value":
                return "Most frequent value in the column and its row count in parentheses, e.g. 3 (5,132)"
        if role == Qt.DisplayRole and orientation == Qt.Vertical:
            return str(section + 1)
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid():
            return None
        r, c = index.row(), index.column()
        if not (0 <= r < len(self._rows) and 0 <= c < len(self._headers)):
            return None
        if role == Qt.DisplayRole:
            return self._rows[r][c]
        if role == Qt.UserRole:
            if r < len(self._sort_values) and c < len(self._sort_values[r]):
                return self._sort_values[r][c]
            return self._rows[r][c]
        if role == Qt.TextAlignmentRole:
            if c in self._RIGHT_ALIGN_COLS:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ToolTipRole:
            return str(self._rows[r][c])
        return None


class _DescriptiveFilterProxy(QSortFilterProxyModel):
    """Filter by role and sort using numeric UserRole values."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._role_filter = "All"

    def set_role_filter(self, role: str) -> None:
        self._role_filter = str(role or "All")
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model = self.sourceModel()
        if model is None:
            return True
        if self._role_filter != "All":
            role_idx = model.index(source_row, 1, source_parent)
            if str(model.data(role_idx, Qt.DisplayRole) or "") != self._role_filter:
                return False
        return True

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        lv = self.sourceModel().data(left, Qt.UserRole)
        rv = self.sourceModel().data(right, Qt.UserRole)
        if lv is None and rv is None:
            return False
        if lv is None:
            return True
        if rv is None:
            return False
        if isinstance(lv, (int, float)) and isinstance(rv, (int, float)):
            return float(lv) < float(rv)
        return str(lv).lower() < str(rv).lower()


class DescriptiveOverviewPanel(QWidget):
    """Fully loaded, auto-formatted Descriptive Overview table inside Data Studio."""

    table_selected = Signal(str)  # emitted when user toggles table inside multi-table model

    def __init__(self, bridge: Any, parent=None) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self._df: Any = None
        self._classification: Optional[dict] = None
        self._worker: Optional[_DescriptiveOverviewWorker] = None
        self._token: int = 0
        self._syncing_tables: bool = False

        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(8)

        # Top toolbar: Table switcher (multi-table/relational) + Role filter + Summary
        bar = QHBoxLayout()
        bar.setSpacing(8)

        self._lbl_table = QLabel("Table:")
        self._lbl_table.setProperty("class", "muted")
        self.cmb_table = QComboBox()
        self.cmb_table.setMinimumWidth(190)
        self.cmb_table.setToolTip("Switch between loaded datasets or relational tables")
        self.cmb_table.currentIndexChanged.connect(self._on_table_combo_changed)
        bar.addWidget(self._lbl_table)
        bar.addWidget(self.cmb_table)

        lbl_role = QLabel("Role:")
        lbl_role.setProperty("class", "muted")
        self.cmb_role = QComboBox()
        self.cmb_role.addItems(["All", "Numeric", "Categorical", "Date/Time"])
        self.cmb_role.setMinimumWidth(115)
        self.cmb_role.currentTextChanged.connect(self._on_role_filter_changed)
        bar.addWidget(lbl_role)
        bar.addWidget(self.cmb_role)

        bar.addStretch()

        self.lbl_summary = QLabel("Load a dataset to view descriptive statistics.")
        self.lbl_summary.setProperty("class", "faint")
        self.lbl_summary.setStyleSheet("font-size: 12px;")
        bar.addWidget(self.lbl_summary)

        root.addLayout(bar)

        # Native table view
        self._table_model = _DescriptiveTableModel(self)
        self._proxy = _DescriptiveFilterProxy(self)
        self._proxy.setSourceModel(self._table_model)

        self.table_view = QTableView()
        self.table_view.setModel(self._proxy)
        self.table_view.setAlternatingRowColors(True)
        self.table_view.setSortingEnabled(True)
        self.table_view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        apply_table_defaults(self.table_view)
        self.table_view.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.table_view.verticalHeader().setDefaultSectionSize(28)
        self.table_view.verticalHeader().setDefaultAlignment(Qt.AlignCenter)
        self.table_view.verticalHeader().setFixedWidth(36)
        self.table_view.horizontalHeader().setStretchLastSection(True)
        root.addWidget(self.table_view, stretch=1)

        self._sync_table_switcher()

    # -- Public API ---------------------------------------------------------

    def _resolve_model_frame(self, model: Any, table_name: str) -> Any:
        """Return an eager DataFrame for *table_name* from *model* (RelationshipModel or stub)."""
        df = None
        if model is not None and table_name:
            if hasattr(model, "get_frame"):
                try:
                    df = model.get_frame(table_name)
                except Exception:
                    df = None
            if df is None and hasattr(model, "frames") and isinstance(model.frames, dict):
                df = model.frames.get(table_name)
            if df is None and hasattr(model, "tables") and isinstance(model.tables, dict):
                tbl = model.tables.get(table_name)
                if tbl is not None and hasattr(tbl, "frame"):
                    df = getattr(tbl, "frame", None)
        if df is None and table_name:
            active_tbl = str(self.bridge.get("active_model_table") or "")
            if not active_tbl or active_tbl == table_name:
                df = getattr(self.bridge, "df", None)
        if df is not None and hasattr(df, "collect") and not hasattr(df, "height"):
            try:
                df = df.collect()
            except Exception:
                pass
        return df

    def sync_tables(self, active_table: Optional[str] = None) -> None:
        """Refresh the multi-table dropdown from ``bridge.data_model`` and load active frame if empty."""
        self._sync_table_switcher(active_table=active_table)
        if self._df is None:
            model = getattr(self.bridge, "data_model", None)
            cur_tbl = str(self.cmb_table.currentData() or "")
            df = self._resolve_model_frame(model, cur_tbl)
            if df is not None:
                all_cls = self.bridge.get("table_classifications") or {}
                cls = all_cls.get(cur_tbl) if isinstance(all_cls, dict) else None
                self._df = df
                if isinstance(cls, dict):
                    self._classification = dict(cls)
                self._recompute()

    def set_dataframe(
        self,
        df: Any,
        classification: Optional[dict] = None,
        active_table: Optional[str] = None,
    ) -> None:
        """Load *df* and compute the full descriptive overview asynchronously."""
        self._df = df
        if classification is not None:
            self._classification = dict(classification)
        self._sync_table_switcher(active_table=active_table)
        self._recompute()

    def set_classification(self, classification: Optional[dict]) -> None:
        """Real-time sync when Column Classification changes."""
        self._classification = dict(classification) if isinstance(classification, dict) else None
        if self._df is not None:
            self._recompute()

    def cancel_workers(self) -> None:
        """Retire any active worker cleanly on page/app shutdown."""
        self._token += 1
        w = self._worker
        self._worker = None
        if w is not None:
            try:
                from desktop.workers import retire_worker
                retire_worker(w)
            except Exception:
                pass

    # -- Internals ----------------------------------------------------------

    def _sync_table_switcher(self, active_table: Optional[str] = None) -> None:
        model = getattr(self.bridge, "data_model", None)
        tables = list(getattr(model, "tables", {}).keys()) if model is not None else []
        self._syncing_tables = True
        try:
            self.cmb_table.blockSignals(True)
            self.cmb_table.clear()
            if len(tables) > 1:
                want = str(
                    active_table
                    or self.bridge.get("active_model_table")
                    or getattr(model, "default_table", "")
                    or tables[0]
                )
                sel_idx = 0
                for i, name in enumerate(tables):
                    tbl = model.tables.get(name)
                    tag = " (derived)" if getattr(tbl, "is_derived", False) else ""
                    self.cmb_table.addItem(f"{name}{tag}", name)
                    if name == want:
                        sel_idx = i
                self.cmb_table.setCurrentIndex(sel_idx)
                self._lbl_table.setVisible(True)
                self.cmb_table.setVisible(True)
            else:
                fname = str(
                    tables[0] if tables else (self.bridge.get("file_name") or "Active dataset")
                )
                self.cmb_table.addItem(fname, fname)
                self._lbl_table.setVisible(False)
                self.cmb_table.setVisible(False)
        finally:
            self.cmb_table.blockSignals(False)
            self._syncing_tables = False

    def _on_table_combo_changed(self, idx: int) -> None:
        if self._syncing_tables or idx < 0:
            return
        table_name = self.cmb_table.itemData(idx)
        if not table_name:
            return
        model = getattr(self.bridge, "data_model", None)
        if model is not None and table_name in getattr(model, "tables", {}):
            try:
                df = self._resolve_model_frame(model, str(table_name))
                all_cls = self.bridge.get("table_classifications") or {}
                cls = all_cls.get(table_name) if isinstance(all_cls, dict) else None
                self._df = df
                self._classification = dict(cls) if isinstance(cls, dict) else None
                self._recompute()
                self.table_selected.emit(str(table_name))
            except Exception:
                log.debug("Failed to switch descriptive overview table to %s", table_name, exc_info=True)

    def _on_role_filter_changed(self, role: str) -> None:
        self._proxy.set_role_filter(role)

    def _recompute(self) -> None:
        self._token += 1
        token = self._token
        if self._df is None:
            self._table_model.update_data([], [], [])
            self.lbl_summary.setText("Load a dataset to view descriptive statistics.")
            return

        self.lbl_summary.setText("Computing descriptive overview…")
        w = self._worker
        if w is not None:
            try:
                from desktop.workers import retire_worker
                retire_worker(w)
            except Exception:
                pass
        worker = _DescriptiveOverviewWorker(token, self._df, self._classification, None)
        worker.finished_ok.connect(self._on_finished)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _on_finished(self, token: int, payload: dict) -> None:
        if token != self._token:
            return
        self._worker = None
        cols = payload.get("columns") or []
        rows = payload.get("rows") or []
        svals = payload.get("sort_values") or []
        summary = payload.get("summary") or {}
        self._table_model.update_data(cols, rows, svals)
        try:
            self.table_view.resizeColumnsToContents()
            # Keep first column readable without blowing out width
            if self.table_view.columnWidth(0) > 220:
                self.table_view.setColumnWidth(0, 220)
        except Exception:
            pass
        n_rows = int(summary.get("rows", 0))
        n_cols = int(summary.get("columns", 0))
        n_num = int(summary.get("numeric", 0))
        n_cat = int(summary.get("categorical", 0))
        n_dt = int(summary.get("datetime", 0))
        self.lbl_summary.setText(
            f"{n_rows:,} rows · {n_cols} cols  "
            f"({n_num} Numeric · {n_cat} Categorical · {n_dt} Date/Time) · Auto units & decimals"
        )

    def _on_failed(self, token: int, err: str) -> None:
        if token != self._token:
            return
        self._worker = None
        self.lbl_summary.setText(f"Could not compute descriptive overview: {err}")
