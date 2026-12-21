"""desktop/widgets/msgraph_browser_dialog.py -- Native OneDrive & SharePoint Browser.

Lightweight PySide6 file browser for Microsoft OneDrive (Personal & Business)
and SharePoint Document Libraries. All Graph API listings and file downloads
run off-thread in cancellable QThread workers.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, List, Optional, Tuple

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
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


class _GraphListWorker(QThread):
    """Fetch sites, drives, or folder children off the UI thread."""

    sites_loaded = Signal(list)
    drives_loaded = Signal(list)
    items_loaded = Signal(list)
    consent_required = Signal(str, str)  # (message, admin_consent_url)
    failed = Signal(str)

    def __init__(
        self,
        provider,
        task: str,
        arg1: str = "",
        arg2: str = "",
        *,
        site_id: str = "",
        parent=None,
    ) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._provider = provider
        self._task = task
        self._arg1 = arg1
        self._arg2 = arg2
        self._site_id = site_id

    def run(self) -> None:
        """Run the widget."""
        try:
            if self._task == "onedrive_children":
                items = self._provider.list_onedrive_children(self._arg1 or "root")
                self.items_loaded.emit(items)
            elif self._task == "sp_sites":
                sites = self._provider.list_sharepoint_sites(self._arg1 or "*")
                self.sites_loaded.emit(sites)
            elif self._task == "sp_drives":
                drives = self._provider.list_site_drives(self._arg1)
                self.drives_loaded.emit(drives)
            elif self._task == "sp_children":
                items = self._provider.list_drive_children(
                    drive_id=self._arg1,
                    folder_id=self._arg2 or "root",
                    site_id=self._site_id,
                )
                self.items_loaded.emit(items)
        except Exception as exc:
            from services.cloud_connectors import CloudCancelledError, CloudConsentRequiredError

            if isinstance(exc, CloudCancelledError):
                self.failed.emit("Sign-in cancelled.")
            elif isinstance(exc, CloudConsentRequiredError):
                self.consent_required.emit(str(exc), exc.admin_consent_url)
            else:
                log.warning("Microsoft Graph browse error (%s): %s", self._task, exc)
                self.failed.emit(str(exc))


class _GraphDownloadWorker(QThread):
    """Download a selected Graph file into local cache off-thread."""

    progress_changed = Signal(int)
    finished_ok = Signal(object, str)  # (CloudFileRef, local_path)
    failed = Signal(str)

    def __init__(self, provider, cloud_ref, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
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
            log.warning("Microsoft Graph download error: %s", exc)
            self.failed.emit(str(exc))


class MSGraphBrowserDialog(QDialog):
    """Unified OneDrive & SharePoint Document Library file browser."""

    def __init__(self, *, mode: str = "onedrive", parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._mode = "sharepoint" if mode == "sharepoint" else "onedrive"
        self.setWindowTitle(
            "SharePoint Document Libraries" if self._mode == "sharepoint" else "Microsoft OneDrive"
        )
        self.setMinimumSize(680, 500)
        self.setModal(True)

        from services.cloud_connectors.msgraph_provider import MSGraphProvider

        self._provider = MSGraphProvider(provider_id=self._mode)
        self._folder_stack: List[Tuple[str, str]] = [("root", "Root")]
        self._all_items: List[Any] = []
        self._sites: List[Any] = []
        self._drives: List[Any] = []
        self._active_site_id: str = ""
        self._active_drive_id: str = ""
        self._list_worker: Optional[_GraphListWorker] = None
        self._dl_worker: Optional[_GraphDownloadWorker] = None
        self._retired_workers: List[QThread] = []

        self.selected_cloud_ref: Any = None
        self.local_cache_path: str = ""

        self._build_ui()
        self._start_initial_load()

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        hdr = QHBoxLayout()
        title_txt = (
            "🏢 SharePoint Document Libraries"
            if self._mode == "sharepoint"
            else "Microsoft OneDrive"
        )
        title = QLabel(title_txt)
        title.setProperty("class", "pageTitle")
        hdr.addWidget(title)
        hdr.addStretch()
        self.lbl_account = QLabel(self._provider.get_account_label() or "Signing in…")
        self.lbl_account.setProperty("class", "muted")
        hdr.addWidget(self.lbl_account)
        root.addLayout(hdr)

        # SharePoint Site + Library selector bar (SharePoint mode only)
        if self._mode == "sharepoint":
            sp_bar = QHBoxLayout()
            sp_bar.setSpacing(8)
            sp_bar.addWidget(QLabel("Site:"))
            self.cmb_site = QComboBox()
            self.cmb_site.setMinimumWidth(200)
            self.cmb_site.currentIndexChanged.connect(self._on_site_changed)
            sp_bar.addWidget(self.cmb_site, stretch=1)

            sp_bar.addWidget(QLabel("Library:"))
            self.cmb_drive = QComboBox()
            self.cmb_drive.setMinimumWidth(160)
            self.cmb_drive.currentIndexChanged.connect(self._on_drive_changed)
            sp_bar.addWidget(self.cmb_drive, stretch=1)
            root.addLayout(sp_bar)

        # Navigation + Filter bar
        nav = QHBoxLayout()
        nav.setSpacing(8)
        self.btn_up = QPushButton("⬆ Up")
        self.btn_up.setProperty("kind", "secondary")
        self.btn_up.setEnabled(False)
        self.btn_up.clicked.connect(self._on_up)
        nav.addWidget(self.btn_up)

        self.lbl_path = QLabel("Root")
        self.lbl_path.setProperty("class", "muted")
        nav.addWidget(self.lbl_path, stretch=1)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Filter files…")
        self.search_input.setMaximumWidth(200)
        self.search_input.textChanged.connect(self._apply_filter)
        nav.addWidget(self.search_input)

        self.btn_refresh = QPushButton("🔄")
        self.btn_refresh.setProperty("kind", "secondary")
        self.btn_refresh.setToolTip("Refresh folder")
        self.btn_refresh.clicked.connect(self._refresh_current_folder)
        nav.addWidget(self.btn_refresh)
        root.addLayout(nav)

        # Table of folders + supported dataset files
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
        self.lbl_status = QLabel("Loading…")
        self.lbl_status.setProperty("class", "muted")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        self.progress.setVisible(False)
        root.addWidget(self.progress)

        # Footer buttons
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

    def _set_loading(self, loading: bool, msg: str = "") -> None:
        """Set loading."""
        self.progress.setVisible(loading)
        if loading:
            self.progress.setRange(0, 0)
        if msg:
            self.lbl_status.setText(msg)
        self.btn_refresh.setEnabled(not loading)

    def _stop_list_worker(self) -> None:
        """Disconnect and cleanly stop any prior listing worker before starting a new one."""
        w = self._list_worker
        self._list_worker = None
        if w is None:
            return
        for sig in (w.sites_loaded, w.drives_loaded, w.items_loaded, w.consent_required, w.failed):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        try:
            if w.isRunning():
                w.requestInterruption()
                self._retired_workers.append(w)
                w.finished.connect(
                    lambda wk=w: self._retired_workers.remove(wk) if wk in self._retired_workers else None
                )
                w.finished.connect(w.deleteLater)
                return
            w.deleteLater()
        except RuntimeError:
            pass

    def _start_initial_load(self) -> None:
        """Start initial load."""
        if self._mode == "sharepoint":
            self._stop_list_worker()
            self._set_loading(True, "Connecting to SharePoint sites…")
            w = _GraphListWorker(self._provider, "sp_sites", "*", parent=None)
            w.sites_loaded.connect(self._on_sites_loaded)
            w.consent_required.connect(self._on_consent_required)
            w.failed.connect(self._on_list_failed)
            self._list_worker = w
            w.start()
        else:
            self._load_onedrive_folder("root")

    def _load_onedrive_folder(self, folder_id: str) -> None:
        """Load onedrive folder."""
        self._stop_list_worker()
        self._set_loading(True, "Loading OneDrive files…")
        w = _GraphListWorker(self._provider, "onedrive_children", folder_id, parent=None)
        w.items_loaded.connect(self._on_items_loaded)
        w.consent_required.connect(self._on_consent_required)
        w.failed.connect(self._on_list_failed)
        self._list_worker = w
        w.start()

    def _on_sites_loaded(self, sites: list) -> None:
        """Handle the sites loaded event."""
        self.lbl_account.setText(self._provider.get_account_label() or "Connected")
        self._sites = list(sites)
        self.cmb_site.blockSignals(True)
        self.cmb_site.clear()
        for s in self._sites:
            self.cmb_site.addItem(s.display_name, s.site_id)
        self.cmb_site.blockSignals(False)
        if self._sites:
            self._on_site_changed(0)
        else:
            self._set_loading(False, "No SharePoint sites found for this account.")

    def _on_site_changed(self, idx: int) -> None:
        """Handle the site changed event."""
        if idx < 0 or idx >= len(self._sites):
            return
        self._active_site_id = self._sites[idx].site_id
        self._stop_list_worker()
        self._set_loading(True, "Loading Document Libraries…")
        w = _GraphListWorker(self._provider, "sp_drives", self._active_site_id, parent=None)
        w.drives_loaded.connect(self._on_drives_loaded)
        w.failed.connect(self._on_list_failed)
        self._list_worker = w
        w.start()

    def _on_drives_loaded(self, drives: list) -> None:
        """Handle the drives loaded event."""
        self._drives = list(drives)
        self.cmb_drive.blockSignals(True)
        self.cmb_drive.clear()
        for d in self._drives:
            self.cmb_drive.addItem(d.name, d.drive_id)
        self.cmb_drive.blockSignals(False)
        if self._drives:
            self._on_drive_changed(0)
        else:
            self._set_loading(False, "No Document Libraries found in this site.")

    def _on_drive_changed(self, idx: int) -> None:
        """Handle the drive changed event."""
        if idx < 0 or idx >= len(self._drives):
            return
        self._active_drive_id = self._drives[idx].drive_id
        self._folder_stack = [("root", self._drives[idx].name)]
        self._load_sp_folder("root")

    def _load_sp_folder(self, folder_id: str) -> None:
        """Load sp folder."""
        self._stop_list_worker()
        self._set_loading(True, "Loading SharePoint files…")
        w = _GraphListWorker(
            self._provider,
            "sp_children",
            self._active_drive_id,
            folder_id,
            site_id=self._active_site_id,
            parent=None,
        )
        w.items_loaded.connect(self._on_items_loaded)
        w.failed.connect(self._on_list_failed)
        self._list_worker = w
        w.start()

    def _on_items_loaded(self, items: list) -> None:
        """Handle the items loaded event."""
        self.lbl_account.setText(self._provider.get_account_label() or "Connected")
        self._all_items = list(items)
        self._update_breadcrumb()
        self._apply_filter()
        self._set_loading(False, f"{len(self._all_items)} items (.csv, .xlsx, .xls, .parquet & folders)")

    def _update_breadcrumb(self) -> None:
        """Update breadcrumb."""
        self.lbl_path.setText(" › ".join(label for _fid, label in self._folder_stack))
        self.btn_up.setEnabled(len(self._folder_stack) > 1)

    def _apply_filter(self) -> None:
        """Apply filter."""
        needle = self.search_input.text().strip().lower()
        visible = [
            it for it in self._all_items
            if not needle or needle in (it.name or "").lower()
        ]
        self.table.setRowCount(len(visible))
        for row, it in enumerate(visible):
            icon = "📁" if it.is_folder else ("📗" if it.name.lower().endswith((".xlsx", ".xls")) else "📄")
            name_item = QTableWidgetItem(f"{icon}  {it.name}")
            name_item.setData(Qt.UserRole, it)
            size_item = QTableWidgetItem("—" if it.is_folder else _fmt_size(it.size_bytes))
            mod_txt = (it.modified_time or "")[:19].replace("T", " ")
            mod_item = QTableWidgetItem(mod_txt)
            self.table.setItem(row, 0, name_item)
            self.table.setItem(row, 1, size_item)
            self.table.setItem(row, 2, mod_item)
        self.btn_import.setEnabled(False)

    def _selected_graph_item(self):
        """Perform selected graph item."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        cell = self.table.item(rows[0].row(), 0)
        return cell.data(Qt.UserRole) if cell is not None else None

    def _on_selection_changed(self) -> None:
        """Handle the selection changed event."""
        it = self._selected_graph_item()
        self.btn_import.setEnabled(bool(it is not None and not it.is_folder))

    def _on_item_double_clicked(self, _cell) -> None:
        """Handle the item double clicked event."""
        it = self._selected_graph_item()
        if it is None:
            return
        if it.is_folder:
            self._folder_stack.append((it.item_id, it.name))
            self._refresh_current_folder()
        else:
            self._on_import_selected()

    def _on_up(self) -> None:
        """Handle the up event."""
        if len(self._folder_stack) > 1:
            self._folder_stack.pop()
            self._refresh_current_folder()

    def _refresh_current_folder(self) -> None:
        """Refresh current folder."""
        folder_id = self._folder_stack[-1][0]
        if self._mode == "sharepoint":
            if self._active_drive_id:
                self._load_sp_folder(folder_id)
        else:
            self._load_onedrive_folder(folder_id)

    def _on_import_selected(self) -> None:
        """Handle the import selected event."""
        it = self._selected_graph_item()
        if it is None or it.is_folder:
            return
        if self._mode == "sharepoint" and self._active_site_id:
            it.site_id = self._active_site_id
        ref = self._provider.item_to_cloud_ref(it)
        self.btn_import.setEnabled(False)
        self._set_loading(True, f"Downloading {ref.name}…")
        w = _GraphDownloadWorker(self._provider, ref, parent=None)
        w.progress_changed.connect(
            lambda pct: (self.progress.setRange(0, 100), self.progress.setValue(pct))
        )
        w.finished_ok.connect(self._on_download_done)
        w.failed.connect(self._on_download_failed)
        self._dl_worker = w
        w.start()

    def _finish_worker(self, attr: str, *, cancel: bool = False) -> None:
        """Perform finish worker."""
        if attr == "_list_worker":
            self._stop_list_worker()
            return
        w = getattr(self, attr, None)
        setattr(self, attr, None)
        if w is None:
            return
        try:
            if cancel and hasattr(w, "request_cancel"):
                w.request_cancel()
            if w.isRunning():
                self._retired_workers.append(w)
                w.finished.connect(
                    lambda wk=w: self._retired_workers.remove(wk) if wk in self._retired_workers else None
                )
                w.finished.connect(w.deleteLater)
            else:
                w.deleteLater()
        except RuntimeError:
            # Internal C++ QThread was already deleted by deleteLater()
            pass

    def _wait_retired_workers(self) -> None:
        """Wait briefly for any retired listing workers before dialog teardown."""
        for w in list(self._retired_workers):
            try:
                if w.isRunning():
                    w.wait(3000)
                w.deleteLater()
            except RuntimeError:
                pass
        self._retired_workers.clear()

    def _on_download_done(self, ref, local_path: str) -> None:
        """Handle the download done event."""
        self._finish_worker("_dl_worker", cancel=False)
        self._finish_worker("_list_worker", cancel=False)
        self.selected_cloud_ref = ref
        self.local_cache_path = local_path
        self.accept()

    def _on_download_failed(self, error: str) -> None:
        """Handle the download failed event."""
        self._finish_worker("_dl_worker", cancel=False)
        self._on_list_failed(error)

    def reject(self) -> None:
        """Cancel and close the dialog."""
        self._finish_worker("_dl_worker", cancel=True)
        self._finish_worker("_list_worker", cancel=False)
        self._wait_retired_workers()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        """Handle widget close cleanup."""
        self._finish_worker("_dl_worker", cancel=True)
        self._finish_worker("_list_worker", cancel=False)
        self._wait_retired_workers()
        super().closeEvent(event)

    def _on_consent_required(self, msg: str, consent_url: str) -> None:
        """Handle the consent required event."""
        self._set_loading(False, msg)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Admin Approval Required")
        box.setText(msg)
        copy_btn = box.addButton("Copy Admin Consent URL", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Ok)
        box.exec()
        if box.clickedButton() == copy_btn and consent_url:
            QApplication.clipboard().setText(consent_url)
            self.lbl_status.setText("Admin consent URL copied to clipboard.")

    def _on_list_failed(self, error: str) -> None:
        """Handle the list failed event."""
        self._set_loading(False, error)
        if "cancelled" not in error.lower():
            QMessageBox.warning(self, self.windowTitle(), error)
