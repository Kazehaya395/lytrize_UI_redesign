"""Lytrize unified cloud-storage connectors (Google Drive, OneDrive, SharePoint)."""

from .base import (
    CSV_MIME,
    GOOGLE_SHEET_MIME,
    XLSX_MIME,
    CloudAuthError,
    CloudCancelledError,
    CloudConsentRequiredError,
    CloudError,
    CloudExportLimitError,
    CloudFileRef,
    CloudNotConfiguredError,
    CloudOfflineError,
    CloudProvider,
    CloudRateLimitError,
    RemoteChangeResult,
)
from .auth_store import LocalTokenStore, get_cloud_cache_dir, get_cloud_dir
from .gdrive_provider import GoogleDriveProvider
from .msgraph_provider import MSGraphProvider


def get_provider(provider_id: str) -> CloudProvider:
    """Return the unified CloudProvider instance for ``gdrive``, ``onedrive``, or ``sharepoint``."""
    pid = str(provider_id or "").strip().lower()
    if pid == "gdrive":
        return GoogleDriveProvider()
    if pid in ("onedrive", "sharepoint"):
        return MSGraphProvider(provider_id=pid)
    raise CloudError(f"Unsupported cloud provider: {provider_id!r}")


__all__ = [
    "CSV_MIME",
    "GOOGLE_SHEET_MIME",
    "XLSX_MIME",
    "CloudAuthError",
    "CloudCancelledError",
    "CloudConsentRequiredError",
    "CloudError",
    "CloudExportLimitError",
    "CloudFileRef",
    "CloudNotConfiguredError",
    "CloudOfflineError",
    "CloudProvider",
    "CloudRateLimitError",
    "RemoteChangeResult",
    "LocalTokenStore",
    "get_cloud_cache_dir",
    "get_cloud_dir",
    "GoogleDriveProvider",
    "MSGraphProvider",
    "get_provider",
]
