"""Unified cloud-storage provider interface, models, and typed errors."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, Callable, Dict, Optional

ProgressCallback = Callable[[int, int], None]  # (bytes_downloaded, total_bytes_or_0)

GOOGLE_SHEET_MIME = "application/vnd.google-apps.spreadsheet"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV_MIME = "text/csv"


# ---------------------------------------------------------------------------
# Typed Exceptions
# ---------------------------------------------------------------------------

class CloudError(RuntimeError):
    """Base error for cloud connector operations."""


class CloudNotConfiguredError(CloudError):
    """Raised when developer OAuth app IDs have not been configured yet."""


class CloudAuthError(CloudError):
    """Raised when user authentication is missing, expired, or revoked."""


class CloudConsentRequiredError(CloudAuthError):
    """Raised when a tenant admin must approve delegated permissions (e.g. SharePoint)."""

    def __init__(self, message: str, admin_consent_url: str = "") -> None:
        """Initialize the instance and its state."""
        super().__init__(message)
        self.admin_consent_url = admin_consent_url


class CloudRateLimitError(CloudError):
    """Raised on HTTP 429 / throttling responses."""

    def __init__(self, message: str, retry_after: float = 60.0) -> None:
        """Initialize the instance and its state."""
        super().__init__(message)
        self.retry_after = max(1.0, float(retry_after))


class CloudExportLimitError(CloudError):
    """Raised when a native cloud document (e.g. Google Sheet) exceeds export limits."""


class CloudOfflineError(CloudError):
    """Raised when the host appears offline or DNS/socket connection fails."""


class CloudCancelledError(CloudError):
    """Raised when a user cancels an OAuth flow, file picker, or download."""


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class CloudFileRef:
    """Provider-agnostic pointer to a remote cloud file + local cache path."""

    provider: str               # "gdrive" | "onedrive" | "sharepoint"
    file_id: str
    name: str
    mime_type: str = ""
    drive_id: str = ""          # Microsoft Graph driveId (OneDrive / SharePoint)
    site_id: str = ""           # SharePoint siteId
    size_bytes: int = 0
    modified_time: str = ""     # RFC3339 timestamp string
    etag: str = ""              # Graph eTag / cTag
    md5_checksum: str = ""      # Google Drive md5Checksum (binary files)
    web_url: str = ""
    local_cache_path: str = ""
    exported_format: str = ""   # e.g. "xlsx" when a native Google Sheet is exported
    account_email: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_google_sheet(self) -> bool:
        """Return whether google sheet."""
        return self.mime_type == GOOGLE_SHEET_MIME

    def effective_filename(self) -> str:
        """Filename with extension suitable for Lytrize's local Polars/Excel loader."""
        base = (self.name or "cloud_dataset").strip()
        if self.is_google_sheet:
            ext = f".{(self.exported_format or 'xlsx').lstrip('.')}"
            if not base.lower().endswith(ext):
                return f"{base}{ext}"
        return base

    def to_dict(self) -> Dict[str, Any]:
        """Credential-free JSON-safe dict suitable for ``source_spec_json``."""
        d = asdict(self)
        # Ensure no secret-like keys ever sneak into extra
        d["extra"] = {
            str(k): v
            for k, v in (self.extra or {}).items()
            if not any(tok in str(k).lower() for tok in ("token", "secret", "password", "api_key", "private_key"))
        }
        return d

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "CloudFileRef":
        """Perform from dict."""
        raw = dict(data or {})
        return cls(
            provider=str(raw.get("provider") or ""),
            file_id=str(raw.get("file_id") or ""),
            name=str(raw.get("name") or ""),
            mime_type=str(raw.get("mime_type") or ""),
            drive_id=str(raw.get("drive_id") or ""),
            site_id=str(raw.get("site_id") or ""),
            size_bytes=int(raw.get("size_bytes") or 0),
            modified_time=str(raw.get("modified_time") or ""),
            etag=str(raw.get("etag") or ""),
            md5_checksum=str(raw.get("md5_checksum") or ""),
            web_url=str(raw.get("web_url") or ""),
            local_cache_path=str(raw.get("local_cache_path") or ""),
            exported_format=str(raw.get("exported_format") or ""),
            account_email=str(raw.get("account_email") or ""),
            extra=dict(raw.get("extra") or {}),
        )


@dataclass
class RemoteChangeResult:
    """Result of a lightweight metadata/change probe."""

    changed: bool
    not_modified: bool = False
    modified_time: str = ""
    etag: str = ""
    md5_checksum: str = ""
    size_bytes: int = 0
    name: str = ""
    mime_type: str = ""
    retry_after_seconds: Optional[float] = None


# ---------------------------------------------------------------------------
# Provider ABC
# ---------------------------------------------------------------------------

class CloudProvider(ABC):
    """Unified interface implemented by Google Drive, OneDrive, and SharePoint."""

    provider_id: str = ""
    display_name: str = ""

    @abstractmethod
    def is_authenticated(self) -> bool:
        """Return True if a stored token/refresh token exists for this provider."""

    @abstractmethod
    def get_account_label(self) -> str:
        """Return signed-in email/display label, or empty string if signed out."""

    @abstractmethod
    def authenticate(
        self,
        *,
        force_interactive: bool = False,
        interactive: bool = True,
        cancel_event: Optional[Event] = None,
    ) -> str:
        """Ensure a valid access token exists (refresh silently or run browser OAuth)."""

    @abstractmethod
    def sign_out(self) -> None:
        """Remove locally persisted tokens for this provider."""

    @abstractmethod
    def check_metadata(self, file_ref: CloudFileRef, *, interactive: bool = True) -> RemoteChangeResult:
        """Perform a lightweight remote metadata check without downloading file content."""

    @abstractmethod
    def download_to_cache(
        self,
        file_ref: CloudFileRef,
        *,
        interactive: bool = True,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_event: Optional[Event] = None,
    ) -> Path:
        """Stream remote file (or exported Google Sheet) atomically into local cache."""
