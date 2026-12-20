"""modules/report_data.py -- Column-pruned dataset payload for the exported file.

A saved HTML report is self-contained, so live in-file slicers need the
rows to filter. Shipping only the columns the board actually reads keeps
even large boards portable: ``payload_columns`` intersects chart specs,
slicer columns and KPI recipe columns.

Per user decision (2026-10-19): the downloadable report embeds the FULL
pruned dataset with NO row cap and NO byte cap. Size warnings are the
caller's responsibility; this module never samples.
"""
from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from typing import Any, Optional

log = logging.getLogger(__name__)

# Maximum distinct columns shipped. This is a disagreement guard, not a
# data cap: a board referencing more distinct columns than this is almost
# certainly a recipe/spec disagreement, not a real dashboard.
MAX_PAYLOAD_COLS = 256


def _kpi_columns(kpis: Optional[list]) -> set:
    """Column names named by KPI recipes (``_recipe`` or flat keys)."""
    cols: set = set()
    for kpi in (kpis or []):
        if not isinstance(kpi, dict):
            continue
        recipe = kpi.get("_recipe") if isinstance(kpi.get("_recipe"), dict) else kpi
        for key in ("col", "group_col", "metric_col", "filter_col", "trend_date_col"):
            name = recipe.get(key)
            if name not in (None, ""):
                cols.add(str(name))
        spark = kpi.get("sparkline") if isinstance(kpi.get("sparkline"), dict) else (
            recipe.get("sparkline") if isinstance(recipe.get("sparkline"), dict) else {})
        if spark.get("date_col"):
            cols.add(str(spark["date_col"]))
        formula = str(recipe.get("formula") or "")
        # Custom formulas name columns directly; pick up backtick-wrapped
        # identifiers as well as bare-word tokens that match real columns.
        kpi_t = str(recipe.get("kpi_type") or "").strip().lower()
        if (kpi_t == "custom" or "custom" in kpi_t) and formula:
            import re
            cols.update(re.findall(r"`([^`]+)`", formula))
            cols.update(re.findall(r"[A-Za-z_][A-Za-z0-9_ ]*", formula))
    return {c.strip() for c in cols if c and c.strip()}


def payload_columns(recipes: dict, slicers: Optional[list],
                    kpis: Optional[list] = None,
                    extra_columns: Optional[list] = None) -> list:
    """Sorted column names the payload must carry.

    ``recipes`` maps chart uid -> recipe dict. ``slicers`` is the slicer
    definition list. ``kpis`` is the KPI definition list (recipes included
    so in-file KPI recompute never misses a column). Order is sorted for
    determinism: the exporter and the tests must build the same column
    list from the same board.
    """
    from modules.chartspec import chart_spec, spec_filter_columns

    cols: set = set()
    for recipe in (recipes or {}).values():
        if not isinstance(recipe, dict):
            continue
        try:
            cols |= set(spec_filter_columns(chart_spec(recipe)))
        except Exception:
            log.debug("payload_columns: bad recipe skipped", exc_info=True)
    for s in (slicers or []):
        if isinstance(s, dict) and s.get("column"):
            cols.add(str(s["column"]))
    cols |= _kpi_columns(kpis)
    # Date/group helper columns some recipes read implicitly (period cols).
    for recipe in (recipes or {}).values():
        if not isinstance(recipe, dict):
            continue
        config = recipe.get("config") if isinstance(recipe.get("config"), dict) else {}
        for key in ("date_col", "time_col", "period_col", "group_col",
                    "filter_col", "x_col", "y_col"):
            name = config.get(key)
            if name not in (None, ""):
                cols.add(str(name))
    for ec in (extra_columns or []):
        if ec not in (None, ""):
            cols.add(str(ec).strip())
    return sorted(c for c in cols if c)[:MAX_PAYLOAD_COLS]
def _json_column(vals: list) -> list:
    """JSON-safe values for ONE column, without a pandas call per cell.

    `_json_cell` is correct but does per-cell `pandas.isna`/`isinstance`
    dispatch; at 1.3 M rows that was ~7.8 s of the worker thread on every
    cold rebuild (measured with cProfile: 1,296,675 calls to `_json_cell`,
    ~40% of them inside `pandas.isna`).

    The semantics here are identical -- verified by comparing the output of
    both paths element-for-element -- but the per-value work is reduced to
    the atom cases the non-object dtypes can actually contain, so most
    values return without any dispatch at all.
    """
    if not vals:
        return []
    # A homogeneous atomic column (string / int / bool) needs no conversion:
    # json.dumps writes those natively. This is the common case and it is
    # free.
    kind = type(vals[0])
    if kind in (str, int, bool) and all(type(v) is kind for v in vals):
        return list(vals)
    out = []
    append = out.append
    for value in vals:
        if value is None:
            append(None)
        elif type(value) is str or type(value) is int or type(value) is bool:
            append(value)
        elif type(value) is float:
            append(None if value != value else value)
        else:
            append(_json_cell(value))
    return out


def _json_cell(value: Any) -> Any:
    """One cell value, JSON-safe (supports nested lists for 1:N set-valued columns)."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return [_json_cell(item) for item in value]
    try:
        import pandas as pd  # local: module must import without pandas
        if value is pd.NaT or (isinstance(value, float) and value != value):
            return None
        if isinstance(value, pd.Timestamp):
            return value.isoformat()
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
    except ImportError:
        pass
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            return str(value)
    if isinstance(value, float) and (value != value):
        return None
    return value


def build_report_payload(df, recipes: dict, slicers: Optional[list],
                         kpis: Optional[list] = None,
                         max_rows: Optional[int] = None,
                         extra_columns: Optional[list] = None) -> dict:
    """Build the ``LYTRIZE_DATA`` payload for *df*.

    Returns ``{"columns", "rows", "dtypes", "truncated", "total_rows"}``.
    ``rows`` is column-major (one list per column) so the browser can
    filter without transposing. Never raises: a payload that cannot be
    built degrades to empty and the file renders static charts.

    NO row cap: the full pruned frame is always embedded (user decision
    2026-10-19). ``max_rows`` is accepted for backward compatibility and
    ignored. ``truncated`` is always False.
    """
    empty = {"columns": [], "rows": [], "dtypes": {},
             "truncated": False, "total_rows": 0}
    is_empty = df is None or (df.is_empty() if hasattr(df, "is_empty") else (getattr(df, "empty", False) or len(df) == 0))
    if is_empty:
        return empty
    try:
        cols = payload_columns(recipes, slicers, kpis, extra_columns=extra_columns)
        frame_cols = list(df.columns)
        cols = [c for c in cols if c in frame_cols]
        try:
            schema_sig = tuple((name, str(getattr(df, "dtypes", {}).get(name, "")))
                               for name in frame_cols) + (int(len(df)),)
        except Exception:
            schema_sig = tuple(frame_cols) + (int(len(df)),)
        source_id = (df, int(len(df)))
        cached = _payload_cache_get(source_id, schema_sig, cols)
        if cached is not None:
            return cached
        total = int(len(df))
        if not cols:
            return dict(empty, total_rows=total)
        frame = df[cols]
        rows = []
        for col in cols:
            try:
                series = frame[col]
                if str(series.dtype).lower() in ("category", "categorical"):
                    if hasattr(series, "cast"):
                        import polars as pl
                        series = series.cast(pl.String)
                    elif hasattr(series, "astype"):
                        series = series.astype(str)
                vals = series.to_list() if hasattr(series, "to_list") else series.tolist()
                rows.append(_json_column(vals))
            except Exception:
                log.debug("build_report_payload: column %r skipped", col,
                          exc_info=True)
                rows.append([None] * len(frame))
        dtypes = {}
        for col in cols:
            try:
                dt = df[col].dtype
                if hasattr(dt, "is_numeric"):
                    import polars as pl
                    if isinstance(dt, pl.List):
                        dtypes[col] = "list"
                    elif dt.is_numeric():
                        dtypes[col] = "number"
                    elif dt.is_temporal():
                        dtypes[col] = "datetime"
                    elif dt == pl.Boolean:
                        dtypes[col] = "boolean"
                    elif dt in (pl.Utf8, pl.String) and _is_date_text_series(df[col]):
                        dtypes[col] = "datetime"
                    else:
                        dtypes[col] = "string"
                else:
                    import pandas as pd
                    if pd.api.types.is_numeric_dtype(dt):
                        dtypes[col] = "number"
                    elif pd.api.types.is_datetime64_any_dtype(dt):
                        dtypes[col] = "datetime"
                    elif pd.api.types.is_bool_dtype(dt):
                        dtypes[col] = "boolean"
                    elif _is_date_text_series(df[col]):
                        dtypes[col] = "datetime"
                    else:
                        dtypes[col] = "string"
            except Exception:
                dtypes[col] = "string"
        payload_obj = _dict_encode_table_payload(
            {"columns": cols, "rows": rows, "dtypes": dtypes,
             "truncated": False, "total_rows": total})
        return _payload_cache_put(source_id, schema_sig, cols, payload_obj)
    except Exception:
        log.warning("build_report_payload failed; static export", exc_info=True)
        return empty


def _payload_cache_key(source_id, schema_sig, cols):
    # The frame itself is UNHASHABLE, so it can never sit in the key; use its
    # id plus the stored length, and keep a strong reference to the frame
    # inside the cache entry so the id cannot be recycled while it lives.
    """Perform payload cache key."""
    frame = source_id[0] if isinstance(source_id, tuple) else source_id
    extra = source_id[1] if isinstance(source_id, tuple) and len(source_id) > 1 else 0
    try:
        extra_key = int(extra)
    except (TypeError, ValueError):
        # e.g. the Polars path keys the frame by its revision signature
        extra_key = str(extra)
    return (id(frame), extra_key, tuple(schema_sig), tuple(cols))


def _payload_cache_get(source_id, schema_sig, cols):
    """Perform payload cache get."""
    frame = source_id[0] if isinstance(source_id, tuple) else source_id
    key = _payload_cache_key(source_id, schema_sig, cols)
    with _PAYLOAD_CACHE_LOCK:
        hit = _PAYLOAD_CACHE.get(key)
        if hit is None:
            return None
        ref, payload = hit
        if ref is not None and frame is not ref:
            # The dict value holds a strong ref, so the live object always wins
            # and a recycled address can never alias here -- belt and braces.
            return None
        _PAYLOAD_CACHE.move_to_end(key)
        return payload


def _payload_cache_put(source_id, schema_sig, cols, payload):
    """Perform payload cache put."""
    frame = source_id[0] if isinstance(source_id, tuple) else source_id
    key = _payload_cache_key(source_id, schema_sig, cols)
    # Keep a strong reference to the source object alongside the payload so
    # the id() in the key can never be recycled by a different frame while
    # this entry lives. Payloads are the biggest thing in the cache; 3 slots
    # is a deliberate ceiling.
    total_rows = int((payload or {}).get("total_rows") or 0)
    max_slots = 1 if total_rows >= 100_000 else _PAYLOAD_CACHE_MAX
    with _PAYLOAD_CACHE_LOCK:
        if max_slots == 1:
            _PAYLOAD_CACHE.clear()
        _PAYLOAD_CACHE[key] = (frame, payload)
        while len(_PAYLOAD_CACHE) > max_slots:
            _PAYLOAD_CACHE.popitem(last=False)
    return payload


def clear_payload_caches() -> None:
    """Release cached report payloads to reclaim RAM on dataset switch."""
    with _PAYLOAD_CACHE_LOCK:
        _PAYLOAD_CACHE.clear()


_PAYLOAD_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_PAYLOAD_CACHE_MAX = 3
_PAYLOAD_CACHE_LOCK = threading.RLock()


_ISO_DATE_RE = re.compile(
    r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[T\s]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)


def _is_date_text_series(series) -> bool:
    """Fast head-sample check for ISO/date strings so live slicers treat them as temporal."""
    try:
        if hasattr(series, "drop_nulls"):
            sample = series.drop_nulls().head(32).to_list()
        else:
            sample = [v for v in series.dropna().head(32).tolist()]
        vals = [str(v).strip() for v in sample if v is not None and str(v).strip()]
        if not vals:
            return False
        hits = sum(1 for v in vals if _ISO_DATE_RE.match(v))
        if hits >= max(1, int(len(vals) * 0.8)):
            return True
        from services.filter_service import _series_is_datetime_text
        return bool(_series_is_datetime_text(series))
    except Exception:
        return False


def _polars_col_to_json_list(series, dtype) -> list:
    """Fast vectorized Polars column -> JSON-safe Python list (avoids per-cell Python loops)."""
    import polars as pl
    if dtype.is_float():
        return series.fill_nan(None).to_list()
    if dtype.is_numeric() or dtype == pl.Boolean:
        return series.to_list()
    if dtype == pl.Date:
        return series.dt.strftime("%Y-%m-%d").to_list()
    if dtype.is_temporal():
        return series.dt.strftime("%Y-%m-%dT%H:%M:%S").to_list()
    if dtype in (pl.Utf8, pl.String):
        return series.to_list()
    return series.cast(pl.String).to_list()


def build_columns_payload(df, dataset, columns: list) -> dict:
    """Serialize ONLY the requested *columns* for incremental live-worker injection."""
    empty = {"columns": [], "rows": [], "dtypes": {}, "total_rows": 0}
    want = [str(c) for c in (columns or []) if c]
    if not want:
        return empty
    if dataset is not None:
        try:
            import polars as pl
            schema = dataset.schema
            cols = [c for c in want if c in schema]
            if not cols:
                return empty
            frame = dataset.frame.select([pl.col(c) for c in cols]).collect()
            total = int(frame.height)
            rows = []
            dtypes = {}
            for col in cols:
                dt = schema[col]
                rows.append(_polars_col_to_json_list(frame[col], dt))
                if dt.is_numeric():
                    dtypes[col] = "number"
                elif dt.is_temporal():
                    dtypes[col] = "datetime"
                elif dt == pl.Boolean:
                    dtypes[col] = "boolean"
                elif dt in (pl.Utf8, pl.String) and _is_date_text_series(frame[col]):
                    dtypes[col] = "datetime"
                else:
                    dtypes[col] = "string"
            return {"columns": cols, "rows": rows, "dtypes": dtypes, "total_rows": total}
        except Exception:
            log.debug("build_columns_payload polars fast-path failed", exc_info=True)
    if df is not None:
        sub = build_report_payload_for_columns(df, want)
        return sub
    return empty


def build_report_payload_for_columns(df, cols: list) -> dict:
    """Serialize explicit *cols* from *df* (Polars or pandas)."""
    empty = {"columns": [], "rows": [], "dtypes": {},
             "truncated": False, "total_rows": 0}
    if df is None:
        return empty
    try:
        frame_cols = list(df.columns)
        cols = [c for c in cols if c in frame_cols]
        total = int(len(df))
        if not cols:
            return dict(empty, total_rows=total)
        rows = []
        dtypes = {}
        for col in cols:
            s = df[col]
            dt = s.dtype
            if hasattr(dt, "is_numeric"):
                import polars as pl
                rows.append(_polars_col_to_json_list(s, dt))
                if dt.is_numeric():
                    dtypes[col] = "number"
                elif dt.is_temporal():
                    dtypes[col] = "datetime"
                elif dt == pl.Boolean:
                    dtypes[col] = "boolean"
                elif dt in (pl.Utf8, pl.String) and _is_date_text_series(s):
                    dtypes[col] = "datetime"
                else:
                    dtypes[col] = "string"
            else:
                import pandas as pd
                if pd.api.types.is_numeric_dtype(dt):
                    dtypes[col] = "number"
                    vals = s.where(s.notna(), None).tolist()
                    rows.append([None if (isinstance(v, float) and v != v) else v for v in vals])
                elif pd.api.types.is_datetime64_any_dtype(dt):
                    dtypes[col] = "datetime"
                    rows.append([v.isoformat() if pd.notna(v) and hasattr(v, "isoformat") else None for v in s.tolist()])
                elif pd.api.types.is_bool_dtype(dt):
                    dtypes[col] = "boolean"
                    rows.append([bool(v) if pd.notna(v) else None for v in s.tolist()])
                else:
                    dtypes[col] = "datetime" if _is_date_text_series(s) else "string"
                    if str(dt).lower() in ("category", "categorical"):
                        s = s.astype(object)
                    rows.append([str(v) if pd.notna(v) else None for v in s.tolist()])
        return {"columns": cols, "rows": rows, "dtypes": dtypes,
                "truncated": False, "total_rows": total}
    except Exception:
        log.debug("build_report_payload_for_columns failed", exc_info=True)
        return empty


def build_report_payload_polars(dataset, recipes: dict,
                                slicers: Optional[list],
                                kpis: Optional[list] = None) -> dict:
    """Build the same payload from a lazy Polars dataset (no pandas copy).

    Collects only the pruned columns. Falls back to empty (static file)
    on any failure.
    """
    empty = {"columns": [], "rows": [], "dtypes": {},
             "truncated": False, "total_rows": 0}
    if dataset is None:
        return empty
    try:
        cols = payload_columns(recipes, slicers, kpis)
        schema = dataset.schema
        # When KPIs are present, automatically include the primary temporal
        # column so live KPI sparklines can recompute without a missing date col.
        if kpis:
            for name, dt in schema.items():
                if hasattr(dt, "is_temporal") and dt.is_temporal() and name not in cols:
                    cols = sorted(set(cols) | {name})
                    break
        cols = [c for c in cols if c in schema]
        # A board that asks for data but resolves to ZERO columns would ship a
        # file with no rows, i.e. a "live" export whose slicers silently do
        # nothing. That happens when a recipe arrives without its config, or
        # when every named column is missing from the current frame.
        #
        # Columns are the size lever this document actually has (rows are what
        # keep the slicers working), so the safe answer is to embed everything
        # rather than degrade to a dead interactive file. MAX_PAYLOAD_COLS
        # still bounds it, and the caller is told so it can warn the user.
        if not cols and (recipes or slicers or kpis):
            # Exclude the engine's own row-id column: it is an internal index,
            # never a chart/slicer input, and it is the largest column in the
            # frame (one unique integer per row).
            try:
                from services.polars_engine import ROW_ID as _ROW_ID
            except Exception:
                _ROW_ID = "__ly_row_id"
            cols = [c for c in schema.keys() if c != _ROW_ID][:MAX_PAYLOAD_COLS]
            log.warning(
                "report payload: no columns could be resolved from the board "
                "(%d recipes, %d slicers, %d kpis); embedding all %d columns so "
                "the interactive file still filters",
                len(recipes or {}), len(slicers or []), len(kpis or []), len(cols))
        schema_sig = tuple(sorted((name, str(dtype))
                                  for name, dtype in schema.items()))
        source_id = (dataset, str(getattr(dataset, "revision", "")))
        cached = _payload_cache_get(source_id, schema_sig, cols)
        if cached is not None:
            return cached
        if not cols:
            try:
                import polars as pl
                total = int(dataset.frame.select(pl.len()).collect().item())
            except Exception:
                total = 0
            return dict(empty, total_rows=total)
        import polars as pl
        frame = dataset.frame.select([pl.col(c) for c in cols]).collect()
        total = int(frame.height)
        rows = []
        dtypes = {}
        for col in cols:
            dt = schema[col]
            try:
                rows.append(_polars_col_to_json_list(frame[col], dt))
            except Exception:
                rows.append([None] * total)
            try:
                if dt.is_numeric():
                    dtypes[col] = "number"
                elif dt.is_temporal():
                    dtypes[col] = "datetime"
                elif dt == pl.Boolean:
                    dtypes[col] = "boolean"
                elif dt in (pl.Utf8, pl.String) and _is_date_text_series(frame[col]):
                    dtypes[col] = "datetime"
                else:
                    dtypes[col] = "string"
            except Exception:
                dtypes[col] = "string"
        payload_obj = _dict_encode_table_payload(
            {"columns": cols, "rows": rows, "dtypes": dtypes,
             "truncated": False, "total_rows": total})
        return _payload_cache_put(source_id, schema_sig, cols, payload_obj)
    except Exception:
        log.warning("build_report_payload_polars failed; static export",
                    exc_info=True)
        return empty


# 2a: rows measured when estimating the embedded payload size in an export
# dialog. 2,000 x ~1.3M rows keeps the estimate within a few percent of the
# true JSON length at a fraction of the cost.
_SIZE_SAMPLE_ROWS = 2000

def payload_json_size(payload: dict) -> int:
    """Approximate serialised byte size of *payload*.

    2a: this used to json.dumps the ENTIRE payload -- a second full
    serialisation of a six-figure-row dataset, on the Qt main thread, purely to
    print an "~N MB" note in a save dialog. On a 1.3M-row board that is a
    visible stall on the click that starts an export.

    Instead, measure a bounded sample of the rows and extrapolate. The number
    is a courtesy estimate shown in a dialog, so sample accuracy is ample and
    the cost is now O(sample) instead of O(payload).
    """
    import json
    if not isinstance(payload, dict):
        return 0
    try:
        if isinstance(payload.get("tables"), dict) and payload["tables"]:
            return sum(payload_json_size(t) for t in payload["tables"].values()) + 512
        cols = payload.get("columns") or []
        rows = payload.get("rows") or []
        total = payload.get("total_rows")
        if not rows:
            # No data arrays: the header is the whole document.
            return len(json.dumps(payload, separators=(",", ":"),
                                  ensure_ascii=False).encode("utf-8"))

        header_bytes = len(json.dumps(
            {k: v for k, v in payload.items() if k != "rows"},
            separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

        # The page payload is COLUMN-MAJOR: rows[i] is a whole column. Getting
        # this wrong made the number meaningless (it treated a 400,000-value
        # column as if it were one row and multiplied it by total_rows).
        #
        # Disambiguation matters: a ROW-major list also has lists as elements.
        # The payload always carries "columns", so the decisive test is whether
        # the number of entries equals the number of columns (column-major) or
        # the number of rows (row-major). Checking only `isinstance(rows[0])`
        # silently sent a row-major payload down the column-major branch.
        n_cols = len(cols)
        n_entries = len(rows)
        column_major = bool(
            n_cols and n_entries == n_cols and isinstance(rows[0], (list, tuple))
            and not (isinstance(total, int) and total == n_entries and n_cols != n_entries))
        if column_major:
            n_rows = int(total) if isinstance(total, int) and total > 0 else max(
                (len(c) for c in rows), default=0)
            total_bytes = 0
            for column in rows:
                if not isinstance(column, (list, tuple)):
                    total_bytes += len(json.dumps(column, separators=(",", ":"),
                                                  ensure_ascii=False).encode("utf-8"))
                    continue
                length = len(column)
                if length <= _SIZE_SAMPLE_ROWS:
                    total_bytes += len(json.dumps(column, separators=(",", ":"),
                                                  ensure_ascii=False).encode("utf-8"))
                    continue
                step = max(1, length // _SIZE_SAMPLE_ROWS)
                sample = list(column[::step])[:_SIZE_SAMPLE_ROWS]
                sample_bytes = len(json.dumps(sample, separators=(",", ":"),
                                              ensure_ascii=False).encode("utf-8"))
                total_bytes += int(sample_bytes / max(1, len(sample)) * length)
            return int(header_bytes + total_bytes)

        # Row-major (one dict/list per row): sample on a stride and extrapolate.
        # A fixed stride rather than a head slice: the first rows of a sorted
        # frame can be atypically short, which would under-report the size.
        n = len(rows)
        sample_n = min(n, _SIZE_SAMPLE_ROWS)
        step = max(1, n // sample_n)
        sample = rows[::step][:sample_n]
        sample_bytes = len(json.dumps(sample, separators=(",", ":"),
                                      ensure_ascii=False).encode("utf-8"))
        per_row = sample_bytes / max(1, len(sample))
        row_total = int(total) if isinstance(total, int) and total >= n else n
        return int(header_bytes + per_row * row_total)
    except Exception:
        return 0


def _dict_encode_column_polars(arr: Any, max_vocab: int) -> Optional[tuple[list[str], list[int]]]:
    """Vectorized Polars Categorical/Enum -> to_physical() dictionary encoder."""
    try:
        import polars as pl
    except ImportError:
        return None
    try:
        if isinstance(arr, pl.Series):
            s = arr if arr.dtype in (pl.Utf8, pl.String) else arr.cast(pl.String, strict=True)
        else:
            s = pl.Series("_v", arr, dtype=pl.String, strict=True)
        cats_series = s.drop_nulls().unique(maintain_order=True)
        n_cats = len(cats_series)
        if n_cats == 0 or n_cats > max_vocab:
            return None
        vocab = cats_series.to_list()
        if hasattr(pl, "Enum"):
            codes = s.cast(pl.Enum(vocab)).to_physical().cast(pl.Int32).fill_null(-1).to_list()
            return vocab, codes
        cat_s = s.cast(pl.Categorical)
        cat_vocab = cat_s.cat.get_categories().to_list()
        if len(cat_vocab) > max_vocab:
            return None
        codes = cat_s.to_physical().cast(pl.Int32).fill_null(-1).to_list()
        return cat_vocab, codes
    except Exception:
        return None


def _dict_encode_table_payload(entry: dict) -> dict:
    """Dictionary-encode repeated string columns to shrink HTML JSON and speed V8 parse."""
    if entry.get("dicts"):
        return entry
    cols = entry.get("columns") or []
    rows = entry.get("rows") or []
    dtypes = entry.get("dtypes") or {}
    total = int(entry.get("total_rows") or 0)
    if total < 500 or not cols or len(rows) != len(cols):
        return entry

    dicts: dict[str, list[str]] = {}
    new_rows = list(rows)
    max_vocab = max(64, total // 2)
    for idx, col in enumerate(cols):
        if dtypes.get(col) not in ("string", "datetime"):
            continue
        arr = rows[idx]
        if not isinstance(arr, list) or not arr:
            continue
        # Fast vectorized Polars path (handles pure str/None columns in Rust)
        if all(v is None or isinstance(v, str) for v in arr[:32]):
            vec = _dict_encode_column_polars(arr, max_vocab)
            if vec is not None:
                dicts[col], new_rows[idx] = vec
                continue
        # Fast Python fallback for plain lists (or when Polars is unavailable)
        vocab: list[str] = []
        lookup: dict[str, int] = {}
        encoded: list[Any] = []
        abort = False
        for v in arr:
            if v is None:
                encoded.append(-1)
            elif isinstance(v, str):
                code = lookup.get(v)
                if code is None:
                    code = len(vocab)
                    if code > max_vocab:
                        abort = True
                        break
                    lookup[v] = code
                    vocab.append(v)
                encoded.append(code)
            else:
                abort = True
                break
        if not abort and vocab:
            dicts[col] = vocab
            new_rows[idx] = encoded

    if not dicts:
        return entry
    out = dict(entry)
    out["rows"] = new_rows
    out["dicts"] = dicts
    return out


def _extract_model_sort_orders(
    data_model: Any,
    frames: dict[str, Any],
    *,
    default_table: str = "",
) -> dict[str, list[str]]:
    """Compute ordered distinct label lists for model ``sort_by`` rules (e.g. Calendar.Month)."""
    tables = getattr(data_model, "tables", None) or {}
    if not tables:
        return {}
    sort_orders: dict[str, list[str]] = {}

    # Process default_table first so unqualified column names prefer it on collision.
    ordered_names = list(tables.keys())
    if default_table and default_table in tables:
        ordered_names = [default_table] + [n for n in ordered_names if n != default_table]

    for tbl_name in ordered_names:
        meta = tables.get(tbl_name)
        sb_map = getattr(meta, "sort_by", None) or {}
        if not sb_map:
            continue
        tbl_frame = None
        if hasattr(data_model, "get_frame"):
            try:
                tbl_frame = data_model.get_frame(tbl_name)
            except Exception:
                tbl_frame = None
        if tbl_frame is None:
            tbl_frame = (frames or {}).get(tbl_name)
        if tbl_frame is None:
            continue
        frame_cols = set(getattr(tbl_frame, "columns", []) or [])
        for col, sort_col in sb_map.items():
            if not col or not sort_col or col not in frame_cols or sort_col not in frame_cols:
                continue
            try:
                if hasattr(tbl_frame, "group_by"):
                    import polars as pl
                    ordered_vals = (
                        tbl_frame.select([pl.col(col), pl.col(sort_col)])
                        .drop_nulls(subset=[col])
                        .group_by(col)
                        .agg(pl.col(sort_col).min().alias("__sort_key"))
                        .sort(["__sort_key", col], nulls_last=True)
                        .get_column(col)
                        .to_list()
                    )
                else:
                    sub = tbl_frame[[col, sort_col]].dropna(subset=[col])
                    grouped = sub.groupby(col, sort=False)[sort_col].min().reset_index()
                    grouped = grouped.sort_values(by=[sort_col, col], na_position="last")
                    ordered_vals = grouped[col].tolist()
                labels: list[str] = []
                seen: set[str] = set()
                for val in ordered_vals:
                    if val is None:
                        continue
                    s_val = str(val)
                    if s_val not in seen:
                        seen.add(s_val)
                        labels.append(s_val)
                if labels:
                    sort_orders[f"{tbl_name}.{col}"] = labels
                    if col not in sort_orders:
                        sort_orders[col] = labels
            except Exception as exc:
                log.debug("_extract_model_sort_orders skipped %s.%s: %s", tbl_name, col, exc)
    return sort_orders



def serialize_semantic_metrics(
    catalog: Any,
    *,
    table_columns: Optional[dict[str, list[str]]] = None,
    default_table: str = "",
    table_aliases: Optional[dict[str, str]] = None,
) -> dict[str, dict]:
    """Compile all ``MetricSpec`` entries in *catalog* to compact JS-ready AST specs."""
    if catalog is None or not hasattr(catalog, "list_metrics"):
        return {}
    metrics = catalog.list_metrics()
    if not metrics:
        return {}
    try:
        from services.metric_engine import compile_metric
    except Exception:
        return {}
    out: dict[str, dict] = {}
    for m in metrics:
        try:
            compiled = compile_metric(
                m.formula,
                catalog=catalog,
                table_columns=table_columns,
                default_table=default_table,
                table_aliases=table_aliases,
                metric_id=m.id,
                metric_name=m.name,
            )
            norm_fmt = m.normalized_format_type() if hasattr(m, "normalized_format_type") else str(m.number_format or "auto")
            norm_unit = m.normalized_units() if hasattr(m, "normalized_units") else str(m.unit or "auto")
            norm_dec = m.normalized_decimals() if hasattr(m, "normalized_decimals") else m.decimals
            spec = compiled.to_js_spec(metric_id=m.id, format_type=norm_fmt)
            spec.update({
                "format_type": norm_fmt,
                "number_format": norm_fmt,
                "decimals": norm_dec,
                "units": norm_unit,
                "unit": norm_unit,
                "prefix": str(m.prefix or ""),
                "suffix": str(m.suffix or ""),
                "description": str(m.description or ""),
            })
            out[m.id] = spec
        except Exception as exc:
            log.debug("serialize_semantic_metrics skipped '%s': %s", getattr(m, "name", ""), exc)
    return out


def build_model_report_payload(
    data_model: Any,
    recipes: dict,
    slicers: Optional[list],
    kpis: Optional[list] = None,
    meta_map: Optional[dict] = None,
) -> dict:
    """Build a multi-grain ``LYTRIZE_DATA`` payload for a Relationship Model HTML export.

    Each distinct base table used by charts/KPIs is flattened independently via
    ``data_model.build_export_grain_tables()`` (preserving native grain with
    zero fan-out and encoding 1:N slicer hops as set-valued columns), then
    column-pruned and dictionary-encoded for fast offline browser slicing.
    """
    empty = {"columns": [], "rows": [], "dtypes": {},
             "truncated": False, "total_rows": 0}
    if data_model is None:
        return empty
    try:
        grain = data_model.build_export_grain_tables(
            recipes or {}, slicers or [], kpis or [], meta_map=meta_map or {}
        )
        frames = grain.get("frames") or {}
        default_tbl = str(grain.get("default_table") or "")
        chart_tables = dict(grain.get("chart_tables") or {})
        kpi_tables = dict(grain.get("kpi_tables") or {})
        metric_cols_by_tbl = dict(grain.get("metric_columns") or {})
        if not frames:
            return empty

        # Cross-filter dimension columns from all recipes so clicking a bar/slice
        # on one grain can still filter sibling grains that share that dimension.
        cross_dim_cols: list[str] = []
        for _rec in (recipes or {}).values():
            if isinstance(_rec, dict):
                _cfg = _rec.get("config") if isinstance(_rec.get("config"), dict) else {}
                for _dk in ("x", "x_col", "category", "group_col", "date_col", "time_col", "color", "color_col"):
                    _v = _cfg.get(_dk)
                    if isinstance(_v, str) and _v.strip():
                        cross_dim_cols.append(_v.strip())

        tables_payload: dict[str, dict] = {}
        for tbl_name, frame in frames.items():
            tbl_recipes = {
                uid: rec for uid, rec in (recipes or {}).items()
                if chart_tables.get(str(uid), default_tbl) == tbl_name
            }
            tbl_kpis = [
                k for idx, k in enumerate(kpis or [])
                if kpi_tables.get(str(idx), default_tbl) == tbl_name
            ]
            extra_cols = list(metric_cols_by_tbl.get(tbl_name) or []) + cross_dim_cols
            entry = build_report_payload(
                frame, tbl_recipes, slicers, tbl_kpis, extra_columns=extra_cols
            )
            tables_payload[tbl_name] = entry

        def_entry = tables_payload.get(default_tbl) or next(iter(tables_payload.values()))
        _tbl_cols = {t: list(meta.columns or []) for t, meta in (getattr(data_model, "tables", None) or {}).items()}
        _tbl_aliases = {
            meta.display_name: t
            for t, meta in (getattr(data_model, "tables", None) or {}).items()
            if (getattr(meta, "display_name", "") or "").strip()
        }
        _sem_metrics = serialize_semantic_metrics(
            getattr(data_model, "semantic_catalog", None),
            table_columns=_tbl_cols,
            default_table=default_tbl,
            table_aliases=_tbl_aliases,
        )
        _payload_out = {
            "tables": tables_payload,
            "default_table": default_tbl,
            "chart_tables": chart_tables,
            "kpi_tables": kpi_tables,
            "columns": list(def_entry.get("columns") or []),
            "rows": [],
            "dtypes": dict(def_entry.get("dtypes") or {}),
            "total_rows": int(def_entry.get("total_rows") or 0),
            "truncated": False,
        }
        if _sem_metrics:
            _payload_out["semantic_metrics"] = _sem_metrics
        _sort_orders = _extract_model_sort_orders(data_model, frames, default_table=default_tbl)
        if _sort_orders:
            _payload_out["sort_orders"] = _sort_orders
        return _payload_out
    except Exception:
        log.warning("build_model_report_payload failed; static export", exc_info=True)
        return empty
