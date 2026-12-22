"""desktop/pages/profile_page.py -- Backup, Restore & Session Dataset Refresh page (Qt).

Provides portable session package backup/restore, in-place dataset replacement
and dashboard refresh (for CSV, Parquet, Excel, and SQL database sources), and
local database location info.
"""

from __future__ import annotations

from datetime import datetime
import json
import hashlib
import logging
import os
from pathlib import Path
import tempfile
from typing import Any, Optional
import zipfile

from PySide6.QtCore import QSize, Signal, Slot, QRunnable, QThread, QThreadPool, QObject
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFileDialog, QMessageBox, QFrame, QGroupBox, QComboBox,
    QCheckBox, QDialog, QScrollArea,
)

from desktop.theme import PAGE_MARGINS, current_mode
from desktop.widgets.icon_registry import get_icon, make_icon_title, make_info_badge
from desktop.session_bridge import SessionBridge
from desktop.workers import SessionRefreshApplyWorker, SessionRefreshLoadWorker
from services.database_service import (
    get_or_create_guest_user, export_sessions_to_dict,
    import_sessions_from_dict, invalidate_sessions_cache,
    get_user_sessions,
)

log = logging.getLogger(__name__)

_BACKUP_FORMAT = "lytrize-session-package"
_BACKUP_VERSION = 2


def _migrate_backup_manifest(manifest: Any) -> dict:
    """Validate and upgrade backup manifests (v1 -> v2) with a clear future-version prompt."""
    if not isinstance(manifest, dict) or manifest.get("format") != _BACKUP_FORMAT:
        raise ValueError("Unsupported Lytrize backup package format.")
    ver = manifest.get("version")
    if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
        raise ValueError("Unsupported Lytrize backup package version.")
    if ver > _BACKUP_VERSION:
        raise ValueError(
            f"This backup was created by a newer version of Lytrize Analytics Desktop "
            f"(backup format v{ver}, supported up to v{_BACKUP_VERSION}). "
            f"Please update Lytrize to restore it."
        )
    out = dict(manifest)
    if ver < 2:
        out.setdefault("assets", [])
        out.setdefault("sessions", [])
    out["version"] = _BACKUP_VERSION
    return out
_MAX_BACKUP_UNPACKED = 8 * 1024 * 1024 * 1024
_MAX_MANIFEST_BYTES = 256 * 1024 * 1024  # 256 MiB streaming cap on manifest.json


class _BackupSignals(QObject):
    exported = Signal(str, int, object)         # path, session count, missing datasets
    restored = Signal(object, object, object)   # sessions, warnings, staged_restore
    failed = Signal(str, str)                   # operation, error


class _BackupTask(QRunnable):
    """Run archive compression, hashing, or extraction away from the UI."""

    def __init__(self, operation: str, signals: _BackupSignals, *,
                 path: Path, sessions: list[dict] | None = None,
                 user_id: int | None = None, username: str = "guest") -> None:
        """Initialize the instance and its state."""
        super().__init__()
        self.operation = operation
        self.signals = signals
        self.path = path
        self.sessions = sessions
        self.user_id = user_id
        self.username = username

    def run(self) -> None:
        """Run the widget."""
        try:
            if self.operation == "export":
                sessions = self.sessions
                if sessions is None:
                    sessions = export_sessions_to_dict(self.user_id, self.username)
                if not sessions:
                    try:
                        self.signals.exported.emit(str(self.path), 0, [])
                    except RuntimeError:
                        pass
                    return
                missing = _package_backup(self.path, sessions)
                try:
                    self.signals.exported.emit(str(self.path), len(sessions), missing)
                except RuntimeError:
                    pass
            else:
                sessions, warnings, staged = _stage_backup(self.path)
                try:
                    self.signals.restored.emit(sessions, warnings, staged)
                except RuntimeError:
                    pass
        except Exception as exc:
            log.exception("Backup %s failed", self.operation)
            try:
                self.signals.failed.emit(self.operation, str(exc))
            except RuntimeError:
                pass


def _package_backup(path: Path, sessions: list[dict]) -> list[str]:
    """Write sessions and available Parquet snapshots as one portable package.

    Large datasets remain separate ZIP members rather than being base64
    expanded into the session JSON. Images are already portable data URIs in
    the saved style record and are checksum-covered with the manifest.
    Returns dataset URIs that could not be included.
    """
    from services.session_bundle import _bundle_dir

    datasets = _bundle_dir()
    assets: list[dict] = []
    missing: set[str] = set()
    files: dict[str, Path] = {}
    def _collect_uri(raw_uri: str) -> None:
        uri = str(raw_uri or "").strip()
        if not uri:
            return
        name = Path(uri).name
        source = datasets / name
        if not name or name in {".", ".."} or not source.is_file():
            missing.add(uri)
            return
        archive_name = f"datasets/{name}"
        if archive_name not in files:
            files[archive_name] = source
            digest = hashlib.sha256()
            size = 0
            with source.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                    size += len(chunk)
            assets.append({"uri": name, "path": archive_name,
                           "sha256": digest.hexdigest(), "size": size})

    for session in sessions:
        _collect_uri(str(session.get("dataset_uri") or ""))
        raw_model = session.get("model_json")
        if raw_model and isinstance(raw_model, str) and raw_model.strip() not in ("", "{}"):
            try:
                mdata = json.loads(raw_model)
                for _tname, tmeta in (mdata.get("tables") or {}).items():
                    if isinstance(tmeta, dict) and tmeta.get("dataset_uri"):
                        _collect_uri(str(tmeta.get("dataset_uri") or ""))
            except Exception:
                pass

    manifest = {
        "app": "lytrize", "format": _BACKUP_FORMAT,
        "version": _BACKUP_VERSION,
        "exported_at": datetime.now().isoformat(),
        "sessions": sessions, "assets": assets,
        "missing_datasets": sorted(missing),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic temp-file write + ZIP_STORED for already-compressed Parquet assets
    # so large backups do not re-compress Parquet or leave a partial .zip on crash.
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".lytrize-backup-", suffix=".tmp"
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6) as archive:
            archive.writestr(
                "manifest.json",
                json.dumps(
                    manifest, ensure_ascii=False, separators=(",", ":"),
                    default=str,
                ).encode("utf-8"),
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=6,
            )
            for archive_name, source in files.items():
                archive.write(source, archive_name, compress_type=zipfile.ZIP_STORED)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return sorted(missing)


def _commit_staged_backup(staged: Optional[dict]) -> list[Path]:
    """Install verified staged Parquet files into bundle_dir; returns newly written paths."""
    installed: list[Path] = []
    if not staged:
        return installed
    bundle_dir: Path = staged["bundle_dir"]
    installs: list[tuple[Path, str, str]] = staged.get("installs") or []
    try:
        for staged_file, uri, expected_hash in installs:
            destination = bundle_dir / uri
            current_hash = ""
            if destination.is_file():
                current = hashlib.sha256()
                with destination.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        current.update(chunk)
                current_hash = current.hexdigest()
            if current_hash != expected_hash:
                os.replace(staged_file, destination)
                installed.append(destination)
        return installed
    except Exception:
        _rollback_committed_backup(installed)
        raise


def _rollback_committed_backup(installed: list[Path]) -> None:
    """Best-effort removal of newly installed Parquet files if DB import fails."""
    for dest in installed or []:
        try:
            dest.unlink(missing_ok=True)
        except Exception:
            pass


def _cleanup_staged_backup(staged: Optional[dict]) -> None:
    """Always remove temporary restore staging directory."""
    if not staged:
        return
    td = staged.get("staged_dir")
    if td is not None:
        try:
            td.cleanup()
        except Exception:
            pass


def _read_backup(path: Path) -> tuple[list[dict], list[str]]:
    """Read, validate, and immediately commit a backup package (compat helper)."""
    sessions, warnings, staged = _stage_backup(path)
    try:
        _commit_staged_backup(staged)
    finally:
        _cleanup_staged_backup(staged)
    return sessions, warnings


def _stage_backup(path: Path) -> tuple[list[dict], list[str], Optional[dict]]:
    """Read and validate a package, with backward compatibility for JSON v1.

    Package contents are staged and all checksums verified before any session
    row is imported. Dataset files are then installed atomically into Lytrize's
    local bundle directory. A legacy JSON backup remains restorable, but its
    machine-local dataset references are cleared because it cannot contain the
    referenced Parquet files.
    """
    if not zipfile.is_zipfile(path):
        data = json.loads(path.read_text(encoding="utf-8"))
        sessions = data.get("sessions", []) if isinstance(data, dict) else data
        if not isinstance(sessions, list) or not all(
                isinstance(item, dict) for item in sessions):
            raise ValueError("Backup must contain a list of session records.")
        for item in sessions:
            if item.get("dataset_uri"):
                item["dataset_uri"] = ""
                item["dataset_hash"] = ""
            raw_m = item.get("model_json")
            if raw_m and isinstance(raw_m, str) and raw_m.strip() not in ("", "{}"):
                try:
                    mdata = json.loads(raw_m)
                    for tmeta in (mdata.get("tables") or {}).values():
                        if isinstance(tmeta, dict):
                            tmeta["dataset_uri"] = ""
                            tmeta["dataset_hash"] = ""
                    item["model_json"] = json.dumps(mdata)
                except Exception:
                    pass
        return sessions, ["Legacy JSON backup: dataset files were not included."], None

    import stat as _stat
    with zipfile.ZipFile(path, "r") as archive:
        infos = archive.infolist()
        for info in infos:
            if _stat.S_ISLNK((info.external_attr or 0) >> 16):
                raise ValueError("Backup package contains a disallowed symlink entry.")
        if sum(max(0, info.file_size) for info in infos) > _MAX_BACKUP_UNPACKED:
            raise ValueError("Backup exceeds the 8 GiB expanded-size limit.")
        names = [info.filename for info in infos]
        if len(names) != len(set(names)) or "manifest.json" not in names:
            raise ValueError("Backup package has duplicate entries or no manifest.")
        # Stream manifest.json with a strict byte cap to defeat zip-bomb manifests.
        manifest_chunks: list[bytes] = []
        manifest_total = 0
        with archive.open("manifest.json", "r") as msrc:
            for chunk in iter(lambda: msrc.read(1024 * 1024), b""):
                manifest_total += len(chunk)
                if manifest_total > _MAX_MANIFEST_BYTES:
                    raise ValueError("Backup manifest exceeds the 256 MiB safety limit.")
                manifest_chunks.append(chunk)
        manifest = json.loads(b"".join(manifest_chunks).decode("utf-8"))
        manifest = _migrate_backup_manifest(manifest)
        sessions = manifest.get("sessions")
        assets = manifest.get("assets", [])
        if (not isinstance(sessions, list)
                or not all(isinstance(item, dict) for item in sessions)
                or not isinstance(assets, list)):
            raise ValueError("Backup manifest has invalid session or asset data.")

        from services.session_bundle import _bundle_dir
        bundle_dir = _bundle_dir()
        bundle_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(bundle_dir, 0o700)
            except OSError:
                pass
        installs: list[tuple[Path, str, str]] = []
        uri_remap: dict[str, str] = {}
        # Stage inside bundle_dir so os.replace() stays on the same filesystem (avoids EXDEV on tmpfs /tmp)
        staged_dir = tempfile.TemporaryDirectory(prefix=".lytrize-restore-", dir=str(bundle_dir))
        try:
            staging = Path(staged_dir.name)
            archived = set(names)
            mapped_uris: set[str] = set()
            declared_total = manifest_total + sum(
                a.get("size", 0)
                for a in assets
                if isinstance(a, dict)
                and isinstance(a.get("size"), int)
                and not isinstance(a.get("size"), bool)
                and a.get("size", 0) >= 0
            )
            if declared_total > _MAX_BACKUP_UNPACKED:
                raise ValueError("Backup exceeds the 8 GiB expanded-size limit.")
            extracted_total = manifest_total
            for asset in assets:
                if not isinstance(asset, dict):
                    raise ValueError("Backup contains an invalid asset record.")
                uri = str(asset.get("uri") or "")
                member = str(asset.get("path") or "")
                digest_expected = str(asset.get("sha256") or "")
                expected_size = asset.get("size")
                if (
                    not uri
                    or "/" in uri
                    or "\\" in uri
                    or ".." in uri
                    or Path(uri).name != uri
                    or not member.startswith("datasets/")
                    or "\\" in member
                    or ".." in member
                    or member != f"datasets/{uri}"
                    or member not in archived
                    or uri in mapped_uris
                    or len(digest_expected) != 64
                    or not isinstance(expected_size, int)
                    or isinstance(expected_size, bool)
                    or expected_size < 0
                ):
                    raise ValueError("Backup contains an unsafe dataset asset path.")
                mapped_uris.add(uri)

                # Windows-safe versioned target URI: if an existing Parquet file
                # has a different content hash, allocate a content-addressed
                # filename instead of os.replace() over an open memory-mapped handle.
                target_uri = uri
                existing_dest = bundle_dir / uri
                if existing_dest.is_file():
                    cur_h = hashlib.sha256()
                    with existing_dest.open("rb") as estream:
                        for echunk in iter(lambda: estream.read(1024 * 1024), b""):
                            cur_h.update(echunk)
                    if cur_h.hexdigest() != digest_expected:
                        stem = Path(uri).stem
                        suffix = Path(uri).suffix or ".parquet"
                        target_uri = f"{stem}_{digest_expected[:12]}{suffix}"
                        uri_remap[uri] = target_uri

                staged_file = staging / target_uri
                digest = hashlib.sha256()
                size = 0
                with archive.open(member, "r") as source, staged_file.open("wb") as target:
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        size += len(chunk)
                        extracted_total += len(chunk)
                        if extracted_total > _MAX_BACKUP_UNPACKED:
                            raise ValueError("Backup exceeds the 8 GiB expanded-size limit.")
                        if size > expected_size:
                            raise ValueError(f"Dataset asset size mismatch: {uri}")
                        digest.update(chunk)
                        target.write(chunk)
                if size != expected_size or digest.hexdigest() != digest_expected:
                    raise ValueError(f"Dataset asset checksum mismatch: {uri}")
                if os.name != "nt":
                    try:
                        os.chmod(staged_file, 0o600)
                    except OSError:
                        pass
                installs.append((staged_file, target_uri, digest_expected))

            unavailable = set(str(uri) for uri in manifest.get("missing_datasets", []))
            for session in sessions:
                uri = str(session.get("dataset_uri") or "")
                base_uri = Path(uri).name if uri else ""
                if uri and base_uri not in mapped_uris:
                    unavailable.add(uri)
                    session["dataset_uri"] = ""
                    session["dataset_hash"] = ""
                elif base_uri and base_uri in uri_remap:
                    session["dataset_uri"] = uri_remap[base_uri]
                raw_m = session.get("model_json")
                if raw_m and isinstance(raw_m, str) and raw_m.strip() not in ("", "{}"):
                    try:
                        mdata = json.loads(raw_m)
                        changed_m = False
                        for tmeta in (mdata.get("tables") or {}).values():
                            if not isinstance(tmeta, dict):
                                continue
                            turi = str(tmeta.get("dataset_uri") or "")
                            tbase = Path(turi).name if turi else ""
                            if turi and tbase not in mapped_uris:
                                unavailable.add(turi)
                                tmeta["dataset_uri"] = ""
                                tmeta["dataset_hash"] = ""
                                changed_m = True
                            elif tbase and tbase in uri_remap:
                                tmeta["dataset_uri"] = uri_remap[tbase]
                                changed_m = True
                        if changed_m:
                            session["model_json"] = json.dumps(mdata)
                    except Exception:
                        pass
            warnings = ([f"Dataset unavailable: {uri}" for uri in sorted(unavailable)])
            staged = {
                "staged_dir": staged_dir,
                "bundle_dir": bundle_dir,
                "installs": installs,
            }
            return sessions, warnings, staged
        except Exception:
            staged_dir.cleanup()
            raise


class _ComposedCloudValidateWorker(QThread):
    """Validate an in-memory recomposed cloud DataFrame against a saved session off-thread."""

    validated = Signal(object, object, object)  # df, source_spec, report
    failed = Signal(str)

    def __init__(
        self,
        *,
        user_id: int,
        session_id: int,
        new_df: Any,
        source_spec: dict,
        replay_pipeline: bool = True,
        target_table: Optional[str] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._user_id = user_id
        self._session_id = session_id
        self._new_df = new_df
        self._source_spec = dict(source_spec or {})
        self._replay_pipeline = bool(replay_pipeline)
        self._target_table = str(target_table).strip() if target_table else None

    def run(self) -> None:
        try:
            from services.database_service import get_session_charts, get_session_meta
            from services.session_bundle import load_frame
            from services.session_refresh_service import (
                extract_session_requirements,
                validate_model_table_replacement,
                validate_replacement_dataset,
            )

            meta = get_session_meta(self._session_id, self._user_id)
            if not meta:
                raise ValueError("Selected session could not be found.")
            charts = get_session_charts(self._session_id, self._user_id)
            old_df = None
            if meta.get("dataset_uri"):
                try:
                    old_df = load_frame(meta["dataset_uri"])
                except Exception:
                    old_df = None
            if self._target_table:
                report = validate_model_table_replacement(
                    self._new_df,
                    meta,
                    self._target_table,
                    session_charts=charts,
                    new_source_spec=self._source_spec,
                )
            else:
                reqs = extract_session_requirements(meta, charts, old_df=old_df)
                report = validate_replacement_dataset(
                    self._new_df,
                    reqs,
                    old_meta=meta,
                    new_source_spec=self._source_spec,
                    old_df=old_df,
                    replay_pipeline=self._replay_pipeline,
                )
            self.validated.emit(self._new_df, self._source_spec, report)
        except Exception as exc:
            log.error("Composed cloud validation failed: %s", exc)
            self.failed.emit(str(exc))


class ProfilePage(QWidget):
    """Backup, Restore & Session Dataset Refresh page."""

    navigate_requested = Signal(str)

    def __init__(self, bridge: SessionBridge, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self.bridge = bridge
        self._backup_signals = _BackupSignals(self)
        self._backup_signals.exported.connect(self._on_backup_exported)
        self._backup_signals.restored.connect(self._on_backup_restored)
        self._backup_signals.failed.connect(self._on_backup_failed)
        self._backup_busy = False

        # Dataset refresh workflow state
        self._refresh_busy = False
        self._refresh_load_worker: Optional[SessionRefreshLoadWorker] = None
        self._refresh_apply_worker: Optional[SessionRefreshApplyWorker] = None
        self._pending_df: Any = None
        self._pending_source_spec: Optional[dict] = None
        self._pending_report: Optional[dict] = None
        self._pending_file_path: str = ""
        self._pending_db_spec: Optional[dict] = None
        self._last_refreshed_sid: Optional[int] = None
        self._last_refreshed_name: str = ""
        self._sessions_cache: list[tuple] = []
        self._selected_cloud_ref: Optional[dict] = None
        self._selected_cloud_compose_spec: Optional[dict] = None
        self._pending_cloud_ref: Optional[dict] = None
        self._cloud_sync_worker: Any = None
        self._cloud_compose_worker: Any = None
        self._cloud_validate_worker: Any = None

        self._build_ui()
        self._connect_signals()
        if hasattr(self.bridge, "theme_changed"):
            self.bridge.theme_changed.connect(self._apply_privacy_badge_theme)
        self._refresh_user_info()
        self._populate_sessions_combo()
        self._refresh_gpu_diagnostics()

    # -- UI construction ----------------------------------------------------

    def _build_ui(self) -> None:
        """Build ui."""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        container = QWidget()
        root = QVBoxLayout(container)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(12)

        # -- Header --
        header = QHBoxLayout()
        title_wrap, _title_lbl = make_icon_title(
            "nav.profile", "Vault & Sync", icon_size=30, title_class="pageTitle"
        )
        header.addWidget(title_wrap)
        header.addStretch()
        root.addLayout(header)

        # -- Backup / Restore section --
        _backup_tip = (
            "Export saved dashboards, datasets, and their settings into one "
            "portable Lytrize package, or restore a package or older JSON backup."
        )
        backup_group = QGroupBox("")
        backup_group.setStyleSheet("QGroupBox { padding-top: 4px; }")
        backup_layout = QVBoxLayout(backup_group)
        backup_layout.setContentsMargins(16, 12, 16, 16)
        backup_layout.setSpacing(10)

        backup_head = QHBoxLayout()
        backup_head.setSpacing(6)
        backup_title_wrap, _ = make_icon_title(
            "vault.session_packages", "Session Packages", icon_size=22, title_class="cardTitle", spacing=8
        )
        backup_title_wrap.setToolTip(_backup_tip)
        backup_head.addWidget(backup_title_wrap)
        backup_head.addWidget(make_info_badge(_backup_tip))
        backup_head.addStretch(1)
        backup_layout.addLayout(backup_head)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_backup = QPushButton("Export Backup")
        self.btn_backup.setToolTip(_backup_tip)
        _ico_save = get_icon("vault.save")
        if not _ico_save.isNull():
            self.btn_backup.setIcon(_ico_save)
            self.btn_backup.setIconSize(QSize(20, 20))
        self.btn_backup.setProperty("kind", "primary")
        btn_row.addWidget(self.btn_backup)

        self.btn_restore = QPushButton("Restore Backup")
        _ico_open = get_icon("hub.session_open")
        if not _ico_open.isNull():
            self.btn_restore.setIcon(_ico_open)
            self.btn_restore.setIconSize(QSize(20, 20))
        self.btn_restore.setProperty("kind", "ghost")
        btn_row.addWidget(self.btn_restore)
        btn_row.addStretch(1)

        backup_layout.addLayout(btn_row)
        root.addWidget(backup_group)

        # -- Dashboard Blueprints (No Data) section --
        _blueprint_tip = (
            "Share reusable ETL steps, model metadata, metrics, and dashboards with zero raw data rows. "
            "Export a lightweight Dashboard Blueprint (.lytrize-blueprint.json) containing Applied Steps, "
            "column classifications, relationships, semantic metrics, chart recipes, and dashboard layout—"
            "then load a matching dataset in Data Studio and apply the Blueprint in one click."
        )
        blueprint_group = QGroupBox("")
        blueprint_group.setStyleSheet("QGroupBox { padding-top: 4px; }")
        blueprint_layout = QVBoxLayout(blueprint_group)
        blueprint_layout.setContentsMargins(16, 12, 16, 16)
        blueprint_layout.setSpacing(10)

        blueprint_head = QHBoxLayout()
        blueprint_head.setSpacing(6)
        blueprint_title_wrap, _ = make_icon_title(
            "vault.session_packages",
            "Dashboard Blueprints (No Data)",
            icon_size=22,
            title_class="cardTitle",
            spacing=8,
        )
        blueprint_title_wrap.setToolTip(_blueprint_tip)
        blueprint_head.addWidget(blueprint_title_wrap)
        blueprint_head.addWidget(make_info_badge(_blueprint_tip))
        blueprint_head.addStretch(1)
        blueprint_layout.addLayout(blueprint_head)

        bp_btn_row = QHBoxLayout()
        bp_btn_row.setSpacing(8)

        self.btn_export_blueprint = QPushButton("Export Blueprint (No Data)")
        self.btn_export_blueprint.setToolTip(_blueprint_tip)
        if not _ico_save.isNull():
            self.btn_export_blueprint.setIcon(_ico_save)
            self.btn_export_blueprint.setIconSize(QSize(20, 20))
        self.btn_export_blueprint.setProperty("kind", "primary")
        bp_btn_row.addWidget(self.btn_export_blueprint)

        self.btn_import_blueprint = QPushButton("Apply Blueprint to Loaded Data")
        self.btn_import_blueprint.setToolTip(
            "Import a zero-data Dashboard Blueprint and run it on your currently loaded dataset."
        )
        if not _ico_open.isNull():
            self.btn_import_blueprint.setIcon(_ico_open)
            self.btn_import_blueprint.setIconSize(QSize(20, 20))
        self.btn_import_blueprint.setProperty("kind", "ghost")
        bp_btn_row.addWidget(self.btn_import_blueprint)
        bp_btn_row.addStretch(1)

        blueprint_layout.addLayout(bp_btn_row)
        root.addWidget(blueprint_group)

        # -- Update Session Dataset section --
        _refresh_tip = (
            "Update an existing saved or restored dashboard with a newer dataset "
            "(CSV, Parquet, Excel, or SQL database table). All charts, KPIs, and "
            "slicers refresh automatically while preserving your layout, pages, "
            "titles, notes, and styling."
        )
        refresh_group = QGroupBox("")
        refresh_group.setStyleSheet("QGroupBox { padding-top: 4px; }")
        refresh_layout = QVBoxLayout(refresh_group)
        refresh_layout.setContentsMargins(16, 12, 16, 16)
        refresh_layout.setSpacing(10)

        refresh_head = QHBoxLayout()
        refresh_head.setSpacing(6)
        refresh_title_wrap, _ = make_icon_title(
            "vault.sync", "Update Session Dataset", icon_size=22, title_class="cardTitle", spacing=8
        )
        refresh_title_wrap.setToolTip(_refresh_tip)
        refresh_head.addWidget(refresh_title_wrap)
        refresh_head.addWidget(make_info_badge(_refresh_tip))
        refresh_head.addStretch(1)
        refresh_layout.addLayout(refresh_head)

        # Row 1: Target session selector
        sess_row = QHBoxLayout()
        sess_row.setSpacing(8)
        lbl_sess = QLabel("Target session:")
        lbl_sess.setStyleSheet("font-weight: 600;")
        sess_row.addWidget(lbl_sess)

        self.cmb_session = QComboBox()
        self.cmb_session.setMinimumWidth(280)
        self.cmb_session.setMaximumWidth(460)
        self.cmb_session.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_session.setMinimumContentsLength(24)
        sess_row.addWidget(self.cmb_session, stretch=1)

        self.btn_refresh_sessions = QPushButton("↻")
        self.btn_refresh_sessions.setProperty("kind", "ghost")
        self.btn_refresh_sessions.setFixedWidth(36)
        self.btn_refresh_sessions.setToolTip("Reload saved sessions list")
        sess_row.addWidget(self.btn_refresh_sessions)
        sess_row.addStretch(1)
        refresh_layout.addLayout(sess_row)

        # Row 1b: Target table selector (shown only when selected session has a Relationship Model)
        self.model_table_row = QWidget()
        mt_lay = QHBoxLayout(self.model_table_row)
        mt_lay.setContentsMargins(0, 0, 0, 0)
        mt_lay.setSpacing(8)
        lbl_mt = QLabel("Target table:")
        lbl_mt.setStyleSheet("font-weight: 600;")
        mt_lay.addWidget(lbl_mt)
        self.cmb_model_table = QComboBox()
        self.cmb_model_table.setMinimumWidth(280)
        self.cmb_model_table.setMaximumWidth(460)
        self.cmb_model_table.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_model_table.setMinimumContentsLength(24)
        self.cmb_model_table.currentIndexChanged.connect(self._on_model_table_changed)
        mt_lay.addWidget(self.cmb_model_table, stretch=1)
        mt_lay.addStretch(1)
        self.model_table_row.setVisible(False)
        refresh_layout.addWidget(self.model_table_row)

        # Row 2: Source pickers + replay pipeline option
        src_row = QHBoxLayout()
        src_row.setSpacing(8)

        self.btn_pick_file = QPushButton("Choose File (CSV / Parquet / Excel)")
        _ico_file = get_icon("unify.local_files")
        if not _ico_file.isNull():
            self.btn_pick_file.setIcon(_ico_file)
            self.btn_pick_file.setIconSize(QSize(20, 20))
        self.btn_pick_file.setProperty("kind", "ghost")
        src_row.addWidget(self.btn_pick_file)

        self.btn_pick_db = QPushButton("Choose Database Table…")
        _ico_db = get_icon("data.database")
        if not _ico_db.isNull():
            self.btn_pick_db.setIcon(_ico_db)
            self.btn_pick_db.setIconSize(QSize(20, 20))
        self.btn_pick_db.setProperty("kind", "ghost")
        src_row.addWidget(self.btn_pick_db)

        self.btn_sync_cloud = QPushButton("Sync from Cloud")
        _ico_cloud = get_icon("vault.sync")
        if not _ico_cloud.isNull():
            self.btn_sync_cloud.setIcon(_ico_cloud)
            self.btn_sync_cloud.setIconSize(QSize(20, 20))
        self.btn_sync_cloud.setProperty("kind", "ghost")
        self.btn_sync_cloud.setToolTip(
            "Download the latest data from this session's connected cloud source "
            "(Google Drive, OneDrive, or SharePoint) and validate it for refresh."
        )
        self.btn_sync_cloud.setEnabled(False)
        src_row.addWidget(self.btn_sync_cloud)

        self.chk_replay_pipeline = QCheckBox("Replay saved Applied Steps")
        self.chk_replay_pipeline.setChecked(True)
        self.chk_replay_pipeline.setToolTip(
            "Automatically re-run any saved cleaning and column transformation "
            "steps on the replacement dataset before rebuilding charts and KPIs."
        )
        src_row.addWidget(self.chk_replay_pipeline)
        src_row.addStretch(1)
        refresh_layout.addLayout(src_row)

        # Row 3: Validation preview card
        self.refresh_preview_frame = QFrame()
        self.refresh_preview_frame.setObjectName("refreshPreviewCard")
        self.refresh_preview_frame.setFrameShape(QFrame.StyledPanel)
        self.refresh_preview_frame.setStyleSheet(
            "QFrame#refreshPreviewCard { border: 1px solid rgba(128,128,128,0.28); "
            "border-radius: 6px; padding: 10px; }"
        )
        prev_layout = QVBoxLayout(self.refresh_preview_frame)
        prev_layout.setContentsMargins(10, 8, 10, 8)
        prev_layout.setSpacing(4)

        self.lbl_refresh_status = QLabel(
            "Select a saved session and choose a replacement file or database table."
        )
        self.lbl_refresh_status.setStyleSheet("font-weight: 600; font-size: 12px;")
        self.lbl_refresh_status.setWordWrap(True)
        prev_layout.addWidget(self.lbl_refresh_status)

        self.lbl_refresh_details = QLabel("")
        self.lbl_refresh_details.setProperty("class", "muted")
        self.lbl_refresh_details.setStyleSheet("font-size: 12px;")
        self.lbl_refresh_details.setWordWrap(True)
        self.lbl_refresh_details.setVisible(False)
        prev_layout.addWidget(self.lbl_refresh_details)

        refresh_layout.addWidget(self.refresh_preview_frame)

        # Row 4: Apply & Open Updated Dashboard buttons
        act_row = QHBoxLayout()
        act_row.setSpacing(8)

        self.btn_apply_refresh = QPushButton("Update && Refresh Dashboard")
        _ico_sync = get_icon("vault.sync")
        if not _ico_sync.isNull():
            self.btn_apply_refresh.setIcon(_ico_sync)
            self.btn_apply_refresh.setIconSize(QSize(20, 20))
        self.btn_apply_refresh.setProperty("kind", "primary")
        self.btn_apply_refresh.setEnabled(False)
        act_row.addWidget(self.btn_apply_refresh)

        self.btn_open_refreshed = QPushButton("Open Updated Dashboard")
        _ico_dash = get_icon("nav.dashboard")
        if not _ico_dash.isNull():
            self.btn_open_refreshed.setIcon(_ico_dash)
            self.btn_open_refreshed.setIconSize(QSize(20, 20))
        self.btn_open_refreshed.setProperty("kind", "success")
        self.btn_open_refreshed.setVisible(False)
        act_row.addWidget(self.btn_open_refreshed)
        act_row.addStretch(1)

        refresh_layout.addLayout(act_row)
        root.addWidget(refresh_group)

        # -- Hardware Acceleration preference & GPU diagnostics --
        _gpu_tip = (
            "Choose how Lytrize renders charts and the Board Canvas. "
            "Auto GPU detects NVIDIA, AMD, and Intel graphics automatically and falls back "
            "to Software Safe Mode if consecutive GPU crashes occur. Changes take effect on restart."
        )
        gpu_group = QGroupBox("")
        gpu_group.setStyleSheet("QGroupBox { padding-top: 4px; }")
        gpu_layout = QVBoxLayout(gpu_group)
        gpu_layout.setContentsMargins(16, 12, 16, 16)
        gpu_layout.setSpacing(10)

        gpu_head = QHBoxLayout()
        gpu_head.setSpacing(6)
        gpu_title_wrap, _ = make_icon_title(
            "vault.sync", "Hardware Acceleration", icon_size=22, title_class="cardTitle", spacing=8
        )
        gpu_title_wrap.setToolTip(_gpu_tip)
        gpu_head.addWidget(gpu_title_wrap)
        gpu_head.addWidget(make_info_badge(_gpu_tip))
        gpu_head.addStretch(1)
        gpu_layout.addLayout(gpu_head)

        gpu_mode_row = QHBoxLayout()
        gpu_mode_row.setSpacing(8)
        lbl_gpu_mode = QLabel("Rendering mode:")
        lbl_gpu_mode.setStyleSheet("QLabel { font-weight: 600; }")
        gpu_mode_row.addWidget(lbl_gpu_mode)

        self.cmb_gpu_mode = QComboBox()
        self.cmb_gpu_mode.setMinimumWidth(240)
        self.cmb_gpu_mode.setMaximumWidth(340)
        self.cmb_gpu_mode.addItem("Auto GPU (Default)", "auto")
        self.cmb_gpu_mode.addItem("Force GPU", "force_gpu")
        self.cmb_gpu_mode.addItem("Software Safe Mode", "software")
        gpu_mode_row.addWidget(self.cmb_gpu_mode)

        self.lbl_gpu_restart_note = QLabel("")
        self.lbl_gpu_restart_note.setObjectName("gpuRestartNote")
        self.lbl_gpu_restart_note.setStyleSheet(
            "QLabel#gpuRestartNote { font-size: 12px; font-weight: 600; color: #f59e0b; }"
        )
        self.lbl_gpu_restart_note.setVisible(False)
        gpu_mode_row.addWidget(self.lbl_gpu_restart_note)
        gpu_mode_row.addStretch(1)
        gpu_layout.addLayout(gpu_mode_row)

        self.lbl_gpu_diagnostics = QLabel("")
        self.lbl_gpu_diagnostics.setObjectName("gpuDiagnosticsBox")
        self.lbl_gpu_diagnostics.setProperty("class", "muted")
        self.lbl_gpu_diagnostics.setWordWrap(True)
        self.lbl_gpu_diagnostics.setStyleSheet(
            "QLabel#gpuDiagnosticsBox { font-size: 12px; padding: 8px 10px; "
            "border: 1px solid rgba(128,128,128,0.25); border-radius: 6px; }"
        )
        gpu_layout.addWidget(self.lbl_gpu_diagnostics)

        root.addWidget(gpu_group)

        # -- Data location highlighted local-first feature card --
        data_group = QFrame()
        data_group.setObjectName("localFeatureBanner")
        data_group.setStyleSheet(
            "QFrame#localFeatureBanner {"
            "  background: qlineargradient(x1:0, y1:0, x2:1, y2:0,"
            "    stop:0 rgba(16, 185, 129, 0.12), stop:1 rgba(99, 102, 241, 0.10));"
            "  border: 1.5px solid rgba(16, 185, 129, 0.45);"
            "  border-left: 5px solid #10b981;"
            "  border-radius: 10px;"
            "}"
        )
        data_layout = QVBoxLayout(data_group)
        data_layout.setContentsMargins(18, 14, 18, 14)
        data_layout.setSpacing(6)
        data_head = QHBoxLayout()
        data_head.setSpacing(8)
        data_title_wrap, _ = make_icon_title(
            "vault.data_location", "Data Location", icon_size=22, title_class="cardTitle", spacing=8
        )
        data_head.addWidget(data_title_wrap)
        self._privacy_badge = QLabel("Local-First Privacy")
        self._apply_privacy_badge_theme(str(self.bridge.get("theme_mode", current_mode()) or current_mode()))
        data_head.addWidget(self._privacy_badge)
        data_head.addStretch(1)
        data_layout.addLayout(data_head)

        data_desc = QLabel(
            "All data is stored locally on this device. No data is sent to any server."
        )
        data_desc.setStyleSheet("QLabel { font-size: 12px; font-weight: 600; background: transparent; }")
        data_desc.setWordWrap(True)
        data_layout.addWidget(data_desc)

        self.lbl_db_path = QLabel("")
        self.lbl_db_path.setProperty("class", "faint")
        self.lbl_db_path.setStyleSheet("QLabel { font-size: 11px; background: transparent; }")
        self.lbl_db_path.setWordWrap(True)
        data_layout.addWidget(self.lbl_db_path)

        root.addWidget(data_group)
        root.addStretch()

        scroll.setWidget(container)
        outer.addWidget(scroll)

    # -- Signal connections -------------------------------------------------

    def _connect_signals(self) -> None:
        """Connect signals."""
        self.btn_backup.clicked.connect(self._on_backup)
        self.btn_restore.clicked.connect(self._on_restore)
        self.btn_export_blueprint.clicked.connect(self._on_export_blueprint)
        self.btn_import_blueprint.clicked.connect(self._on_import_blueprint)
        self.btn_refresh_sessions.clicked.connect(self._populate_sessions_combo)
        self.cmb_session.currentIndexChanged.connect(self._on_session_selection_changed)
        self.btn_pick_file.clicked.connect(self._on_pick_replacement_file)
        self.btn_pick_db.clicked.connect(self._on_pick_replacement_db)
        self.btn_sync_cloud.clicked.connect(self._on_sync_session_cloud)
        self.chk_replay_pipeline.toggled.connect(self._on_replay_toggled)
        self.cmb_gpu_mode.currentIndexChanged.connect(self._on_gpu_mode_changed)
        self.btn_apply_refresh.clicked.connect(self._on_apply_refresh)
        self.btn_open_refreshed.clicked.connect(self._on_open_refreshed_dashboard)

    # -- User info ----------------------------------------------------------

    def _refresh_user_info(self) -> None:
        """Refresh the displayed local database location."""
        from services.database_service import DB_PATH
        self.lbl_db_path.setText(f"Database: {DB_PATH}")

    # -- Session Dataset Refresh Workflow -----------------------------------

    def _selected_session_id(self) -> Optional[int]:
        """Perform selected session id."""
        idx = self.cmb_session.currentIndex()
        if idx < 0:
            return None
        val = self.cmb_session.itemData(idx)
        return int(val) if val is not None else None

    def _populate_sessions_combo(self, select_session_id: Optional[int] = None) -> None:
        """Populate sessions combo."""
        user_id = self.bridge.get("user_id")
        prev_sid = select_session_id if select_session_id is not None else self._selected_session_id()

        self.cmb_session.blockSignals(True)
        try:
            self.cmb_session.clear()
            self._sessions_cache = list(get_user_sessions(user_id) or []) if user_id else []
            if not self._sessions_cache:
                self.cmb_session.addItem("No saved sessions available", None)
                self.cmb_session.setEnabled(False)
                self.btn_pick_file.setEnabled(False)
                self.btn_pick_db.setEnabled(False)
                self.btn_sync_cloud.setEnabled(False)
            else:
                self.cmb_session.setEnabled(not self._refresh_busy)
                self.btn_pick_file.setEnabled(not self._refresh_busy)
                self.btn_pick_db.setEnabled(not self._refresh_busy)
                target_idx = 0
                for idx, row in enumerate(self._sessions_cache):
                    sid = row[0]
                    sname = row[1] or f"Session #{sid}"
                    fname = row[2] or "dataset"
                    rcount = int(row[3] or 0)
                    ccount = int(row[4] or 0)
                    label = f"{sname} — {fname} ({rcount:,} × {ccount})"
                    self.cmb_session.addItem(label, sid)
                    if prev_sid is not None and int(sid) == int(prev_sid):
                        target_idx = idx
                self.cmb_session.setCurrentIndex(target_idx)
        finally:
            self.cmb_session.blockSignals(False)

        self._sync_refresh_model_tables()
        self._reset_refresh_validation()

    def _reset_refresh_validation(self) -> None:
        """Reset refresh validation."""
        self._pending_df = None
        self._pending_source_spec = None
        self._pending_report = None
        self._pending_file_path = ""
        self._pending_db_spec = None
        self.btn_apply_refresh.setEnabled(False)
        if not self._sessions_cache:
            self.lbl_refresh_status.setText(
                "No saved sessions found. Save a dashboard or restore a backup first."
            )
        else:
            self.lbl_refresh_status.setText(
                "Choose a replacement file (CSV / Parquet / Excel) or database table to validate."
            )
        self.lbl_refresh_details.setText("")
        self.lbl_refresh_details.setVisible(False)

    def _selected_model_table(self) -> Optional[str]:
        """Perform selected model table."""
        if not getattr(self, "model_table_row", None) or not self.model_table_row.isVisible():
            return None
        val = self.cmb_model_table.currentData()
        return str(val) if val else None

    def _sync_refresh_model_tables(self) -> None:
        """Populate the Target Table picker when the selected session has a Relationship Model."""
        user_id = self.bridge.get("user_id")
        sid = self._selected_session_id()
        self._selected_cloud_ref = None
        self._selected_cloud_compose_spec = None
        if not user_id or sid is None:
            self.model_table_row.setVisible(False)
            self.btn_sync_cloud.setEnabled(False)
            return
        meta = None
        try:
            from services.database_service import get_session_meta
            from services.session_refresh_service import parse_session_model_tables
            meta = get_session_meta(sid, user_id)
            tables = parse_session_model_tables(meta)
        except Exception:
            tables = []
        self._extract_session_cloud_info(meta)
        has_cloud = bool(self._selected_cloud_ref or self._selected_cloud_compose_spec)
        self.btn_sync_cloud.setEnabled(has_cloud and not self._refresh_busy)
        self.cmb_model_table.blockSignals(True)
        try:
            self.cmb_model_table.clear()
            for t in tables:
                role = str(t.get("role") or "fact").upper()
                tag = " · primary" if t.get("is_default") else ""
                label = f"{t['name']} ({role}{tag} · {t.get('rows', 0):,} × {t.get('cols', 0)})"
                self.cmb_model_table.addItem(label, t["name"])
        finally:
            self.cmb_model_table.blockSignals(False)
        self.model_table_row.setVisible(len(tables) > 0)

    def _on_model_table_changed(self, _index: int) -> None:
        """Handle the model table changed event."""
        if self._pending_file_path or self._pending_db_spec:
            self._start_validation_worker()

    def _on_session_selection_changed(self, _index: int) -> None:
        """Handle the session selection changed event."""
        self.btn_open_refreshed.setVisible(False)
        self._sync_refresh_model_tables()
        # If a replacement source was already selected, re-validate against the newly chosen session
        if self._pending_file_path or self._pending_db_spec:
            self._start_validation_worker()
        else:
            self._reset_refresh_validation()

    def _on_replay_toggled(self, _checked: bool) -> None:
        """Handle the replay toggled event."""
        if self._pending_file_path or self._pending_db_spec:
            self._start_validation_worker()

    def _on_pick_replacement_file(self) -> None:
        """Handle the pick replacement file event."""
        sid = self._selected_session_id()
        if sid is None:
            QMessageBox.information(self, "No Session", "Select a saved session first.")
            return
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose Replacement Dataset",
            str(Path.home()),
            "Data Files (*.csv *.parquet *.pq *.xlsx *.xls);;"
            "CSV Files (*.csv);;Parquet Files (*.parquet *.pq);;Excel Files (*.xlsx *.xls)",
        )
        if not file_path:
            return
        self._pending_file_path = file_path
        self._pending_db_spec = None
        self._pending_cloud_ref = None
        self.btn_open_refreshed.setVisible(False)
        self._start_validation_worker()

    def _on_pick_replacement_db(self) -> None:
        """Handle the pick replacement db event."""
        sid = self._selected_session_id()
        if sid is None:
            QMessageBox.information(self, "No Session", "Select a saved session first.")
            return
        from desktop.widgets.database_dialog import DatabaseDialog
        dialog = DatabaseDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        spec = dialog.load_spec()
        if not spec:
            return
        self._pending_db_spec = dict(spec)
        self._pending_file_path = ""
        self._pending_cloud_ref = None
        self.btn_open_refreshed.setVisible(False)
        self._start_validation_worker()

    def _set_refresh_busy(self, busy: bool, status_text: str = "") -> None:
        """Set refresh busy."""
        self._refresh_busy = bool(busy)
        has_sessions = bool(self._sessions_cache)
        self.cmb_session.setEnabled(has_sessions and not busy)
        self.btn_refresh_sessions.setEnabled(not busy)
        self.btn_pick_file.setEnabled(has_sessions and not busy)
        self.btn_pick_db.setEnabled(has_sessions and not busy)
        has_cloud = bool(self._selected_cloud_ref or self._selected_cloud_compose_spec)
        self.btn_sync_cloud.setEnabled(has_sessions and has_cloud and not busy)
        self.chk_replay_pipeline.setEnabled(not busy)
        if busy:
            self.btn_apply_refresh.setEnabled(False)
            if status_text:
                self.lbl_refresh_status.setText(status_text)
        else:
            can_apply = bool(
                self._pending_df is not None
                and isinstance(self._pending_report, dict)
                and self._pending_report.get("ok")
            )
            self.btn_apply_refresh.setEnabled(can_apply)

    def _start_validation_worker(self) -> None:
        """Start validation worker."""
        user_id = self.bridge.get("user_id")
        sid = self._selected_session_id()
        if not user_id or sid is None:
            return
        self._set_refresh_busy(True, "⏳ Loading replacement dataset & validating schema…")
        self.lbl_refresh_details.setVisible(False)

        worker = SessionRefreshLoadWorker(
            user_id=user_id,
            session_id=sid,
            file_path=self._pending_file_path,
            db_spec=self._pending_db_spec,
            replay_pipeline=self.chk_replay_pipeline.isChecked(),
            target_table=self._selected_model_table(),
            parent=self,
        )
        worker.validated.connect(self._on_refresh_validated)
        worker.failed.connect(self._on_refresh_load_failed)
        self._refresh_load_worker = worker
        worker.start()

    @Slot(object, object, object)
    def _on_refresh_validated(self, new_df, source_spec: dict, report: dict) -> None:
        """Handle the refresh validated event."""
        self._pending_df = new_df
        merged_spec = dict(source_spec or {})
        if getattr(self, "_pending_cloud_ref", None) and not merged_spec.get("cloud_ref"):
            merged_spec["kind"] = "cloud"
            merged_spec["cloud_ref"] = dict(self._pending_cloud_ref)
        self._pending_source_spec = merged_spec
        self._pending_report = dict(report or {})
        self._set_refresh_busy(False)

        ok = bool(report.get("ok"))
        scenario = report.get("scenario") or "Dataset match"
        src_label = (
            source_spec.get("label")
            or source_spec.get("file_name")
            or Path(self._pending_file_path).name
            or "Replacement dataset"
        )

        if ok:
            self.lbl_refresh_status.setText(f"✅ Compatible — {scenario}")
        else:
            self.lbl_refresh_status.setText(f"❌ Incompatible dataset — {scenario}")

        lines = [
            f"Source: {src_label}",
            f"Dimensions: {report.get('old_rows', 0):,} × {report.get('old_cols', 0)}  →  "
            f"{report.get('new_rows', 0):,} × {report.get('new_cols', 0)}",
            f"Components to refresh: {report.get('charts_count', 0)} chart(s), "
            f"{report.get('kpis_count', 0)} KPI(s), {report.get('slicers_count', 0)} slicer(s)",
        ]
        if report.get("pipeline_steps_count"):
            mode = "will replay" if self.chk_replay_pipeline.isChecked() else "skipped"
            lines.append(
                f"Saved Applied Steps: {report['pipeline_steps_count']} step(s) ({mode})"
            )

        db_val = report.get("db_validation") or {}
        if db_val.get("is_db"):
            old_t = db_val.get("old_table") or "—"
            new_t = db_val.get("new_table") or "(custom query)"
            match = db_val.get("table_match")
            if match is True:
                lines.append(f"Database table: '{new_t}' (exact match)")
            elif match is False:
                lines.append(f"Database table: '{old_t}' → '{new_t}' (table changed)")
            else:
                lines.append(f"Database source: {new_t}")

        for err in report.get("blocking_errors") or []:
            lines.append(f"• Error: {err}")
        for warn in (report.get("warnings") or [])[:5]:
            lines.append(f"• Warning: {warn}")
        for info_msg in (report.get("info") or [])[:4]:
            lines.append(f"• {info_msg}")

        self.lbl_refresh_details.setText("\n".join(lines))
        self.lbl_refresh_details.setVisible(True)

    @Slot(str)
    def _on_refresh_load_failed(self, error: str) -> None:
        """Handle the refresh load failed event."""
        self._pending_df = None
        self._pending_source_spec = None
        self._pending_report = None
        self._set_refresh_busy(False)
        self.lbl_refresh_status.setText("❌ Could not load replacement dataset.")
        self.lbl_refresh_details.setText(str(error))
        self.lbl_refresh_details.setVisible(True)

    def _on_apply_refresh(self) -> None:
        """Handle the apply refresh event."""
        user_id = self.bridge.get("user_id")
        sid = self._selected_session_id()
        if not user_id or sid is None or self._pending_df is None:
            return

        report = self._pending_report or {}
        warns = report.get("warnings") or []
        if warns:
            preview = "\n".join(f"• {w}" for w in warns[:5])
            ans = QMessageBox.question(
                self,
                "Proceed with Warnings?",
                f"The replacement dataset passed validation with warning(s):\n\n"
                f"{preview}\n\nUpdate and refresh this dashboard anyway?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if ans != QMessageBox.Yes:
                return

        spec = self._pending_source_spec or {}
        new_file_name = (
            spec.get("file_name")
            or spec.get("label")
            or Path(self._pending_file_path).name
            or "updated_dataset"
        )
        self._set_refresh_busy(True, "⏳ Replaying steps & regenerating charts, KPIs, and slicers…")

        worker = SessionRefreshApplyWorker(
            user_id=user_id,
            session_id=sid,
            new_df=self._pending_df,
            new_file_name=str(new_file_name),
            source_spec=spec,
            replay_pipeline=self.chk_replay_pipeline.isChecked(),
            target_table=self._selected_model_table(),
            parent=self,
        )
        worker.completed.connect(self._on_refresh_completed)
        worker.failed.connect(self._on_refresh_apply_failed)
        self._refresh_apply_worker = worker
        worker.start()

    @Slot(object)
    def _on_refresh_completed(self, result: dict) -> None:
        """Handle the refresh completed event."""
        self._set_refresh_busy(False)
        sid = result.get("session_id")
        sname = result.get("session_name") or "Saved Session"
        self._last_refreshed_sid = sid
        self._last_refreshed_name = sname

        # Refresh session list so updated filename and row/col counts appear immediately
        self._populate_sessions_combo(select_session_id=sid)

        self.lbl_refresh_status.setText(
            f"✅ Dashboard '{sname}' updated successfully!"
        )
        lines = [
            f"Dataset: {result.get('old_file_name') or '—'} → {result.get('new_file_name')}",
            f"Dimensions: {result.get('old_rows', 0):,} × {result.get('old_cols', 0)}  →  "
            f"{result.get('new_rows', 0):,} × {result.get('new_cols', 0)}",
            f"Refreshed: {result.get('charts_refreshed', 0)}/{result.get('charts_total', 0)} chart(s), "
            f"{result.get('kpis_refreshed', 0)} KPI(s), {result.get('slicers_refreshed', 0)} slicer(s)",
        ]
        failed_charts = result.get("charts_failed") or []
        if failed_charts:
            lines.append(
                f"• {len(failed_charts)} chart(s) kept previous figure: "
                + ", ".join(failed_charts[:4])
            )
        self.lbl_refresh_details.setText("\n".join(lines))
        self.lbl_refresh_details.setVisible(True)
        self.btn_open_refreshed.setVisible(True)

    @Slot(str)
    def _on_refresh_apply_failed(self, error: str) -> None:
        """Handle the refresh apply failed event."""
        self._set_refresh_busy(False)
        self.lbl_refresh_status.setText("❌ Dashboard refresh failed.")
        self.lbl_refresh_details.setText(str(error))
        self.lbl_refresh_details.setVisible(True)
        QMessageBox.critical(self, "Refresh Error", str(error))

    def _on_open_refreshed_dashboard(self) -> None:
        """Handle the open refreshed dashboard event."""
        if not self._last_refreshed_sid:
            return
        self.bridge.set("view_session_id", self._last_refreshed_sid)
        self.bridge.set("view_session_name", self._last_refreshed_name)
        self.navigate_requested.emit("dashboard")

    # -- One-Click Cloud Sync for Saved Sessions ----------------------------

    def _extract_session_cloud_info(self, meta: Optional[dict]) -> None:
        """Detect cloud_ref or compose_spec.cloud_sources on a saved session metadata row."""
        self._selected_cloud_ref = None
        self._selected_cloud_compose_spec = None
        if not isinstance(meta, dict):
            return
        raw_spec = meta.get("source_spec_json")
        if isinstance(raw_spec, str) and raw_spec.strip():
            try:
                spec = json.loads(raw_spec)
            except Exception:
                spec = {}
            if isinstance(spec, dict):
                cref = spec.get("cloud_ref")
                if isinstance(cref, dict) and cref.get("file_id"):
                    self._selected_cloud_ref = dict(cref)
                    return
                cspec = spec.get("compose_spec")
                if isinstance(cspec, dict) and isinstance(cspec.get("cloud_sources"), dict) and cspec["cloud_sources"]:
                    self._selected_cloud_compose_spec = dict(cspec)
                    return
        raw_model = meta.get("model_json")
        if isinstance(raw_model, str) and raw_model.strip() not in ("", "{}"):
            try:
                mdata = json.loads(raw_model)
                cloud_tables: dict[str, dict] = {}
                sources_list: list[dict] = []
                for tname, tmeta in (mdata.get("tables") or {}).items():
                    if not isinstance(tmeta, dict):
                        continue
                    tcref = tmeta.get("cloud_ref")
                    if isinstance(tcref, dict) and tcref.get("file_id"):
                        cloud_tables[str(tname)] = dict(tcref)
                    if not tmeta.get("is_derived", False):
                        sources_list.append({
                            "name": str(tname),
                            "path": str(tmeta.get("source_path") or ""),
                            "sheet_name": tmeta.get("sheet_name"),
                            "separator": tmeta.get("separator"),
                        })
                if len(cloud_tables) == 1:
                    self._selected_cloud_ref = next(iter(cloud_tables.values()))
                    return
                if len(cloud_tables) > 1:
                    self._selected_cloud_compose_spec = {
                        "mode": "model",
                        "sources": sources_list,
                        "cloud_sources": cloud_tables,
                    }
                    return
            except Exception:
                pass

    def _on_sync_session_cloud(self) -> None:
        """Non-blocking one-click cloud sync for the selected saved session."""
        sid = self._selected_session_id()
        if sid is None or self._refresh_busy:
            return
        if self._selected_cloud_ref is not None:
            from services.cloud_connectors import CloudFileRef
            from desktop.widgets.cloud_import_dialog import CloudSyncWorker

            ref = CloudFileRef.from_dict(self._selected_cloud_ref)
            self.btn_open_refreshed.setVisible(False)
            self._set_refresh_busy(True, "☁️ Downloading latest cloud dataset…")
            self.lbl_refresh_details.setVisible(False)

            worker = CloudSyncWorker(ref, force=True, parent=None)
            worker.status_changed.connect(lambda msg: self.lbl_refresh_status.setText(f"☁️ {msg}"))
            worker.downloaded.connect(self._on_profile_cloud_downloaded)
            worker.up_to_date.connect(self._on_profile_cloud_up_to_date)
            worker.failed.connect(self._on_profile_cloud_failed)
            self._cloud_sync_worker = worker
            worker.start()
        elif self._selected_cloud_compose_spec is not None:
            from desktop.widgets.cloud_import_dialog import MultiCloudSyncWorker

            self.btn_open_refreshed.setVisible(False)
            self._set_refresh_busy(True, "☁️ Syncing multi-source cloud files…")
            self.lbl_refresh_details.setVisible(False)

            worker = MultiCloudSyncWorker(dict(self._selected_cloud_compose_spec), force=True, parent=None)
            worker.status_changed.connect(lambda msg: self.lbl_refresh_status.setText(f"☁️ {msg}"))
            worker.synced.connect(self._on_profile_multi_cloud_synced)
            worker.up_to_date.connect(lambda spec: self._on_profile_multi_cloud_synced(spec, []))
            if hasattr(worker, "partial_failed"):
                worker.partial_failed.connect(self._on_profile_multi_cloud_partial)
            worker.failed.connect(self._on_profile_cloud_failed)
            self._cloud_sync_worker = worker
            worker.start()

    def _release_profile_cloud_worker(self) -> None:
        w = getattr(self, "_cloud_sync_worker", None)
        self._cloud_sync_worker = None
        if w is not None:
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

    def _on_profile_cloud_downloaded(self, cloud_ref, local_path: str) -> None:
        self._release_profile_cloud_worker()
        self._pending_file_path = str(local_path or "")
        self._pending_db_spec = None
        self._pending_cloud_ref = cloud_ref.to_dict() if cloud_ref is not None else None
        self._start_validation_worker()

    def _on_profile_cloud_up_to_date(self, cloud_ref) -> None:
        self._release_profile_cloud_worker()
        cached = str(getattr(cloud_ref, "local_cache_path", "") or "")
        if cached and Path(cached).is_file():
            self._pending_file_path = cached
            self._pending_db_spec = None
            self._pending_cloud_ref = cloud_ref.to_dict()
            self._start_validation_worker()
            return
        self._set_refresh_busy(False)
        self.lbl_refresh_status.setText("☁️ Cloud source is already up to date.")

    def _on_profile_cloud_failed(self, error: str) -> None:
        self._release_profile_cloud_worker()
        self._set_refresh_busy(False)
        self.lbl_refresh_status.setText("❌ Cloud sync failed.")
        self.lbl_refresh_details.setText(str(error))
        self.lbl_refresh_details.setVisible(True)

    def _on_profile_multi_cloud_partial(self, updated_spec: dict, changed_names: list, table_errors: dict) -> None:
        errs = "; ".join(f"{k}: {v}" for k, v in (table_errors or {}).items())
        self.lbl_refresh_details.setText(f"Partial cloud sync warnings: {errs}")
        self.lbl_refresh_details.setVisible(True)
        self._on_profile_multi_cloud_synced(updated_spec, changed_names)

    def _on_profile_multi_cloud_synced(self, updated_spec: dict, changed_names: list) -> None:
        from services.dataset_composer import ComposeSource
        from desktop.workers import DatasetComposeWorker

        self._release_profile_cloud_worker()

        def _to_cs(item):
            if isinstance(item, ComposeSource):
                return item
            if isinstance(item, dict):
                return ComposeSource(
                    name=str(item.get("name") or ""),
                    path=Path(str(item.get("path") or "")),
                    sheet_name=item.get("sheet_name"),
                    separator=item.get("separator"),
                )
            return item

        rebuilt = dict(updated_spec)
        mode = str(rebuilt.get("mode") or "union").lower()
        if mode in ("union", "model") and isinstance(rebuilt.get("sources"), list):
            rebuilt["sources"] = [_to_cs(s) for s in rebuilt["sources"]]
        elif mode == "join":
            if rebuilt.get("fact_source") is not None:
                rebuilt["fact_source"] = _to_cs(rebuilt["fact_source"])
            if isinstance(rebuilt.get("join_configs"), list):
                rebuilt["join_configs"] = [
                    {**jc, "dim_source": _to_cs(jc["dim_source"])} if isinstance(jc, dict) and jc.get("dim_source") is not None else jc
                    for jc in rebuilt["join_configs"]
                ]

        self._pending_compose_cloud_spec = updated_spec
        self._pending_composed_model = None
        self.lbl_refresh_status.setText("⏳ Re-composing cloud sources & validating schema…")
        worker = DatasetComposeWorker(rebuilt, self)
        if hasattr(worker, "model_ready"):
            worker.model_ready.connect(lambda m: setattr(self, "_pending_composed_model", m))
        worker.finished_ok.connect(self._on_profile_multi_cloud_composed)
        worker.failed.connect(self._on_profile_cloud_failed)
        worker.finished.connect(worker.deleteLater)
        self._cloud_compose_worker = worker
        worker.start()

    def _on_profile_multi_cloud_composed(self, df, _summary: str, label: str) -> None:
        from services.session_refresh_service import redact_source_spec

        user_id = self.bridge.get("user_id")
        sid = self._selected_session_id()
        if not user_id or sid is None:
            self._set_refresh_busy(False)
            return
        cspec = dict(getattr(self, "_pending_compose_cloud_spec", None) or {})
        source_spec = redact_source_spec({
            "kind": "compose",
            "format": "parquet",
            "file_name": f"{label}.parquet",
            "label": label,
            "compose_mode": str(cspec.get("mode") or "union"),
            "compose_spec": cspec,
        }, df=df)
        self._pending_file_path = ""
        self._pending_db_spec = None
        self._pending_cloud_ref = None
        _target_tbl = self._selected_model_table()
        _effective_df = df
        _cmodel = getattr(self, "_pending_composed_model", None)
        if _cmodel is not None and _target_tbl:
            try:
                _tbl_df = _cmodel.get_frame(_target_tbl)
                if _tbl_df is not None:
                    _effective_df = _tbl_df
            except Exception:
                pass
        val_worker = _ComposedCloudValidateWorker(
            user_id=user_id,
            session_id=sid,
            new_df=_effective_df,
            source_spec=source_spec,
            replay_pipeline=self.chk_replay_pipeline.isChecked(),
            target_table=_target_tbl,
            parent=self,
        )
        val_worker.validated.connect(self._on_refresh_validated)
        val_worker.failed.connect(self._on_refresh_load_failed)
        val_worker.finished.connect(val_worker.deleteLater)
        self._cloud_validate_worker = val_worker
        val_worker.start()

    # -- Hardware Acceleration Preferences & GPU Diagnostics ----------------

    def _refresh_gpu_diagnostics(self) -> None:
        """Load persisted GPU mode and detected hardware diagnostics from desktop.gpu_bootstrap."""
        if not hasattr(self, "cmb_gpu_mode") or not hasattr(self, "lbl_gpu_diagnostics"):
            return
        try:
            from desktop.gpu_bootstrap import get_gpu_diagnostics, get_gpu_mode

            mode = get_gpu_mode()
            diag = get_gpu_diagnostics()
        except Exception as exc:
            log.debug("Could not load GPU diagnostics: %s", exc)
            self.lbl_gpu_diagnostics.setText("GPU diagnostics unavailable in this environment.")
            return

        self.cmb_gpu_mode.blockSignals(True)
        try:
            idx = self.cmb_gpu_mode.findData(mode)
            if idx >= 0:
                self.cmb_gpu_mode.setCurrentIndex(idx)
        finally:
            self.cmb_gpu_mode.blockSignals(False)

        probe = diag.get("probe") or {}
        effective = str(diag.get("effective_mode") or "unconfigured")
        profile = str(diag.get("profile") or "unconfigured")
        primary = str(probe.get("primary_vendor") or "none").upper()
        vendors = [str(v).upper() for v in (probe.get("vendors") or [])]
        ds = str(probe.get("display_server") or probe.get("os") or "unknown")
        has_hw = bool(probe.get("has_hardware_gpu"))
        nv_ver = probe.get("nvidia_driver_version")
        fallback_reason = str(diag.get("auto_fallback_reason") or "").strip()

        hw_desc = (
            f"{', '.join(vendors)} (primary: {primary})"
            if vendors
            else "No hardware GPU detected"
        )
        if nv_ver:
            hw_desc += f" · NVIDIA driver {nv_ver}"
        eff_label = (
            "Hardware GPU" if effective == "gpu"
            else ("Software Safe Mode" if effective == "software" else effective)
        )
        runtime_renderer = str(diag.get("runtime_renderer") or "").strip()
        runtime_hw = diag.get("runtime_hw_verified")
        lines = [
            f"Active renderer: {eff_label} ({profile})  ·  Display: {ds}",
            f"Detected graphics: {hw_desc}  ·  Hardware GPU: {'Yes' if has_hw else 'No'}",
        ]
        if runtime_renderer:
            hw_tag = "Hardware verified" if runtime_hw else "Software fallback"
            lines.append(f"Live WebGL/Canvas GPU: {runtime_renderer} ({hw_tag})")
        if fallback_reason:
            lines.append(f"Auto-fallback notice: {fallback_reason}")
        self.lbl_gpu_diagnostics.setText("\n".join(lines))

    def _on_gpu_mode_changed(self, _index: int) -> None:
        """Persist the user's Hardware Acceleration preference via desktop.gpu_bootstrap."""
        mode = str(self.cmb_gpu_mode.currentData() or "auto")
        try:
            from desktop.gpu_bootstrap import set_gpu_mode
            set_gpu_mode(mode)
            self.lbl_gpu_restart_note.setText("Saved — restart Lytrize to apply.")
            self.lbl_gpu_restart_note.setVisible(True)
            self._refresh_gpu_diagnostics()
        except Exception as exc:
            log.warning("Failed to save GPU mode %r: %s", mode, exc)
            QMessageBox.warning(self, "Hardware Acceleration", f"Could not save GPU preference:\n{exc}")

    # -- Backup / Restore ---------------------------------------------------

    def _on_backup(self) -> None:
        """Export all sessions and local dataset snapshots to a package."""
        user_id = self.bridge.get("user_id")
        if not user_id:
            QMessageBox.warning(self, "No User", "No user session found.")
            return

        username = self.bridge.get("username", "guest")
        try:
            file_path, _ = QFileDialog.getSaveFileName(
                self, "Export Backup", str(Path.home() / "lytrize_backup.lybackup"),
                "Lytrize Backup Package (*.lybackup)",
            )
            if not file_path:
                return
            target = Path(file_path)
            if target.suffix.lower() != ".lybackup":
                target = target.with_suffix(".lybackup")
            self._set_backup_busy(True)
            task = _BackupTask("export", self._backup_signals,
                               path=target, sessions=None,
                               user_id=user_id, username=username)
            QThreadPool.globalInstance().start(task)
        except Exception as exc:
            log.error("Backup failed: %s", exc)
            QMessageBox.critical(self, "Backup Error", str(exc))

    @Slot(str, int, object)
    def _on_backup_exported(self, path: str, count: int, missing) -> None:
        """Handle the backup exported event."""
        self._set_backup_busy(False)
        if count == 0:
            QMessageBox.information(self, "No Sessions",
                                    "No saved sessions to export.")
            return
        note = (f"\n{len(missing)} dataset reference(s) were unavailable "
                "and could not be included." if missing else "")
        QMessageBox.information(self, "Backup Complete",
                                f"Exported {count} sessions and their available "
                                f"datasets to:\n{path}{note}")

    def _on_restore(self) -> None:
        """Restore sessions from a backup package or legacy JSON file."""
        user_id = self.bridge.get("user_id")
        if not user_id:
            QMessageBox.warning(self, "No User", "No user session found.")
            return

        file_path, _ = QFileDialog.getOpenFileName(
            self, "Restore Backup", str(Path.home()),
            "Lytrize Backup Package (*.lybackup);;Legacy JSON Backup (*.json)",
        )
        if not file_path:
            return

        self._set_backup_busy(True)
        task = _BackupTask("restore", self._backup_signals, path=Path(file_path))
        QThreadPool.globalInstance().start(task)

    def _apply_privacy_badge_theme(self, mode: str = "dark") -> None:
        """Style the Local-First Privacy badge cleanly for light and dark themes."""
        if not hasattr(self, "_privacy_badge") or self._privacy_badge is None:
            return
        is_dark = str(mode or "dark").lower() == "dark"
        fg = "#34d399" if is_dark else "#059669"
        bg = "rgba(16, 185, 129, 0.20)" if is_dark else "rgba(16, 185, 129, 0.14)"
        bd = "rgba(52, 211, 153, 0.45)" if is_dark else "rgba(16, 185, 129, 0.45)"
        self._privacy_badge.setStyleSheet(
            f"background: {bg}; color: {fg}; border: 1px solid {bd};"
            "border-radius: 10px; padding: 2px 10px; font-size: 11px; font-weight: 700;"
        )

    @Slot(object, object, object)
    def _on_backup_restored(self, sessions, warnings, staged=None) -> None:
        """Handle the backup restored event (commit staged Parquet files only after DB import)."""
        self._set_backup_busy(False)
        if not sessions:
            _cleanup_staged_backup(staged)
            QMessageBox.warning(self, "Invalid Backup",
                                "No sessions found in the backup file.")
            return
        user_id = self.bridge.get("user_id")
        installed_paths: list[Path] = []
        try:
            # Fail-loud DB import first; only commit staged Parquet files after DB succeeds.
            imported, updated, skipped = import_sessions_from_dict(user_id, sessions)
            installed_paths = _commit_staged_backup(staged)
            invalidate_sessions_cache()
            # Immediately expose restored sessions in both Profile and Home pages
            self._populate_sessions_combo()
            win = self.window()
            hp = getattr(win, "home_page", None)
            if hp is not None and hasattr(hp, "refresh"):
                try:
                    hp.refresh()
                except Exception:
                    log.debug("HomePage refresh after restore failed", exc_info=True)
            msg = f"Imported: {imported}\nUpdated: {updated}"
            if skipped:
                msg += f"\nSkipped: {len(skipped)}"
            if warnings:
                msg += "\n\n" + "\n".join(warnings[:8])
                if len(warnings) > 8:
                    msg += f"\n…and {len(warnings) - 8} more unavailable datasets."
            QMessageBox.information(self, "Restore Complete", msg)
        except Exception as exc:
            _rollback_committed_backup(installed_paths)
            log.exception("Restoring sessions into the local database failed")
            QMessageBox.critical(self, "Restore Error", str(exc))
        finally:
            _cleanup_staged_backup(staged)

    @Slot(str, str)
    def _on_backup_failed(self, operation: str, error: str) -> None:
        """Handle the backup failed event."""
        self._set_backup_busy(False)
        title = "Backup Error" if operation == "export" else "Restore Error"
        QMessageBox.critical(self, title, error)

    def _set_backup_busy(self, busy: bool) -> None:
        """Set backup busy."""
        self._backup_busy = bool(busy)
        self.btn_backup.setEnabled(not busy)
        self.btn_restore.setEnabled(not busy)
        self.btn_backup.setText("Working…" if busy else "Export Backup")
        self.btn_restore.setText("Working…" if busy else "Restore Backup")

    # -- Dashboard Blueprints (No Data) -------------------------------------

    def _on_export_blueprint(self) -> None:
        """Export the active workspace as a zero-data reusable Dashboard Blueprint."""
        from services.blueprint_service import (
            export_blueprint_from_bridge,
            write_blueprint_file,
        )

        has_steps = bool(getattr(getattr(self.bridge, "pipeline", None), "steps", None))
        has_charts = bool(self.bridge.get("charts", []))
        has_df = self.bridge.df is not None
        if not (has_df or has_steps or has_charts):
            QMessageBox.information(
                self,
                "Nothing to Export",
                "Load a dataset or build charts in your current workspace before exporting a Blueprint.",
            )
            return

        default_name = (
            self.bridge.get("editing_session_name")
            or self.bridge.get("dash_title")
            or "lytrize_dashboard"
        )
        safe_slug = "".join(
            c if (c.isalnum() or c in ("-", "_")) else "_" for c in str(default_name)
        ).strip("_") or "lytrize_dashboard"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Dashboard Blueprint (No Data)",
            f"{safe_slug}.lytrize-blueprint.json",
            "Lytrize Blueprint (*.lytrize-blueprint.json *.json)",
        )
        if not path:
            return
        try:
            bp = export_blueprint_from_bridge(self.bridge, name=str(default_name))
            out_path = write_blueprint_file(bp, path)
            QMessageBox.information(
                self,
                "Blueprint Exported",
                f"Saved zero-data Dashboard Blueprint to:\n{out_path}\n\n"
                f"• Applied Steps: {len(bp.get('pipeline_steps') or [])}\n"
                f"• Charts: {len(bp.get('chart_recipes') or [])}\n"
                f"• Raw Data Rows Included: 0",
            )
        except Exception as exc:
            log.exception("Exporting Dashboard Blueprint failed")
            QMessageBox.critical(self, "Blueprint Export Error", str(exc))

    def _on_import_blueprint(self) -> None:
        """Import a zero-data Dashboard Blueprint and apply it to the currently loaded dataset."""
        from services.blueprint_service import (
            apply_blueprint_to_bridge,
            read_blueprint_file,
            validate_blueprint_against_bridge,
        )

        if self.bridge.df is None and getattr(self.bridge, "data_model", None) is None:
            QMessageBox.warning(
                self,
                "No Dataset Loaded",
                "Load your new dataset in Data Studio first, then apply a Dashboard Blueprint.",
            )
            return

        path, _ = QFileDialog.getOpenFileName(
            self,
            "Apply Dashboard Blueprint (No Data)",
            "",
            "Lytrize Blueprint (*.lytrize-blueprint.json *.json)",
        )
        if not path:
            return
        try:
            bp = read_blueprint_file(path)
            validation = validate_blueprint_against_bridge(bp, self.bridge)
            if not validation["ok"]:
                warn_text = "\n".join(f"• {w}" for w in validation["warnings"][:8])
                reply = QMessageBox.question(
                    self,
                    "Schema Differences Detected",
                    f"The loaded dataset differs slightly from the Blueprint schema:\n\n{warn_text}\n\n"
                    "Apply matching steps, model metadata, and charts anyway?",
                    QMessageBox.Yes | QMessageBox.No,
                )
                if reply != QMessageBox.Yes:
                    return

            res = apply_blueprint_to_bridge(bp, self.bridge, allow_partial=True)
            lines = [
                f"Applied Blueprint '{res['name']}' to your loaded dataset:",
                "",
                f"• Applied Steps replayed: {res['steps_replayed']}",
                f"• Charts rebuilt: {res['charts_rebuilt']}",
                f"• KPIs recomputed: {res['kpis_recomputed']}",
                f"• Slicers refreshed: {res['slicers_refreshed']}",
                f"• Semantic metrics loaded: {res['metrics_loaded']}",
            ]
            if res["relationships_applied"]:
                lines.append(f"• Relationships applied: {res['relationships_applied']}")
            if res["errors"]:
                lines.append("\nStep errors:\n" + "\n".join(f"• {e}" for e in res["errors"][:5]))
            elif res["warnings"]:
                lines.append("\nWarnings:\n" + "\n".join(f"• {w}" for w in res["warnings"][:5]))

            msg_box = QMessageBox(self)
            msg_box.setWindowTitle("Blueprint Applied")
            msg_box.setIcon(QMessageBox.Information)
            msg_box.setText("\n".join(lines))
            btn_open = msg_box.addButton("Open Board Canvas", QMessageBox.AcceptRole)
            msg_box.addButton(QMessageBox.Ok)
            msg_box.exec()
            if msg_box.clickedButton() == btn_open and res["charts_rebuilt"] > 0:
                self.navigate_requested.emit("dashboard")
        except Exception as exc:
            log.exception("Applying Dashboard Blueprint failed")
            QMessageBox.critical(self, "Blueprint Apply Error", str(exc))

    # -- Public API ----------------------------------------------------------

    def refresh(self) -> None:
        """Refresh the page when navigated to."""
        self._refresh_user_info()
        target_sid = self.bridge.pop("refresh_target_session_id", None)
        self._populate_sessions_combo(select_session_id=target_sid)
        self._refresh_gpu_diagnostics()
