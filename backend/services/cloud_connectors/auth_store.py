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
    else:
        base = pathlib.Path.home() / ".local" / "share" / "lytrize"
    try:
        base.mkdir(parents=True, exist_ok=True)
        return base
    except OSError:
        fallback = pathlib.Path(tempfile.gettempdir()) / "lytrize"
        fallback.mkdir(parents=True, exist_ok=True)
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
    except Exception:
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

    def _load_or_create_key(self) -> bytes:
        """Load or create key."""
        if self._key_path.is_file():
            raw = self._key_path.read_bytes()
            if len(raw) == 32:
                return raw
        key = secrets.token_bytes(32)
        tmp = self._dir / f".key.{secrets.token_hex(6)}.tmp"
        tmp.write_bytes(key)
        _chmod_owner_only(tmp)
        os.replace(tmp, self._key_path)
        _chmod_owner_only(self._key_path)
        return key

    def _read_all(self) -> Dict[str, Dict[str, Any]]:
        """Read all."""
        if not self._store_path.is_file():
            return {}
        try:
            key = self._load_or_create_key()
            pt = _decrypt_bytes(key, self._store_path.read_bytes())
            data = json.loads(pt.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            log.warning("Could not read local cloud token store (%s); treating as empty.", exc)
            return {}

    def _write_all(self, data: Dict[str, Dict[str, Any]]) -> None:
        """Write all."""
        key = self._load_or_create_key()
        pt = json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")
        blob = _encrypt_bytes(key, pt)
        tmp = self._dir / f"tokens.{secrets.token_hex(6)}.tmp"
        tmp.write_bytes(blob)
        _chmod_owner_only(tmp)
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
            data = self._read_all()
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
