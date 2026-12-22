"""Local encrypted token storage inside Lytrize's own system data folder.

Design constraints:
- ZERO OS keyring / KDE KWallet / GNOME Keyring / D-Bus Secret Service dependency.
- Tokens live alongside ``lytrize.db`` in ``<lytrize_data_dir>/cloud/tokens.enc``.
- Encrypted at rest with a per-installation 256-bit random key in
  ``<lytrize_data_dir>/cloud/.key`` (mode 0600 on POSIX).
- Uses AES-256-GCM when ``cryptography`` is available, with a zero-dependency
  authenticated SHA-256-CTR + HMAC-SHA256 fallback so Lytrize works cleanly
  in any minimal Python 3.11+ environment.
- Never included in ``.lybackup`` session exports.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import pathlib
import secrets
import tempfile
import threading
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

_STORE_LOCK = threading.RLock()


def get_lytrize_system_dir() -> pathlib.Path:
    """Return Lytrize's local system data directory (same parent as lytrize.db)."""
    env_db = os.environ.get("LYTRIZE_DB_PATH")
    if env_db:
        base = pathlib.Path(env_db).expanduser().resolve().parent
        try:
            base.mkdir(parents=True, exist_ok=True)
            _chmod_owner_only(base, is_dir=True)
            return base
        except OSError:
            pass
    try:
        from modules.runtime_paths import app_data_dir
        return app_data_dir()
    except Exception:
        uid_tag = f"_{os.getuid()}" if hasattr(os, "getuid") else ""
        fallback = pathlib.Path(tempfile.gettempdir()) / f"lytrize{uid_tag}"
        fallback.mkdir(parents=True, exist_ok=True)
        _chmod_owner_only(fallback, is_dir=True)
        return fallback


def get_cloud_dir(base_dir: Optional[pathlib.Path] = None) -> pathlib.Path:
    """Return ``<lytrize_system_dir>/cloud`` with owner-only permissions on POSIX."""
    root = pathlib.Path(base_dir) if base_dir is not None else (get_lytrize_system_dir() / "cloud")
    root.mkdir(parents=True, exist_ok=True)
    _chmod_owner_only(root, is_dir=True)
    return root


def get_cloud_cache_dir(provider: str, base_dir: Optional[pathlib.Path] = None) -> pathlib.Path:
    """Return local cache directory for streamed cloud files."""
    safe_prov = "".join(ch for ch in str(provider or "cloud") if ch.isalnum() or ch in ("_", "-")) or "cloud"
    cache_dir = get_cloud_dir(base_dir) / "cache" / safe_prov
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def _chmod_owner_only(path: pathlib.Path, *, is_dir: bool = False) -> None:
    """Perform chmod owner only."""
    if os.name == "posix":
        try:
            os.chmod(path, 0o700 if is_dir else 0o600)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Windows DPAPI Key Wrapping (zero dependencies, zero UI popups)
# ---------------------------------------------------------------------------

_DPAPI_PREFIX = b"dpapi:"
_DPAPI_ENTROPY = b"lytrize-cloud-token-key-v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


def _dpapi_protect(data: bytes) -> Optional[bytes]:
    """Wrap ``data`` with Windows DPAPI (current-user scope), or return None off Windows."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(DATA_BLOB),
            wintypes.LPCWSTR,
            ctypes.POINTER(DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(DATA_BLOB),
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        in_buf = ctypes.create_string_buffer(data, len(data))
        in_blob = DATA_BLOB(len(data), in_buf)
        ent_buf = ctypes.create_string_buffer(_DPAPI_ENTROPY, len(_DPAPI_ENTROPY))
        ent_blob = DATA_BLOB(len(_DPAPI_ENTROPY), ent_buf)
        out_blob = DATA_BLOB()
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "LytrizeCloudKey",
            ctypes.byref(ent_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))
    except Exception as exc:
        log.debug("Windows DPAPI protect unavailable (%s); falling back to raw key file.", exc)
        return None


def _dpapi_unprotect(data: bytes) -> Optional[bytes]:
    """Unwrap Windows DPAPI-protected bytes, or return None on failure."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(DATA_BLOB),
            ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(DATA_BLOB),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        in_buf = ctypes.create_string_buffer(data, len(data))
        in_blob = DATA_BLOB(len(data), in_buf)
        ent_buf = ctypes.create_string_buffer(_DPAPI_ENTROPY, len(_DPAPI_ENTROPY))
        ent_blob = DATA_BLOB(len(_DPAPI_ENTROPY), ent_buf)
        out_blob = DATA_BLOB()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))
    except Exception as exc:
        log.warning("Windows DPAPI unprotect failed (%s).", exc)
        return None


# ---------------------------------------------------------------------------
# Authenticated Encryption Helpers (AES-256-GCM preferred, stdlib fallback)
# ---------------------------------------------------------------------------

def _sha256_ctr_xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    """Pure-stdlib SHA-256 CTR keystream XOR (used only if cryptography is absent)."""
    out = bytearray(len(data))
    counter = 0
    pos = 0
    n = len(data)
    while pos < n:
        block = hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest()
        chunk_len = min(32, n - pos)
        for i in range(chunk_len):
            out[pos + i] = data[pos + i] ^ block[i]
        pos += chunk_len
        counter += 1
    return bytes(out)


def _encrypt_bytes(key: bytes, plaintext: bytes) -> bytes:
    """Perform encrypt bytes."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore

        nonce = secrets.token_bytes(12)
        ct = AESGCM(key).encrypt(nonce, plaintext, b"lytrize-cloud-v1")
        return b"v1:aesgcm:" + base64.b64encode(nonce + ct)
    except ImportError:
        enc_key = hashlib.sha256(key + b":enc").digest()
        mac_key = hashlib.sha256(key + b":mac").digest()
        nonce = secrets.token_bytes(16)
        ct = _sha256_ctr_xor(enc_key, nonce, plaintext)
        tag = hmac.new(mac_key, b"v1:hmacctr:" + nonce + ct, hashlib.sha256).digest()
        return b"v1:hmacctr:" + base64.b64encode(nonce + tag + ct)


def _decrypt_bytes(key: bytes, blob: bytes) -> bytes:
    """Perform decrypt bytes."""
    if blob.startswith(b"v1:aesgcm:"):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore

        raw = base64.b64decode(blob[len(b"v1:aesgcm:"):])
        nonce, ct = raw[:12], raw[12:]
        return AESGCM(key).decrypt(nonce, ct, b"lytrize-cloud-v1")
    if blob.startswith(b"v1:hmacctr:"):
        raw = base64.b64decode(blob[len(b"v1:hmacctr:"):])
        nonce, tag, ct = raw[:16], raw[16:48], raw[48:]
        enc_key = hashlib.sha256(key + b":enc").digest()
        mac_key = hashlib.sha256(key + b":mac").digest()
        expected = hmac.new(mac_key, b"v1:hmacctr:" + nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise ValueError("Token store integrity check failed")
        return _sha256_ctr_xor(enc_key, nonce, ct)
    raise ValueError("Unsupported token store format")


class LocalTokenStore:
    """Thread-safe local encrypted OAuth token store inside Lytrize's system folder."""

    def __init__(self, base_dir: Optional[pathlib.Path] = None) -> None:
        """Initialize the instance and its state."""
        self._dir = get_cloud_dir(base_dir)
        self._key_path = self._dir / ".key"
        self._store_path = self._dir / "tokens.enc"

    @staticmethod
    def _write_owner_only_bytes(path: Path, payload: bytes) -> None:
        """Create and write *path* with mode 0600 on POSIX (avoiding umask window)."""
        if os.name == "posix":
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(str(path), flags, 0o600)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(payload)
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
        else:
            path.write_bytes(payload)
        _chmod_owner_only(path)

    def _write_key_file(self, key: bytes) -> None:
        """Persist the 32-byte key atomically (DPAPI-wrapped on Windows, 0600 on POSIX)."""
        payload = key
        protected = _dpapi_protect(key)
        if protected is not None:
            payload = _DPAPI_PREFIX + protected
        tmp = self._dir / f".key.{secrets.token_hex(6)}.tmp"
        self._write_owner_only_bytes(tmp, payload)
        os.replace(tmp, self._key_path)
        _chmod_owner_only(self._key_path)

    def _load_or_create_key(self) -> bytes:
        """Load or create key (supports DPAPI-wrapped Windows keys and 32-byte POSIX keys)."""
        if self._key_path.is_file():
            raw = self._key_path.read_bytes()
            if raw.startswith(_DPAPI_PREFIX):
                unwrapped = _dpapi_unprotect(raw[len(_DPAPI_PREFIX):])
                if unwrapped is not None and len(unwrapped) == 32:
                    return unwrapped
                log.warning("Could not unwrap DPAPI-protected cloud key; preserving .key and backing up to .key.bak.")
                try:
                    bak = self._key_path.with_suffix(self._key_path.suffix + ".bak")
                    if not bak.exists():
                        bak.write_bytes(raw)
                        _chmod_owner_only(bak)
                except OSError:
                    pass
                raise RuntimeError(
                    "Could not unwrap DPAPI-protected cloud token key; refusing to overwrite existing key."
                )
            elif len(raw) == 32:
                # Transparently upgrade legacy raw Windows .key files to DPAPI protection.
                if os.name == "nt":
                    try:
                        self._write_key_file(raw)
                    except OSError:
                        pass
                return raw
        key = secrets.token_bytes(32)
        self._write_key_file(key)
        return key

    def _read_all(self, *, strict: bool = False) -> Dict[str, Dict[str, Any]]:
        """Read all stored provider tokens. When strict=True, propagate errors so writes never clobber existing tokens."""
        if not self._store_path.is_file():
            return {}
        try:
            key = self._load_or_create_key()
            pt = _decrypt_bytes(key, self._store_path.read_bytes())
            data = json.loads(pt.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            if strict:
                raise RuntimeError(f"Could not decrypt local cloud token store: {exc}") from exc
            log.warning("Could not read local cloud token store (%s); treating as empty.", exc)
            return {}

    def _write_all(self, data: Dict[str, Dict[str, Any]]) -> None:
        """Write all."""
        key = self._load_or_create_key()
        pt = json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")
        blob = _encrypt_bytes(key, pt)
        tmp = self._dir / f"tokens.{secrets.token_hex(6)}.tmp"
        self._write_owner_only_bytes(tmp, blob)
        os.replace(tmp, self._store_path)
        _chmod_owner_only(self._store_path)

    def get_tokens(self, provider: str) -> Optional[Dict[str, Any]]:
        """Return tokens."""
        with _STORE_LOCK:
            data = self._read_all()
            entry = data.get(str(provider))
            return dict(entry) if isinstance(entry, dict) else None

    def set_tokens(self, provider: str, tokens: Dict[str, Any]) -> None:
        """Set tokens."""
        with _STORE_LOCK:
            data = self._read_all(strict=True)
            data[str(provider)] = dict(tokens)
            self._write_all(data)

    def delete_tokens(self, provider: str) -> None:
        """Delete tokens."""
        with _STORE_LOCK:
            data = self._read_all()
            if str(provider) in data:
                del data[str(provider)]
                self._write_all(data)

    def list_providers(self) -> List[str]:
        """List providers."""
        with _STORE_LOCK:
            return sorted(self._read_all().keys())
