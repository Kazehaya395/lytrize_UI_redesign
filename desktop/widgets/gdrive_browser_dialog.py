"""desktop/widgets/gdrive_browser_dialog.py -- Hybrid In-App Google Drive Explorer.

Matches MSGraphBrowserDialog's native PySide6 look & feel while staying 100%
on Google's non-sensitive ``drive.file`` scope (no paid CASA audit):
  - Immediately lists all Google Drive files & folders previously granted to
    Lytrize right inside the app (no browser tab needed to re-open or browse
    inside granted folders).
  - Provides "+ Grant / Pick from Google Drive…" to authorize new files or
    folders via Google's official 2026 Desktop OAuth Picker (trigger_onepick).
"""

from __future__ import annotations

import logging
import threading
from typing import Any, List, Optional, Tuple

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

log = logging.getLogger(__name__)


def _fmt_size(n: int) -> str:
    """Format size."""
    if n <= 0:
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return f"{n:.1f} GB"


class _GDriveListWorker(QThread):
    items_loaded = Signal(list)
    failed = Signal(str)

    def __init__(self, provider, folder_id: Optional[str] = None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent=None)
        self._provider = provider
        self._folder_id = folder_id

    def run(self) -> None:
        """Run the widget."""
        try:
            items = self._provider.list_authorized_items(folder_id=self._folder_id)
            self.items_loaded.emit(items)
        except Exception as exc:
            log.warning("Google Drive list error: %s", exc)
            self.failed.emit(str(exc))


class _GDrivePickWorker(QThread):
    picked = Signal(list)   # List[CloudFileRef]
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, provider) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent=None)
        self._provider = provider
        self._cancel = threading.Event()

    def request_cancel(self) -> None:
        """Perform request cancel."""
        self._cancel.set()

    def run(self) -> None:
        """Run the widget."""
        try:
            refs = self._provider.pick_items(cancel_event=self._cancel)
            if not refs:
                self.cancelled.emit()
            else:
                self.picked.emit(refs)
        except Exception as exc:
            from services.cloud_connectors import CloudCancelledError

            if isinstance(exc, CloudCancelledError) or self._cancel.is_set():
                self.cancelled.emit()
            else:
                log.warning("Google Drive picker error: %s", exc)
                self.failed.emit(str(exc))


class _GDriveDownloadWorker(QThread):
    progress_changed = Signal(int)
    finished_ok = Signal(object, str)  # (CloudFileRef, local_path)
    failed = Signal(str)

    def __init__(self, provider, cloud_ref) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent=None)
        self._provider = provider
        self._ref = cloud_ref
        self._cancel = threading.Event()

    def request_cancel(self) -> None:
        """Perform request cancel."""
        self._cancel.set()

    def run(self) -> None:
        """Run the widget."""
        try:
            def _on_prog(done: int, total: int) -> None:
                if total > 0:
                    self.progress_changed.emit(min(99, max(1, int(done * 100 / total))))

            path = self._provider.download_to_cache(
                self._ref, progress_cb=_on_prog, cancel_event=self._cancel
            )
            self.progress_changed.emit(100)
            self.finished_ok.emit(self._ref, str(path))
        except Exception as exc:
            log.warning("Google Drive download error: %s", exc)
            self.failed.emit(str(exc))


class GDriveBrowserDialog(QDialog):
    """Native PySide6 hybrid explorer for Google Drive & Google Sheets."""

    def __init__(self, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.setWindowTitle("Google Drive & Sheets")
        self.setMinimumSize(680, 500)
        self.setModal(True)

        from services.cloud_connectors.gdrive_provider import GoogleDriveProvider

        self._provider = GoogleDriveProvider()
        self._folder_stack: List[Tuple[Optional[str], str]] = [(None, "Granted Files & Folders")]
        self._all_items: List[Any] = []
        self._list_worker: Optional[_GDriveListWorker] = None
        self._pick_worker: Optional[_GDrivePickWorker] = None
        self._dl_worker: Optional[_GDriveDownloadWorker] = None

        self.selected_cloud_ref: Any = None
        self.local_cache_path: str = ""

        self._build_ui()
        if self._provider.is_authenticated():
            self._load_folder(None)
        else:
            self.lbl_status.setText(
                "Not signed in yet. Click '+ Pick New File / Folder…' to connect Google Drive."
            )

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        hdr = QHBoxLayout()
        title = QLabel("Google Drive & Sheets")
        title.setProperty("class", "pageTitle")
        hdr.addWidget(title)
        hdr.addStretch()

        self.btn_pick_new = QPushButton("+ Pick New File / Folder…")
        self.btn_pick_new.setProperty("kind", "secondary")
        self.btn_pick_new.setToolTip(
            "Authorize new Google Drive files, Google Sheets, or folders for Lytrize"
        )
        self.btn_pick_new.clicked.connect(self._on_pick_new)
        hdr.addWidget(self.btn_pick_new)
        root.addLayout(hdr)

        # Navigation + Filter bar
        nav = QHBoxLayout()
        nav.setSpacing(8)
        self.btn_up = QPushButton("⬆ Up")
        self.btn_up.setProperty("kind", "secondary")
        self.btn_up.setEnabled(False)
        self.btn_up.clicked.connect(self._on_up)
        nav.addWidget(self.btn_up)

        self.lbl_path = QLabel("Granted Files & Folders")
        self.lbl_path.setProperty("class", "muted")
        nav.addWidget(self.lbl_path, stretch=1)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Filter files…")
        self.search_input.setMaximumWidth(200)
        self.search_input.textChanged.connect(self._apply_filter)
        nav.addWidget(self.search_input)

        self.btn_refresh = QPushButton("🔄")
        self.btn_refresh.setProperty("kind", "secondary")
        self.btn_refresh.setToolTip("Refresh list")
        self.btn_refresh.clicked.connect(self._refresh_current_folder)
        nav.addWidget(self.btn_refresh)
        root.addLayout(nav)

        # File table
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Name", "Size", "Modified"])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.itemDoubleClicked.connect(self._on_item_double_clicked)
        root.addWidget(self.table, stretch=1)

        # Status + Progress
        self.lbl_status = QLabel("Ready")
        self.lbl_status.setProperty("class", "muted")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        self.progress.setVisible(False)
        root.addWidget(self.progress)

        # Footer
        footer = QHBoxLayout()
        footer.addStretch()
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setProperty("kind", "ghost")
        self.btn_cancel.clicked.connect(self.reject)
        footer.addWidget(self.btn_cancel)

        self.btn_import = QPushButton("Import Selected")
        self.btn_import.setProperty("kind", "primary")
        self.btn_import.setEnabled(False)
        self.btn_import.clicked.connect(self._on_import_selected)
        footer.addWidget(self.btn_import)
        root.addLayout(footer)

    def _finish_worker(self, attr: str, *, cancel: bool = False) -> None:
        """Perform finish worker."""
        w = getattr(self, attr, None)
        setattr(self, attr, None)
        if w is None:
            return
        try:
            if cancel and hasattr(w, "request_cancel"):
                w.request_cancel()
            if w.isRunning():
                retiring = getattr(self, "_retiring_workers", None)
                if retiring is None:
                    retiring = []
                    self._retiring_workers = retiring
                retiring.append(w)
                w.finished.connect(lambda wk=w, lst=retiring: lst.remove(wk) if wk in lst else None)
                w.finished.connect(w.deleteLater)
            else:
                w.deleteLater()
        except RuntimeError:
            pass

    def _set_loading(self, loading: bool, msg: str = "") -> None:
        """Set loading."""
        self.progress.setVisible(loading)
        if loading:
            self.progress.setRange(0, 0)
        if msg:
            self.lbl_status.setText(msg)
        self.btn_refresh.setEnabled(not loading)
        self.btn_pick_new.setEnabled(not loading)

    def _load_folder(self, folder_id: Optional[str]) -> None:
        """Load folder."""
        self._finish_worker("_list_worker", cancel=False)
        self._set_loading(True, "Loading authorized Google Drive files…")
        w = _GDriveListWorker(self._provider, folder_id=folder_id)
        w.items_loaded.connect(self._on_items_loaded)
        w.failed.connect(self._on_list_failed)
        self._list_worker = w
        w.start()

    def _on_items_loaded(self, items: list) -> None:
        """Handle the items loaded event."""
        self._finish_worker("_list_worker", cancel=False)
        self._all_items = list(items)
        self._update_breadcrumb()
        self._apply_filter()
        if self._all_items:
            self._set_loading(
                False,
                f"{len(self._all_items)} items (.csv, .xlsx, .xls, Google Sheets & granted folders)",
            )
        else:
            self._set_loading(
                False,
                "No granted files here yet — click '+ Pick New File / Folder…' to select from Google Drive.",
            )

    def _on_list_failed(self, error: str) -> None:
        """Handle the list failed event."""
        self._finish_worker("_list_worker", cancel=False)
        self._set_loading(False, error)
        if "cancelled" not in error.lower():
            QMessageBox.warning(self, "Google Drive", error)

    def _update_breadcrumb(self) -> None:
        """Update breadcrumb."""
        self.lbl_path.setText(" › ".join(label for _fid, label in self._folder_stack))
        self.btn_up.setEnabled(len(self._folder_stack) > 1)

    def _apply_filter(self) -> None:
        """Apply filter."""
        from services.cloud_connectors.base import GOOGLE_SHEET_MIME

        needle = self.search_input.text().strip().lower()
        visible = [
            it for it in self._all_items
            if not needle or needle in (it.name or "").lower()
        ]
        self.table.setRowCount(len(visible))
        for row, it in enumerate(visible):
            if it.is_folder:
                icon = "📁"
            elif it.mime_type == GOOGLE_SHEET_MIME:
                icon = "📊"
            elif it.name.lower().endswith((".xlsx", ".xls")):
                icon = "📗"
            else:
                icon = "📄"
            name_item = QTableWidgetItem(f"{icon}  {it.name}")
            name_item.setData(Qt.UserRole, it)
            size_item = QTableWidgetItem("—" if (it.is_folder or it.mime_type == GOOGLE_SHEET_MIME) else _fmt_size(it.size_bytes))
            mod_txt = (it.modified_time or "")[:19].replace("T", " ")
            mod_item = QTableWidgetItem(mod_txt)
            self.table.setItem(row, 0, name_item)
            self.table.setItem(row, 1, size_item)
            self.table.setItem(row, 2, mod_item)
        self.btn_import.setEnabled(False)

    def _selected_item(self):
        """Perform selected item."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        cell = self.table.item(rows[0].row(), 0)
        return cell.data(Qt.UserRole) if cell is not None else None

    def _on_selection_changed(self) -> None:
        """Handle the selection changed event."""
        it = self._selected_item()
        self.btn_import.setEnabled(bool(it is not None and not it.is_folder))

    def _on_item_double_clicked(self, _cell) -> None:
        """Handle the item double clicked event."""
        it = self._selected_item()
        if it is None:
            return
        if it.is_folder:
            self._folder_stack.append((it.item_id, it.name))
            self._load_folder(it.item_id)
        else:
            self._on_import_selected()

    def _on_up(self) -> None:
        """Handle the up event."""
        if len(self._folder_stack) > 1:
            self._folder_stack.pop()
            self._load_folder(self._folder_stack[-1][0])

    def _refresh_current_folder(self) -> None:
        """Refresh current folder."""
        if self._provider.is_authenticated():
            self._load_folder(self._folder_stack[-1][0])

    def _on_pick_new(self) -> None:
        """Handle the pick new event."""
        self._finish_worker("_pick_worker", cancel=True)
        self._set_loading(True, "Sign in and pick a file or folder in your browser…")
        w = _GDrivePickWorker(self._provider)
        w.picked.connect(self._on_picked)
        w.cancelled.connect(self._on_pick_cancelled)
        w.failed.connect(self._on_pick_failed)
        self._pick_worker = w
        w.start()

    def _on_picked(self, refs: list) -> None:
        """Handle the picked event."""
        self._finish_worker("_pick_worker", cancel=False)
        # If user picked a single dataset file (not a folder), download & import immediately!
        if len(refs) == 1 and refs[0].mime_type != "application/vnd.google-apps.folder":
            self._start_download(refs[0])
            return
        # If user picked a folder (or multiple items), refresh the in-app explorer
        if len(refs) == 1 and refs[0].mime_type == "application/vnd.google-apps.folder":
            self._folder_stack = [(None, "Granted Files & Folders"), (refs[0].file_id, refs[0].name)]
            self._load_folder(refs[0].file_id)
        else:
            self._folder_stack = [(None, "Granted Files & Folders")]
            self._load_folder(None)

    def _on_pick_cancelled(self) -> None:
        """Handle the pick cancelled event."""
        self._finish_worker("_pick_worker", cancel=False)
        self._set_loading(False, "Selection cancelled.")

    def _on_pick_failed(self, error: str) -> None:
        """Handle the pick failed event."""
        self._finish_worker("_pick_worker", cancel=False)
        self._set_loading(False, error)
        QMessageBox.warning(self, "Google Drive", error)

    def _on_import_selected(self) -> None:
        """Handle the import selected event."""
        it = self._selected_item()
        if it is None or it.is_folder:
            return
        ref = self._provider.item_to_cloud_ref(it)
        self._start_download(ref)

    def _start_download(self, ref) -> None:
        """Start download."""
        self._finish_worker("_dl_worker", cancel=True)
        self.btn_import.setEnabled(False)
        self._set_loading(True, f"Downloading {ref.effective_filename()}…")
        w = _GDriveDownloadWorker(self._provider, ref)
        w.progress_changed.connect(
            lambda pct: (self.progress.setRange(0, 100), self.progress.setValue(pct))
        )
        w.finished_ok.connect(self._on_download_done)
        w.failed.connect(self._on_download_failed)
        self._dl_worker = w
        w.start()

    def _on_download_done(self, ref, local_path: str) -> None:
        """Handle the download done event."""
        self._finish_worker("_dl_worker", cancel=False)
        self._finish_worker("_list_worker", cancel=False)
        self._finish_worker("_pick_worker", cancel=False)
        self.selected_cloud_ref = ref
        self.local_cache_path = local_path
        self.accept()

    def _on_download_failed(self, error: str) -> None:
        """Handle the download failed event."""
        self._finish_worker("_dl_worker", cancel=False)
        self._set_loading(False, error)
        QMessageBox.warning(self, "Google Drive Download", error)

    def _wait_retiring_workers(self) -> None:
        """Wait briefly for retiring workers before dialog destruction."""
        for _w in list(getattr(self, "_retiring_workers", []) or []):
            try:
                if _w.isRunning():
                    if hasattr(_w, "request_cancel"):
                        _w.request_cancel()
                    elif hasattr(_w, "requestInterruption"):
                        _w.requestInterruption()
                    _w.wait(3000)
                _w.deleteLater()
            except RuntimeError:
                pass
        if hasattr(self, "_retiring_workers"):
            self._retiring_workers.clear()

    def reject(self) -> None:
        """Cancel and close the dialog."""
        self._finish_worker("_dl_worker", cancel=True)
        self._finish_worker("_pick_worker", cancel=True)
        self._finish_worker("_list_worker", cancel=False)
        self._wait_retiring_workers()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        """Handle widget close cleanup."""
        self._finish_worker("_dl_worker", cancel=True)
        self._finish_worker("_pick_worker", cancel=True)
        self._finish_worker("_list_worker", cancel=False)
        self._wait_retiring_workers()
        super().closeEvent(event)
