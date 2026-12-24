"""Descriptive statistics builder backed by Polars and native table models."""

from __future__ import annotations

import math
import re
from typing import Any, Optional

DESCRIPTIVE_COLUMNS = [
    "Column",
    "Role",
    "Type",
    "Non-Null",
    "Missing %",
    "Unique",
    "Mean",
    "Std",
    "Min",
    "25%",
    "Median",
    "75%",
    "Max",
    "Top Value",
]

_CURRENCY_PREFIX_PATTERNS = (
    (re.compile(r"\(\s*\$\s*\)|(?:^|[\s_\-(])(?:usd|dollar|dollars)(?:$|[\s_\-)])", re.IGNORECASE), "$"),
    (re.compile(r"\(\s*€\s*\)|(?:^|[\s_\-(])(?:eur|euro|euros)(?:$|[\s_\-)])", re.IGNORECASE), "€"),
    (re.compile(r"\(\s*£\s*\)|(?:^|[\s_\-(])(?:gbp|pound|pounds)(?:$|[\s_\-)])", re.IGNORECASE), "£"),
    (re.compile(r"\(\s*₹\s*\)|(?:^|[\s_\-(])(?:inr|rupee|rupees)(?:$|[\s_\-)])", re.IGNORECASE), "₹"),
    (re.compile(r"\(\s*¥\s*\)|(?:^|[\s_\-(])(?:jpy|yen)(?:$|[\s_\-)])", re.IGNORECASE), "¥"),
)
_PERCENT_PATTERN = re.compile(r"\(\s*%\s*\)|%|_pct\b|\bpct\b|\bpercent(?:age)?\b|\brate\b", re.IGNORECASE)
_PAREN_UNIT_PATTERN = re.compile(r"\(([^()]{1,10})\)\s*$")


def detect_column_unit(col_name: str) -> tuple[str, str]:
    """Infer an optional ``(prefix, suffix)`` display unit from *col_name*."""
    name = str(col_name or "").strip()
    if not name:
        return "", ""
    for pat, sym in _CURRENCY_PREFIX_PATTERNS:
        if pat.search(name):
            return sym, ""
    if _PERCENT_PATTERN.search(name):
        return "", "%"
    m = _PAREN_UNIT_PATTERN.search(name)
    if m:
        unit = m.group(1).strip()
        if unit and not unit.isdigit() and len(unit) <= 6 and unit.lower() not in {"id", "no", "num", "qty"}:
            return "", f" {unit}"
    return "", ""


def _trim_decimals(num: float, decimals: int) -> str:
    """Format *num* with up to *decimals* places, trimming trailing zeros."""
    if decimals <= 0:
        return f"{num:,.0f}"
    text = f"{num:,.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def format_auto_stat(
    value: Any,
    *,
    is_percent: bool = False,
    is_count: bool = False,
    unit: tuple[str, str] = ("", ""),
) -> str:
    """Auto-manage decimals and compact units for descriptive overview cells."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return "—"
        if is_count:
            return f"{int(round(value)):,}"
        if is_percent:
            v = float(value)
            if abs(v) < 1e-9:
                return "0%"
            return f"{_trim_decimals(v, 1 if abs(v) >= 1 else 2)}%"

        prefix, suffix = unit if isinstance(unit, tuple) and len(unit) == 2 else ("", "")
        v = float(value)
        abs_v = abs(v)
        sign = "-" if v < 0 else ""

        if abs_v >= 1e12:
            body = f"{_trim_decimals(abs_v / 1e12, 2)}T"
        elif abs_v >= 1e9:
            body = f"{_trim_decimals(abs_v / 1e9, 2)}B"
        elif abs_v >= 1e6:
            body = f"{_trim_decimals(abs_v / 1e6, 2)}M"
        elif abs_v >= 1e4:
            body = f"{_trim_decimals(abs_v / 1e4 * 10, 2)}K" if False else f"{_trim_decimals(abs_v / 1e3, 2)}K"
        elif abs_v == 0:
            body = "0"
        elif abs(v - round(v)) < 1e-9 and abs_v < 1e4:
            body = f"{int(round(abs_v)):,}"
        elif abs_v >= 100:
            body = _trim_decimals(abs_v, 1)
        elif abs_v >= 1:
            body = _trim_decimals(abs_v, 2)
        elif abs_v >= 0.01:
            body = _trim_decimals(abs_v, 3)
        else:
            body = _trim_decimals(abs_v, 4)

        return f"{sign}{prefix}{body}{suffix}"

    text = str(value).strip()
    return text if text else "—"


def _resolve_role_map(columns: list[str], schema: dict[str, Any], classification: Optional[dict]) -> dict[str, str]:
    """Map every column to its human-readable role synced with Column Classification."""
    role_map: dict[str, str] = {}
    if isinstance(classification, dict):
        for c in classification.get("numeric") or []:
            role_map[str(c)] = "Numeric"
        for c in classification.get("categorical") or []:
            role_map[str(c)] = "Categorical"
        for c in classification.get("datetime") or []:
            role_map[str(c)] = "Date/Time"
    for col in columns:
        if col in role_map:
            continue
        dtype = schema.get(col)
        try:
            if dtype is not None and dtype.is_numeric():
                role_map[col] = "Numeric"
            elif dtype is not None and (dtype.is_temporal() or "Date" in str(dtype) or "Datetime" in str(dtype)):
                role_map[col] = "Date/Time"
            else:
                role_map[col] = "Categorical"
        except Exception:
            role_map[col] = "Categorical"
    return role_map


def compute_descriptive_overview(df: Any, classification: Optional[dict] = None) -> dict[str, Any]:
    """Compute a complete, auto-formatted Descriptive Overview table across all columns.

    Syncs column roles with *classification* (from Data Studio's Column Classification),
    computes vectorized Polars aggregations in one pass, and auto-manages decimals and
    compact units.
    """
    import polars as pl

    if df is None:
        return {"columns": list(DESCRIPTIVE_COLUMNS), "rows": [], "sort_values": [], "summary": {}}
    if not isinstance(df, pl.DataFrame):
        df = pl.from_pandas(df)
    total_rows = int(df.height)
    cols = [c for c in df.columns if c != "__lytrize_row_id__"]
    if not cols or total_rows == 0:
        return {
            "columns": list(DESCRIPTIVE_COLUMNS),
            "rows": [],
            "sort_values": [],
            "summary": {"rows": total_rows, "columns": len(cols), "numeric": 0, "categorical": 0, "datetime": 0},
        }

    schema = df.schema
    role_map = _resolve_role_map(cols, schema, classification)

    exprs = []
    num_flags: dict[int, bool] = {}
    dt_flags: dict[int, bool] = {}
    for idx, col in enumerate(cols):
        dtype = schema[col]
        is_num_dtype = bool(dtype.is_numeric())
        is_dt_dtype = bool(dtype.is_temporal())
        role = role_map.get(col, "Categorical")
        compute_num = is_num_dtype and role == "Numeric"
        compute_dt = is_dt_dtype or (role == "Date/Time" and is_dt_dtype)
        num_flags[idx] = compute_num
        dt_flags[idx] = compute_dt

        s = pl.col(col)
        if dtype.is_float():
            s_clean = pl.when(s.is_nan()).then(None).otherwise(s)
        else:
            s_clean = s

        exprs.append(s_clean.count().alias(f"{idx}_count"))
        exprs.append(s_clean.n_unique().alias(f"{idx}_nunique"))

        if compute_num:
            exprs.extend((
                s_clean.mean().alias(f"{idx}_mean"),
                s_clean.std(ddof=1).alias(f"{idx}_std"),
                s_clean.min().alias(f"{idx}_min"),
                s_clean.quantile(0.25, interpolation="linear").alias(f"{idx}_q25"),
                s_clean.quantile(0.50, interpolation="linear").alias(f"{idx}_q50"),
                s_clean.quantile(0.75, interpolation="linear").alias(f"{idx}_q75"),
                s_clean.max().alias(f"{idx}_max"),
            ))
        elif compute_dt:
            exprs.extend((
                s_clean.min().alias(f"{idx}_min"),
                s_clean.max().alias(f"{idx}_max"),
            ))

    agg_row = df.lazy().select(exprs).collect().row(0, named=True)

    # Top value (mode) for every column, including numeric columns
    top_map: dict[str, str] = {}
    for idx, col in enumerate(cols):
        try:
            col_expr = pl.col(col)
            if schema[col].is_float():
                col_expr = pl.when(col_expr.is_nan()).then(None).otherwise(col_expr)
            vc = (
                df.lazy()
                .select(col_expr.alias("__tv"))
                .drop_nulls()
                .group_by("__tv")
                .len()
                .sort(["len", "__tv"], descending=[True, False])
                .limit(1)
                .collect()
            )
            if vc.height > 0:
                val = vc.row(0)[0]
                cnt = int(vc.row(0)[1])
                if num_flags[idx]:
                    s_val = format_auto_stat(val, unit=detect_column_unit(col))
                else:
                    s_val = str(val)
                    if len(s_val) > 28:
                        s_val = s_val[:25] + "…"
                top_map[col] = f"{s_val} ({cnt:,})"
        except Exception:
            pass

    rows: list[list[str]] = []
    sort_values: list[list[Any]] = []
    role_counts = {"Numeric": 0, "Categorical": 0, "Date/Time": 0}

    for idx, col in enumerate(cols):
        role = role_map.get(col, "Categorical")
        role_counts[role] = role_counts.get(role, 0) + 1
        dtype_str = str(schema[col])
        non_null = int(agg_row.get(f"{idx}_count") or 0)
        missing_pct = ((total_rows - non_null) / total_rows * 100.0) if total_rows > 0 else 0.0
        nunique = int(agg_row.get(f"{idx}_nunique") or 0)
        unit = detect_column_unit(col) if num_flags[idx] else ("", "")

        if num_flags[idx]:
            raw_mean = agg_row.get(f"{idx}_mean")
            raw_std = agg_row.get(f"{idx}_std")
            raw_min = agg_row.get(f"{idx}_min")
            raw_q25 = agg_row.get(f"{idx}_q25")
            raw_q50 = agg_row.get(f"{idx}_q50")
            raw_q75 = agg_row.get(f"{idx}_q75")
            raw_max = agg_row.get(f"{idx}_max")
            # Std uses same currency prefix only if not %, never double-scales
            std_unit = unit
            row = [
                col,
                role,
                dtype_str,
                format_auto_stat(non_null, is_count=True),
                format_auto_stat(missing_pct, is_percent=True),
                format_auto_stat(nunique, is_count=True),
                format_auto_stat(raw_mean, unit=unit),
                format_auto_stat(raw_std, unit=std_unit),
                format_auto_stat(raw_min, unit=unit),
                format_auto_stat(raw_q25, unit=unit),
                format_auto_stat(raw_q50, unit=unit),
                format_auto_stat(raw_q75, unit=unit),
                format_auto_stat(raw_max, unit=unit),
                top_map.get(col, "—"),
            ]
            svals = [
                col.lower(), role, dtype_str, non_null, missing_pct, nunique,
                raw_mean, raw_std, raw_min, raw_q25, raw_q50, raw_q75, raw_max, top_map.get(col, "—").lower(),
            ]
        elif dt_flags[idx]:
            raw_min = agg_row.get(f"{idx}_min")
            raw_max = agg_row.get(f"{idx}_max")
            min_s = str(raw_min)[:19] if raw_min is not None else "—"
            max_s = str(raw_max)[:19] if raw_max is not None else "—"
            top_s = top_map.get(col, "—")
            row = [
                col,
                role,
                dtype_str,
                format_auto_stat(non_null, is_count=True),
                format_auto_stat(missing_pct, is_percent=True),
                format_auto_stat(nunique, is_count=True),
                "—", "—", min_s, "—", "—", "—", max_s, top_s,
            ]
            svals = [
                col.lower(), role, dtype_str, non_null, missing_pct, nunique,
                None, None, min_s, None, None, None, max_s, top_s.lower(),
            ]
        else:
            top_s = top_map.get(col, "—")
            row = [
                col,
                role,
                dtype_str,
                format_auto_stat(non_null, is_count=True),
                format_auto_stat(missing_pct, is_percent=True),
                format_auto_stat(nunique, is_count=True),
                "—", "—", "—", "—", "—", "—", "—", top_s,
            ]
            svals = [
                col.lower(), role, dtype_str, non_null, missing_pct, nunique,
                None, None, None, None, None, None, None, top_s.lower(),
            ]

        rows.append(row)
        sort_values.append(svals)

    return {
        "columns": list(DESCRIPTIVE_COLUMNS),
        "rows": rows,
        "sort_values": sort_values,
        "summary": {
            "rows": total_rows,
            "columns": len(cols),
            "numeric": role_counts.get("Numeric", 0),
            "categorical": role_counts.get("Categorical", 0),
            "datetime": role_counts.get("Date/Time", 0),
        },
    }


def run_descriptive(df, roles=None, layout=None, typography=None, **kwargs):
    """Build a semantic Descriptive Statistics table.

    ``df`` is accepted for the analysis-service compatibility API. New callers
    should pass ``polars_dataset`` and avoid crossing the pandas boundary.
    The return shape remains a list of ``(title, chart model)`` pairs, but no
    Plotly figure is created.
    """
    dataset = kwargs.get("polars_dataset")
    if dataset is None:
        from services.polars_engine import ensure_dataset
        dataset = ensure_dataset(df, source="descriptive")
    from services.polars_chart_service import build_descriptive_table_chart
    model = build_descriptive_table_chart(
        dataset, roles=roles, layout=layout, typography=typography)
    return [(model["title"], model)] if model else []
