"""services/session_bundle.py -- Persist a session as a whole, self-contained bundle.

The bug this replaces
---------------------
"Saving a session" only wrote ``charts_json`` (Plotly figures) + styling +
geometry. It never wrote the DataFrame the charts came from, and never the
slicer definitions. The consequence, exactly as reported: a session saved and
reopened (after the app is closed) shows figures that can no longer be
filtered or re-derived -- the slicers are dead because there is no data behind
them, and the board reads as broken/empty. The rows survive in the DB, but the
*package* the user built does not.

The design
----------
A session now references three extra columns on its row:

* ``dataset_hash`` / ``dataset_uri`` -- the DataFrame, stored ONCE as a
  content-addressed Parquet file beside the database. Content-addressed means
  two sessions over the same dataset share one file, and a re-save with
  unchanged data is a no-op rather than a second copy. Parquet (not inline
  JSON) because a 1.3M-row frame is ~100 MB as JSON and a few MB as Parquet,
  and it must never bloat the SQLite row.
* ``slicers_json`` -- the slicer definitions, so they come back live.

The charts keep their stored figures as a fast first paint; on open the bundle
also reloads the DataFrame and re-derives the figures from it, so a reopened
board behaves like the live one (filters work, charts regenerate).

Every function here is best-effort and never raises into a caller: a bundle
that cannot be written still saves the session (the old behaviour), and one
that cannot be read still opens the stored figures. Losing the bundle degrades
a feature; losing the save would lose the user's work.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Optional

import pandas as pd

log = logging.getLogger(__name__)

# Parquet files live in a ``datasets`` directory next to the database file, so
# the whole Lytrize store stays under one root the user can back up as a unit.
_SUBDIR = "datasets"


def _bundle_dir() -> Path:
    """Perform bundle dir."""
    from modules.database import DB_PATH
    root = Path(DB_PATH).resolve().parent / _SUBDIR
    root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
    return root


def _frame_hash(df: pd.DataFrame) -> str:
    """A stable content hash for *df*.

    Uses shape + dtypes + a hash of a bounded sample of values, NOT the whole
    frame: hashing 1.3M rows on every save is the exact UI-thread stall this
    bundle must avoid. Two edits to the same dataset will almost always differ
    in shape, columns or an early sample, so this is a reliable change-detector
    without being a cryptographic digest of every cell.
    """
    try:
        sample = df.head(2000)
        payload = repr(sample.to_dict("list")).encode("utf-8", "replace")
        h = hashlib.sha1(payload).hexdigest()
        return f"{len(df)}x{df.shape[1]}:{h[:16]}"
    except Exception as exc:  # pragma: no cover - defensive
        log.debug("session_bundle: hash failed, falling back to shape: %s", exc)
        return f"{len(df)}x{df.shape[1]}"


# 2d: identity -> already-computed content hash.
#
# Saving an UNCHANGED board re-wrote the Parquet artifact and re-read it end to
# end to SHA-256 it, on the UI thread, for a file whose name is its own hash.
# The frame object is immutable here (Polars frames are not mutated in place;
# every transform produces a new one), so (id(frame), height, width) is a safe
# identity for "this exact content was already hashed this session".
#
# Deliberately bounded to one entry: it exists to make the common repeated-save
# case free, not to be a general cache.
import threading as _threading
import weakref as _weakref

_LAST_SAVE_LOCK = _threading.Lock()
_LAST_SAVE: dict = {"key": None, "ref": None, "digest": "", "uri": ""}


def _save_memo_key(frame, kind: str) -> tuple:
    """Save memo key."""
    try:
        shape = getattr(frame, "shape", None)
        if shape is None:
            shape = (getattr(frame, "height", -1), len(getattr(frame, "columns", ())))
        return (kind, id(frame), int(shape[0]), int(shape[1]))
    except Exception:
        return (kind, id(frame), -1, -1)


def _last_save_lookup(frame, key: tuple, root: Path) -> Optional[tuple[str, str]]:
    """Return cached (digest, uri) only if the exact weakref-tracked object is still alive."""
    with _LAST_SAVE_LOCK:
        if _LAST_SAVE.get("key") != key or not _LAST_SAVE.get("uri"):
            return None
        ref = _LAST_SAVE.get("ref")
        if ref is None or ref() is not frame:
            return None
        digest = _LAST_SAVE["digest"]
        uri = _LAST_SAVE["uri"]
    if (root / uri).exists():
        return digest, uri
    return None


def _last_save_store(frame, key: tuple, digest: str, uri: str) -> None:
    """Record the last saved object via weakref so GC + id() reuse can never collide."""
    try:
        ref = _weakref.ref(frame)
    except TypeError:
        ref = None
    with _LAST_SAVE_LOCK:
        _LAST_SAVE.update({"key": key, "ref": ref, "digest": digest, "uri": uri})


def save_dataset(df: Optional[pd.DataFrame]) -> tuple[str, str]:
    """Persist *df* as content-addressed Parquet; return ``(hash, uri)``.

    ``uri`` is the file name relative to the bundle dir (portable if the store
    moves), or ``""`` on any failure -- the caller stores an empty uri and the
    session simply reopens without a live dataset, which is the pre-bundle
    behaviour, not a crash.
    """
    if df is None:
        return "", ""
    # A Polars dataset can be persisted without converting the complete frame
    # through pandas. Keep the established pandas route as the default for
    # existing sessions while the upload/session cutover is staged.
    try:
        from services.polars_engine import PolarsDataset
    except Exception:  # pragma: no cover - optional migration dependency
        PolarsDataset = ()
    if isinstance(df, PolarsDataset):
        return save_polars_dataset(df)
    try:
        import polars as pl  # the desktop bridge hands down pl.DataFrame
    except Exception:
        pl = None
    if pl is not None and isinstance(df, pl.DataFrame):
        # Same content-addressing as the lazy path: write once, hash the
        # artifact, store under its digest. Dedups repeat saves of an
        # unchanged board without ever routing through pandas.
        try:
            if df.height == 0:
                return "", ""
            # 2d: unchanged frame already hashed this session -> no write, no
            # hash. This is the common "save, tweak a chart, save again" case.
            key = _save_memo_key(df, "eager")
            hit = _last_save_lookup(df, key, _bundle_dir())
            if hit is not None:
                log.debug("session_bundle: dataset unchanged, reusing %s", hit[1])
                return hit
            root = _bundle_dir()
            import uuid as _uuid
            tmp = root / f".eager-{os.getpid()}-{_uuid.uuid4().hex[:10]}.parquet.tmp"
            df.write_parquet(tmp)
            digest = hashlib.sha256()
            with tmp.open("rb") as saved:
                for chunk in iter(lambda: saved.read(1024 * 1024), b""):
                    digest.update(chunk)
            frame_hash = digest.hexdigest()
            uri = f"{frame_hash}.parquet"
            target = root / uri
            if target.exists():
                tmp.unlink(missing_ok=True)
            else:
                if os.name == "posix":
                    try:
                        os.chmod(tmp, 0o600)
                    except OSError:
                        pass
                tmp.replace(target)
            _last_save_store(df, key, frame_hash, uri)
            return frame_hash, uri
        except Exception as exc:
            log.warning("session_bundle: could not persist Polars dataset: %s", exc)
            return "", ""
    try:
        if len(df) == 0:
            return "", ""
        import uuid as _uuid
        root = _bundle_dir()
        tmp = root / f".pandas-{os.getpid()}-{_uuid.uuid4().hex[:10]}.parquet.tmp"
        df.to_parquet(tmp, index=False)
        digest = hashlib.sha256()
        with tmp.open("rb") as saved:
            for chunk in iter(lambda: saved.read(1024 * 1024), b""):
                digest.update(chunk)
        frame_hash = digest.hexdigest()
        uri = f"{frame_hash}.parquet"
        path = root / uri
        if path.exists():
            tmp.unlink(missing_ok=True)
        else:
            if os.name == "posix":
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
            tmp.replace(path)
        return frame_hash, uri
    except Exception as exc:
        log.warning("session_bundle: could not persist dataset: %s", exc)
        return "", ""


def save_polars_dataset(dataset) -> tuple[str, str]:
    """Persist a lazy Polars dataset as content-addressed Parquet.

    The lazy query writes directly to a temporary Parquet file. Hashing the
    resulting artifact gives the stored snapshot an identity based on the
    actual rows (including transformed/filter state), rather than only on the
    original CSV source revision.
    """
    if dataset is None:
        return "", ""
    temporary = None
    try:
        from services.polars_engine import PolarsDataset
        if not isinstance(dataset, PolarsDataset):
            return "", ""
        root = _bundle_dir()
        # 2d: a lazy dataset carries a revision; an unchanged (source,
        # revision) pair means the artifact is byte-identical, so reuse the
        # digest instead of re-sinking and re-hashing the file.
        key = _save_memo_key(dataset, f"lazy:{dataset.source}:{dataset.revision}")
        hit = _last_save_lookup(dataset, key, root)
        if hit is not None:
            log.debug("session_bundle: dataset unchanged, reusing %s", hit[1])
            return hit
        import uuid as _uuid
        temporary = root / (
            f".polars-{os.getpid()}-{_uuid.uuid4().hex[:10]}.parquet.tmp"
        )
        dataset.frame.sink_parquet(temporary)
        digest = hashlib.sha256()
        with temporary.open("rb") as saved:
            for chunk in iter(lambda: saved.read(1024 * 1024), b""):
                digest.update(chunk)
        frame_hash = digest.hexdigest()
        uri = f"{frame_hash}.parquet"
        target = root / uri
        if target.exists():
            temporary.unlink(missing_ok=True)
        else:
            if os.name == "posix":
                try:
                    os.chmod(temporary, 0o600)
                except OSError:
                    pass
            temporary.replace(target)
        _last_save_store(dataset, key, frame_hash, uri)
        return frame_hash, uri
    except Exception as exc:
        log.warning("session_bundle: could not persist Polars dataset: %s", exc)
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        return "", ""


def load_dataset(uri: str) -> Optional[pd.DataFrame]:
    """Load the Parquet dataset *uri* refers to, or None if unavailable."""
    if not uri:
        return None
    try:
        path = _bundle_dir() / Path(uri).name  # name only: no path escape
        if not path.exists():
            return None
        return pd.read_parquet(path)
    except Exception as exc:
        log.warning("session_bundle: could not load dataset %r: %s", uri, exc)
        return None


def load_frame(uri: str):
    """Load *uri* as an eager Polars DataFrame, or None.

    This is what the UI restore path needs: ``session_bundle`` used to hand
    back a PANDAS frame from :func:`load_dataset`, which was then pushed into
    ``bridge.set_df()`` -- whose consumers are written for Polars and call
    ``.height``. That raised

        AttributeError: 'DataFrame' object has no attribute 'height'

    on every reopen of a saved session, which aborted the restore half-way (so
    the board came back with charts but no live data). The portable snapshot is
    already Parquet, so read it with Polars and never materialise pandas.
    """
    dataset = load_polars_dataset(uri)
    if dataset is None:
        return None
    try:
        frame = dataset.frame
        if hasattr(frame, "collect"):
            frame = frame.collect()
        return frame
    except Exception as exc:
        log.warning("session_bundle: could not collect dataset %r: %s", uri, exc)
        return None


def load_polars_dataset(uri: str):
    """Load a portable Parquet snapshot as a lazy Polars dataset.

    :func:`load_frame` collects it for the UI restore path; :func:`load_dataset`
    remains only for the pandas callers that genuinely still need it.
    """
    if not uri:
        return None
    try:
        import polars as pl
        from services.polars_engine import PolarsDataset, ROW_ID
        path = _bundle_dir() / Path(uri).name
        if not path.is_file():
            return None
        lazy = pl.scan_parquet(path)
        schema = lazy.collect_schema()
        row_id = ROW_ID
        names = set(schema.names())
        if ROW_ID not in names:
            lazy = lazy.with_row_index(row_id, offset=0)
        digest = hashlib.sha256()
        with path.open("rb") as saved:
            for chunk in iter(lambda: saved.read(1024 * 1024), b""):
                digest.update(chunk)
        return PolarsDataset(lazy, str(path), digest.hexdigest(), row_id)
    except Exception as exc:
        log.warning("session_bundle: could not load Polars dataset %r: %s", uri, exc)
        return None
