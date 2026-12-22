"""backend/services/data_engine.py -- High-performance offline data engine.

Combines:
- **Rust ``fastexcel`` (calamine)** for zero-copy, multi-threaded-free fast
  ``.xlsx``/``.xlsm``/``.xlsb``/``.xls`` inspection & Arrow/Polars loading.
- **Polars** (``LazyFrame``, Parquet/Arrow IPC, streaming ``sink_parquet``)
  for columnar transforms, projections, and single-pass chart queries.
- **Embedded DuckDB** for out-of-core analytical SQL pushdown (``GROUP BY``,
  ``ROLLUP`` hierarchies, multi-CSV ``UNION ALL BY NAME``, star-schema joins,
  and dashboard slicer pushdown with automatic temp-disk spill).

All helpers degrade gracefully to existing Polars/openpyxl paths if an optional
accelerator encounters an unsupported legacy file quirk.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

import polars as pl

log = logging.getLogger(__name__)

def _private_work_parquet_dir() -> Path:
    try:
        from modules.runtime_paths import app_cache_dir
        base = app_cache_dir() / "work_parquet"
    except Exception:
        uid_tag = f"_{os.getuid()}" if hasattr(os, "getuid") else ""
        base = Path(tempfile.gettempdir()) / f"lytrize_work_parquet{uid_tag}"
    try:
        base.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(base, 0o700)
    except OSError:
        pass
    return base


_WORK_PARQUET_DIR = _private_work_parquet_dir()
_PARQUET_STREAM_THRESHOLD_BYTES = 150 * 1024 * 1024  # 150 MiB CSVs spill to Parquet
_MAX_WORK_PARQUET_FILES = 6


def fastexcel_available() -> bool:
    """Perform fastexcel available."""
    try:
        import fastexcel  # noqa: F401
        return True
    except Exception:
        return False


def duckdb_available() -> bool:
    """Perform duckdb available."""
    try:
        import duckdb  # noqa: F401
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Rust Excel Accelerator (fastexcel / calamine)
# ---------------------------------------------------------------------------

def _fastexcel_reader(source: Any):
    """Perform fastexcel reader."""
    import fastexcel

    if isinstance(source, (str, Path)):
        return fastexcel.read_excel(str(Path(source).expanduser().resolve()))
    if hasattr(source, "seek"):
        source.seek(0)
    raw = source.read() if hasattr(source, "read") else bytes(source)
    return fastexcel.read_excel(raw)


def excel_sheet_names(source: Any) -> list[str]:
    """Return workbook sheet names via Rust calamine without parsing rows."""
    try:
        return list(_fastexcel_reader(source).sheet_names)
    except Exception:
        log.debug("fastexcel sheet_names fallback to pandas/openpyxl", exc_info=True)
    import pandas as pd
    if hasattr(source, "seek"):
        source.seek(0)
    with pd.ExcelFile(source) as xl:
        return list(xl.sheet_names)


def excel_sheet_columns(source: Any, sheet_name: Any = 0) -> list[str]:
    """Return a sheet's header column names without loading its row data."""
    try:
        sheet = _fastexcel_reader(source).load_sheet(sheet_name, n_rows=0)
        return [str(col.name) for col in sheet.available_columns()]
    except Exception:
        log.debug("fastexcel sheet_columns fallback to pandas nrows=0", exc_info=True)
    import pandas as pd
    if hasattr(source, "seek"):
        source.seek(0)
    head = pd.read_excel(source, sheet_name=sheet_name, nrows=0)
    return [str(c) for c in head.columns]


def read_excel_fast(
    source: Any,
    sheet_name: Any = 0,
    *,
    n_rows: Optional[int] = None,
    columns: Optional[list[str] | list[int]] = None,
) -> pl.DataFrame:
    """Read an Excel sheet directly to a Polars DataFrame via Rust calamine."""
    try:
        reader = _fastexcel_reader(source)
        kwargs: dict[str, Any] = {}
        if n_rows is not None:
            kwargs["n_rows"] = int(n_rows)
        if columns is not None:
            kwargs["use_columns"] = list(columns)
        sheet = reader.load_sheet(sheet_name, **kwargs)
        df = sheet.to_polars()
        # Normalize datetime/duration precision quirks cleanly when empty
        return df
    except Exception:
        log.debug("fastexcel load_sheet failed; falling back to pandas/openpyxl",
                  exc_info=True)

    import pandas as pd
    if hasattr(source, "seek"):
        source.seek(0)
    pd_kwargs: dict[str, Any] = {"sheet_name": sheet_name}
    if n_rows is not None:
        pd_kwargs["nrows"] = int(n_rows)
    if columns is not None:
        pd_kwargs["usecols"] = list(columns)
    pdf = pd.read_excel(source, **pd_kwargs)
    return pl.from_pandas(pdf)


# ---------------------------------------------------------------------------
# Embedded DuckDB Engine (Zero-Copy Arrow / Polars + Disk Spill)
# ---------------------------------------------------------------------------

def _safe_ident(name: str) -> str:
    """Perform safe ident."""
    return '"' + str(name).replace('"', '""') + '"'


def _default_duckdb_memory_limit() -> str:
    """Compute a safe DuckDB memory ceiling (<=1024MB on 8 GB RAM systems)."""
    try:
        if hasattr(os, "sysconf") and "SC_PAGE_SIZE" in os.sysconf_names and "SC_PHYS_PAGES" in os.sysconf_names:
            total_mb = (os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) // (1024 * 1024)
            if total_mb <= 9216:
                return f"{max(512, min(1024, int(total_mb * 0.14)))}MB"
            return f"{min(2048, int(total_mb * 0.18))}MB"
    except Exception:
        pass
    return "1024MB"


@contextmanager
def duckdb_connection(
    *,
    memory_limit: Optional[str] = None,
    temp_dir: Optional[Path] = None,
    threads: Optional[int] = None,
    allow_external_access: bool = False,
) -> Iterator[Any]:
    """Open an ephemeral in-process DuckDB connection with bounded memory + spill."""
    import duckdb

    base_spill = Path(temp_dir) if temp_dir else (_WORK_PARQUET_DIR / "duckdb_spill")
    base_spill.mkdir(parents=True, exist_ok=True)
    spill = Path(tempfile.mkdtemp(prefix="duckdb_", dir=str(base_spill)))
    con = duckdb.connect(":memory:")
    try:
        default_mem = _default_duckdb_memory_limit()
        safe_mem = str(memory_limit or default_mem).strip()
        if not re.fullmatch(r"\d+(?:\.\d+)?\s*(?:B|KB|MB|GB|TB|KiB|MiB|GiB|TiB)", safe_mem, re.I):
            safe_mem = default_mem
        con.execute(f"SET memory_limit = '{safe_mem}'")
        escaped_spill = str(spill).replace("'", "''")
        con.execute(f"SET temp_directory = '{escaped_spill}'")
        n_threads = threads or max(1, min(4, (os.cpu_count() or 2)))
        con.execute(f"SET threads = {int(n_threads)}")
        if not allow_external_access:
            con.execute("SET enable_external_access = false")
        yield con
    finally:
        try:
            con.close()
        except Exception:
            pass
        shutil.rmtree(spill, ignore_errors=True)


def register_duckdb_sources(con: Any, sources: dict[str, Any]) -> None:
    """Register Polars DataFrames/LazyFrames, PolarsDatasets, or file paths as views."""
    from services.polars_engine import PolarsDataset

    for alias, obj in (sources or {}).items():
        if obj is None:
            continue
        ident = _safe_ident(alias)
        if isinstance(obj, PolarsDataset):
            frame = obj.frame
            if isinstance(frame, pl.LazyFrame):
                try:
                    # DuckDB 2.0 handles Polars LazyFrames / DataFrames directly via Arrow
                    con.register(alias, frame)
                except Exception:
                    con.register(alias, frame.collect())
            else:
                con.register(alias, frame)
        elif isinstance(obj, (pl.DataFrame, pl.LazyFrame)):
            try:
                con.register(alias, obj)
            except Exception:
                con.register(alias, obj.collect() if isinstance(obj, pl.LazyFrame) else obj)
        elif isinstance(obj, (str, Path)):
            p = str(Path(obj).expanduser().resolve()).replace("'", "''")
            ext = Path(obj).suffix.lower()
            if ext in (".parquet", ".pq"):
                con.execute(f"CREATE OR REPLACE TEMP VIEW {ident} AS SELECT * FROM read_parquet('{p}')")
            elif ext == ".csv":
                from services.polars_engine import ensure_utf8_csv
                safe_p = str(ensure_utf8_csv(obj)).replace("'", "''")
                con.execute(f"CREATE OR REPLACE TEMP VIEW {ident} AS SELECT * FROM read_csv_auto('{safe_p}')")
            else:
                raise ValueError(f"Unsupported file source for DuckDB: {obj}")
        else:
            con.register(alias, obj)


def duckdb_query_polars(
    sources: dict[str, Any],
    sql: str,
    *,
    params: Optional[list[Any]] = None,
    memory_limit: Optional[str] = None,
) -> pl.DataFrame:
    """Execute SQL over registered Polars/Parquet sources and return Polars DataFrame."""
    with duckdb_connection(memory_limit=memory_limit) as con:
        register_duckdb_sources(con, sources)
        rel = con.sql(sql, params=params) if params is not None else con.sql(sql)
        return rel.pl()


# ---------------------------------------------------------------------------
# Session Parquet Workspace Materialization
# ---------------------------------------------------------------------------

def _prune_work_parquet(keep: Optional[Path] = None) -> None:
    """Perform prune work parquet."""
    try:
        if not _WORK_PARQUET_DIR.is_dir():
            return
        files = sorted(
            (p for p in _WORK_PARQUET_DIR.glob("*.parquet") if p != keep),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[_MAX_WORK_PARQUET_FILES - 1:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


def _collect_streaming(lf: pl.LazyFrame) -> pl.DataFrame:
    """Collect a Polars LazyFrame using the streaming engine when supported."""
    try:
        return lf.collect(engine="streaming")
    except TypeError:
        return lf.collect()



def _csv_parquet_cache_path(sig: str, separator: str, schema_overrides: Any) -> Path:
    """Build a collision-free Parquet cache path incorporating delimiter and schema overrides."""
    ov_key = ""
    if isinstance(schema_overrides, dict) and schema_overrides:
        ov_key = "|".join(f"{k}={v}" for k, v in sorted((str(k), str(v)) for k, v in schema_overrides.items()))
    elif schema_overrides:
        ov_key = str(schema_overrides)
    digest = hashlib.sha256(f"{sig}|{separator}|{ov_key}".encode("utf-8")).hexdigest()[:20]
    return _WORK_PARQUET_DIR / f"csv_{digest}.parquet"


def import_csv_lazy(
    path: str | Path,
    *,
    separator: str = ",",
    schema_overrides: Optional[dict] = None,
) -> Any:
    """Open a CSV as a bounded-memory lazy ``PolarsDataset`` without eager materialization.

    Files larger than ``_PARQUET_STREAM_THRESHOLD_BYTES`` are streamed once to a
    local LZ4 Parquet cache via ``sink_parquet`` and scanned lazily thereafter.
    """
    from services.polars_engine import PolarsDataset, ROW_ID, compute_file_signature, scan_csv_resilient

    file_path = Path(path).expanduser().resolve()
    if not file_path.is_file():
        raise FileNotFoundError(file_path)

    sig = compute_file_signature(file_path)
    file_size = file_path.stat().st_size

    if file_size > _PARQUET_STREAM_THRESHOLD_BYTES:
        _WORK_PARQUET_DIR.mkdir(parents=True, exist_ok=True)
        pq_path = _csv_parquet_cache_path(sig, separator, schema_overrides)
        if not pq_path.exists():
            from services.polars_engine import ensure_utf8_csv
            lazy_csv = scan_csv_resilient(
                file_path,
                separator=separator,
                has_header=True,
                try_parse_dates=True,
                infer_schema_length=10_000,
                schema_overrides=schema_overrides,
                low_memory=True,
            )
            tmp_pq = pq_path.with_suffix(".parquet.tmp")
            try:
                lazy_csv.sink_parquet(tmp_pq, compression="lz4")
            except Exception as exc:
                low_err = str(exc).lower()
                if "utf-8" not in low_err and "utf8" not in low_err:
                    tmp_pq.unlink(missing_ok=True)
                    raise
                safe_path = ensure_utf8_csv(file_path, force_full_scan=True)
                lazy_retry = pl.scan_csv(
                    safe_path,
                    separator=separator,
                    has_header=True,
                    try_parse_dates=True,
                    infer_schema_length=10_000,
                    schema_overrides=schema_overrides,
                    low_memory=True,
                    encoding="utf8" if safe_path != file_path else "utf8-lossy",
                )
                try:
                    lazy_retry.sink_parquet(tmp_pq, compression="lz4")
                except Exception:
                    tmp_pq.unlink(missing_ok=True)
                    raise
            tmp_pq.replace(pq_path)
            _prune_work_parquet(pq_path)
        scan = pl.scan_parquet(pq_path)
    else:
        scan = scan_csv_resilient(
            file_path,
            separator=separator,
            has_header=True,
            try_parse_dates=True,
            infer_schema_length=10_000,
            schema_overrides=schema_overrides,
            low_memory=True,
        )

    names = set(scan.collect_schema().names())
    row_id = ROW_ID
    while row_id in names:
        row_id = "_" + row_id
    return PolarsDataset(
        scan.with_row_index(row_id, offset=0),
        str(file_path),
        sig,
        row_id,
    )


def import_csv_fast(
    path: str | Path,
    *,
    separator: str = ",",
    schema_overrides: Optional[dict] = None,
    lazy: bool = False,
    preview_rows: Optional[int] = None,
) -> tuple[Any, Any]:
    """Import CSV once and produce both eager UI frame and scan-fast PolarsDataset.

    Eliminates repeated CSV text parsing on every chart/slicer query:
    - When ``lazy=True``: returns ``(LazyFrame, PolarsDataset)`` with zero full-frame
      RAM materialization.
    - Files <= 150 MiB: collect once in Polars (streaming), returning user DataFrame
      and PolarsDataset backed by that in-memory DataFrame (zero disk re-scans).
    - Files > 150 MiB: stream CSV -> LZ4 Parquet cache via ``sink_parquet``,
      and return PolarsDataset backed by ``pl.scan_parquet`` + streaming-collected UI frame.
    """
    from services.polars_engine import PolarsDataset, ROW_ID, compute_file_signature, scan_csv_resilient

    file_path = Path(path).expanduser().resolve()
    if not file_path.is_file():
        raise FileNotFoundError(file_path)

    if lazy:
        dataset = import_csv_lazy(
            file_path,
            separator=separator,
            schema_overrides=schema_overrides,
        )
        return dataset.frame.drop(dataset.row_id), dataset

    sig = compute_file_signature(file_path)
    file_size = file_path.stat().st_size

    if file_size > _PARQUET_STREAM_THRESHOLD_BYTES:
        _WORK_PARQUET_DIR.mkdir(parents=True, exist_ok=True)
        pq_path = _csv_parquet_cache_path(sig, separator, schema_overrides)
        if not pq_path.exists():
            lazy_csv = scan_csv_resilient(
                file_path,
                separator=separator,
                has_header=True,
                try_parse_dates=True,
                infer_schema_length=10_000,
                schema_overrides=schema_overrides,
                low_memory=True,
            )
            from services.polars_engine import ensure_utf8_csv
            tmp_pq = pq_path.with_suffix(".parquet.tmp")
            try:
                lazy_csv.sink_parquet(tmp_pq, compression="lz4")
            except Exception as exc:
                low_err = str(exc).lower()
                if "utf-8" not in low_err and "utf8" not in low_err:
                    tmp_pq.unlink(missing_ok=True)
                    raise
                safe_path = ensure_utf8_csv(file_path, force_full_scan=True)
                lazy_retry = pl.scan_csv(
                    safe_path,
                    separator=separator,
                    has_header=True,
                    try_parse_dates=True,
                    infer_schema_length=10_000,
                    schema_overrides=schema_overrides,
                    low_memory=True,
                    encoding="utf8" if safe_path != file_path else "utf8-lossy",
                )
                try:
                    lazy_retry.sink_parquet(tmp_pq, compression="lz4")
                except Exception:
                    tmp_pq.unlink(missing_ok=True)
                    raise
            tmp_pq.replace(pq_path)
            _prune_work_parquet(pq_path)

        scan = pl.scan_parquet(pq_path)
        names = set(scan.collect_schema().names())
        row_id = ROW_ID
        while row_id in names:
            row_id = "_" + row_id
        dataset = PolarsDataset(
            scan.with_row_index(row_id, offset=0),
            str(file_path),
            sig,
            row_id,
        )
        target_scan = scan.head(int(preview_rows)) if (preview_rows is not None and preview_rows > 0) else scan
        df_user = _collect_streaming(target_scan)
        return df_user, dataset

    lazy_csv = scan_csv_resilient(
        file_path,
        separator=separator,
        has_header=True,
        try_parse_dates=True,
        infer_schema_length=10_000,
        schema_overrides=schema_overrides,
        low_memory=True,
    )
    df_user = _collect_streaming(lazy_csv)
    dataset = PolarsDataset.from_polars(
        df_user,
        source=str(file_path),
        revision=sig,
    )
    return df_user, dataset
