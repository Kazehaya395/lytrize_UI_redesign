"""Google Drive & Google Sheets connector using Drive REST v3 + PKCE + Picker.

Zero heavy Google SDKs — uses Python's standard library ``urllib.request``
directly against Drive REST v3 so Lytrize stays fast and lightweight.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import logging
import os
import pathlib
import secrets
import socket
import threading
import time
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
    GOOGLE_SHEET_MIME,
    XLSX_MIME,
    CloudAuthError,
    CloudCancelledError,
    CloudError,
    CloudExportLimitError,
    CloudFileRef,
    CloudNotConfiguredError,
    CloudOfflineError,
    CloudProvider,
    CloudRateLimitError,
    ProgressCallback,
    RemoteChangeResult,
)
from .loopback_server import run_oauth_loopback

log = logging.getLogger(__name__)

_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
_USERINFO_ENDPOINT = "https://www.googleapis.com/oauth2/v2/userinfo"
_DRIVE_ABOUT_API = "https://www.googleapis.com/drive/v3/about"
_DRIVE_FILES_API = "https://www.googleapis.com/drive/v3/files"

# Non-sensitive per-file scope (required standalone for Google's 2026 Desktop Picker).
GOOGLE_SCOPES = (
    "https://www.googleapis.com/auth/drive.file",
)

_PICKER_MIMETYPES = ",".join([
    "text/csv",
    "text/tab-separated-values",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.apache.parquet",
    "application/octet-stream",
    GOOGLE_SHEET_MIME,
])

_CHUNK_SIZE = 1024 * 1024  # 1 MB streaming chunks
_DEFAULT_MAX_DOWNLOAD_MB = 500
GOOGLE_FOLDER_MIME = "application/vnd.google-apps.folder"
_SUPPORTED_DRIVE_EXTS = {".csv", ".xlsx", ".xls", ".parquet", ".pq", ".tsv"}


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


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce HTTPS-only redirects and strip Authorization on cross-host redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        scheme = (urllib.parse.urlsplit(newurl).scheme or "").lower()
        if scheme != "https":
            raise CloudError(f"Blocked insecure ({scheme or 'unknown'}) redirect during Google Drive download.")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            old_host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
            new_host = (urllib.parse.urlsplit(newurl).hostname or "").lower()
            if old_host != new_host:
                new_req.headers.pop("Authorization", None)
                new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


_DOWNLOAD_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler())


@dataclass
class DriveItem:
    item_id: str
    name: str
    is_folder: bool
    mime_type: str = ""
    size_bytes: int = 0
    modified_time: str = ""
    md5_checksum: str = ""
    web_url: str = ""


def _pkce_pair() -> tuple[str, str]:
    """Perform pkce pair."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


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


def _is_network_error(exc: Exception) -> bool:
    """Return whether network error."""
    return isinstance(exc, (urllib.error.URLError, socket.gaierror, TimeoutError, ConnectionError))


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


def _https_urlopen(req, *, timeout: float = 20.0):
    """Execute HTTP request via HTTPS-only redirect opener (strips cross-host auth)."""
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    return opener.open(req, timeout=timeout)


class GoogleDriveProvider(CloudProvider):
    """Unified Google Drive + Google Sheets adapter."""

    provider_id = "gdrive"
    display_name = "Google Drive"

    def __init__(
        self,
        token_store: Optional[LocalTokenStore] = None,
        *,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        picker_api_key: Optional[str] = None,
    ) -> None:
        """Initialize the instance and its state."""
        self._store = token_store or LocalTokenStore()
        self._auth_lock = threading.RLock()
        self._auth_epoch = 0
        self._client_id = client_id if client_id is not None else creds.get_google_client_id()
        self._client_secret = client_secret if client_secret is not None else creds.get_google_client_secret()
        self._picker_api_key = picker_api_key if picker_api_key is not None else creds.get_google_picker_api_key()
        self._app_id = (
            self._client_id.split("-", 1)[0]
            if "-" in self._client_id and self._client_id.split("-", 1)[0].isdigit()
            else creds.get_google_app_id()
        )

    def _require_configured(self, *, need_picker: bool = False) -> None:
        """Perform require configured."""
        if not self._client_id:
            raise CloudNotConfiguredError(
                "Google Drive Client ID is not configured in "
                "backend/services/cloud_connectors/app_credentials.py "
                "(or LYTRIZE_GOOGLE_CLIENT_ID)."
            )
        # Google's 2026 Desktop Picker uses OAuth trigger_onepick=true (no Picker API Key required).

    def is_authenticated(self) -> bool:
        """Return whether authenticated."""
        tok = self._store.get_tokens(self.provider_id)
        return bool(tok and (tok.get("refresh_token") or tok.get("access_token")))

    def get_account_label(self) -> str:
        """Return account label."""
        tok = self._store.get_tokens(self.provider_id) or {}
        return str(tok.get("account_email") or "")

    def sign_out(self) -> None:
        """Perform sign out."""
        with self._auth_lock:
            self._auth_epoch += 1
            self._store.delete_tokens(self.provider_id)

    # ------------------------------------------------------------------
    # OAuth 2.0 + PKCE + Silent Refresh
    # ------------------------------------------------------------------

    def authenticate(
        self,
        *,
        force_interactive: bool = False,
        force_refresh: bool = False,
        interactive: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        """Perform authenticate."""
        self._require_configured()
        tok = self._store.get_tokens(self.provider_id) or {}
        now = time.time()

        if not force_interactive or not interactive:
            access_token = str(tok.get("access_token") or "")
            expires_at = float(tok.get("expires_at") or 0.0)
            if not force_refresh and access_token and expires_at > now + 60.0:
                return access_token
            refresh_token = str(tok.get("refresh_token") or "")
            if refresh_token:
                try:
                    return self._refresh_access_token(refresh_token, existing=tok)
                except CloudAuthError:
                    if not interactive:
                        raise CloudAuthError(
                            "Google Drive sign-in expired or was revoked. "
                            "Reconnect via Import -> Google Drive."
                        )
                    log.info("Stored Google refresh token expired/revoked; prompting sign-in.")

        if not interactive:
            raise CloudAuthError(
                "Google Drive sign-in is required or has expired. "
                "Reconnect via Import -> Google Drive."
            )

        # Interactive PKCE loopback flow
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(24)

        def _build_url(redirect_uri: str) -> str:
            q = urllib.parse.urlencode({
                "client_id": self._client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(GOOGLE_SCOPES),
                "access_type": "offline",
                "prompt": "consent select_account",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            })
            return f"{_AUTH_ENDPOINT}?{q}"

        cb = run_oauth_loopback(
            _build_url,
            expected_state=state,
            cancel_event=cancel_event,
        )
        return self._exchange_code(cb["code"], cb["redirect_uri"], verifier)

    def _post_token_form(self, form_data: Dict[str, str]) -> Dict[str, Any]:
        """Perform post token form."""
        encoded = urllib.parse.urlencode(form_data).encode("utf-8")
        req = urllib.request.Request(
            _TOKEN_ENDPOINT,
            data=encoded,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with _https_urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            status, text, parsed = _parse_http_error(exc)
            err = parsed.get("error") or f"HTTP {status}"
            desc = parsed.get("error_description") or text[:200]
            if status in (400, 401) and err in ("invalid_grant", "unauthorized_client", "invalid_client"):
                raise CloudAuthError(f"Google authorization failed ({err}): {desc}") from exc
            raise CloudError(f"Google token request failed ({status}): {desc}") from exc
        except Exception as exc:
            if _is_network_error(exc):
                raise CloudOfflineError("Unable to reach Google sign-in servers (offline).") from exc
            raise

    def _exchange_code(self, code: str, redirect_uri: str, verifier: str) -> str:
        """Exchange OAuth authorization code for tokens (guarded against concurrent sign_out)."""
        with self._auth_lock:
            start_epoch = self._auth_epoch
        form = {
            "client_id": self._client_id,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
        if self._client_secret:
            form["client_secret"] = self._client_secret
        payload = self._post_token_form(form)
        access_token = str(payload.get("access_token") or "")
        if not access_token:
            raise CloudAuthError("Google OAuth response did not include an access token.")
        expires_in = float(payload.get("expires_in") or 3600)
        existing = self._store.get_tokens(self.provider_id) or {}
        email = self._fetch_user_email(access_token) or str(existing.get("account_email") or "")
        refresh_tok = str(payload.get("refresh_token") or "").strip() or str(existing.get("refresh_token") or "").strip()
        stored = {
            "access_token": access_token,
            "refresh_token": refresh_tok,
            "expires_at": time.time() + expires_in,
            "account_email": email,
        }
        with self._auth_lock:
            if self._auth_epoch != start_epoch:
                raise CloudAuthError("Google Drive session was signed out during authorization.")
            self._store.set_tokens(self.provider_id, stored)
        return access_token

    def _refresh_access_token(self, refresh_token: str, *, existing: Dict[str, Any]) -> str:
        """Refresh access token (guarded against concurrent sign_out)."""
        with self._auth_lock:
            start_epoch = self._auth_epoch
        form = {
            "client_id": self._client_id,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
        if self._client_secret:
            form["client_secret"] = self._client_secret
        payload = self._post_token_form(form)
        access_token = str(payload.get("access_token") or "")
        if not access_token:
            raise CloudAuthError("Google token refresh failed.")
        expires_in = float(payload.get("expires_in") or 3600)
        updated = dict(existing)
        updated["access_token"] = access_token
        new_refresh = str(payload.get("refresh_token") or "").strip()
        if new_refresh:
            updated["refresh_token"] = new_refresh
        elif refresh_token and not str(updated.get("refresh_token") or "").strip():
            updated["refresh_token"] = refresh_token
        updated["expires_at"] = time.time() + expires_in
        if not updated.get("account_email"):
            updated["account_email"] = self._fetch_user_email(access_token)
        with self._auth_lock:
            if self._auth_epoch != start_epoch:
                raise CloudAuthError("Google Drive session was signed out during token refresh.")
            self._store.set_tokens(self.provider_id, updated)
        return access_token

    def _fetch_user_email(self, access_token: str) -> str:
        """Fetch signed-in user email via Drive about endpoint, falling back to userinfo."""
        headers = {"Authorization": f"Bearer {access_token}"}
        about_url = f"{_DRIVE_ABOUT_API}?fields={urllib.parse.quote('user(emailAddress)', safe='()')}"
        try:
            req = urllib.request.Request(about_url, headers=headers)
            with _https_urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                user_info = data.get("user") if isinstance(data, dict) else None
                if isinstance(user_info, dict):
                    email = str(user_info.get("emailAddress") or "").strip()
                    if email:
                        return email
        except Exception:
            pass
        try:
            req = urllib.request.Request(_USERINFO_ENDPOINT, headers=headers)
            with _https_urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict):
                    return str(data.get("email") or "").strip()
        except Exception:
            pass
        return ""

    # ------------------------------------------------------------------
    # File Selection (Google Picker via System Browser Loopback)
    # ------------------------------------------------------------------

    def pick_items(
        self,
        *,
        allow_folder_selection: bool = True,
        allow_multiple: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> List[CloudFileRef]:
        """Run Google's official 2026 Desktop OAuth Picker (trigger_onepick=true).

        Supports selecting individual CSV/Excel/Google Sheets files OR granting
        a folder so Lytrize can browse inside it natively in-app.
        """
        self._require_configured(need_picker=True)
        verifier, challenge = _pkce_pair()
        state = secrets.token_urlsafe(24)

        def _build_picker_auth_url(redirect_uri: str) -> str:
            params = {
                "client_id": self._client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(GOOGLE_SCOPES),
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "trigger_onepick": "true",
                "mimetypes": _PICKER_MIMETYPES,
            }
            if allow_folder_selection:
                params["allow_folder_selection"] = "true"
            if allow_multiple:
                params["allow_multiple"] = "true"
            return f"{_AUTH_ENDPOINT}?{urllib.parse.urlencode(params)}"

        cb = run_oauth_loopback(
            _build_picker_auth_url,
            expected_state=state,
            timeout=300.0,
            cancel_event=cancel_event,
        )
        token = self._exchange_code(cb["code"], cb["redirect_uri"], verifier)
        raw_ids = str(cb.get("picked_file_ids") or "").strip()
        picked_ids = [fid.strip() for fid in raw_ids.split(",") if fid.strip()]
        refs: List[CloudFileRef] = []
        for file_id in picked_ids:
            meta = self._get_file_metadata_raw(file_id, token)
            mime = str(meta.get("mimeType") or "")
            refs.append(
                CloudFileRef(
                    provider=self.provider_id,
                    file_id=file_id,
                    name=str(meta.get("name") or "google_drive_file"),
                    mime_type=mime,
                    size_bytes=int(meta.get("size") or 0),
                    modified_time=str(meta.get("modifiedTime") or ""),
                    md5_checksum=str(meta.get("md5Checksum") or ""),
                    web_url=str(meta.get("webViewLink") or ""),
                    exported_format="xlsx" if mime == GOOGLE_SHEET_MIME else "",
                    account_email=self.get_account_label(),
                )
            )
        return refs

    def pick_file(self, *, cancel_event: Optional[threading.Event] = None) -> Optional[CloudFileRef]:
        """Backward-compatible single-file picker helper."""
        refs = self.pick_items(allow_folder_selection=False, allow_multiple=False, cancel_event=cancel_event)
        return refs[0] if refs else None

    def list_authorized_items(
        self,
        *,
        folder_id: Optional[str] = None,
        _retried: bool = False,
    ) -> List[DriveItem]:
        """List Drive files & folders already authorized for Lytrize under ``drive.file``."""
        token = self.authenticate()
        if folder_id:
            if not re.fullmatch(r"[A-Za-z0-9_\-]{1,128}", str(folder_id)):
                raise CloudError("Invalid Google Drive folder_id format.")
            q = f"'{folder_id}' in parents and trashed = false"
        else:
            q = "trashed = false"
        params = urllib.parse.urlencode({
            "q": q,
            "fields": "files(id,name,mimeType,size,modifiedTime,md5Checksum,webViewLink)",
            "pageSize": "200",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "orderBy": "folder,name",
        })
        url = f"{_DRIVE_FILES_API}?{params}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with _https_urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            status, text, parsed = _parse_http_error(exc)
            if status == 401 and not _retried:
                self.authenticate(force_refresh=True)
                return self.list_authorized_items(folder_id=folder_id, _retried=True)
            if status == 429:
                retry_after = _parse_retry_after_seconds(exc.headers.get("Retry-After"), 60.0)
                raise CloudRateLimitError("Google Drive rate limit reached.", retry_after=retry_after) from exc
            msg = (parsed.get("error") or {}).get("message") if isinstance(parsed.get("error"), dict) else text[:200]
            raise CloudError(f"Google Drive list error ({status}): {msg}") from exc
        except Exception as exc:
            if _is_network_error(exc):
                raise CloudOfflineError("Cannot reach Google Drive (offline).") from exc
            raise

        items: List[DriveItem] = []
        for f in data.get("files") or []:
            mime = str(f.get("mimeType") or "")
            name = str(f.get("name") or "")
            is_folder = mime == GOOGLE_FOLDER_MIME
            if not is_folder and mime != GOOGLE_SHEET_MIME:
                if pathlib.Path(name).suffix.lower() not in _SUPPORTED_DRIVE_EXTS:
                    continue
            items.append(
                DriveItem(
                    item_id=str(f.get("id") or ""),
                    name=name,
                    is_folder=is_folder,
                    mime_type=mime,
                    size_bytes=int(f.get("size") or 0),
                    modified_time=str(f.get("modifiedTime") or ""),
                    md5_checksum=str(f.get("md5Checksum") or ""),
                    web_url=str(f.get("webViewLink") or ""),
                )
            )
        items.sort(key=lambda x: (0 if x.is_folder else 1, x.name.lower()))
        return items

    def item_to_cloud_ref(self, item: DriveItem) -> CloudFileRef:
        """Perform item to cloud ref."""
        return CloudFileRef(
            provider=self.provider_id,
            file_id=item.item_id,
            name=item.name,
            mime_type=item.mime_type,
            size_bytes=item.size_bytes,
            modified_time=item.modified_time,
            md5_checksum=item.md5_checksum,
            web_url=item.web_url,
            exported_format="xlsx" if item.mime_type == GOOGLE_SHEET_MIME else "",
            account_email=self.get_account_label(),
        )

    # ------------------------------------------------------------------
    # Metadata Probe & Streaming Download
    # ------------------------------------------------------------------

    def _get_file_metadata_raw(
        self, file_id: str, token: str, *, interactive: bool = True, _retried: bool = False
    ) -> Dict[str, Any]:
        """Return file metadata raw."""
        fields = "id,name,mimeType,modifiedTime,md5Checksum,size,webViewLink"
        url = f"{_DRIVE_FILES_API}/{urllib.parse.quote(file_id, safe='')}?fields={urllib.parse.quote(fields, safe=',')}&supportsAllDrives=true"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with _https_urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            status, text, parsed = _parse_http_error(exc)
            if status == 401 and not _retried:
                new_tok = self.authenticate(force_refresh=True, interactive=interactive)
                return self._get_file_metadata_raw(file_id, new_tok, interactive=interactive, _retried=True)
            if status == 429:
                retry_after = _parse_retry_after_seconds(exc.headers.get("Retry-After"), 60.0)
                raise CloudRateLimitError("Google Drive rate limit reached.", retry_after=retry_after) from exc
            if status == 404:
                raise CloudError(
                    "Google Drive file not found or access was revoked. "
                    "Re-select the file using Import → Google Drive."
                ) from exc
            msg = (parsed.get("error") or {}).get("message") if isinstance(parsed.get("error"), dict) else text[:200]
            raise CloudError(f"Google Drive metadata error ({status}): {msg}") from exc
        except Exception as exc:
            if _is_network_error(exc):
                raise CloudOfflineError("Cannot reach Google Drive (offline).") from exc
            raise

    def check_metadata(self, file_ref: CloudFileRef, *, interactive: bool = True) -> RemoteChangeResult:
        """Check metadata."""
        token = self.authenticate(interactive=interactive)
        meta = self._get_file_metadata_raw(file_ref.file_id, token, interactive=interactive)
        new_mod = str(meta.get("modifiedTime") or "")
        new_md5 = str(meta.get("md5Checksum") or "")
        new_size = int(meta.get("size") or 0)
        new_name = str(meta.get("name") or file_ref.name)
        new_mime = str(meta.get("mimeType") or file_ref.mime_type)

        if new_md5 and file_ref.md5_checksum:
            changed = new_md5 != file_ref.md5_checksum
        elif new_mod and file_ref.modified_time:
            changed = new_mod != file_ref.modified_time
        else:
            changed = True

        return RemoteChangeResult(
            changed=changed,
            not_modified=not changed,
            modified_time=new_mod,
            md5_checksum=new_md5,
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
        token = self.authenticate(interactive=interactive, cancel_event=cancel_event)
        cache_dir = get_cloud_cache_dir(self.provider_id)

        if file_ref.is_google_sheet:
            ext = ".xlsx"
            url = (
                f"{_DRIVE_FILES_API}/{urllib.parse.quote(file_ref.file_id, safe='')}/export"
                f"?mimeType={urllib.parse.quote(XLSX_MIME, safe='')}"
            )
        else:
            suffix = pathlib.Path(file_ref.name or "").suffix.lower()
            ext = suffix if suffix in (".csv", ".xlsx", ".xls", ".parquet", ".pq", ".tsv") else ".csv"
            url = (
                f"{_DRIVE_FILES_API}/{urllib.parse.quote(file_ref.file_id, safe='')}"
                f"?alt=media&supportsAllDrives=true"
            )

        safe_id = "".join(ch for ch in file_ref.file_id if ch.isalnum() or ch in ("_", "-")) or "file"
        dest_path = cache_dir / f"{safe_id}{ext}"
        part_path = cache_dir / f"{safe_id}.{secrets.token_hex(4)}.part"

        max_bytes = _max_download_bytes()
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with _DOWNLOAD_OPENER.open(req, timeout=120) as resp:
                total = int(resp.headers.get("Content-Length") or file_ref.size_bytes or 0)
                if total > max_bytes:
                    limit_mb = max(1, max_bytes // (1024 * 1024))
                    raise CloudError(
                        f"Google Drive file exceeds the {limit_mb} MB download safety limit "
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
                                f"Google Drive download aborted: exceeded the {limit_mb} MB safety limit "
                                "(set LYTRIZE_MAX_CLOUD_DOWNLOAD_MB to adjust)."
                            )
                        fh.write(chunk)
                        if progress_cb is not None:
                            progress_cb(downloaded, total)
            os.replace(part_path, dest_path)
            file_ref.local_cache_path = str(dest_path)
            if file_ref.is_google_sheet:
                file_ref.exported_format = "xlsx"
            return dest_path
        except urllib.error.HTTPError as exc:
            self._safe_unlink(part_path)
            status, text, parsed = _parse_http_error(exc)
            if status == 401 and not _retried:
                self.authenticate(force_refresh=True, interactive=interactive, cancel_event=cancel_event)
                return self.download_to_cache(
                    file_ref,
                    interactive=interactive,
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                    _retried=True,
                )
            if status == 429:
                retry_after = _parse_retry_after_seconds(exc.headers.get("Retry-After"), 60.0)
                raise CloudRateLimitError("Google Drive rate limit reached.", retry_after=retry_after) from exc
            if status == 403 and "exportSizeLimitExceeded" in text:
                raise CloudExportLimitError(
                    "This Google Sheet exceeds Google Drive's 10 MB direct export limit. "
                    "Export it as CSV/XLSX from Google Sheets or split it into smaller sheets."
                ) from exc
            msg = (parsed.get("error") or {}).get("message") if isinstance(parsed.get("error"), dict) else text[:200]
            raise CloudError(f"Google Drive download failed ({status}): {msg}") from exc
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
