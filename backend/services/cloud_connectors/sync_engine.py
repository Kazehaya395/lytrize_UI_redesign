"""Background Auto-Sync controller for Lytrize cloud connectors (Phase 3).

Design guarantees (zero negative performance impact):
- Polls ONLY lightweight remote metadata (~150 B on Google Drive, 304 0-byte on
  Microsoft Graph) in a detached QThread (parent=None) — never blocks the UI.
- Pauses polling automatically while the Lytrize window is minimized/inactive.
- Large-file Notify Mode: datasets > 25 MB or > 250,000 rows show a non-intrusive
  "Remote update available" notification instead of silently re-parsing mid-work.
- Graceful resilience: HTTP 429 Retry-After + exponential backoff (up to 15m),
  offline auto-backoff, and automatic pause on revoked/expired auth tokens.
"""

from __future__ import annotations

import logging
import random
from typing import Any, Optional

from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import QApplication

log = logging.getLogger(__name__)

# Large-dataset guard thresholds (switch from auto-download to Notify Mode)
LARGE_FILE_BYTES = 25 * 1024 * 1024   # 25 MB
LARGE_ROW_COUNT = 250_000             # 250k rows
MAX_BACKOFF_SECONDS = 900             # 15 minutes cap


def should_notify_only(size_bytes: int = 0, row_count: int = 0) -> bool:
    """Return True if a dataset is large enough to prefer Notify Mode over silent auto-reload."""
    return int(size_bytes or 0) > LARGE_FILE_BYTES or int(row_count or 0) > LARGE_ROW_COUNT


def compute_backoff_seconds(
    base_interval: int,
    consecutive_failures: int,
    *,
    retry_after: Optional[float] = None,
    jitter_ratio: float = 0.1,
) -> int:
    """Compute bounded exponential backoff (respecting HTTP 429 Retry-After)."""
    base = max(30, int(base_interval or 60))
    step = max(1, int(consecutive_failures))
    exp = min(MAX_BACKOFF_SECONDS, base * (2 ** min(step - 1, 4)))
    if retry_after is not None and retry_after > 0:
        exp = min(MAX_BACKOFF_SECONDS, max(exp, int(retry_after)))
    jitter = int(exp * jitter_ratio * random.random()) if jitter_ratio > 0 else 0
    return min(MAX_BACKOFF_SECONDS, max(30, exp + jitter))


class _MetadataProbeWorker(QThread):
    """Detached QThread that checks remote metadata without downloading content."""

    unchanged = Signal(object)             # (CloudFileRef,)
    changed = Signal(object, object)       # (CloudFileRef, RemoteChangeResult)
    rate_limited = Signal(float, str)      # (retry_after_sec, message)
    offline = Signal(str)
    auth_error = Signal(str)
    failed = Signal(str)

    def __init__(self, cloud_ref: Any) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent=None)
        self._ref = cloud_ref
        self._cancelled = False

    def request_cancel(self) -> None:
        """Mark this metadata probe as cancelled."""
        self._cancelled = True
        try:
            self.requestInterruption()
        except Exception:
            pass

    def run(self) -> None:
        """Run the widget."""
        try:
            from services.cloud_connectors import (
                CloudAuthError,
                CloudFileRef,
                CloudOfflineError,
                CloudRateLimitError,
                get_provider,
            )

            ref = self._ref if isinstance(self._ref, CloudFileRef) else CloudFileRef.from_dict(self._ref)
            provider = get_provider(ref.provider)
            probe = provider.check_metadata(ref, interactive=False)
            if probe.not_modified or not probe.changed:
                self.unchanged.emit(ref)
            else:
                self.changed.emit(ref, probe)
        except Exception as exc:
            from services.cloud_connectors import (
                CloudAuthError,
                CloudOfflineError,
                CloudRateLimitError,
            )

            if isinstance(exc, CloudRateLimitError):
                self.rate_limited.emit(exc.retry_after, str(exc))
            elif isinstance(exc, CloudOfflineError):
                self.offline.emit(str(exc))
            elif isinstance(exc, CloudAuthError):
                self.auth_error.emit(str(exc))
            else:
                log.debug("Auto-sync metadata probe failed: %s", exc)
                self.failed.emit(str(exc))


class CloudAutoSyncController(QObject):
    """Manages periodic metadata polling, backoff, and large-file Notify Mode."""

    status_updated = Signal(str)           # Compact status text for Data Studio pill
    auto_apply_requested = Signal(object)  # (CloudFileRef,) -> trigger silent download+reload
    update_available = Signal(object)      # (CloudFileRef,) -> show Notify Mode button
    auth_required = Signal(str)            # Pause & inform user to reconnect

    def __init__(self, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._cloud_ref: Any = None
        self._row_count: int = 0
        self._interval_sec: int = 0        # 0 = Off
        self._busy_external: bool = False  # True while manual sync/import is running
        self._consecutive_failures: int = 0
        self._probe_worker: Optional[_MetadataProbeWorker] = None

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_tick)

    @property
    def interval_seconds(self) -> int:
        """Perform interval seconds."""
        return self._interval_sec

    def set_busy(self, busy: bool) -> None:
        """Set busy."""
        self._busy_external = bool(busy)

    def configure(self, cloud_ref: Any, *, interval_sec: int, row_count: int = 0) -> None:
        """Bind controller to an active cloud dataset and polling interval (0 = Off)."""
        self._cloud_ref = cloud_ref
        self._row_count = int(row_count or 0)
        self._interval_sec = max(0, int(interval_sec or 0))
        self._consecutive_failures = 0
        self._timer.stop()
        if self._cloud_ref is not None and self._interval_sec > 0:
            self._schedule_next(self._interval_sec)

    def stop(self) -> None:
        """Stop polling and retire any in-flight metadata probe."""
        self._timer.stop()
        self._cloud_ref = None
        self._interval_sec = 0
        self._consecutive_failures = 0
        self._cleanup_probe()

    def wait_retiring_workers(self, timeout_ms: int = 1500) -> None:
        """Bounded wait for retiring probe workers during app teardown."""
        retiring = getattr(self, "_retiring_workers", None)
        if not isinstance(retiring, list):
            return
        for wk in list(retiring):
            if wk is None:
                continue
            try:
                if hasattr(wk, "request_cancel"):
                    wk.request_cancel()
                if wk.isRunning():
                    wk.quit()
                    wk.wait(timeout_ms)
            except RuntimeError:
                pass
            except Exception:
                pass
        retiring.clear()

    def _cleanup_probe(self) -> None:
        """Perform cleanup probe."""
        w = self._probe_worker
        self._probe_worker = None
        if w is None:
            return
        try:
            if hasattr(w, "request_cancel"):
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

    def _schedule_next(self, seconds: int) -> None:
        """Schedule next."""
        if self._cloud_ref is None or self._interval_sec <= 0:
            return
        self._timer.start(max(5, int(seconds)) * 1000)

    def _is_app_active(self) -> bool:
        """Return whether app active."""
        app = QApplication.instance()
        if app is None:
            return True
        win = app.activeWindow()
        if win is None:
            return False
        try:
            if win.isMinimized():
                return False
        except Exception:
            pass
        return True

    def _on_tick(self) -> None:
        """Handle the tick event."""
        if self._cloud_ref is None or self._interval_sec <= 0:
            return
        # Pause silently when window is minimized/unfocused or a sync is already running
        if self._busy_external or self._probe_worker is not None or not self._is_app_active():
            self._schedule_next(self._interval_sec)
            return

        w = _MetadataProbeWorker(self._cloud_ref)
        w.unchanged.connect(self._on_probe_unchanged)
        w.changed.connect(self._on_probe_changed)
        w.rate_limited.connect(self._on_probe_rate_limited)
        w.offline.connect(self._on_probe_offline)
        w.auth_error.connect(self._on_probe_auth_error)
        w.failed.connect(self._on_probe_failed)
        self._probe_worker = w
        w.start()

    def _on_probe_unchanged(self, _ref) -> None:
        """Handle the probe unchanged event."""
        from datetime import datetime

        self._cleanup_probe()
        self._consecutive_failures = 0
        self.status_updated.emit(f"Auto-Sync · Up to date ({datetime.now().strftime('%H:%M')})")
        self._schedule_next(self._interval_sec)

    def _on_probe_changed(self, ref, probe) -> None:
        """Handle the probe changed event."""
        self._cleanup_probe()
        self._consecutive_failures = 0
        size_bytes = int(getattr(probe, "size_bytes", 0) or getattr(ref, "size_bytes", 0) or 0)
        if should_notify_only(size_bytes=size_bytes, row_count=self._row_count):
            self.status_updated.emit("Remote update ready (large dataset)")
            self.update_available.emit(ref)
            # Keep polling at normal cadence until user applies or turns off
            self._schedule_next(self._interval_sec)
        else:
            self.status_updated.emit("Remote change detected — syncing…")
            self.auto_apply_requested.emit(ref)
            self._schedule_next(self._interval_sec)

    def _on_probe_rate_limited(self, retry_after: float, _msg: str) -> None:
        """Handle the probe rate limited event."""
        self._cleanup_probe()
        self._consecutive_failures += 1
        delay = compute_backoff_seconds(
            self._interval_sec, self._consecutive_failures, retry_after=retry_after
        )
        self.status_updated.emit(f"Rate-limited — retrying in {delay}s")
        self._schedule_next(delay)

    def _on_probe_offline(self, _msg: str) -> None:
        """Handle the probe offline event."""
        self._cleanup_probe()
        self._consecutive_failures += 1
        delay = compute_backoff_seconds(self._interval_sec, self._consecutive_failures)
        self.status_updated.emit(f"Offline — retrying in {delay}s")
        self._schedule_next(delay)

    def _on_probe_auth_error(self, msg: str) -> None:
        """Handle the probe auth error event."""
        self._cleanup_probe()
        self._timer.stop()
        self._interval_sec = 0
        self.status_updated.emit("Sign-in expired — Auto-Sync paused")
        self.auth_required.emit(msg)

    def _on_probe_failed(self, _msg: str) -> None:
        """Handle the probe failed event."""
        self._cleanup_probe()
        self._consecutive_failures += 1
        delay = compute_backoff_seconds(self._interval_sec, self._consecutive_failures)
        self.status_updated.emit(f"Sync check delayed ({delay}s)")
        self._schedule_next(delay)
