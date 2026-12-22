"""backend/services/dataset_composer.py -- Multi-file union & star-schema merge engine.

Built for offline-first analytics over multiple CSVs, Excel sheets, Parquet
files, or in-memory DataFrames using Rust ``fastexcel``, Polars lazy pipelines,
and embedded DuckDB (out-of-core spill for large multi-source compositions).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

import polars as pl

from services import data_engine

log = logging.getLogger(__name__)

VALID_JOIN_TYPES = ("left", "inner", "full", "semi", "anti")


@dataclass
class ComposeSource:
    """Descriptor for one dataset input (file path, Excel sheet, or frame)."""

    name: str
    path: Optional[Path] = None
    sheet_name: Any = None
    separator: str = ""
    frame: Any = None  # pl.DataFrame | pl.LazyFrame | PolarsDataset

    def __post_init__(self) -> None:
        """Implement Python `post_init` behavior."""
        if self.path is not None and not isinstance(self.path, Path):
            self.path = Path(self.path).expanduser().resolve()


@dataclass
class UnionResult:
    """Result and schema diagnostics from vertically appending multiple datasets."""

    df: pl.DataFrame
    log_lines: list[str] = field(default_factory=list)
    source_rows: dict[str, int] = field(default_factory=dict)
    added_columns: dict[str, list[str]] = field(default_factory=dict)
    parquet_path: Optional[Path] = None


@dataclass
class JoinResult:
    """Result and cardinality diagnostics from joining fact & dimension tables."""

    df: pl.DataFrame
    log_lines: list[str] = field(default_factory=list)
    parquet_path: Optional[Path] = None


def coerce_source(spec: Any) -> ComposeSource:
    """Normalize a path, dict, or ``ComposeSource`` into a ``ComposeSource``."""
    if isinstance(spec, ComposeSource):
        return spec
    if isinstance(spec, (str, Path)):
        p = Path(spec).expanduser().resolve()
        return ComposeSource(name=p.stem, path=p)
    if isinstance(spec, dict):
        raw_path = spec.get("path")
        p = Path(raw_path).expanduser().resolve() if raw_path else None
        name = str(spec.get("name") or (p.stem if p else "dataset"))
        return ComposeSource(
            name=name,
            path=p,
            sheet_name=spec.get("sheet_name"),
            separator=str(spec.get("separator") or ""),
            frame=spec.get("frame"),
        )
    raise TypeError(f"Unsupported ComposeSource spec: {type(spec).__name__}")


def _to_lazy(obj: Any) -> pl.LazyFrame:
    """Perform to lazy."""
    from services.polars_engine import PolarsDataset

    if isinstance(obj, PolarsDataset):
        return obj.frame.drop(obj.row_id) if obj.row_id in obj.schema else obj.frame
    if isinstance(obj, pl.LazyFrame):
        return obj
    if isinstance(obj, pl.DataFrame):
        return obj.lazy()
    if hasattr(obj, "to_pandas") or hasattr(obj, "columns"):
        return pl.from_pandas(obj).lazy()
    raise TypeError(f"Cannot convert {type(obj).__name__} to Polars LazyFrame")


def _detect_csv_separator(path: Path) -> str:
    """Detect csv separator."""
    ext = path.suffix.lower()
    if ext == ".tsv":
        return "\t"
    try:
        from services.polars_engine import ensure_utf8_csv
        safe_path = ensure_utf8_csv(path)
        import csv as _csv
        with safe_path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            sample = fh.read(65536)
        if sample:
            try:
                dialect = _csv.Sniffer().sniff(sample, delimiters=",;\t|")
                if dialect.delimiter in (",", ";", "\t", "|"):
                    return dialect.delimiter
            except _csv.Error:
                pass
            first = sample.splitlines()[0] if sample.splitlines() else sample[:8192]
            for cand in (",", ";", "\t", "|"):
                if first.count(cand) > 0:
                    return max((",", ";", "\t", "|"), key=lambda c: first.count(c))
    except OSError:
        pass
    return ","


def inspect_source_schema(spec: Any, *, sample_rows: int = 5) -> dict[str, Any]:
    """Return column names, dtypes dict, and estimated height without full load."""
    src = coerce_source(spec)
    if src.frame is not None:
        lf = _to_lazy(src.frame)
        schema = lf.collect_schema()
        head = lf.head(sample_rows).collect()
        return {
            "name": src.name,
            "columns": list(schema.names()),
            "dtypes": {k: str(v) for k, v in schema.items()},
            "sample": head,
        }
    if src.path is None or not src.path.is_file():
        raise FileNotFoundError(f"Dataset file not found: {src.path}")

    ext = src.path.suffix.lower()
    if ext in (".parquet", ".pq"):
        lf = pl.scan_parquet(src.path)
        schema = lf.collect_schema()
        head = lf.head(sample_rows).collect()
    elif ext in (".xlsx", ".xlsm", ".xlsb", ".xls"):
        sheet = 0 if src.sheet_name is None else src.sheet_name
        cols = data_engine.excel_sheet_columns(src.path, sheet)
        head = data_engine.read_excel_fast(src.path, sheet, n_rows=sample_rows)
        schema = head.schema if not head.is_empty() else {c: pl.String for c in cols}
    else:
        from services.polars_engine import scan_csv_resilient
        sep = src.separator if src.separator else _detect_csv_separator(src.path)
        lf = scan_csv_resilient(
            src.path,
            separator=sep,
            has_header=True,
            try_parse_dates=True,
            infer_schema_length=2_000,
        )
        schema = lf.collect_schema()
        head = lf.head(sample_rows).collect()

    return {
        "name": src.name,
        "columns": list(schema.keys()),
        "dtypes": {k: str(v) for k, v in schema.items()},
        "sample": head,
    }


def load_source_lazy(
    spec: Any,
    *,
    columns: Optional[Sequence[str]] = None,
    n_rows: Optional[int] = None,
) -> pl.LazyFrame:
    """Open *spec* as a Polars ``LazyFrame`` using Rust fastexcel for spreadsheets."""
    src = coerce_source(spec)
    cols = list(columns) if columns else None

    if src.frame is not None:
        lf = _to_lazy(src.frame)
        if cols:
            keep = [c for c in cols if c in lf.collect_schema().names()]
            lf = lf.select(keep)
        return lf.head(n_rows) if n_rows is not None else lf

    if src.path is None or not src.path.is_file():
        raise FileNotFoundError(f"Dataset file not found: {src.path}")

    ext = src.path.suffix.lower()
    if ext in (".parquet", ".pq"):
        lf = pl.scan_parquet(src.path)
        if cols:
            lf = lf.select(cols)
        return lf.head(n_rows) if n_rows is not None else lf

    if ext in (".xlsx", ".xlsm", ".xlsb", ".xls"):
        sheet = 0 if src.sheet_name is None else src.sheet_name
        df = data_engine.read_excel_fast(
            src.path, sheet, n_rows=n_rows, columns=cols,
        )
        return df.lazy()

    from services.polars_engine import scan_csv_resilient
    sep = src.separator if src.separator else _detect_csv_separator(src.path)
    lf = scan_csv_resilient(
        src.path,
        separator=sep,
        has_header=True,
        try_parse_dates=True,
        infer_schema_length=10_000,
        low_memory=True,
    )
    if cols:
        lf = lf.select(cols)
    return lf.head(n_rows) if n_rows is not None else lf


def _norm_key(name: str) -> str:
    """Perform norm key."""
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def suggest_join_keys(
    left_columns: Sequence[str],
    right_columns: Sequence[str],
) -> tuple[str, str]:
    """Pick the likeliest join key pair between left and right schemas."""
    right_list = list(right_columns or [])
    left_list = list(left_columns or [])
    if not left_list or not right_list:
        return (left_list[0] if left_list else ""), (right_list[0] if right_list else "")

    exact = set(left_list) & set(right_list)
    if exact:
        # Prefer *_id / id / key columns over generic names when multiple overlap
        ranked = sorted(
            exact,
            key=lambda c: (
                0 if (_norm_key(c).endswith("id") or _norm_key(c).endswith("key")
                      or _norm_key(c).endswith("code")) else 1,
                left_list.index(c),
            ),
        )
        return ranked[0], ranked[0]

    right_norm = {_norm_key(c): c for c in right_list if _norm_key(c)}
    for lc in left_list:
        nk = _norm_key(lc)
        if nk in right_norm:
            return lc, right_norm[nk]

    return left_list[0], right_list[0]


def compose_union(
    sources: Sequence[Any],
    *,
    source_column: Optional[str] = "_source_file",
    preview_rows: Optional[int] = None,
    out_parquet: Optional[Path] = None,
    load_result: bool = True,
) -> UnionResult:
    """Vertically combine multiple datasets with schema superset alignment.

    Missing columns in any file/sheet are cleanly filled with nulls via Polars
    ``diagonal_relaxed`` concatenation, with optional ``source_column`` lineage.
    When ``out_parquet`` is specified, streams to Parquet via ``sink_parquet``.
    """
    specs = [coerce_source(s) for s in (sources or [])]
    if not specs:
        raise ValueError("Select at least one dataset to combine.")

    frames: list[pl.LazyFrame] = []
    source_schemas: list[tuple[str, list[str]]] = []
    source_rows: dict[str, int] = {}
    seen_names: dict[str, int] = {}

    for src in specs:
        base_label = str(src.name or "dataset")
        seen_names[base_label] = seen_names.get(base_label, 0) + 1
        src_label = (
            base_label
            if seen_names[base_label] == 1
            else f"{base_label} ({seen_names[base_label]})"
        )
        lf = load_source_lazy(src, n_rows=preview_rows)
        names = list(lf.collect_schema().names())
        source_schemas.append((src_label, names))
        if source_column:
            col_name = str(source_column)
            lf = lf.with_columns(pl.lit(src_label).alias(col_name))
        else:
            try:
                source_rows[src_label] = int(lf.select(pl.len()).collect().item())
            except Exception:
                source_rows[src_label] = 0
        frames.append(lf)

    union_cols: list[str] = []
    seen_cols: set[str] = set()
    for _, cols in source_schemas:
        for c in cols:
            if c not in seen_cols:
                seen_cols.add(c)
                union_cols.append(c)

    added_columns: dict[str, list[str]] = {}
    for src_name, cols in source_schemas:
        missing = [c for c in union_cols if c not in cols]
        if missing:
            added_columns[src_name] = missing

    combined_lf = pl.concat(frames, how="diagonal_relaxed")
    if out_parquet is not None:
        out_path = Path(out_parquet).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        combined_lf.sink_parquet(out_path, compression="lz4")
        df = pl.read_parquet(out_path) if load_result else pl.scan_parquet(out_path).head(0).collect()
    else:
        out_path = None
        df = combined_lf.collect()

    if source_column and str(source_column) in df.columns:
        col_name = str(source_column)
        counts_map = {
            str(k): int(v)
            for k, v in df.group_by(col_name).len().iter_rows()
        }
        for src_name, _ in source_schemas:
            source_rows[src_name] = counts_map.get(src_name, 0)

    log_lines = [
        f"Combined {len(specs)} datasets ({sum(source_rows.values()):,} total rows -> {df.height:,} rows x {df.width} cols)"
    ]
    for src_name, cols in source_schemas:
        gap = added_columns.get(src_name)
        gap_msg = f" (null-filled +{len(gap)} cols)" if gap else ""
        log_lines.append(f"  - {src_name}: {source_rows.get(src_name, 0):,} rows x {len(cols)} cols{gap_msg}")

    return UnionResult(
        df=df,
        log_lines=log_lines,
        source_rows=source_rows,
        added_columns=added_columns,
        parquet_path=out_path,
    )


def _align_join_keys(
    left: pl.LazyFrame,
    right: pl.LazyFrame,
    left_key: str,
    right_key: str,
) -> tuple[pl.LazyFrame, pl.LazyFrame]:
    """Coerce mismatched join key dtypes cleanly (e.g., Int64 vs Utf8/Float)."""
    ls = left.collect_schema()
    rs = right.collect_schema()
    ldt = ls.get(left_key)
    rdt = rs.get(right_key)
    if ldt is None or rdt is None or ldt == rdt:
        return left, right
    if ldt.is_numeric() and rdt.is_numeric():
        if ldt.is_float() or rdt.is_float():
            return (
                left.with_columns(pl.col(left_key).cast(pl.Float64)),
                right.with_columns(pl.col(right_key).cast(pl.Float64)),
            )
        if pl.UInt64 in (ldt, rdt) and ldt != rdt:
            # Avoid UInt64 -> Int64 overflow when pairing unsigned 64-bit IDs with signed ints.
            return (
                left.with_columns(pl.col(left_key).cast(pl.String)),
                right.with_columns(pl.col(right_key).cast(pl.String)),
            )
        return (
            left.with_columns(pl.col(left_key).cast(pl.Int64)),
            right.with_columns(pl.col(right_key).cast(pl.Int64)),
        )
    l_expr = pl.col(left_key).cast(pl.String).str.strip_chars()
    r_expr = pl.col(right_key).cast(pl.String).str.strip_chars()
    if ldt.is_numeric() or rdt.is_numeric():
        l_expr = l_expr.str.replace(r"^(-?\d+)\.0+$", "$1")
        r_expr = r_expr.str.replace(r"^(-?\d+)\.0+$", "$1")
    return (
        left.with_columns(l_expr),
        right.with_columns(r_expr),
    )


def compose_join(
    fact_source: Any,
    join_configs: Sequence[dict[str, Any]],
    *,
    preview_rows: Optional[int] = None,
    out_parquet: Optional[Path] = None,
    load_result: bool = True,
) -> JoinResult:
    """Join a primary fact table with ordered dimension tables in Polars.

    Each item in *join_configs* supports:
      - ``dim_source`` or ``dim_df``: path, dict spec, or DataFrame/LazyFrame
      - ``dim_name``: suffix label on overlapping columns
      - ``fact_key`` / ``dim_key``: join key columns
      - ``join_type``: ``"left"`` | ``"inner"`` | ``"full"`` | ``"semi"`` | ``"anti"``
      - ``cols_to_bring``: optional subset of dimension columns to attach
      - ``dedupe_dim``: optional bool to deduplicate dim table on ``dim_key``
        first (prevents unintentional row fan-out in 1-to-many joins)
    """
    merged_lf = load_source_lazy(fact_source, n_rows=preview_rows)
    merge_log: list[str] = []

    for cfg in (join_configs or []):
        dim_raw = cfg.get("dim_source") if cfg.get("dim_source") is not None else cfg.get("dim_df")
        if dim_raw is None:
            continue
        dim_name = str(cfg.get("dim_name") or "dim").strip() or "dim"
        fact_key = str(cfg.get("fact_key") or "")
        dim_key = str(cfg.get("dim_key") or "")
        how = str(cfg.get("join_type") or "left").strip().lower()
        if how == "outer":
            how = "full"
        if how not in VALID_JOIN_TYPES:
            how = "left"

        # Never truncate dimension lookup tables with preview_rows (avoids false NULLs in preview joins)
        dim_lf = (
            _to_lazy(dim_raw)
            if isinstance(dim_raw, (pl.DataFrame, pl.LazyFrame)) or hasattr(dim_raw, "columns")
            else load_source_lazy(dim_raw)
        )
        dim_schema = dim_lf.collect_schema()
        fact_schema = merged_lf.collect_schema()

        if fact_key not in fact_schema or dim_key not in dim_schema:
            raise ValueError(
                f"Join keys not found ({fact_key!r} in primary vs {dim_key!r} in {dim_name!r})"
            )

        if how in ("semi", "anti"):
            dim_sub = dim_lf.select([dim_key])
            merged_lf, dim_sub = _align_join_keys(merged_lf, dim_sub, fact_key, dim_key)
            dim_sub = dim_sub.unique(subset=[dim_key])
            merged_lf = merged_lf.join(
                dim_sub, left_on=fact_key, right_on=dim_key, how=how,
            )
            merge_log.append(f"✅ Filtered by {dim_name} ({how})")
            continue

        raw_cols = cfg.get("cols_to_bring")
        if raw_cols is None:
            cols_to_bring = [c for c in dim_schema.names() if c != dim_key]
        else:
            cols_to_bring = [str(c) for c in raw_cols if str(c) in dim_schema and str(c) != dim_key]

        dim_sub = dim_lf.select([dim_key, *cols_to_bring])

        # Explicitly suffix overlapping columns BEFORE joining so Polars
        # predictable naming applies consistently even with multiple joins.
        existing = set(fact_schema.names())
        rename_map = {}
        for c in cols_to_bring:
            if c in existing:
                cand = f"{c}_{dim_name}"
                i = 2
                while cand in existing or cand in rename_map.values():
                    cand = f"{c}_{dim_name}_{i}"
                    i += 1
                rename_map[c] = cand
        if rename_map:
            dim_sub = dim_sub.rename(rename_map)

        merged_lf, dim_sub = _align_join_keys(merged_lf, dim_sub, fact_key, dim_key)
        if cfg.get("dedupe_dim"):
            dim_sub = dim_sub.unique(subset=[dim_key], keep="first", maintain_order=True)

        if how == "full" and fact_key == dim_key:
            merged_lf = merged_lf.join(
                dim_sub,
                on=fact_key,
                how="full",
                coalesce=True,
                suffix=f"_{dim_name}",
            )
        elif how == "full":
            merged_lf = merged_lf.join(
                dim_sub,
                left_on=fact_key,
                right_on=dim_key,
                how="full",
                coalesce=True,
                suffix=f"_{dim_name}",
            )
        else:
            merged_lf = merged_lf.join(
                dim_sub,
                left_on=fact_key,
                right_on=dim_key,
                how=how,
                suffix=f"_{dim_name}",
            )

        added_n = len(cols_to_bring)
        merge_log.append(f"✅ Joined {dim_name} ({how}, +{added_n} cols)")

    if out_parquet is not None:
        out_path = Path(out_parquet).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        merged_lf.sink_parquet(out_path, compression="lz4")
        df = pl.read_parquet(out_path) if load_result else pl.scan_parquet(out_path).head(0).collect()
    else:
        out_path = None
        df = merged_lf.collect()

    merge_log.append(f"Result: {df.height:,} rows x {df.width} cols")
    return JoinResult(df=df, log_lines=merge_log, parquet_path=out_path)


def compose_union_duckdb(
    file_paths: Sequence[str | Path],
    *,
    source_column: Optional[str] = "_source_file",
    out_parquet: Optional[Path] = None,
    memory_limit: Optional[str] = None,
    load_result: bool = True,
) -> UnionResult:
    """Out-of-core multi-CSV/Parquet UNION ALL BY NAME via embedded DuckDB.

    Ideal for combining very large multi-department CSV exports that exceed RAM:
    DuckDB streams CSV/Parquet files with ``union_by_name=true`` and spills to
    disk within ``memory_limit``.
    """
    paths = [Path(p).expanduser().resolve() for p in (file_paths or [])]
    if not paths:
        raise ValueError("No files provided for DuckDB union.")

    stems = [p.stem for p in paths]
    can_count_from_source_col = bool(source_column) and len(set(stems)) == len(stems)
    use_temp_idx = (not can_count_from_source_col) and (out_parquet is None)
    temp_idx_col = "__ly_union_src_idx__"

    with data_engine.duckdb_connection(memory_limit=memory_limit, allow_external_access=True) as con:
        selects: list[str] = []
        source_rows: dict[str, int] = {p.name: 0 for p in paths}
        for idx, p in enumerate(paths):
            if not p.is_file():
                raise FileNotFoundError(p)
            ext = p.suffix.lower()
            is_parquet = ext in (".parquet", ".pq")
            if not is_parquet:
                from services.polars_engine import ensure_utf8_csv
                p_read = ensure_utf8_csv(p)
            else:
                p_read = p
            esc_path = str(p_read).replace("'", "''")
            reader = (
                f"read_parquet('{esc_path}')"
                if is_parquet
                else f"read_csv_auto('{esc_path}', union_by_name=true, normalize_names=false)"
            )
            extra_exprs: list[str] = []
            if source_column:
                src_lit = p.stem.replace("'", "''")
                col_ident = '"' + str(source_column).replace('"', '""') + '"'
                extra_exprs.append(f"'{src_lit}' AS {col_ident}")
            if use_temp_idx:
                extra_exprs.append(f"{idx} AS \"{temp_idx_col}\"")
            if extra_exprs:
                selects.append(f"SELECT *, {', '.join(extra_exprs)} FROM {reader}")
            else:
                selects.append(f"SELECT * FROM {reader}")

        union_sql = "\nUNION ALL BY NAME\n".join(selects)
        if out_parquet is not None:
            out_path = Path(out_parquet).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            esc_out = str(out_path).replace("'", "''")
            con.execute(f"COPY ({union_sql}) TO '{esc_out}' (FORMAT PARQUET, COMPRESSION ZSTD)")
            df = pl.read_parquet(out_path) if load_result else pl.scan_parquet(out_path).head(0).collect()
        else:
            out_path = None
            df = con.sql(union_sql).pl()

        # Derive per-source row counts in a single pass from the union result
        # (eliminates double CSV scans).
        if can_count_from_source_col and source_column in df.columns:
            vc = df.group_by(source_column).len()
            counts_by_stem = {
                str(row[0]): int(row[1]) for row in vc.iter_rows()
            }
            for p in paths:
                source_rows[p.name] = counts_by_stem.get(p.stem, 0)
        elif use_temp_idx and temp_idx_col in df.columns:
            vc = df.group_by(temp_idx_col).len()
            counts_by_idx = {int(row[0]): int(row[1]) for row in vc.iter_rows()}
            for idx, p in enumerate(paths):
                source_rows[p.name] = counts_by_idx.get(idx, 0)
            df = df.drop(temp_idx_col)
        elif len(paths) == 1:
            source_rows[paths[0].name] = int(df.height)

    log_lines = [
        f"DuckDB UNION ALL BY NAME across {len(paths)} files -> {df.height:,} rows x {df.width} cols"
    ]
    for name, cnt in source_rows.items():
        log_lines.append(f"  - {name}: {cnt:,} rows")
    return UnionResult(df=df, log_lines=log_lines, source_rows=source_rows, parquet_path=out_path)
