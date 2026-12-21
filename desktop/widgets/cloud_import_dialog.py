"""desktop/widgets/cloud_import_dialog.py -- Unified Local + Cloud Import Dialog.

Opens when the user clicks "📁 Import" in Data Studio, letting them choose
between:
  - Local File (CSV, Excel, Parquet)
  - Google Drive & Google Sheets (OAuth PKCE + browser Picker, Phase 1)
  - Microsoft OneDrive & SharePoint (Phase 2 placeholder)

All OAuth, Google Picker, download, and sync operations run off the UI thread
in cancellable QThread workers so Lytrize stays responsive.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import Qt, QThread, Signal
from desktop.widgets.icon_registry import get_pixmap
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Background Workers (Zero UI-Thread Blocking)
# ---------------------------------------------------------------------------

class GoogleDriveImportWorker(QThread):
    """Run Google OAuth + Picker + streaming download in a background thread."""

    status_changed = Signal(str)
    progress_changed = Signal(int)   # 0-100, or -1 for indeterminate
    picked_and_downloaded = Signal(object, str)  # (CloudFileRef, local_cache_path)
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        """Perform request cancel."""
        self._cancel_event.set()

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.cloud_connectors import (
                CloudCancelledError,
                GoogleDriveProvider,
            )

            provider = GoogleDriveProvider()
            self.status_changed.emit(
                "Sign in and select a CSV, Excel, or Google Sheet in your browser…"
            )
            self.progress_changed.emit(-1)
            ref = provider.pick_file(cancel_event=self._cancel_event)
            if ref is None:
                self.cancelled.emit()
                return

            label = ref.effective_filename()
            self.status_changed.emit(f"Downloading {label}…")
            self.progress_changed.emit(0 if ref.size_bytes else -1)

            def _on_progress(done: int, total: int) -> None:
                if total > 0:
                    pct = min(99, max(1, int(done * 100 / total)))
                    self.progress_changed.emit(pct)

            local_path = provider.download_to_cache(
                ref,
                progress_cb=_on_progress,
                cancel_event=self._cancel_event,
                interactive=self._interactive,
            )
            self.progress_changed.emit(100)
            self.picked_and_downloaded.emit(ref, str(local_path))
        except Exception as exc:
            from services.cloud_connectors import CloudCancelledError

            if isinstance(exc, CloudCancelledError) or self._cancel_event.is_set():
                self.cancelled.emit()
            else:
                log.warning("Google Drive import failed: %s", exc)
                self.failed.emit(str(exc))


class CloudSyncWorker(QThread):
    """Check remote metadata and download + re-load only when changed."""

    status_changed = Signal(str)
    progress_changed = Signal(int)
    up_to_date = Signal(object)            # (CloudFileRef,)
    downloaded = Signal(object, str)       # (updated CloudFileRef, local_cache_path)
    failed = Signal(str)

    def __init__(self, cloud_ref: Any, *, force: bool = False, interactive: bool = True, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._ref = cloud_ref
        self._force = bool(force)
        self._interactive = bool(interactive)
        self._cancel_event = threading.Event()

    def request_cancel(self) -> None:
        """Perform request cancel."""
        self._cancel_event.set()

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.cloud_connectors import CloudFileRef, get_provider

            ref = self._ref if isinstance(self._ref, CloudFileRef) else CloudFileRef.from_dict(self._ref)
            provider = get_provider(ref.provider)
            self.status_changed.emit(f"Checking {ref.name} on {provider.display_name}…")
            self.progress_changed.emit(-1)
            try:
                probe = provider.check_metadata(ref, interactive=self._interactive)
            except TypeError:
                probe = provider.check_metadata(ref)

            cache_exists = bool(ref.local_cache_path and Path(ref.local_cache_path).is_file())
            if not self._force and probe.not_modified and cache_exists:
                if probe.etag and not ref.etag:
                    ref.etag = probe.etag
                self.up_to_date.emit(ref)
                return

            # Update metadata fields from probe before downloading
            if probe.modified_time:
                ref.modified_time = probe.modified_time
            if probe.etag:
                ref.etag = probe.etag
            if probe.md5_checksum:
                ref.md5_checksum = probe.md5_checksum
            if probe.size_bytes:
                ref.size_bytes = probe.size_bytes
            if probe.name:
                ref.name = probe.name

            self.status_changed.emit(f"Syncing updated {ref.effective_filename()}…")
            self.progress_changed.emit(0 if ref.size_bytes else -1)

            def _on_progress(done: int, total: int) -> None:
                if total > 0:
                    self.progress_changed.emit(min(99, max(1, int(done * 100 / total))))

            local_path = provider.download_to_cache(
                ref,
                progress_cb=_on_progress,
                cancel_event=self._cancel_event,
            )
            self.progress_changed.emit(100)
            self.downloaded.emit(ref, str(local_path))
        except Exception as exc:
            log.warning("Cloud sync failed: %s", exc)
            self.failed.emit(str(exc))




class MultiCloudSyncWorker(QThread):
    """Check and re-download any updated cloud sources inside a composed dataset/model."""

    status_changed = Signal(str)
    progress_changed = Signal(int)
    up_to_date = Signal(dict)              # (compose_spec,)
    synced = Signal(dict, list)            # (updated_compose_spec, changed_source_names)
    partial_failed = Signal(dict, list, dict)  # (updated_compose_spec, changed_names, table_errors)
    failed = Signal(str)

    def __init__(self, compose_spec: dict, *, force: bool = False, interactive: bool = True, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        import copy
        self._compose_spec = copy.deepcopy(compose_spec or {})
        self._force = bool(force)
        self._interactive = bool(interactive)
        self._cancel_event = threading.Event()
        self.table_errors: dict[str, str] = {}
        self.table_succeeded: list[str] = []

    def request_cancel(self) -> None:
        """Perform request cancel."""
        self._cancel_event.set()

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.cloud_connectors import CloudCancelledError, CloudFileRef, get_provider

            cspec = self._compose_spec
            cloud_sources = dict(cspec.get("cloud_sources") or {})
            if not cloud_sources:
                self.up_to_date.emit(cspec)
                return

            changed: list[str] = []
            up_to_date_names: list[str] = []
            table_errors: dict[str, str] = {}
            updated_paths: dict[str, str] = {}
            updated_refs: dict[str, dict] = {}
            total = len(cloud_sources)

            for idx, (src_name, raw_ref) in enumerate(cloud_sources.items(), start=1):
                if self._cancel_event.is_set():
                    return
                try:
                    ref = raw_ref if isinstance(raw_ref, CloudFileRef) else CloudFileRef.from_dict(raw_ref)
                    provider = get_provider(ref.provider)
                    self.status_changed.emit(
                        f"Checking {src_name} ({idx}/{total}) on {provider.display_name}…"
                    )
                    self.progress_changed.emit(-1)
                    try:
                        probe = provider.check_metadata(ref, interactive=self._interactive)
                    except TypeError:
                        probe = provider.check_metadata(ref)

                    cache_exists = bool(ref.local_cache_path and Path(ref.local_cache_path).is_file())
                    if not self._force and probe.not_modified and cache_exists:
                        if probe.etag and not ref.etag:
                            ref.etag = probe.etag
                        updated_refs[src_name] = ref.to_dict()
                        up_to_date_names.append(src_name)
                        continue

                    if probe.modified_time:
                        ref.modified_time = probe.modified_time
                    if probe.etag:
                        ref.etag = probe.etag
                    if probe.md5_checksum:
                        ref.md5_checksum = probe.md5_checksum
                    if probe.size_bytes:
                        ref.size_bytes = probe.size_bytes
                    if probe.name:
                        ref.name = probe.name

                    self.status_changed.emit(
                        f"Syncing {ref.effective_filename()} ({idx}/{total})…"
                    )
                    self.progress_changed.emit(0 if ref.size_bytes else -1)

                    def _on_progress(done: int, total_b: int) -> None:
                        if total_b > 0:
                            self.progress_changed.emit(min(99, max(1, int(done * 100 / total_b))))

                    local_path = provider.download_to_cache(
                        ref,
                        progress_cb=_on_progress,
                        cancel_event=self._cancel_event,
                        interactive=self._interactive,
                    )
                    ref.local_cache_path = str(local_path)
                    updated_paths[src_name] = str(local_path)
                    updated_refs[src_name] = ref.to_dict()
                    changed.append(src_name)
                except Exception as table_exc:
                    if isinstance(table_exc, CloudCancelledError) or self._cancel_event.is_set():
                        return
                    log.warning("Cloud sync failed for table %r: %s", src_name, table_exc)
                    table_errors[src_name] = str(table_exc)
                    if hasattr(raw_ref, "to_dict"):
                        updated_refs[src_name] = raw_ref.to_dict()
                    elif isinstance(raw_ref, dict):
                        updated_refs[src_name] = dict(raw_ref)
                    self.status_changed.emit(f"Sync error on {src_name} — continuing…")

            self.table_errors = dict(table_errors)
            self.table_succeeded = list(changed) + list(up_to_date_names)

            # Patch updated local cache paths and cloud_refs back into compose_spec
            if updated_refs:
                cspec["cloud_sources"] = updated_refs
            if table_errors:
                cspec["_sync_errors"] = dict(table_errors)
            else:
                cspec.pop("_sync_errors", None)

            def _patch_src(s: Any) -> None:
                if isinstance(s, dict):
                    nm = str(s.get("name") or "")
                    if nm in updated_paths:
                        s["path"] = updated_paths[nm]
                    if nm in updated_refs:
                        s["cloud_ref"] = updated_refs[nm]
                elif hasattr(s, "name") and hasattr(s, "path"):
                    nm = str(getattr(s, "name", "") or "")
                    if nm in updated_paths:
                        try:
                            s.path = Path(updated_paths[nm])
                        except Exception:
                            pass

            for s in (cspec.get("sources") or []):
                _patch_src(s)
            if cspec.get("fact_source") is not None:
                _patch_src(cspec["fact_source"])
            for jc in (cspec.get("join_configs") or []):
                if isinstance(jc, dict) and jc.get("dim_source") is not None:
                    _patch_src(jc["dim_source"])

            if changed:
                if table_errors:
                    err_names = ", ".join(table_errors.keys())
                    self.status_changed.emit(
                        f"Synced {len(changed)} table(s); {len(table_errors)} failed ({err_names})"
                    )
                self.progress_changed.emit(100)
                self.synced.emit(cspec, changed)
                if table_errors:
                    self.partial_failed.emit(cspec, changed, dict(table_errors))
                return

            if table_errors:
                err_lines = [f"{name}: {msg}" for name, msg in table_errors.items()]
                up_to_date_str = ", ".join(up_to_date_names)
                prefix = f"Up to date: {up_to_date_str}\n" if up_to_date_names else ""
                self.failed.emit(prefix + "Failed to sync:\n" + "\n".join(err_lines))
                return

            self.up_to_date.emit(cspec)
        except Exception as exc:
            log.warning("Multi-source cloud sync failed: %s", exc)
            self.failed.emit(str(exc))


# ---------------------------------------------------------------------------
# Unified Import Source Dialog
# ---------------------------------------------------------------------------

class ImportSourceDialog(QDialog):
    """Compact modal launcher letting the user import from Local or Cloud Drive."""

    def __init__(self, parent=None, *, cloud_only: bool = False) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._cloud_only = bool(cloud_only)
        self.setWindowTitle("Add Cloud Dataset" if self._cloud_only else "Import Dataset")
        self.setMinimumWidth(520)
        self.setModal(True)

        self.choice: str = ""            # "local" | "cloud"
        self.cloud_ref: Any = None       # CloudFileRef when choice == "cloud"
        self.local_cache_path: str = ""  # Downloaded path when choice == "cloud"
        self._worker: Optional[GoogleDriveImportWorker] = None

        self._build_ui()
        self._refresh_account_badges()

    def _build_ui(self) -> None:
        """Build ui."""
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        hdr_row = QHBoxLayout()
        hdr_row.setContentsMargins(0, 0, 0, 0)
        hdr_row.setSpacing(8)
        hdr_pm = get_pixmap("unify.cloud" if self._cloud_only else "nav.upload", 24)
        if not hdr_pm.isNull():
            hdr_ico = QLabel()
            hdr_ico.setPixmap(hdr_pm)
            hdr_ico.setFixedSize(24, 24)
            hdr_row.addWidget(hdr_ico)
        heading = QLabel("Add Dataset from Cloud" if self._cloud_only else "Import Dataset")
        heading.setProperty("class", "pageTitle")
        hdr_row.addWidget(heading)
        hdr_row.addStretch()
        root.addLayout(hdr_row)

        sub = QLabel(
            "Choose a dataset from Google Drive, OneDrive, or SharePoint to include in your model."
            if self._cloud_only
            else "Load a dataset from your computer or connect a cloud drive."
        )
        sub.setProperty("class", "muted")
        root.addWidget(sub)

        # -- 1. Local File Card --
        local_card = self._make_card(
            title="Local Computer",
            desc="Open CSV, Excel (.xlsx / .xls), or Parquet files stored on this machine.",
            icon_key="import.local",
        )
        self.btn_local = QPushButton("Browse Local Files…")
        self.btn_local.setProperty("kind", "primary")
        self.btn_local.clicked.connect(self._on_pick_local)
        local_card.layout().addWidget(self.btn_local)
        local_card.setVisible(not self._cloud_only)
        root.addWidget(local_card)

        # -- 2. Google Drive & Sheets Card --
        gdrive_card = self._make_card(
            title="Google Drive & Google Sheets",
            desc="Sign in with Google and pick .csv, .xlsx, or native Google Sheets.",
            icon_key="import.gdrive",
        )
        gd_row = QHBoxLayout()
        gd_row.setSpacing(8)
        self.lbl_gdrive_status = QLabel("Not signed in")
        self.lbl_gdrive_status.setProperty("class", "muted")
        gd_row.addWidget(self.lbl_gdrive_status, stretch=1)

        self.btn_gdrive_signout = QPushButton("Sign out")
        self.btn_gdrive_signout.setProperty("kind", "ghost")
        self.btn_gdrive_signout.setVisible(False)
        self.btn_gdrive_signout.clicked.connect(self._on_gdrive_signout)
        gd_row.addWidget(self.btn_gdrive_signout)

        self.btn_gdrive = QPushButton("Browse Google Drive…")
        self.btn_gdrive.setProperty("kind", "secondary")
        self.btn_gdrive.clicked.connect(self._on_pick_gdrive)
        gd_row.addWidget(self.btn_gdrive)
        gdrive_card.layout().addLayout(gd_row)
        root.addWidget(gdrive_card)

        # -- 3. Microsoft OneDrive & SharePoint Card --
        ms_card = self._make_card(
            title="Microsoft OneDrive & SharePoint",
            desc="Browse Personal/Business OneDrive folders or SharePoint Document Libraries.",
            icon_key="import.ms",
        )
        ms_row = QHBoxLayout()
        ms_row.setSpacing(8)
        self.lbl_ms_status = QLabel("Not signed in")
        self.lbl_ms_status.setProperty("class", "muted")
        ms_row.addWidget(self.lbl_ms_status, stretch=1)

        self.btn_ms_signout = QPushButton("Sign out")
        self.btn_ms_signout.setProperty("kind", "ghost")
        self.btn_ms_signout.setVisible(False)
        self.btn_ms_signout.clicked.connect(self._on_ms_signout)
        ms_row.addWidget(self.btn_ms_signout)

        self.btn_onedrive = QPushButton("OneDrive…")
        self.btn_onedrive.setProperty("kind", "secondary")
        self.btn_onedrive.clicked.connect(lambda: self._on_pick_msgraph("onedrive"))
        ms_row.addWidget(self.btn_onedrive)

        self.btn_sharepoint = QPushButton("SharePoint…")
        self.btn_sharepoint.setProperty("kind", "secondary")
        self.btn_sharepoint.clicked.connect(lambda: self._on_pick_msgraph("sharepoint"))
        ms_row.addWidget(self.btn_sharepoint)
        ms_card.layout().addLayout(ms_row)
        root.addWidget(ms_card)

        # -- Progress / Status Area (hidden until cloud flow starts) --
        self.lbl_progress = QLabel("")
        self.lbl_progress.setProperty("class", "muted")
        self.lbl_progress.setWordWrap(True)
        self.lbl_progress.setVisible(False)
        root.addWidget(self.lbl_progress)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        self.progress.setVisible(False)
        root.addWidget(self.progress)

        # -- Footer --
        footer = QHBoxLayout()
        footer.addStretch()
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setProperty("kind", "ghost")
        self.btn_cancel.clicked.connect(self._on_cancel)
        footer.addWidget(self.btn_cancel)
        root.addLayout(footer)

    @staticmethod
    def _make_card(title: str, desc: str, icon_key: str = "") -> QFrame:
        """Build card."""
        card = QFrame()
        card.setProperty("class", "card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(6)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        if icon_key:
            pm = get_pixmap(icon_key, 20)
            if not pm.isNull():
                lbl_ico = QLabel()
                lbl_ico.setPixmap(pm)
                lbl_ico.setFixedSize(20, 20)
                title_row.addWidget(lbl_ico)
        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("font-weight: 700; font-size: 13px;")
        title_row.addWidget(lbl_t)
        title_row.addStretch()
        lbl_d = QLabel(desc)
        lbl_d.setProperty("class", "muted")
        lbl_d.setWordWrap(True)
        lay.addLayout(title_row)
        lay.addWidget(lbl_d)
        return card

    def _refresh_account_badges(self) -> None:
        """Refresh account badges."""
        try:
            from services.cloud_connectors import GoogleDriveProvider

            gd = GoogleDriveProvider()
            if gd.is_authenticated():
                acct = gd.get_account_label() or "Connected"
                self.lbl_gdrive_status.setText(f"Signed in: {acct}")
                self.btn_gdrive_signout.setVisible(True)
            else:
                self.lbl_gdrive_status.setText("Not signed in")
                self.btn_gdrive_signout.setVisible(False)
        except Exception:
            self.lbl_gdrive_status.setText("Not signed in")
            self.btn_gdrive_signout.setVisible(False)

        try:
            from services.cloud_connectors import MSGraphProvider

            ms = MSGraphProvider("onedrive")
            if ms.is_authenticated():
                acct = ms.get_account_label() or "Connected"
                self.lbl_ms_status.setText(f"Signed in: {acct}")
                self.btn_ms_signout.setVisible(True)
            else:
                self.lbl_ms_status.setText("Not signed in")
                self.btn_ms_signout.setVisible(False)
        except Exception:
            self.lbl_ms_status.setText("Not signed in")
            self.btn_ms_signout.setVisible(False)

    def _set_busy(self, busy: bool, message: str = "") -> None:
        """Set busy."""
        self.btn_local.setEnabled(not busy)
        self.btn_gdrive.setEnabled(not busy)
        self.btn_gdrive_signout.setEnabled(not busy)
        self.btn_onedrive.setEnabled(not busy)
        self.btn_sharepoint.setEnabled(not busy)
        self.btn_ms_signout.setEnabled(not busy)
        self.lbl_progress.setVisible(busy and bool(message))
        self.lbl_progress.setText(message)
        self.progress.setVisible(busy)
        if busy:
            self.progress.setRange(0, 0)

    def _on_pick_local(self) -> None:
        """Handle the pick local event."""
        self.choice = "local"
        self.accept()

    def _on_ms_signout(self) -> None:
        """Handle the ms signout event."""
        try:
            from services.cloud_connectors import MSGraphProvider

            MSGraphProvider("onedrive").sign_out()
        except Exception:
            pass
        self._refresh_account_badges()

    def _on_pick_msgraph(self, mode: str) -> None:
        """Handle the pick msgraph event."""
        from desktop.widgets.msgraph_browser_dialog import MSGraphBrowserDialog

        browser = MSGraphBrowserDialog(mode=mode, parent=self)
        if browser.exec() == QDialog.Accepted and browser.local_cache_path:
            self.choice = "cloud"
            self.cloud_ref = browser.selected_cloud_ref
            self.local_cache_path = browser.local_cache_path
            self.accept()
        else:
            self._refresh_account_badges()

    def _on_gdrive_signout(self) -> None:
        """Handle the gdrive signout event."""
        try:
            from services.cloud_connectors import GoogleDriveProvider

            GoogleDriveProvider().sign_out()
        except Exception:
            pass
        self._refresh_account_badges()

    def _on_pick_gdrive(self) -> None:
        """Handle the pick gdrive event."""
        from desktop.widgets.gdrive_browser_dialog import GDriveBrowserDialog

        browser = GDriveBrowserDialog(parent=self)
        if browser.exec() == QDialog.Accepted and browser.local_cache_path:
            self.choice = "cloud"
            self.cloud_ref = browser.selected_cloud_ref
            self.local_cache_path = browser.local_cache_path
            self.accept()
        else:
            self._refresh_account_badges()

    def _on_worker_progress(self, pct: int) -> None:
        """Handle the worker progress event."""
        if pct < 0:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, 100)
            self.progress.setValue(pct)

    def _finish_worker(self, *, cancel: bool = False) -> None:
        """Perform finish worker."""
        w = self._worker
        self._worker = None
        if w is None:
            return
        try:
            if cancel:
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

    def _on_gdrive_done(self, ref: Any, local_path: str) -> None:
        """Handle the gdrive done event."""
        self._finish_worker(cancel=False)
        self.choice = "cloud"
        self.cloud_ref = ref
        self.local_cache_path = local_path
        self.accept()

    def _on_gdrive_cancelled(self) -> None:
        """Handle the gdrive cancelled event."""
        self._finish_worker(cancel=False)
        self._set_busy(False)
        self._refresh_account_badges()

    def _on_gdrive_failed(self, error: str) -> None:
        """Handle the gdrive failed event."""
        self._finish_worker(cancel=False)
        self._set_busy(False)
        self._refresh_account_badges()
        QMessageBox.warning(self, "Google Drive Import", error)

    def _on_cancel(self) -> None:
        """Handle the cancel event."""
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_cancel()
            self.lbl_progress.setText("Cancelling…")
            return
        self.reject()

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

    def closeEvent(self, event) -> None:  # noqa: N802
        """Handle widget close cleanup."""
        self._finish_worker(cancel=True)
        self._wait_retiring_workers()
        super().closeEvent(event)
