"""Microsoft OneDrive (Personal & Business) + SharePoint connector via MSAL & Graph v1.0.

Design highlights:
- Uses MSAL ``PublicClientApplication`` (PKCE + system browser ``http://localhost``).
- Stores MSAL's ``SerializableTokenCache`` inside Lytrize's own local encrypted
  ``LocalTokenStore`` (``~/.local/share/lytrize/cloud/tokens.enc``) — ZERO OS keyring.
- Incremental consent: requests ``User.Read`` + ``Files.Read`` for OneDrive; only
  requests ``Sites.Read.All`` when a Work/School account opens SharePoint.
- Detects tenant admin consent blocks (``AADSTS65001`` / ``AADSTS90094``) and builds
  a ready-to-copy Admin Consent URL.
- Uses raw Graph REST v1.0 over stdlib ``urllib.request`` with a custom redirect
  handler that strips ``Authorization`` on cross-host 302 pre-signed download URLs.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import secrets
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

try:
    from . import app_credentials as creds
except ImportError:
    from . import _credentials_fallback as creds
from .auth_store import LocalTokenStore, get_cloud_cache_dir
from .base import (
    CloudAuthError,
    CloudCancelledError,
    CloudConsentRequiredError,
    CloudError,
    CloudFileRef,
    CloudNotConfiguredError,
    CloudOfflineError,
    CloudProvider,
    CloudRateLimitError,
    ProgressCallback,
    RemoteChangeResult,
)

log = logging.getLogger(__name__)

_AUTHORITY_COMMON = "https://login.microsoftonline.com/common"
_GRAPH_V1 = "https://graph.microsoft.com/v1.0"
_MSA_TENANT_ID = "9188040d-6c67-4c5b-b112-36a304b66dad"

# Note: MSAL Python manages offline_access/openid/profile automatically and
# rejects them if passed explicitly in scopes.
ONEDRIVE_SCOPES = ["User.Read", "Files.Read"]
SHAREPOINT_SCOPES = ["User.Read", "Files.Read", "Sites.Read.All"]

SUPPORTED_CLOUD_EXTS = {".csv", ".xlsx", ".xls", ".parquet", ".pq", ".tsv"}
_CHUNK_SIZE = 1024 * 1024  # 1 MB streaming chunks
_DEFAULT_MAX_DOWNLOAD_MB = 500
_TOKEN_STORE_KEY = "msgraph"


def _max_download_bytes() -> int:
    """Return configured maximum cloud download size in bytes (default 500 MB)."""
    raw = (os.environ.get("LYTRIZE_MAX_CLOUD_DOWNLOAD_MB") or "").strip()
    try:
        mb = float(raw) if raw else float(_DEFAULT_MAX_DOWNLOAD_MB)
        if mb <= 0:
            mb = float(_DEFAULT_MAX_DOWNLOAD_MB)
    except ValueError:
        mb = float(_DEFAULT_MAX_DOWNLOAD_MB)
    return int(mb * 1024 * 1024)


@dataclass
class GraphSite:
    site_id: str
    display_name: str
    web_url: str = ""


@dataclass
class GraphDrive:
    drive_id: str
    name: str
    drive_type: str = ""
    web_url: str = ""


@dataclass
class GraphItem:
    item_id: str
    name: str
    is_folder: bool
    size_bytes: int = 0
    modified_time: str = ""
    etag: str = ""
    mime_type: str = ""
    drive_id: str = ""
    site_id: str = ""
    web_url: str = ""


class _StripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip Authorization header when following cross-host 302 download redirects.

    Microsoft Graph's ``/content`` endpoint redirects to a pre-authenticated
    SharePoint/OneDrive storage URL that rejects a Graph Bearer token with 401.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Enforce HTTPS-only redirects and strip Authorization on cross-host hops."""
        scheme = (urllib.parse.urlsplit(newurl).scheme or "").lower()
        if scheme != "https":
            raise CloudError(f"Blocked insecure ({scheme or 'unknown'}) redirect during Microsoft Graph download.")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            old_host = urllib.parse.urlsplit(req.full_url).hostname or ""
            new_host = urllib.parse.urlsplit(newurl).hostname or ""
            if old_host.lower() != new_host.lower():
                new_req.headers.pop("Authorization", None)
                new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


_REDIRECT_OPENER = urllib.request.build_opener(_StripAuthRedirectHandler())


def _is_network_error(exc: Exception) -> bool:
    """Return whether network error."""
    return isinstance(exc, (urllib.error.URLError, socket.gaierror, TimeoutError, ConnectionError))


def _parse_http_error(exc: urllib.error.HTTPError) -> tuple[int, str, Dict[str, Any]]:
    """Parse http error."""
    status = int(getattr(exc, "code", 0) or 0)
    raw = b""
    try:
        raw = exc.read()
    except Exception:
        pass
    text = raw.decode("utf-8", errors="replace")
    parsed: Dict[str, Any] = {}
    try:
        j = json.loads(text)
        if isinstance(j, dict):
            parsed = j
    except Exception:
        pass
    return status, text, parsed


def _parse_retry_after_seconds(raw_val, default: float = 60.0) -> float:
    """Parse HTTP Retry-After header (numeric seconds or RFC 7231 HTTP-date)."""
    if not raw_val:
        return default
    txt = str(raw_val).strip()
    try:
        return max(1.0, min(300.0, float(txt)))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        import datetime as _dt
        dt = parsedate_to_datetime(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        delta = (dt - _dt.datetime.now(_dt.timezone.utc)).total_seconds()
        return max(1.0, min(300.0, float(delta)))
    except Exception:
        return default


def _https_urlopen(req, *, timeout: float = 25.0):
    """Execute HTTP request via HTTPS-only redirect opener (strips cross-host auth)."""
    opener = urllib.request.build_opener(_StripAuthRedirectHandler())
    return opener.open(req, timeout=timeout)


class MSGraphProvider(CloudProvider):
    """Unified Microsoft OneDrive (Personal/Business) & SharePoint provider."""

    provider_id = "onedrive"
    display_name = "Microsoft OneDrive"

    def __init__(
        self,
        provider_id: str = "onedrive",
        token_store: Optional[LocalTokenStore] = None,
        *,
        client_id: Optional[str] = None,
    ) -> None:
        """Initialize the instance and its state."""
        self.provider_id = "sharepoint" if provider_id == "sharepoint" else "onedrive"
        self.display_name = "SharePoint" if self.provider_id == "sharepoint" else "Microsoft OneDrive"
        self._store = token_store
        self._auth_lock = threading.RLock()
        self._auth_epoch = 0 or LocalTokenStore()
        self._client_id = client_id if client_id is not None else creds.get_ms_client_id()

    def _require_configured(self) -> None:
        """Perform require configured."""
        if not self._client_id:
            raise CloudNotConfiguredError(
                "Microsoft Application (Client) ID is not configured in "
                "backend/services/cloud_connectors/app_credentials.py "
                "(or LYTRIZE_MS_CLIENT_ID)."
            )

    def _load_msal_app(self):
        """Load msal app."""
        self._require_configured()
        try:
            import msal  # type: ignore
        except ImportError as exc:
            raise CloudError(
                "Microsoft OneDrive & SharePoint require the 'msal' package.\n"
                "Install it in your environment with: pip install msal"
            ) from exc

        cache = msal.SerializableTokenCache()
        stored = self._store.get_tokens(_TOKEN_STORE_KEY) or {}
        blob = stored.get("msal_cache")
        if isinstance(blob, str) and blob:
            try:
                cache.deserialize(blob)
            except Exception as exc:
                log.warning("Could not deserialize local MSAL cache (%s); starting fresh.", exc)
        app = msal.PublicClientApplication(
            client_id=self._client_id,
            authority=_AUTHORITY_COMMON,
            token_cache=cache,
        )
        return app, cache

    def _save_msal_cache(self, cache, *, account: Optional[Dict[str, Any]] = None, expected_epoch: Optional[int] = None) -> None:
        """Save msal cache (guarded against concurrent sign_out)."""
        with self._auth_lock:
            if expected_epoch is not None and self._auth_epoch != expected_epoch:
                return
            existing = self._store.get_tokens(_TOKEN_STORE_KEY) or {}
            if getattr(cache, "has_state_changed", False) or account:
                existing["msal_cache"] = cache.serialize()
                if account:
                    existing["account_email"] = str(account.get("username") or existing.get("account_email") or "")
                    existing["tenant_id"] = str(account.get("realm") or existing.get("tenant_id") or "")
                self._store.set_tokens(_TOKEN_STORE_KEY, existing)

    def is_authenticated(self) -> bool:
        """Return whether authenticated."""
        stored = self._store.get_tokens(_TOKEN_STORE_KEY) or {}
        return bool(stored.get("msal_cache"))

    def get_account_label(self) -> str:
        """Return account label."""
        stored = self._store.get_tokens(_TOKEN_STORE_KEY) or {}
        return str(stored.get("account_email") or "")

    def is_personal_account(self) -> bool:
        """Return whether personal account."""
        stored = self._store.get_tokens(_TOKEN_STORE_KEY) or {}
        tid = str(stored.get("tenant_id") or "").strip().lower()
        return tid in (_MSA_TENANT_ID, "consumers")

    def sign_out(self) -> None:
        """Perform sign out."""
        with self._auth_lock:
            self._auth_epoch += 1
            self._store.delete_tokens(_TOKEN_STORE_KEY)

    # ------------------------------------------------------------------
    # Authentication (MSAL PKCE + Silent Refresh + Incremental Consent)
    # ------------------------------------------------------------------

    def authenticate(
        self,
        *,
        force_interactive: bool = False,
        force_refresh: bool = False,
        interactive: bool = True,
        cancel_event: Optional[threading.Event] = None,
        scopes: Optional[List[str]] = None,
    ) -> str:
        """Perform authenticate."""
        with self._auth_lock:
            _start_epoch = self._auth_epoch
        req_scopes = list(scopes or (SHAREPOINT_SCOPES if self.provider_id == "sharepoint" else ONEDRIVE_SCOPES))
        app, cache = self._load_msal_app()
        accounts = app.get_accounts()
        result: Optional[Dict[str, Any]] = None

        if (not force_interactive or not interactive) and accounts:
            try:
                result = app.acquire_token_silent(req_scopes, account=accounts[0], force_refresh=force_refresh)
            except Exception as exc:
                if _is_network_error(exc):
                    raise CloudOfflineError("Cannot reach Microsoft sign-in servers (offline).") from exc
                log.debug("MSAL silent token acquisition failed: %s", exc)

        if not result or "access_token" not in result:
            if not interactive:
                raise CloudAuthError(
                    f"{self.display_name} sign-in is required or has expired. "
                    f"Reconnect via Import -> {self.display_name}."
                )
            if cancel_event is not None and cancel_event.is_set():
                raise CloudCancelledError("Microsoft sign-in cancelled.")
            try:
                result = app.acquire_token_interactive(
                    scopes=req_scopes,
                    prompt="select_account" if force_interactive else None,
                    timeout=180,
                )
            except Exception as exc:
                if _is_network_error(exc):
                    raise CloudOfflineError("Cannot reach Microsoft sign-in servers (offline).") from exc
                raise CloudAuthError(f"Microsoft sign-in error: {exc}") from exc

        if not isinstance(result, dict):
            raise CloudAuthError("Microsoft sign-in returned an unexpected response.")

        if "access_token" not in result:
            err = str(result.get("error") or "auth_error")
            desc = str(result.get("error_description") or "")
            joined = f"{err} {desc}".lower()
            if "cancel" in joined or "access_denied" in joined:
                raise CloudCancelledError("Microsoft sign-in was cancelled.")
            if any(tok in joined for tok in ("aadsts65001", "aadsts90094", "consent_required", "admin approval")):
                tenant = str((accounts[0].get("realm") if accounts else "") or "organizations")
                consent_url = (
                    f"https://login.microsoftonline.com/{tenant}/adminconsent"
                    f"?client_id={urllib.parse.quote(self._client_id, safe='')}"
                )
                raise CloudConsentRequiredError(
                    "Your organization's Microsoft 365 administrator must approve "
                    "SharePoint/OneDrive access for Lytrize.",
                    admin_consent_url=consent_url,
                )
            raise CloudAuthError(f"Microsoft sign-in failed ({err}): {desc[:240]}")

        accts_after = app.get_accounts()
        acct = accts_after[0] if accts_after else None
        self._save_msal_cache(cache, account=acct, expected_epoch=_start_epoch)
        return str(result["access_token"])

    # ------------------------------------------------------------------
    # Graph REST v1.0 Helpers
    # ------------------------------------------------------------------

    def _graph_get_json(
        self,
        url: str,
        *,
        scopes: List[str],
        extra_headers: Optional[Dict[str, str]] = None,
        interactive: bool = True,
        _retried: bool = False,
    ) -> tuple[int, Dict[str, Any]]:
        """Perform graph get json."""
        token = self.authenticate(scopes=scopes, interactive=interactive)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, headers=headers)
        try:
            with _https_urlopen(req, timeout=25) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                body = resp.read().decode("utf-8", errors="replace")
                return status, (json.loads(body) if body else {})
        except urllib.error.HTTPError as exc:
            status, text, parsed = _parse_http_error(exc)
            if status == 304:
                return 304, {}
            if status == 401 and not _retried:
                self.authenticate(
                    force_interactive=False,
                    force_refresh=True,
                    interactive=interactive,
                    scopes=scopes,
                )
                return self._graph_get_json(
                    url,
                    scopes=scopes,
                    extra_headers=extra_headers,
                    interactive=interactive,
                    _retried=True,
                )
            if status == 429:
                retry_after = _parse_retry_after_seconds(exc.headers.get("Retry-After"), 60.0)
                raise CloudRateLimitError("Microsoft Graph rate limit reached.", retry_after=retry_after) from exc
            err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
            msg = err_obj.get("message") or text[:240]
            if status == 403 and any(tok in str(msg).lower() for tok in ("access denied", "consent", "privilege", "forbidden")):
                raise CloudAuthError(f"Microsoft Graph permission denied (403): {msg}") from exc
            raise CloudError(f"Microsoft Graph error ({status}): {msg}") from exc
        except Exception as exc:
            if _is_network_error(exc):
                raise CloudOfflineError("Cannot reach Microsoft Graph (offline).") from exc
            raise

    @staticmethod
    def _parse_graph_items(
        raw_items: List[Dict[str, Any]],
        *,
        drive_id: str = "",
        site_id: str = "",
    ) -> List[GraphItem]:
        """Parse graph items."""
        out: List[GraphItem] = []
        for it in raw_items:
            name = str(it.get("name") or "")
            is_folder = "folder" in it
            if not is_folder:
                suffix = pathlib.Path(name).suffix.lower()
                if suffix not in SUPPORTED_CLOUD_EXTS:
                    continue
            parent_ref = it.get("parentReference") if isinstance(it.get("parentReference"), dict) else {}
            item_drive = str(parent_ref.get("driveId") or drive_id or "")
            file_info = it.get("file") if isinstance(it.get("file"), dict) else {}
            out.append(
                GraphItem(
                    item_id=str(it.get("id") or ""),
                    name=name,
                    is_folder=is_folder,
                    size_bytes=int(it.get("size") or 0),
                    modified_time=str(it.get("lastModifiedDateTime") or ""),
                    etag=str(it.get("eTag") or ""),
                    mime_type=str(file_info.get("mimeType") or ""),
                    drive_id=item_drive,
                    site_id=site_id,
                    web_url=str(it.get("webUrl") or ""),
                )
            )
        # Folders first, then files alphabetically
        out.sort(key=lambda x: (0 if x.is_folder else 1, x.name.lower()))
        return out

    # ------------------------------------------------------------------
    # OneDrive & SharePoint Browsing
    # ------------------------------------------------------------------

    def list_onedrive_children(self, folder_id: str = "root") -> List[GraphItem]:
        """List onedrive children."""
        select = "$select=id,name,size,lastModifiedDateTime,eTag,file,folder,parentReference,webUrl&$top=200"
        if folder_id == "root":
            url = f"{_GRAPH_V1}/me/drive/root/children?{select}"
        else:
            url = f"{_GRAPH_V1}/me/drive/items/{urllib.parse.quote(folder_id, safe='')}/children?{select}"
        _st, data = self._graph_get_json(url, scopes=ONEDRIVE_SCOPES)
        return self._parse_graph_items(list(data.get("value") or []))

    def list_sharepoint_sites(self, query: str = "*") -> List[GraphSite]:
        # Ensure SharePoint scope is acquired (incremental consent)
        """List sharepoint sites."""
        self.authenticate(scopes=SHAREPOINT_SCOPES)
        if self.is_personal_account():
            raise CloudAuthError(
                "SharePoint Document Libraries require a Work or School Microsoft 365 account. "
                "Sign out and sign in with your organizational account, or use Microsoft OneDrive."
            )
        q = urllib.parse.quote((query or "*").strip() or "*", safe="")
        url = f"{_GRAPH_V1}/sites?search={q}&$select=id,displayName,name,webUrl&$top=50"
        try:
            _st, data = self._graph_get_json(url, scopes=SHAREPOINT_SCOPES)
        except CloudError as exc:
            low = str(exc).lower()
            if "msa accounts" in low or "microsoft.fileservices,false" in low:
                raise CloudAuthError(
                    "SharePoint Document Libraries require a Work or School Microsoft 365 account. "
                    "Your current sign-in is a Personal Microsoft account — use Microsoft OneDrive instead, "
                    "or sign out and sign in with a Work/School account."
                ) from exc
            raise
        sites: List[GraphSite] = []
        for s in data.get("value") or []:
            sid = str(s.get("id") or "")
            if not sid:
                continue
            sites.append(
                GraphSite(
                    site_id=sid,
                    display_name=str(s.get("displayName") or s.get("name") or sid),
                    web_url=str(s.get("webUrl") or ""),
                )
            )
        if not sites:
            # Fallback to tenant root site
            try:
                _st2, root_s = self._graph_get_json(
                    f"{_GRAPH_V1}/sites/root?$select=id,displayName,name,webUrl",
                    scopes=SHAREPOINT_SCOPES,
                )
                if root_s.get("id"):
                    sites.append(
                        GraphSite(
                            site_id=str(root_s["id"]),
                            display_name=str(root_s.get("displayName") or root_s.get("name") or "Root Site"),
                            web_url=str(root_s.get("webUrl") or ""),
                        )
                    )
            except Exception:
                pass
        sites.sort(key=lambda x: x.display_name.lower())
        return sites

    def list_site_drives(self, site_id: str) -> List[GraphDrive]:
        """List site drives."""
        url = f"{_GRAPH_V1}/sites/{urllib.parse.quote(site_id, safe='')}/drives?$select=id,name,driveType,webUrl"
        _st, data = self._graph_get_json(url, scopes=SHAREPOINT_SCOPES)
        drives = [
            GraphDrive(
                drive_id=str(d.get("id") or ""),
                name=str(d.get("name") or "Documents"),
                drive_type=str(d.get("driveType") or ""),
                web_url=str(d.get("webUrl") or ""),
            )
            for d in (data.get("value") or [])
            if d.get("id")
        ]
        drives.sort(key=lambda x: x.name.lower())
        return drives

    def list_drive_children(self, drive_id: str, folder_id: str = "root", *, site_id: str = "") -> List[GraphItem]:
        """List drive children."""
        select = "$select=id,name,size,lastModifiedDateTime,eTag,file,folder,parentReference,webUrl&$top=200"
        q_drive = urllib.parse.quote(drive_id, safe="")
        if folder_id == "root":
            url = f"{_GRAPH_V1}/drives/{q_drive}/root/children?{select}"
        else:
            url = f"{_GRAPH_V1}/drives/{q_drive}/items/{urllib.parse.quote(folder_id, safe='')}/children?{select}"
        scopes = SHAREPOINT_SCOPES if (site_id or self.provider_id == "sharepoint") else ONEDRIVE_SCOPES
        _st, data = self._graph_get_json(url, scopes=scopes)
        return self._parse_graph_items(list(data.get("value") or []), drive_id=drive_id, site_id=site_id)

    def item_to_cloud_ref(self, item: GraphItem) -> CloudFileRef:
        """Perform item to cloud ref."""
        prov = "sharepoint" if (item.site_id or self.provider_id == "sharepoint") else "onedrive"
        return CloudFileRef(
            provider=prov,
            file_id=item.item_id,
            name=item.name,
            mime_type=item.mime_type,
            drive_id=item.drive_id,
            site_id=item.site_id,
            size_bytes=item.size_bytes,
            modified_time=item.modified_time,
            etag=item.etag,
            web_url=item.web_url,
            account_email=self.get_account_label(),
        )

    # ------------------------------------------------------------------
    # Metadata Probe (304 Not Modified via If-None-Match) & Download
    # ------------------------------------------------------------------

    def _item_base_url(self, file_ref: CloudFileRef) -> str:
        """Perform item base url."""
        fid = urllib.parse.quote(file_ref.file_id, safe="")
        if file_ref.drive_id:
            did = urllib.parse.quote(file_ref.drive_id, safe="")
            return f"{_GRAPH_V1}/drives/{did}/items/{fid}"
        return f"{_GRAPH_V1}/me/drive/items/{fid}"

    def _scopes_for_ref(self, file_ref: CloudFileRef) -> List[str]:
        """Perform scopes for ref."""
        return SHAREPOINT_SCOPES if (file_ref.provider == "sharepoint" or file_ref.site_id) else ONEDRIVE_SCOPES

    def check_metadata(self, file_ref: CloudFileRef, *, interactive: bool = True) -> RemoteChangeResult:
        """Check metadata."""
        url = f"{self._item_base_url(file_ref)}?$select=id,name,size,lastModifiedDateTime,eTag,file"
        extra = {"If-None-Match": file_ref.etag} if file_ref.etag else None
        status, data = self._graph_get_json(
            url,
            scopes=self._scopes_for_ref(file_ref),
            extra_headers=extra,
            interactive=interactive,
        )
        if status == 304:
            return RemoteChangeResult(
                changed=False,
                not_modified=True,
                modified_time=file_ref.modified_time,
                etag=file_ref.etag,
                size_bytes=file_ref.size_bytes,
                name=file_ref.name,
                mime_type=file_ref.mime_type,
            )

        new_etag = str(data.get("eTag") or "")
        new_mod = str(data.get("lastModifiedDateTime") or "")
        new_size = int(data.get("size") or 0)
        new_name = str(data.get("name") or file_ref.name)
        file_info = data.get("file") if isinstance(data.get("file"), dict) else {}
        new_mime = str(file_info.get("mimeType") or file_ref.mime_type)

        if new_etag and file_ref.etag:
            changed = new_etag != file_ref.etag
        elif new_mod and file_ref.modified_time:
            changed = new_mod != file_ref.modified_time
        else:
            changed = True

        return RemoteChangeResult(
            changed=changed,
            not_modified=not changed,
            modified_time=new_mod,
            etag=new_etag,
            size_bytes=new_size,
            name=new_name,
            mime_type=new_mime,
        )

    def download_to_cache(
        self,
        file_ref: CloudFileRef,
        *,
        interactive: bool = True,
        progress_cb: Optional[ProgressCallback] = None,
        cancel_event: Optional[threading.Event] = None,
        _retried: bool = False,
    ) -> pathlib.Path:
        """Download to cache."""
        scopes = self._scopes_for_ref(file_ref)
        token = self.authenticate(scopes=scopes, interactive=interactive, cancel_event=cancel_event)
        prov = file_ref.provider or self.provider_id
        cache_dir = get_cloud_cache_dir(prov)

        suffix = pathlib.Path(file_ref.name or "").suffix.lower()
        ext = suffix if suffix in SUPPORTED_CLOUD_EXTS else ".csv"
        safe_id = "".join(ch for ch in file_ref.file_id if ch.isalnum() or ch in ("_", "-")) or "file"
        dest_path = cache_dir / f"{safe_id}{ext}"
        part_path = cache_dir / f"{safe_id}.{secrets.token_hex(4)}.part"

        max_bytes = _max_download_bytes()
        url = f"{self._item_base_url(file_ref)}/content"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with _REDIRECT_OPENER.open(req, timeout=120) as resp:
                total = int(resp.headers.get("Content-Length") or file_ref.size_bytes or 0)
                if total > max_bytes:
                    limit_mb = max(1, max_bytes // (1024 * 1024))
                    raise CloudError(
                        f"Microsoft Graph file exceeds the {limit_mb} MB download safety limit "
                        "(set LYTRIZE_MAX_CLOUD_DOWNLOAD_MB to adjust)."
                    )
                downloaded = 0
                with open(part_path, "wb") as fh:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise CloudCancelledError("Download cancelled.")
                        chunk = resp.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > max_bytes:
                            limit_mb = max(1, max_bytes // (1024 * 1024))
                            raise CloudError(
                                f"Microsoft Graph download aborted: exceeded the {limit_mb} MB safety limit "
                                "(set LYTRIZE_MAX_CLOUD_DOWNLOAD_MB to adjust)."
                            )
                        fh.write(chunk)
                        if progress_cb is not None:
                            progress_cb(downloaded, total)
            os.replace(part_path, dest_path)
            file_ref.local_cache_path = str(dest_path)
            return dest_path
        except urllib.error.HTTPError as exc:
            self._safe_unlink(part_path)
            status, text, parsed = _parse_http_error(exc)
            if status == 401 and not _retried:
                self.authenticate(
                    force_refresh=True,
                    interactive=interactive,
                    scopes=scopes,
                    cancel_event=cancel_event,
                )
                return self.download_to_cache(
                    file_ref,
                    interactive=interactive,
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                    _retried=True,
                )
            if status == 429:
                retry_after = _parse_retry_after_seconds(exc.headers.get("Retry-After"), 60.0)
                raise CloudRateLimitError("Microsoft Graph rate limit reached.", retry_after=retry_after) from exc
            err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
            msg = err_obj.get("message") or text[:200]
            raise CloudError(f"Microsoft Graph download failed ({status}): {msg}") from exc
        except Exception as exc:
            self._safe_unlink(part_path)
            if isinstance(exc, CloudError):
                raise
            if _is_network_error(exc):
                raise CloudOfflineError("Download interrupted — network appears offline.") from exc
            raise

    @staticmethod
    def _safe_unlink(path: pathlib.Path) -> None:
        """Perform safe unlink."""
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass
