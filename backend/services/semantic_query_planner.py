"""backend/services/semantic_query_planner.py -- Multi-grain zero-fan-out query planner.

Executes ``AnalyticalQuery`` requests (dimensions + reusable Metrics + filters)
against either a multi-table ``RelationshipModel`` or a single ``pl.DataFrame``:

1. Expands every requested Metric into its ``LeafAggregate`` definitions.
2. Groups leaf aggregates by ``(grain_table, ignore_all, ignore_dims)`` so each
   fact/dimension table is aggregated **independently at its native grain**
   (guaranteeing zero row multiplication across 1:1, N:1, 1:N, and M:N models).
3. Pushes active filters down per grain via ``RelationshipModel.resolve_query_frame``.
4. Stitches the small per-grain aggregated tables on shared dimension keys via
   full-outer join and evaluates post-aggregation expressions (ratios, ``DIVIDE``,
   ``ALL()`` % of total, differences, conditionals).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from services.metric_engine import (
    CompiledMetric,
    LeafAggregate,
    _collect_condition_tables,
    compile_metric,
)
from services.semantic_model import MetricSpec, SemanticCatalog

log = logging.getLogger(__name__)


@dataclass
class AnalyticalQuery:
    """Declarative analytical query consumed by charts, Pivot Tables, and KPIs."""

    dimensions: List[str] = field(default_factory=list)
    metrics: List[MetricSpec | str] = field(default_factory=list)
    filters: Optional[Dict[str, List[dict]]] = None
    sort_by: Optional[str] = None
    descending: bool = True
    limit: Optional[int] = None
    default_table: str = ""
    # Dormant hook for future cloud data warehouse DirectQuery pushdown.
    # Remains False in v2.0.0 so all queries execute locally on Polars.
    allow_source_pushdown: bool = False


@dataclass
class QueryResult:
    """Structured result from ``execute_semantic_query``."""

    df: Any                                     # pl.DataFrame
    dimensions: List[str]
    metric_columns: List[str]
    metric_formats: Dict[str, dict]
    grains_used: List[str]


def _is_relationship_model(source: Any) -> bool:
    return (
        source is not None
        and hasattr(source, "tables")
        and hasattr(source, "resolve_query_frame")
        and isinstance(getattr(source, "tables", None), dict)
    )


def _unwrap_frame(source: Any):
    """Extract an eager Polars DataFrame from a DataFrame, LazyFrame, or PolarsDataset."""
    import polars as pl

    if isinstance(source, pl.DataFrame):
        return source
    if isinstance(source, pl.LazyFrame):
        return source.collect()
    inner = getattr(source, "frame", None)
    if inner is not None:
        return inner.collect() if isinstance(inner, pl.LazyFrame) else inner
    return pl.from_pandas(source)


def _condition_ast_to_polars(node: dict, col_resolver) -> Any:
    """Compile a row-level condition AST into a Polars boolean ``pl.Expr``."""
    import polars as pl

    op = node.get("op")
    if op == "lit":
        return pl.lit(node.get("value"))
    if op == "col":
        actual = col_resolver(node.get("table", ""), node.get("column", ""))
        return pl.col(actual)
    if op == "neg":
        return -_condition_ast_to_polars(node["expr"], col_resolver).cast(pl.Float64, strict=False)
    if op == "not":
        return ~_condition_ast_to_polars(node["expr"], col_resolver).cast(pl.Boolean, strict=False)
    if op == "bin":
        l_e = _condition_ast_to_polars(node["left"], col_resolver).cast(pl.Float64, strict=False)
        r_e = _condition_ast_to_polars(node["right"], col_resolver).cast(pl.Float64, strict=False)
        arith = node["arith"]
        if arith == "+":
            return l_e + r_e
        if arith == "-":
            return l_e - r_e
        if arith == "*":
            return l_e * r_e
        if arith == "/":
            return pl.when(r_e != 0).then(l_e / r_e).otherwise(None)
    if op == "cmp":
        left_node, right_node = node["left"], node["right"]
        l_e = _condition_ast_to_polars(left_node, col_resolver)
        r_e = _condition_ast_to_polars(right_node, col_resolver)
        # Align numeric vs string comparisons cleanly when literal is on either side
        if right_node.get("op") == "lit":
            rv = right_node.get("value")
            if isinstance(rv, (int, float)) and not isinstance(rv, bool):
                l_e = l_e.cast(pl.Float64, strict=False)
            elif isinstance(rv, str):
                l_e = l_e.cast(pl.String, strict=False)
        elif left_node.get("op") == "lit":
            lv = left_node.get("value")
            if isinstance(lv, (int, float)) and not isinstance(lv, bool):
                r_e = r_e.cast(pl.Float64, strict=False)
            elif isinstance(lv, str):
                r_e = r_e.cast(pl.String, strict=False)
        cmp_op = node["cmp"]
        if cmp_op == "==":
            return l_e == r_e
        if cmp_op == "!=":
            return l_e != r_e
        if cmp_op == "<":
            return l_e < r_e
        if cmp_op == "<=":
            return l_e <= r_e
        if cmp_op == ">":
            return l_e > r_e
        if cmp_op == ">=":
            return l_e >= r_e
    if op == "logic":
        args = [_condition_ast_to_polars(a, col_resolver).cast(pl.Boolean, strict=False) for a in node["args"]]
        acc = args[0]
        for nxt in args[1:]:
            acc = (acc & nxt) if node["func"] == "and" else (acc | nxt)
        return acc
    if op == "call":
        fn = str(node.get("func") or "").upper()
        args = [_condition_ast_to_polars(a, col_resolver) for a in (node.get("args") or [])]
        if fn == "DIVIDE":
            num = args[0].cast(pl.Float64, strict=False)
            den = args[1].cast(pl.Float64, strict=False)
            fb = args[2].cast(pl.Float64, strict=False) if len(args) >= 3 else pl.lit(None)
            return pl.when(den.is_not_null() & (den != 0)).then(num / den).otherwise(fb)
        if fn == "IF":
            cond = args[0].cast(pl.Boolean, strict=False).fill_null(False)
            return pl.when(cond).then(args[1]).otherwise(args[2] if len(args) >= 3 else pl.lit(None))
        if fn == "COALESCE":
            return pl.coalesce(args)
        if fn == "ABS":
            return args[0].cast(pl.Float64, strict=False).abs()
        if fn == "ROUND":
            dec = int(node["args"][1].get("value", 0)) if len(node["args"]) >= 2 and node["args"][1].get("op") == "lit" else 0
            return args[0].cast(pl.Float64, strict=False).round(dec)
        if fn == "CEIL":
            return args[0].cast(pl.Float64, strict=False).ceil()
        if fn == "FLOOR":
            return args[0].cast(pl.Float64, strict=False).floor()
        if fn == "POWER":
            return args[0].cast(pl.Float64, strict=False).pow(args[1].cast(pl.Float64, strict=False))
        if fn == "SQRT":
            v = args[0].cast(pl.Float64, strict=False)
            return pl.when(v >= 0).then(v.sqrt()).otherwise(None)
        if fn == "MIN":
            return pl.min_horizontal([a.cast(pl.Float64, strict=False) for a in args])
        if fn == "MAX":
            return pl.max_horizontal([a.cast(pl.Float64, strict=False) for a in args])
        if fn == "AND":
            acc = args[0].cast(pl.Boolean, strict=False)
            for nxt in args[1:]:
                acc = acc & nxt.cast(pl.Boolean, strict=False)
            return acc
        if fn == "OR":
            acc = args[0].cast(pl.Boolean, strict=False)
            for nxt in args[1:]:
                acc = acc | nxt.cast(pl.Boolean, strict=False)
            return acc
        if fn == "NOT":
            return ~args[0].cast(pl.Boolean, strict=False)
    raise ValueError(f"Unsupported condition/row expression node '{op}'.")


def _leaf_to_polars_agg(leaf: LeafAggregate, col_resolver, schema: Optional[Dict[str, Any]] = None) -> Any:
    """Compile one ``LeafAggregate`` into a Polars aggregation expression."""
    import polars as pl

    cond_expr = _condition_ast_to_polars(leaf.condition_ast, col_resolver) if leaf.condition_ast else None

    if leaf.func == "count_rows":
        if cond_expr is not None:
            return cond_expr.fill_null(False).sum().cast(pl.Float64).alias(leaf.alias)
        return pl.len().cast(pl.Float64).alias(leaf.alias)

    actual_col_name: Optional[str] = None
    if leaf.value_ast is not None:
        base = _condition_ast_to_polars(leaf.value_ast, col_resolver)
    else:
        actual_col_name = col_resolver(leaf.table, leaf.column or "")
        base = pl.col(actual_col_name)
    if cond_expr is not None:
        base = pl.when(cond_expr.fill_null(False)).then(base).otherwise(None)

    col_dtype = schema.get(actual_col_name) if (schema and actual_col_name) else None
    is_numeric_col = bool(col_dtype is not None and hasattr(col_dtype, "is_numeric") and col_dtype.is_numeric())
    if is_numeric_col:
        num_base = base.cast(pl.Float64, strict=False).fill_nan(None)
    else:
        raw_str = base.cast(pl.String, strict=False).str.strip_chars()
        is_acct_neg = raw_str.str.starts_with("(") & raw_str.str.ends_with(")")
        is_eu = raw_str.str.contains(r"^[^0-9]*-?\d{1,3}(?:\.\d{3})+,\d+\D*$") | (
            raw_str.str.contains(r"^[^0-9]*-?\d+,\d{1,2}\D*$") & ~raw_str.str.contains(r"\.")
        )
        eu_norm = raw_str.str.replace_all(r"\.", "").str.replace_all(",", ".")
        norm_str = pl.when(is_eu).then(eu_norm).otherwise(raw_str)
        cleaned = (
            norm_str.str.replace_all(r"[^0-9.\-]", "")
            .cast(pl.Float64, strict=False)
        )
        parsed_str = pl.when(is_acct_neg).then(-cleaned.abs()).otherwise(cleaned)
        num_base = (
            pl.when(base.cast(pl.Float64, strict=False).is_not_null())
            .then(base.cast(pl.Float64, strict=False))
            .otherwise(parsed_str)
            .fill_nan(None)
        )
    if leaf.func == "sum":
        return num_base.sum().alias(leaf.alias)
    if leaf.func == "mean":
        return num_base.mean().alias(leaf.alias)
    if leaf.func == "median":
        return num_base.median().alias(leaf.alias)
    if leaf.func == "min":
        return num_base.min().alias(leaf.alias)
    if leaf.func == "max":
        return num_base.max().alias(leaf.alias)
    if leaf.func == "count":
        return base.is_not_null().sum().cast(pl.Float64).alias(leaf.alias)
    if leaf.func == "n_unique":
        return base.drop_nulls().n_unique().cast(pl.Float64).alias(leaf.alias)
    raise ValueError(f"Unsupported aggregate function '{leaf.func}'.")


def _post_ast_to_polars(node: dict) -> Any:
    """Compile a post-aggregation AST referencing leaf aliases into a ``pl.Expr``."""
    import polars as pl

    op = node.get("op")
    if op == "lit":
        return pl.lit(node.get("value"))
    if op == "leaf":
        return pl.col(node["alias"]).cast(pl.Float64, strict=False)
    if op == "neg":
        return -_post_ast_to_polars(node["expr"])
    if op == "not":
        return ~_post_ast_to_polars(node["expr"]).cast(pl.Boolean, strict=False)
    if op == "bin":
        l_e = _post_ast_to_polars(node["left"]).cast(pl.Float64, strict=False)
        r_e = _post_ast_to_polars(node["right"]).cast(pl.Float64, strict=False)
        arith = node["arith"]
        if arith == "+":
            return l_e + r_e
        if arith == "-":
            return l_e - r_e
        if arith == "*":
            return l_e * r_e
        if arith == "/":
            return pl.when(r_e.is_not_null() & (r_e != 0)).then(l_e / r_e).otherwise(None)
    if op == "cmp":
        l_e = _post_ast_to_polars(node["left"])
        r_e = _post_ast_to_polars(node["right"])
        cmp_op = node["cmp"]
        if cmp_op == "==":
            return l_e == r_e
        if cmp_op == "!=":
            return l_e != r_e
        if cmp_op == "<":
            return l_e < r_e
        if cmp_op == "<=":
            return l_e <= r_e
        if cmp_op == ">":
            return l_e > r_e
        if cmp_op == ">=":
            return l_e >= r_e
    if op == "logic":
        args = [_post_ast_to_polars(a).cast(pl.Boolean, strict=False) for a in node["args"]]
        acc = args[0]
        for nxt in args[1:]:
            acc = (acc & nxt) if node["func"] == "and" else (acc | nxt)
        return acc
    if op == "call":
        fn = node["func"]
        args = [_post_ast_to_polars(a) for a in node["args"]]
        if fn == "DIVIDE":
            num = args[0].cast(pl.Float64, strict=False)
            den = args[1].cast(pl.Float64, strict=False)
            fb = args[2].cast(pl.Float64, strict=False) if len(args) >= 3 else pl.lit(None)
            return pl.when(den.is_not_null() & (den != 0)).then(num / den).otherwise(fb)
        if fn == "IF":
            cond = args[0].cast(pl.Boolean, strict=False).fill_null(False)
            return pl.when(cond).then(args[1]).otherwise(args[2] if len(args) >= 3 else pl.lit(None))
        if fn == "COALESCE":
            return pl.coalesce(args)
        if fn == "ABS":
            return args[0].cast(pl.Float64, strict=False).abs()
        if fn == "ROUND":
            dec = int(node["args"][1].get("value", 0)) if len(node["args"]) >= 2 and node["args"][1].get("op") == "lit" else 0
            return args[0].cast(pl.Float64, strict=False).round(dec)
        if fn == "CEIL":
            return args[0].cast(pl.Float64, strict=False).ceil()
        if fn == "FLOOR":
            return args[0].cast(pl.Float64, strict=False).floor()
        if fn == "POWER":
            return args[0].cast(pl.Float64, strict=False).pow(args[1].cast(pl.Float64, strict=False))
        if fn == "SQRT":
            v = args[0].cast(pl.Float64, strict=False)
            return pl.when(v >= 0).then(v.sqrt()).otherwise(None)
        if fn == "MIN":
            return pl.min_horizontal([a.cast(pl.Float64, strict=False) for a in args])
        if fn == "MAX":
            return pl.max_horizontal([a.cast(pl.Float64, strict=False) for a in args])
        if fn == "AND":
            acc = args[0].cast(pl.Boolean, strict=False)
            for nxt in args[1:]:
                acc = acc & nxt.cast(pl.Boolean, strict=False)
            return acc
        if fn == "OR":
            acc = args[0].cast(pl.Boolean, strict=False)
            for nxt in args[1:]:
                acc = acc | nxt.cast(pl.Boolean, strict=False)
            return acc
        if fn == "NOT":
            return ~args[0].cast(pl.Boolean, strict=False)
    raise ValueError(f"Unsupported post-aggregation node '{op}'.")


def _resolve_dim_spec(source: Any, dim: str, default_table: str) -> Tuple[str, str, str]:
    """Return ``(table, raw_col, output_dim_name)`` for a requested grouping dimension."""
    if not _is_relationship_model(source):
        return ("", dim, dim)
    t, c = source.find_column_table(dim, preferred_table=default_table)
    return (t or default_table, c, dim)


def _strip_filter_cols(
    filters: Optional[Dict[str, List[dict]]],
    cols_to_strip: Tuple[str, ...],
) -> Optional[Dict[str, List[dict]]]:
    """Remove filter specs matching any column in ``cols_to_strip``.

    Qualified entries (``Table.Column``) only strip filters on that specific
    table; unqualified entries strip matching column names on any table.
    """
    if not filters or not cols_to_strip:
        return filters
    qualified_set = {c for c in cols_to_strip if "." in c}
    bare_set = {c for c in cols_to_strip if "." not in c}
    out: Dict[str, List[dict]] = {}
    for t, specs in filters.items():
        kept = []
        for sp in specs:
            col = str(sp.get("column") or "")
            if f"{t}.{col}" in qualified_set or col in qualified_set or col in bare_set:
                continue
            kept.append(sp)
        if kept:
            out[t] = kept
    return out or None


def _is_marked_date_table(source: Any, tbl_name: str) -> bool:
    if not tbl_name or not _is_relationship_model(source):
        return False
    mt = source.tables.get(tbl_name)
    return bool(mt is not None and getattr(mt, "is_date_table", False))


def _strip_table_filters(
    filters: Optional[Dict[str, List[dict]]],
    table_name: str,
) -> Optional[Dict[str, List[dict]]]:
    """Remove ALL filter specs targeting *table_name* (e.g. Calendar.Year/Quarter/Month/Date)."""
    if not filters or not table_name:
        return filters
    out = {t: specs for t, specs in filters.items() if t != table_name and specs}
    return out or None


def _parse_date_series_for_ti(dt_series: "pl.Series") -> "pl.Series":
    import polars as pl
    from services.relationship_model import _parse_date_expr_polars

    if dt_series.dtype == pl.Date:
        return dt_series
    if dt_series.dtype == pl.Datetime or isinstance(dt_series.dtype, pl.Datetime):
        return dt_series.dt.date()
    if dt_series.dtype == pl.Utf8 or dt_series.dtype == pl.String:
        return pl.DataFrame({"__d": dt_series}).select(
            _parse_date_expr_polars("__d").alias("__d")
        )["__d"]
    return dt_series.cast(pl.Date, strict=False)


def _apply_time_intel_frame(
    grain_df: "pl.DataFrame",
    date_col: str,
    ti: Dict[str, Any],
    *,
    ref_min: Any = None,
    ref_max: Any = None,
) -> "pl.DataFrame":
    """Filter ``grain_df`` to the target Time Intelligence window for scalar / KPI evaluation."""
    import calendar
    import datetime as _dt
    import polars as pl

    if grain_df.height == 0 or date_col not in grain_df.columns:
        return grain_df

    parsed = _parse_date_series_for_ti(grain_df[date_col])
    if ref_min is not None and ref_max is not None:
        min_d, max_d = ref_min, ref_max
    else:
        non_null = parsed.drop_nulls()
        if len(non_null) == 0:
            return grain_df.head(0)
        max_d = non_null.max()
        min_d = non_null.min()
    if not isinstance(max_d, _dt.date) or not isinstance(min_d, _dt.date):
        return grain_df

    kind = str(ti.get("kind") or "").lower()

    def _shift_months(d: _dt.date, delta_months: int) -> _dt.date:
        y = d.year + (d.month - 1 + delta_months) // 12
        m = (d.month - 1 + delta_months) % 12 + 1
        last_day = calendar.monthrange(y, m)[1]
        return _dt.date(y, m, min(d.day, last_day))

    if kind == "ytd":
        lo, hi = _dt.date(max_d.year, 1, 1), max_d
    elif kind == "qtd":
        q_start_m = ((max_d.month - 1) // 3) * 3 + 1
        lo, hi = _dt.date(max_d.year, q_start_m, 1), max_d
    elif kind == "mtd":
        lo, hi = _dt.date(max_d.year, max_d.month, 1), max_d
    elif kind == "prev_year":
        lo, hi = _shift_months(min_d, -12), _shift_months(max_d, -12)
    elif kind == "prev_quarter":
        lo, hi = _shift_months(min_d, -3), _shift_months(max_d, -3)
    elif kind == "prev_month":
        lo, hi = _shift_months(min_d, -1), _shift_months(max_d, -1)
    elif kind in ("rolling_sum", "rolling_avg"):
        periods = max(1, int(ti.get("periods") or 30))
        lo, hi = max_d - _dt.timedelta(days=periods - 1), max_d
    else:
        return grain_df

    mask = (parsed >= lo) & (parsed <= hi)
    return grain_df.filter(mask)


def _shift_calendar_key(raw_val: Any, delta_months: int) -> Any:
    """Shift a date/month/quarter/year bucket key by ``delta_months`` for calendar-offset lookup."""
    import calendar
    import datetime as _dt
    import re as _re

    if raw_val is None:
        return None
    if isinstance(raw_val, _dt.datetime):
        y = raw_val.year + (raw_val.month - 1 + delta_months) // 12
        m = (raw_val.month - 1 + delta_months) % 12 + 1
        d = min(raw_val.day, calendar.monthrange(y, m)[1])
        return raw_val.replace(year=y, month=m, day=d)
    if isinstance(raw_val, _dt.date):
        y = raw_val.year + (raw_val.month - 1 + delta_months) // 12
        m = (raw_val.month - 1 + delta_months) % 12 + 1
        d = min(raw_val.day, calendar.monthrange(y, m)[1])
        return _dt.date(y, m, d)
    s = str(raw_val).strip()
    m_ymd = _re.match(r"^(\d{4})-(\d{2})-(\d{2})(.*)$", s)
    if m_ymd:
        yr, mo, dy, tail = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)), m_ymd.group(4)
        ny = yr + (mo - 1 + delta_months) // 12
        nm = (mo - 1 + delta_months) % 12 + 1
        nd = min(dy, calendar.monthrange(ny, nm)[1])
        return f"{ny:04d}-{nm:02d}-{nd:02d}{tail}"
    m_ym = _re.match(r"^(\d{4})-(\d{2})$", s)
    if m_ym:
        yr, mo = int(m_ym.group(1)), int(m_ym.group(2))
        ny = yr + (mo - 1 + delta_months) // 12
        nm = (mo - 1 + delta_months) % 12 + 1
        return f"{ny:04d}-{nm:02d}"
    m_yq = _re.match(r"^(\d{4})-Q([1-4])$", s, _re.IGNORECASE)
    if m_yq:
        yr, q = int(m_yq.group(1)), int(m_yq.group(2))
        total_q = yr * 4 + (q - 1) + (delta_months // 3)
        ny, nq = divmod(total_q, 4)
        return f"{ny:04d}-Q{nq + 1}"
    m_y = _re.match(r"^(\d{4})$", s)
    if m_y:
        yr = int(m_y.group(1))
        return f"{yr + (delta_months // 12):04d}"
    return None


def _apply_grouped_time_intel(
    grouped: "pl.DataFrame",
    dim_col: str,
    alias: str,
    ti: Dict[str, Any],
    partition_dims: Optional[List[str]] = None,
) -> "pl.DataFrame":
    """Apply grouped Time Intelligence (YTD/QTD/MTD cumulative, calendar-offset lag, or rolling) over a sorted date axis."""
    import polars as pl

    if grouped.height == 0 or dim_col not in grouped.columns or alias not in grouped.columns:
        return grouped
    kind = str(ti.get("kind") or "").lower()
    part_cols = [p for p in (partition_dims or []) if p in grouped.columns and p != dim_col]
    dim_dtype = grouped.schema.get(dim_col)
    _parsed_dim = None
    if dim_dtype is not None and not (dim_dtype == pl.Date or isinstance(dim_dtype, pl.Datetime)):
        try:
            _parsed_raw = _parse_date_series_for_ti(grouped[dim_col])
            if _parsed_raw.null_count() < grouped.height:
                _parsed_dim = _parsed_raw
        except Exception:
            _parsed_dim = None

    if _parsed_dim is not None:
        df_sorted = (
            grouped.with_columns(_parsed_dim.alias("__ly_ti_sort_date"))
            .sort(part_cols + ["__ly_ti_sort_date", dim_col], nulls_last=True)
        )
        _parsed_dim = df_sorted["__ly_ti_sort_date"]
        df_sorted = df_sorted.drop("__ly_ti_sort_date")
    else:
        sort_cols = part_cols + [dim_col]
        df_sorted = grouped.sort(sort_cols, nulls_last=True)

    if kind == "ytd":
        if dim_dtype is not None and (dim_dtype == pl.Date or isinstance(dim_dtype, pl.Datetime)):
            yr_expr = pl.col(dim_col).dt.year().cast(pl.Utf8)
        elif _parsed_dim is not None:
            df_sorted = df_sorted.with_columns(_parsed_dim.dt.year().cast(pl.Utf8).alias("__ly_ti_yr"))
            yr_expr = pl.col("__ly_ti_yr")
        else:
            yr_expr = pl.col(dim_col).cast(pl.Utf8).str.slice(0, 4)
        over_keys = [pl.col(p) for p in part_cols] + [yr_expr]
        out_df = df_sorted.with_columns(pl.col(alias).fill_null(0.0).cum_sum().over(over_keys).alias(alias))
        return out_df.drop("__ly_ti_yr") if "__ly_ti_yr" in out_df.columns else out_df
    if kind == "mtd":
        if dim_dtype is not None and (dim_dtype == pl.Date or isinstance(dim_dtype, pl.Datetime)):
            grp_expr = pl.col(dim_col).dt.strftime("%Y-%m")
        elif _parsed_dim is not None:
            df_sorted = df_sorted.with_columns(_parsed_dim.dt.strftime("%Y-%m").alias("__ly_ti_ym"))
            grp_expr = pl.col("__ly_ti_ym")
        else:
            grp_expr = pl.col(dim_col).cast(pl.Utf8).str.slice(0, 7)
        over_keys = [pl.col(p) for p in part_cols] + [grp_expr]
        out_df = df_sorted.with_columns(pl.col(alias).fill_null(0.0).cum_sum().over(over_keys).alias(alias))
        return out_df.drop("__ly_ti_ym") if "__ly_ti_ym" in out_df.columns else out_df
    if kind == "qtd":
        if dim_dtype is not None and (dim_dtype == pl.Date or isinstance(dim_dtype, pl.Datetime)):
            grp_expr = (pl.col(dim_col).dt.year().cast(pl.Utf8) + pl.lit("-Q") + pl.col(dim_col).dt.quarter().cast(pl.Utf8))
        elif _parsed_dim is not None:
            df_sorted = df_sorted.with_columns(
                (_parsed_dim.dt.year().cast(pl.Utf8) + pl.lit("-Q") + _parsed_dim.dt.quarter().cast(pl.Utf8)).alias("__ly_ti_yq")
            )
            grp_expr = pl.col("__ly_ti_yq")
        else:
            parsed = pl.col(dim_col).cast(pl.Utf8).str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False)
            grp_expr = pl.when(parsed.is_not_null()).then(
                parsed.dt.year().cast(pl.Utf8) + pl.lit("-Q") + parsed.dt.quarter().cast(pl.Utf8)
            ).otherwise(pl.col(dim_col).cast(pl.Utf8).str.slice(0, 7))
        over_keys = [pl.col(p) for p in part_cols] + [grp_expr]
        out_df = df_sorted.with_columns(pl.col(alias).fill_null(0.0).cum_sum().over(over_keys).alias(alias))
        return out_df.drop("__ly_ti_yq") if "__ly_ti_yq" in out_df.columns else out_df
    if kind in ("prev_year", "prev_month", "prev_quarter"):
        delta_m = {"prev_year": -12, "prev_quarter": -3, "prev_month": -1}[kind]
        dim_vals = df_sorted[dim_col].to_list()
        part_tuples = (
            list(zip(*(df_sorted[p].to_list() for p in part_cols)))
            if part_cols
            else [() for _ in range(df_sorted.height)]
        )
        alias_vals = df_sorted[alias].to_list()
        lookup = {
            (part_tuples[i], dim_vals[i]): alias_vals[i]
            for i in range(df_sorted.height)
            if dim_vals[i] is not None
        }
        shifted_vals = []
        any_parsed = False
        for i in range(df_sorted.height):
            prev_k = _shift_calendar_key(dim_vals[i], delta_m)
            if prev_k is not None:
                any_parsed = True
                shifted_vals.append(lookup.get((part_tuples[i], prev_k)))
            else:
                shifted_vals.append(None)
        if any_parsed:
            return df_sorted.with_columns(pl.Series(alias, shifted_vals, dtype=pl.Float64))
        if kind == "prev_year":
            return df_sorted.with_columns(pl.lit(None, dtype=pl.Float64).alias(alias))
        shift_expr = pl.col(alias).shift(1)
        if part_cols:
            shift_expr = shift_expr.over([pl.col(p) for p in part_cols])
        return df_sorted.with_columns(shift_expr.alias(alias))
    if kind == "rolling_sum":
        win = max(1, int(ti.get("periods") or 3))
        expr = pl.col(alias).rolling_sum(window_size=win, min_samples=1)
        if part_cols:
            expr = expr.over([pl.col(p) for p in part_cols])
        return df_sorted.with_columns(expr.alias(alias))
    if kind == "rolling_avg":
        win = max(1, int(ti.get("periods") or 3))
        expr = pl.col(alias).rolling_mean(window_size=win, min_samples=1)
        if part_cols:
            expr = expr.over([pl.col(p) for p in part_cols])
        return df_sorted.with_columns(expr.alias(alias))
    return df_sorted


def execute_semantic_query(
    source: Any,
    query: AnalyticalQuery,
    *,
    catalog: Optional[SemanticCatalog] = None,
) -> QueryResult:
    """Execute *query* against a ``RelationshipModel`` or single ``pl.DataFrame``."""
    import polars as pl

    is_model = _is_relationship_model(source)
    eff_catalog = catalog
    if eff_catalog is None and is_model:
        eff_catalog = getattr(source, "semantic_catalog", None)
    default_tbl = query.default_table or (getattr(source, "default_table", "") if is_model else "")

    # 1. Compile all requested Metrics
    compiled_specs: List[Tuple[str, CompiledMetric, dict]] = []
    used_names: Dict[str, int] = {}
    for item in query.metrics:
        if isinstance(item, MetricSpec):
            spec = item
        else:
            raw_ref = str(item or "").strip()
            spec = eff_catalog.resolve(raw_ref) if eff_catalog is not None else None
            if spec is None:
                spec = MetricSpec(name=raw_ref, formula=raw_ref, table_hint=default_tbl)
        cm = compile_metric(
            spec,
            source,
            catalog=eff_catalog,
            default_table=spec.table_hint or default_tbl,
        )
        out_name = spec.name
        if out_name in used_names:
            used_names[out_name] += 1
            out_name = f"{out_name} ({used_names[out_name]})"
        else:
            used_names[out_name] = 1
        compiled_specs.append((out_name, cm, spec.to_dict()))

    # 2. Prefix leaf aliases per metric so multiple metrics never collide
    all_leaves: List[LeafAggregate] = []
    metric_post_asts: List[Tuple[str, dict]] = []
    for m_idx, (out_name, cm, _meta) in enumerate(compiled_specs):
        remap: Dict[str, str] = {}
        for la in cm.leaf_aggs:
            unique_alias = f"__m{m_idx}_{la.alias}"
            remap[la.alias] = unique_alias
            all_leaves.append(
                LeafAggregate(
                    alias=unique_alias,
                    func=la.func,
                    table=la.table,
                    column=la.column,
                    condition_ast=la.condition_ast,
                    ignore_all=la.ignore_all,
                    ignore_dims=la.ignore_dims,
                    value_ast=la.value_ast,
                    ignore_grouping_only=la.ignore_grouping_only,
                    override_dims=la.override_dims,
                    time_intel=la.time_intel,
                    use_relationship=la.use_relationship,
                )
            )
        from services.metric_engine import _remap_leaf_aliases
        metric_post_asts.append((out_name, _remap_leaf_aliases(cm.post_ast, remap)))

    dim_infos = [_resolve_dim_spec(source, d, default_tbl) for d in (query.dimensions or [])]
    dim_names = [d[2] for d in dim_infos]

    # 3. Group leaves by (grain_table, ignore_all, ignore_grouping_only, ignore_dims, override_dims, time_intel, use_relationship)
    buckets: Dict[Tuple[Any, ...], List[LeafAggregate]] = {}
    for la in all_leaves:
        ti_key = tuple(sorted(la.time_intel.items())) if la.time_intel else ()
        key = (
            la.table,
            la.ignore_all,
            la.ignore_grouping_only,
            la.ignore_dims,
            la.override_dims,
            ti_key,
            la.use_relationship,
        )
        buckets.setdefault(key, []).append(la)

    stitched: Optional[pl.DataFrame] = None
    scalar_broadcasts: Dict[str, Any] = {}
    grains_used: List[str] = []

    for (
        grain_tbl,
        ignore_all,
        ignore_grouping_only,
        ignore_dims,
        override_dims,
        ti_key,
        use_rel,
    ), bucket_leaves in buckets.items():
        ti_spec = dict(ti_key) if ti_key else None
        if grain_tbl and grain_tbl not in grains_used:
            grains_used.append(grain_tbl)

        # Determine effective grouping dimensions for this bucket
        if ignore_all or ignore_grouping_only or not dim_infos:
            eff_dims: List[Tuple[str, str, str]] = []
        else:
            ignored_set = set(ignore_dims)
            eff_dims = [
                di for di in dim_infos
                if di[2] not in ignored_set and f"{di[0]}.{di[1]}" not in ignored_set and di[1] not in ignored_set
            ]

        # Build the minimal grain DataFrame (with filter pushdown & only needed columns)
        if is_model:
            req_cols: Dict[str, List[str]] = {}
            base_tbl = grain_tbl or default_tbl
            req_cols.setdefault(base_tbl, [])
            for la in bucket_leaves:
                if la.column and la.column not in req_cols[base_tbl]:
                    req_cols[base_tbl].append(la.column)
                for ct in _collect_condition_tables(la.condition_ast):
                    req_cols.setdefault(ct, [])
                _collect_condition_cols(la.condition_ast, req_cols, base_tbl)
                if la.value_ast is not None:
                    for vt in _collect_condition_tables(la.value_ast):
                        req_cols.setdefault(vt, [])
                    _collect_condition_cols(la.value_ast, req_cols, base_tbl)
            if ti_spec and ti_spec.get("date_col"):
                ti_tbl = str(ti_spec.get("date_table") or base_tbl)
                ti_col = str(ti_spec["date_col"])
                req_cols.setdefault(ti_tbl, [])
                if ti_col not in req_cols[ti_tbl]:
                    req_cols[ti_tbl].append(ti_col)
            for dtbl, dcol, _dout in eff_dims:
                target_t = dtbl or base_tbl
                req_cols.setdefault(target_t, [])
                if dcol not in req_cols[target_t]:
                    req_cols[target_t].append(dcol)

            # Drop empty table lists for non-base tables; keep base_tbl all-cols if empty (e.g. COUNT_ROWS)
            clean_req = {t: cols for t, cols in req_cols.items() if cols}
            if base_tbl not in clean_req:
                # Ensure at least one column is projected from base_tbl
                bframe = source.get_frame(base_tbl)
                if bframe is not None and bframe.columns:
                    clean_req[base_tbl] = [bframe.columns[0]]

            eff_filters = None if ignore_all else query.filters
            strip_cols = tuple(sorted(set(ignore_dims) | set(override_dims)))
            if eff_filters and strip_cols:
                eff_filters = _strip_filter_cols(eff_filters, strip_cols)

            active_model = source
            if use_rel and hasattr(source, "with_active_relationship"):
                active_model = source.with_active_relationship(use_rel[0], use_rel[1])

            grain_df = active_model.resolve_query_frame(
                base_tbl,
                required_columns=clean_req or None,
                filters=eff_filters or None,
                deduplicate_lookups=True,
                qualify_linked_columns=True,
            )

            def _resolve_col(t: str, c: str, _base=base_tbl, _cols=set(grain_df.columns)) -> str:
                if t and t != _base and f"{t}.{c}" in _cols:
                    return f"{t}.{c}"
                if c in _cols:
                    return c
                if t and f"{t}.{c}" in _cols:
                    return f"{t}.{c}"
                raise ValueError(f"Column '{t}.{c}' missing from resolved grain frame '{_base}'.")
        else:
            grain_df = _unwrap_frame(source)
            eff_single_filters = None if ignore_all else _strip_filter_cols(
                query.filters, tuple(sorted(set(ignore_dims) | set(override_dims)))
            )
            if eff_single_filters:
                from services.filter_service import apply_specs
                for _t, specs in eff_single_filters.items():
                    if specs:
                        grain_df = apply_specs(grain_df, specs)

            def _resolve_col(t: str, c: str, _cols=set(grain_df.columns)) -> str:
                if c in _cols:
                    return c
                raise ValueError(f"Column '{c}' not found in dataset.")

        agg_exprs = [_leaf_to_polars_agg(la, _resolve_col, schema=grain_df.schema) for la in bucket_leaves]

        if not eff_dims:
            # Scalar aggregation (KPI, ALL(), or ALLSELECTED() total)
            ti_kind = str((ti_spec or {}).get("kind") or "").lower()
            dt_actual_ti: Optional[str] = None
            if ti_spec and ti_spec.get("date_col"):
                dt_tbl = str(ti_spec.get("date_table") or "")
                dt_col = str(ti_spec["date_col"])
                dt_actual_ti = _resolve_col(dt_tbl, dt_col)
                ref_min = ref_max = None
                if grain_df.height > 0 and dt_actual_ti in grain_df.columns:
                    _parsed_ref = _parse_date_series_for_ti(grain_df[dt_actual_ti]).drop_nulls()
                    if len(_parsed_ref) > 0:
                        ref_min = _parsed_ref.min()
                        ref_max = _parsed_ref.max()
                # Re-resolve with ONLY the Time Intelligence date column filters stripped so
                # prev_year/ytd/qtd/mtd/rolling can reach prior dates while keeping non-date slicers.
                if ref_min is not None and ref_max is not None and ti_kind in (
                    "ytd", "qtd", "mtd", "prev_year", "prev_quarter", "prev_month", "rolling_sum", "rolling_avg"
                ):
                    ti_strip = (f"{dt_tbl}.{dt_col}", dt_col) if dt_tbl else (dt_col,)
                    if is_model:
                        ti_filters = None if ignore_all else _strip_filter_cols(eff_filters, ti_strip)
                        if ti_filters and _is_marked_date_table(active_model, dt_tbl):
                            ti_filters = _strip_table_filters(ti_filters, dt_tbl)
                        if ti_filters != eff_filters:
                            grain_df = active_model.resolve_query_frame(
                                base_tbl,
                                required_columns=clean_req or None,
                                filters=ti_filters or None,
                                deduplicate_lookups=True,
                                qualify_linked_columns=True,
                            )
                    else:
                        ti_single_filters = None if ignore_all else _strip_filter_cols(eff_single_filters, ti_strip)
                        if ti_single_filters != eff_single_filters:
                            grain_df = _unwrap_frame(source)
                            if ti_single_filters:
                                from services.filter_service import apply_specs
                                for _t, specs in ti_single_filters.items():
                                    if specs:
                                        grain_df = apply_specs(grain_df, specs)
                grain_df = _apply_time_intel_frame(
                    grain_df, dt_actual_ti, ti_spec, ref_min=ref_min, ref_max=ref_max
                )
            if grain_df.height == 0:
                row_vals = {
                    la.alias: (0.0 if la.func in ("count", "count_rows", "n_unique") else None)
                    for la in bucket_leaves
                }
            elif ti_kind == "rolling_avg" and dt_actual_ti and dt_actual_ti in grain_df.columns:
                daily_df = (
                    grain_df.with_columns(_parse_date_series_for_ti(grain_df[dt_actual_ti]).alias("__ti_day__"))
                    .filter(pl.col("__ti_day__").is_not_null())
                    .group_by("__ti_day__")
                    .agg(agg_exprs)
                )
                if daily_df.height == 0:
                    row_vals = {la.alias: None for la in bucket_leaves}
                else:
                    mean_row = daily_df.select([pl.col(la.alias).mean().alias(la.alias) for la in bucket_leaves])
                    row_vals = {la.alias: mean_row[la.alias][0] for la in bucket_leaves}
            else:
                agg_row = grain_df.select(agg_exprs)
                row_vals = {la.alias: agg_row[la.alias][0] for la in bucket_leaves}
            if not dim_names:
                scalar_broadcasts.update(row_vals)
            else:
                scalar_broadcasts.update(row_vals)
            continue

        # Grouped aggregation at this grain
        group_exprs = []
        group_out_names = []
        for dtbl, dcol, dout in eff_dims:
            actual_d = _resolve_col(dtbl, dcol)
            group_exprs.append(pl.col(actual_d).alias(dout))
            group_out_names.append(dout)

        # When Time Intelligence is active on a marked date table and the user has
        # date-table slicers (e.g. Calendar.Year == 2025), strip ALL filters on dt_tbl
        # before computing shifted lags/cumulative windows, then re-apply the user's
        # date window to the grouped result.
        ti_allowed_keys = None
        if ti_spec and group_out_names and is_model:
            ti_kind_g = str(ti_spec.get("kind") or "").lower()
            dt_tbl_g = str(ti_spec.get("date_table") or "")
            dt_col_g = str(ti_spec.get("date_col") or "")
            if (
                ti_kind_g in (
                    "ytd", "qtd", "mtd", "prev_year", "prev_quarter", "prev_month", "rolling_sum", "rolling_avg"
                )
                and not ignore_all
                and eff_filters
                and _is_marked_date_table(active_model, dt_tbl_g)
            ):
                ti_strip_g = (f"{dt_tbl_g}.{dt_col_g}", dt_col_g) if dt_col_g else ()
                ti_filters_g = _strip_filter_cols(eff_filters, ti_strip_g) if ti_strip_g else eff_filters
                ti_filters_g = _strip_table_filters(ti_filters_g, dt_tbl_g)
                if ti_filters_g != eff_filters:
                    ti_allowed_keys = grain_df.select(group_exprs).unique()
                    grain_df = active_model.resolve_query_frame(
                        base_tbl,
                        required_columns=clean_req or None,
                        filters=ti_filters_g or None,
                        deduplicate_lookups=True,
                        qualify_linked_columns=True,
                    )

        grouped = grain_df.group_by(group_exprs, maintain_order=True).agg(agg_exprs)
        if ti_spec and group_out_names:
            ti_date_col = str(ti_spec.get("date_col") or "").strip()
            ti_date_tbl = str(ti_spec.get("date_table") or "").strip()
            date_axis = None
            for d_out in group_out_names:
                if d_out == ti_date_col or (ti_date_tbl and d_out == f"{ti_date_tbl}.{ti_date_col}"):
                    date_axis = d_out
                    break
            if date_axis is None:
                for d_out in group_out_names:
                    dt_d = grouped.schema.get(d_out)
                    if dt_d is not None and (dt_d in (pl.Date, pl.Datetime) or isinstance(dt_d, pl.Datetime)):
                        date_axis = d_out
                        break
            if date_axis is None:
                date_axis = group_out_names[0]
            part_dims = [d for d in group_out_names if d != date_axis]
            for la in bucket_leaves:
                grouped = _apply_grouped_time_intel(
                    grouped, date_axis, la.alias, ti_spec, partition_dims=part_dims
                )
            if ti_allowed_keys is not None:
                grouped = grouped.join(ti_allowed_keys, on=group_out_names, how="semi")
        if stitched is None:
            stitched = grouped
        else:
            join_keys = [k for k in group_out_names if k in stitched.columns]
            if join_keys:
                stitched = stitched.join(grouped, on=join_keys, how="full", coalesce=True, join_nulls=True)
            else:
                stitched = stitched.join(grouped, how="cross")

    # 4. Assemble final frame & attach scalar/ALL broadcasts
    if stitched is None:
        # Pure scalar query (e.g. KPI card with 0 dimensions)
        stitched = pl.DataFrame({k: [v] for k, v in scalar_broadcasts.items()})
    elif scalar_broadcasts:
        stitched = stitched.with_columns([pl.lit(v).cast(pl.Float64).alias(k) for k, v in scalar_broadcasts.items()])

    # 5. Evaluate post-aggregation expressions for each Metric
    post_exprs = [_post_ast_to_polars(ast).alias(out_name) for out_name, ast in metric_post_asts]
    stitched = stitched.with_columns(post_exprs)

    metric_cols = [name for name, _ in metric_post_asts]
    final_cols = [c for c in dim_names + metric_cols if c in stitched.columns]
    result_df = stitched.select(final_cols)

    if query.sort_by and query.sort_by in result_df.columns:
        result_df = result_df.sort(query.sort_by, descending=bool(query.descending), nulls_last=True)
    elif is_model and dim_infos and hasattr(source, "get_sort_by"):
        dtbl0, dcol0, dout0 = dim_infos[0]
        sort_col = source.get_sort_by(dtbl0 or default_tbl, dcol0)
        if sort_col and dout0 in result_df.columns:
            ref_df = source.get_frame(dtbl0 or default_tbl)
            if ref_df is not None and dcol0 in ref_df.columns and sort_col in ref_df.columns:
                order_map = (
                    ref_df.select([pl.col(dcol0).alias(dout0), pl.col(sort_col).alias("__lyt_sort_key")])
                    .drop_nulls(subset=[dout0])
                    .unique(subset=[dout0], keep="first")
                )
                result_df = (
                    result_df.join(order_map, on=dout0, how="left")
                    .sort("__lyt_sort_key", nulls_last=True)
                    .drop("__lyt_sort_key")
                )
    if query.limit is not None and int(query.limit) > 0:
        result_df = result_df.head(int(query.limit))

    formats = {out_name: meta for out_name, _cm, meta in compiled_specs}
    return QueryResult(
        df=result_df,
        dimensions=dim_names,
        metric_columns=metric_cols,
        metric_formats=formats,
        grains_used=grains_used,
    )


def _collect_condition_cols(node: Optional[dict], req_cols: Dict[str, List[str]], fallback_table: str) -> None:
    if not isinstance(node, dict):
        return
    if node.get("op") == "col":
        t = str(node.get("table") or fallback_table)
        c = str(node.get("column") or "")
        if c:
            req_cols.setdefault(t, [])
            if c not in req_cols[t]:
                req_cols[t].append(c)
    for key in ("expr", "left", "right"):
        if isinstance(node.get(key), dict):
            _collect_condition_cols(node[key], req_cols, fallback_table)
    for a in (node.get("args") or []):
        if isinstance(a, dict):
            _collect_condition_cols(a, req_cols, fallback_table)


def evaluate_metric_scalar(
    source: Any,
    formula_or_spec: str | MetricSpec,
    *,
    catalog: Optional[SemanticCatalog] = None,
    filters: Optional[Dict[str, List[dict]]] = None,
    default_table: str = "",
) -> Any:
    """Evaluate a Metric as a single scalar value (for KPI cards)."""
    res = execute_semantic_query(
        source,
        AnalyticalQuery(
            dimensions=[],
            metrics=[formula_or_spec],
            filters=filters,
            default_table=default_table,
        ),
        catalog=catalog,
    )
    if res.df.height == 0 or not res.metric_columns:
        return None
    return res.df[res.metric_columns[0]][0]


def _try_source_pushdown(*_args: Any, **_kwargs: Any) -> Optional[QueryResult]:
    """Compatibility stub retained for dormant DirectQuery contract tests."""
    return None
