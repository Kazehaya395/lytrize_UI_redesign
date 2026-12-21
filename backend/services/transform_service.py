"""services/transform_service.py -- Headless data transformation & cleaning.

Pure functions only: every function takes a DataFrame (and plain
arguments) and returns either a result dict/DataFrame or a NEW
DataFrame. Nothing here touches global state, Streamlit, or the Qt
event loop -- callers (desktop/pages/upload_page.py) are responsible
for pushing any resulting DataFrame back through
``SessionBridge.set_df()``.

The whole module is **Polars-native**: every function takes and returns
``pl.DataFrame`` / ``pl.Series``. pandas is not used here at all -- the
only place pandas survives in this application is reading Excel files,
which Polars cannot parse.

Ported from the original Streamlit modules:
  modules/ui/column_manager.py -> add/remove/rename column
  modules/ui/column_tools.py   -> dtype preview/convert, column classify
  modules/ui/data_cleaner.py   -> text clean, find/replace, validate,
                                    string ops, numeric clean
"""

from __future__ import annotations

import ast
import datetime
import logging
import operator
import re
import unicodedata
from typing import Any, Optional

import polars as pl

from services.transformation_models import (
    series_quality_counts,
    sample_frame_deterministic,
    validate_output_column_name,
)

log = logging.getLogger(__name__)

MAX_FORMULA_LEN = 4096
MAX_AST_NODES = 256
MAX_AST_DEPTH = 32
# Exact integer precision ceiling for IEEE-754 Float64
_FLOAT64_EXACT_INT_MAX = (1 << 53)

# =========================================================================
# Column Manager -- add / remove / rename
# =========================================================================

_SAFE_BIN_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_SAFE_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def evaluate_formula_with_diagnostics(
    df: pl.DataFrame,
    formula: str,
    *,
    div_by_zero: str = "null",
) -> tuple[pl.Series, list[str]]:
    """Safely evaluate a derived-column arithmetic formula with diagnostics.

    Preserves Int64 precision whenever all inputs and operations stay integer;
    explicitly handles division-by-zero and rejects overly complex formulas or
    disallowed Python syntax.
    """
    if df is None:
        raise ValueError("No data to evaluate the formula against.")
    raw_formula = str(formula or "").strip()
    if not raw_formula:
        raise ValueError("Formula is empty.")
    if len(raw_formula) > MAX_FORMULA_LEN:
        raise ValueError(
            f"Formula exceeds maximum length ({MAX_FORMULA_LEN} chars)."
        )

    numeric_cols = {c for c in df.columns if df[c].dtype.is_numeric()}
    column_aliases: dict[str, str] = {}

    def replace_backtick(match: re.Match) -> str:
        col = match.group(1)
        if col not in df.columns:
            raise ValueError(f"Unknown column: {col}")
        alias = f"__col_{len(column_aliases)}"
        column_aliases[alias] = col
        return alias

    expr_str = re.sub(r"`([^`]+)`", replace_backtick, raw_formula)
    if not expr_str:
        raise ValueError("Formula is empty.")

    try:
        tree = ast.parse(expr_str, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid formula syntax: {exc.msg}") from exc

    node_count = 0
    warnings: list[str] = []

    def _infer_numeric_kind(node, depth: int) -> tuple[bool, bool]:
        """Return ``(all_int_exact, requires_float)`` and enforce AST bounds."""
        nonlocal node_count
        node_count += 1
        if node_count > MAX_AST_NODES:
            raise ValueError(f"Formula is too complex (>{MAX_AST_NODES} nodes).")
        if depth > MAX_AST_DEPTH:
            raise ValueError(f"Formula nesting exceeds max depth ({MAX_AST_DEPTH}).")
        if isinstance(node, ast.Expression):
            return _infer_numeric_kind(node.body, depth + 1)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError("Only numeric constants are allowed.")
            return isinstance(node.value, int), isinstance(node.value, float)
        if isinstance(node, ast.Name):
            col = column_aliases.get(node.id, node.id)
            if col not in df.columns:
                raise ValueError(f"Unknown column: {col}")
            if col not in numeric_cols:
                raise ValueError(f"Column '{col}' is not numeric.")
            is_int = bool(df[col].dtype.is_integer())
            return is_int, not is_int
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
            return _infer_numeric_kind(node.operand, depth + 1)
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
            li, lf = _infer_numeric_kind(node.left, depth + 1)
            ri, rf = _infer_numeric_kind(node.right, depth + 1)
            if isinstance(node.op, ast.Div):
                return False, True
            if isinstance(node.op, ast.Pow):
                if isinstance(node.right, ast.Constant) and isinstance(node.right.value, int) and node.right.value >= 0 and li and ri:
                    return True, False
                return False, True
            return (li and ri), (lf or rf)
        raise ValueError("Only arithmetic with numeric columns and constants is allowed.")

    all_int_exact, requires_float = _infer_numeric_kind(tree, 0)
    # Warn if large 64-bit integers are coerced to Float64
    if requires_float:
        for col in set(column_aliases.values()) | {
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id not in column_aliases
        }:
            if col in numeric_cols and df[col].dtype.is_integer() and df.height > 0:
                try:
                    mx = df[col].abs().max()
                    if mx is not None and int(mx) >= _FLOAT64_EXACT_INT_MAX:
                        warnings.append(
                            f"Integer column '{col}' contains values >= 2^53; Float64 arithmetic may lose exact least-significant digits."
                        )
                except Exception:
                    pass

    div_zero_checks: list[pl.Expr] = []

    def eval_node(node) -> pl.Expr:
        if isinstance(node, ast.Expression):
            return eval_node(node.body)
        if isinstance(node, ast.Constant):
            dtype = pl.Int64 if (all_int_exact and isinstance(node.value, int)) else pl.Float64
            return pl.lit(node.value, dtype=dtype)
        if isinstance(node, ast.Name):
            col = column_aliases.get(node.id, node.id)
            target_dtype = pl.Int64 if all_int_exact else pl.Float64
            return pl.col(col).cast(target_dtype, strict=False)
        if isinstance(node, ast.UnaryOp):
            return _SAFE_UNARY_OPS[type(node.op)](eval_node(node.operand))
        if isinstance(node, ast.BinOp):
            lhs = eval_node(node.left)
            rhs = eval_node(node.right)
            if type(node.op) in (ast.Div, ast.FloorDiv, ast.Mod):
                div_zero_checks.append(rhs == 0)
                if div_by_zero == "zero":
                    return (
                        pl.when(rhs == 0)
                        .then(pl.lit(0, dtype=pl.Int64 if all_int_exact else pl.Float64))
                        .otherwise(_SAFE_BIN_OPS[type(node.op)](lhs, rhs))
                    )
                return (
                    pl.when(rhs == 0)
                    .then(pl.lit(None))
                    .otherwise(_SAFE_BIN_OPS[type(node.op)](lhs, rhs))
                )
            return _SAFE_BIN_OPS[type(node.op)](lhs, rhs)
        raise ValueError("Only arithmetic with numeric columns and constants is allowed.")

    compiled = eval_node(tree)
    if div_zero_checks and df.height > 0:
        zero_expr = div_zero_checks[0]
        for chk in div_zero_checks[1:]:
            zero_expr = zero_expr | chk
        try:
            z_cnt = int(df.select(zero_expr.fill_null(False).sum()).item() or 0)
            if z_cnt > 0:
                if div_by_zero == "error":
                    raise ValueError(
                        f"Division or modulo by zero occurred in {z_cnt:,} row(s)."
                    )
                repl_lbl = "0" if div_by_zero == "zero" else "null"
                warnings.append(
                    f"Division by zero in {z_cnt:,} row(s) was converted to {repl_lbl}."
                )
        except ValueError:
            raise
        except Exception:
            pass

    result = df.select(compiled.alias("__formula_result"))
    return result.get_column("__formula_result").rename(""), warnings


def safe_formula_eval(df: pl.DataFrame, formula: str) -> pl.Series:
    """Evaluate a derived-column arithmetic formula, e.g. ``` `Sales` / `Units` ```.

    The grammar is the app's safe subset: numeric columns, numeric constants
    and arithmetic operators. Function calls, attributes, indexing
    and every other Python syntax are rejected -- a formula is typed by the
    user into a text box, and it must never be able to call anything.
    """
    series, _warnings = evaluate_formula_with_diagnostics(df, formula)
    return series


_SLASH_DATE_RE = r"^\s*(\d{1,2})[/\-](\d{1,2})[/\-]\d{2,4}(?:\s.*)?$"


def _detect_dayfirst(s: pl.Series) -> Optional[bool]:
    """Infer day-first vs month-first layout from slash/dash date strings.

    If any first component exceeds 12 the column must be day-first
    (e.g. '13/01/2023' present); if only the second component ever exceeds
    12 it must be month-first ('01/13/2023'); otherwise ambiguous (None) and
    the month-first default is kept.
    """
    try:
        first = s.str.extract(_SLASH_DATE_RE, 1).cast(pl.Float64, strict=False)
        second = s.str.extract(_SLASH_DATE_RE, 2).cast(pl.Float64, strict=False)
    except Exception as exc:
        log.debug("_detect_dayfirst failed: %s", exc)
        return None
    if first.is_empty() or first.null_count() == len(first):
        return None
    a_gt12 = bool((first.drop_nulls() > 12).any())
    b_gt12 = bool((second.drop_nulls() > 12).any())
    if a_gt12 and not b_gt12:
        return True   # day-first, e.g. transaction_date '01/01/2023'..'30/06/2023'
    if b_gt12 and not a_gt12:
        return False  # month-first
    return None       # ambiguous -> month-first default


def _parse_datetime_robust(series: Any) -> pl.Series:
    """Parse a column as datetimes, trying every layout the app has seen.

    A bare month-first parse turns every DD/MM/YYYY value with day>12 into
    null and silently month/day-swaps every day<=12 value -- the "date
    conversion not working" bug on a transaction_date column where 39% of the
    values came out null. So the layout is detected first, and the explicit
    formats are retried for whatever is still unparsed.
    """
    if series is None:
        return pl.Series([], dtype=pl.Datetime)
    if not isinstance(series, pl.Series):
        series = pl.Series(series)
    if series.dtype in (pl.Date, pl.Datetime):
        return series.cast(pl.Datetime)
    # Numeric-only columns (e.g. transaction_id) can never be dates; skip
    # parsing entirely so no epoch interpretation is ever attempted.
    if series.dtype.is_numeric() or series.dtype == pl.Boolean:
        return pl.Series([None] * len(series), dtype=pl.Datetime)

    s = series.cast(pl.Utf8).str.strip_chars()
    dayfirst = _detect_dayfirst(s)

    result = pl.Series([None] * len(s), dtype=pl.Datetime)
    # First pass: an explicit format, strictly in the column-detected order
    # so US and EU date orders are never mixed row-by-row within one column.
    date_fmts = (("%d/%m/%Y",) if dayfirst else ("%m/%d/%Y",))
    for fmt in date_fmts:
        try:
            parsed = s.str.to_datetime(fmt, strict=False)
        except Exception:
            # Explicit format that cannot parse anything raises ComputeError
            # rather than returning all-null; treat as "no matches".
            parsed = None
        result = _fill_datetimes(result, parsed)
        if result is not None and result.null_count() == 0:
            return result

    # Second pass: the loose parser (handles "2019-04-22 16:02:01" and
    # ISO-8601 with a T). Exclude plain DD/MM/YYYY or MM/DD/YYYY slash dates
    # so the loose parser cannot re-introduce the opposite dayfirst order.
    try:
        is_plain_slash = s.str.contains(r"^\d{1,2}/\d{1,2}/\d{4}$").fill_null(False)
        s_loose = pl.DataFrame({"_s": s, "_sl": is_plain_slash}).select(
            pl.when(pl.col("_sl")).then(None).otherwise(pl.col("_s")).alias("_out")
        ).get_column("_out")
        loose = s_loose.str.to_datetime(strict=False)
    except Exception:
        # The loose parser raises ComputeError when nothing can be parsed at
        # all; a column of garbage must yield all-null, never an exception.
        loose = None
    if loose is not None:
        result = _fill_datetimes(result, loose)
        if result.null_count() == 0:
            return result

    # Third pass: the time-oriented formats (respecting column-level dayfirst).
    normalised = (s.str.to_uppercase()
                  .str.replace(r"([AP]M)$", r" \1")
                  .str.replace(r"\s{2,}", " "))
    _slash_dt_fmts = (
        ("%d/%m/%Y %I:%M %p", "%d/%m/%Y %H:%M")
        if dayfirst
        else ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M")
    )
    for fmt in ("%I:%M %p", "%I:%M:%S %p", "%I:%M%p", "%I:%M:%S%p", "%I %p",
                *_slash_dt_fmts):
        try:
            parsed = normalised.str.to_datetime(fmt, strict=False)
        except Exception:
            continue
        result = _fill_datetimes(result, parsed)
        if result.null_count() == 0:
            return result
    return result


def _fill_datetimes(current: pl.Series, parsed: pl.Series) -> pl.Series:
    """Fill the still-null entries of *current* from *parsed*."""
    if parsed is None or len(parsed) != len(current):
        return current
    if parsed.dtype not in (pl.Date, pl.Datetime):
        return current
    return current.fill_null(parsed.cast(pl.Datetime))


def date_diff_column(df: Any, col_a: str, col_b: Optional[str],
                      unit: str) -> Any:
    """Compute a date-difference derived column. *col_b* None means "today"."""
    is_pandas = not isinstance(df, pl.DataFrame)
    pldf = pl.from_pandas(df) if is_pandas else df
    # Use the robust parser (multi-format, coerce) -- a naive parse tries to
    # interpret numeric columns as epoch timestamps and nulls the lot.
    series_a = _parse_datetime_robust(pldf[col_a])
    series_b = (
        pl.Series([datetime.datetime.now()] * pldf.height, dtype=pl.Datetime)
        if col_b is None else _parse_datetime_robust(pldf[col_b])
    )

    for name, series in ((col_a, series_a), (col_b, series_b)):
        if col_b is None and name == col_b:
            continue  # "today" sentinel -- nothing to validate
        if series.null_count() == len(series):
            raise ValueError(
                f"Column '{name}' doesn't look like a date column. "
                f"Pick a column containing dates/times."
            )

    if unit == "Days":
        res = (series_b - series_a).dt.total_days().cast(pl.Int64)
    elif unit == "Months":
        result = ((series_b.dt.year() - series_a.dt.year()) * 12
                  + (series_b.dt.month() - series_a.dt.month()))
        adj = (series_b.dt.day() < series_a.dt.day()).cast(pl.Int64)
        res = (result - adj).cast(pl.Int64)
    elif unit in ("Years", "Age (Years from DOB vs Today)"):
        res = (
            (series_b.dt.year() - series_a.dt.year()).cast(pl.Float64)
            + (series_b.dt.month() - series_a.dt.month()).cast(pl.Float64) / 12.0
            + (series_b.dt.day() - series_a.dt.day()).cast(pl.Float64) / 365.0
        )
    elif unit == "Previous Year (subtract 1 year)":
        res = series_a.dt.offset_by("-1y")
    elif unit == "Previous Month (subtract 1 month)":
        res = series_a.dt.offset_by("-1mo")
    else:
        res = (series_b - series_a).dt.total_days()
    return res.to_pandas() if is_pandas else res


DATE_PART_OPTIONS = [
    "Date (YYYY-MM-DD)", "Year", "Quarter", "Month (Number)", "Month Name",
    "Week Number", "Day", "Weekday Name", "Hour (12h AM/PM)", "Hour (24h)",
]


def extract_date_part(df: pl.DataFrame, col: str, part: str) -> pl.Series:
    """Extract a date/time component (year, month name, etc.) from *col*."""
    dt = _parse_datetime_robust(df[col])
    mapping = {
        "Date (YYYY-MM-DD)": dt.dt.date(),
        "Year": dt.dt.year().cast(pl.Int64),
        "Quarter": dt.dt.quarter().cast(pl.Int64),
        "Month (Number)": dt.dt.month().cast(pl.Int64),
        "Month Name": dt.dt.strftime("%B"),
        "Week Number": dt.dt.week().cast(pl.Int64),
        "Day": dt.dt.day().cast(pl.Int64),
        "Weekday Name": dt.dt.strftime("%A"),
        "Hour (12h AM/PM)": dt.dt.strftime("%I %p"),
        "Hour (24h)": dt.dt.hour().cast(pl.Int64),
    }
    if part not in mapping:
        raise ValueError(f"Unknown date part: {part}")
    return mapping[part]


def add_column_op(df: pl.DataFrame, col_a: str, col_b: str, op: str) -> pl.Series:
    """Compute Column [op] Column (op is one of '*','/','+','-')."""
    return safe_formula_eval(df, f"`{col_a}` {op} `{col_b}`")


def moving_average_column(
    df: pl.DataFrame,
    col: str,
    window: int,
    *,
    partition_by: Optional[list[str]] = None,
    order_by: Optional[str] = None,
    descending: bool = False,
) -> pl.Series:
    """Rolling moving average over *window* observations.

    Supports optional *partition_by* and *order_by* (restoring original row
    alignment afterwards) while keeping the row-window behavior for callers
    that omit ordering.
    """
    window = max(int(window), 1)
    if col not in df.columns:
        raise ValueError(f"Unknown column: '{col}'.")
    parts = [p for p in (partition_by or []) if p in df.columns]
    if order_by and order_by in df.columns:
        work = df.with_row_index("__ly_ma_idx")
        sort_cols = parts + [order_by]
        sort_desc = [False] * len(parts) + [bool(descending)]
        work = work.sort(sort_cols, descending=sort_desc, maintain_order=True)
        expr = pl.col(col).cast(pl.Float64, strict=False).rolling_mean(
            window_size=window, min_samples=1
        )
        if parts:
            expr = expr.over(parts)
        res = (
            work.with_columns(expr.alias("__ly_ma_val"))
            .sort("__ly_ma_idx")
            .get_column("__ly_ma_val")
        )
        return res.rename("")
    if parts:
        expr = (
            pl.col(col)
            .cast(pl.Float64, strict=False)
            .rolling_mean(window_size=window, min_samples=1)
            .over(parts)
            .alias("__ly_ma_val")
        )
        return df.select(expr).get_column("__ly_ma_val").rename("")
    numeric = df[col].cast(pl.Float64, strict=False)
    return numeric.rolling_mean(window_size=window, min_samples=1)


def add_derived_column(
    df: pl.DataFrame,
    new_col_name: str,
    series: pl.Series,
    *,
    allow_replace: bool = False,
) -> pl.DataFrame:
    """Return a copy of *df* with a derived column added (or explicitly replaced)."""
    mode = "replace_column" if (allow_replace and new_col_name in df.columns) else "new_column"
    clean_name = validate_output_column_name(
        new_col_name, df.columns, mode=mode, allow_strip=True
    )
    return df.with_columns(series.rename(clean_name).alias(clean_name))


def remove_column(df: pl.DataFrame, col: str) -> pl.DataFrame:
    """Return a copy of *df* with *col* dropped."""
    return df.drop(col)


def rename_column(df: pl.DataFrame, col: str, new_name: str) -> pl.DataFrame:
    """Return a copy of *df* with *col* renamed to *new_name*."""
    clean = validate_output_column_name(new_name, df.columns, mode="new_column", allow_strip=False)
    return df.rename({col: clean})


# =========================================================================
# Dtype Transformer
# =========================================================================

DTYPE_OPTIONS = [
    "int64", "float64", "string", "category", "bool",
    "datetime64[ns]", "date", "time", "timedelta64[ns]",
]


def preview_dtype_conversion(series: pl.Series, new_dtype: str) -> dict:
    """Preview the effect of converting *series* to *new_dtype*. Pure, no mutation."""
    total = len(series)
    n_null_before = int(series.null_count())

    try:
        if new_dtype == "datetime64[ns]":
            # Robust parser (day-first detection + explicit-format retries):
            # a bare month-first parse swaps day<=12 values and nulls day>12
            # values for DD/MM/YYYY columns like transaction_date.
            converted = _parse_datetime_robust(series)
        elif new_dtype == "date":
            converted = _parse_datetime_robust(series).dt.date()
        elif new_dtype == "time":
            # A real TIME, not a strftime string: 'time' must be a usable
            # time type downstream -- the Analysis time filters and
            # classify_columns() both key off real time values. A strftime
            # result is just text and silently demotes the column back to the
            # text family.
            converted = _parse_time_of_day(series)
        elif new_dtype == "timedelta64[ns]":
            converted = _parse_timedelta(series)
        elif new_dtype in ("string", "object"):
            converted = series.cast(pl.Utf8)
        elif new_dtype == "category":
            converted = series.cast(pl.Categorical)
        elif new_dtype == "bool":
            converted = _parse_bool(series)
        elif new_dtype in ("int64", "float64"):
            if series.dtype in (pl.Utf8, pl.String, pl.Categorical):
                from services.expression_engine import _to_numeric_expr
                cleaned_f = pl.DataFrame({"_v": series}).select(
                    _to_numeric_expr(pl.col("_v"), series.dtype, pl.Float64).alias("out")
                ).get_column("out")
                converted = cleaned_f.cast(pl.Int64, strict=False) if new_dtype == "int64" else cleaned_f
            elif new_dtype == "int64":
                direct = series.cast(pl.Int64, strict=False)
                fallback = series.cast(pl.Float64, strict=False).cast(pl.Int64, strict=False)
                converted = pl.DataFrame({"d": direct, "f": fallback}).select(
                    pl.coalesce([pl.col("d"), pl.col("f")]).alias("out")
                ).get_column("out")
            else:
                converted = series.cast(pl.Float64, strict=False)
        else:
            converted = series
    except Exception as exc:
        return {"error": str(exc)}

    n_null_after = int(converted.null_count())
    new_nulls = max(0, n_null_after - n_null_before)
    success = total - new_nulls
    pct = round((success / total) * 100, 1) if total else 0.0

    # The rows that were fine before and became null after -- these are the
    # rows the user needs to see to understand the conversion.
    failed_mask = (converted.is_null() & series.is_not_null())
    try:
        fail_positions = failed_mask.arg_true().head(3).to_list()
    except Exception:
        fail_positions = [i for i, bad in enumerate(failed_mask.to_list()) if bad][:3]
    sample_positions = list(range(min(6, total)))
    sample_positions = list(dict.fromkeys(sample_positions + fail_positions))[:8]

    before_vals = [str(v) for v in series[sample_positions].to_list()]
    after_vals = [_display_value(v) for v in converted[sample_positions].to_list()]
    sample_df = pl.DataFrame({"Before": before_vals, "After": after_vals})

    return {
        "total": total, "success": success, "new_nulls": new_nulls,
        "pct": pct, "sample_df": sample_df,
        "dtype_after": str(converted.dtype),
        "converted": converted,
    }


def _display_value(value) -> str:
    """Render one value for the preview table, flagging nulls."""
    if value is None:
        return "⚠️ null"
    try:
        if isinstance(value, float) and value != value:   # NaN
            return "⚠️ null"
    except Exception:
        pass
    return str(value)


def _merge_series(current: pl.Series, parsed: pl.Series) -> pl.Series:
    """Fill the still-null entries of *current* from *parsed*.

    Done at the frame level: a ``Series.when`` does not exist, and the
    frame-level ``when/then/otherwise`` handles the null-preserving merge
    that a dtype like ``Time`` needs.
    """
    if parsed is None or len(parsed) != len(current):
        return current
    frame = pl.DataFrame({"__current": current, "__parsed": parsed})
    return frame.select(
        pl.when(pl.col("__current").is_null() & pl.col("__parsed").is_not_null())
        .then(pl.col("__parsed"))
        .otherwise(pl.col("__current"))
        .alias("value")
    ).to_series()


def _is_polars_datetime(dtype: Any) -> bool:
    """Return True if *dtype* is a Polars Datetime (any time_unit/time_zone)."""
    return dtype == pl.Datetime or isinstance(dtype, pl.Datetime) or str(dtype).startswith("Datetime")


def _is_polars_duration(dtype: Any) -> bool:
    """Return True if *dtype* is a Polars Duration (any time_unit)."""
    return dtype == pl.Duration or isinstance(dtype, pl.Duration) or str(dtype).startswith("Duration")


def _parse_time_of_day(series: pl.Series) -> pl.Series:
    """Parse a column of times, Excel Datetimes ("1899-12-31 07:06:11"), or time strings into TIME."""
    if series.dtype == pl.Time:
        return series
    if _is_polars_datetime(series.dtype):
        return series.dt.time()
    if _is_polars_duration(series.dtype):
        ns = series.cast(pl.Int64, strict=False) % 86_400_000_000_000
        return ns.cast(pl.Time)
    src = series.cast(pl.Utf8).str.strip_chars()
    result = pl.Series([None] * len(src), dtype=pl.Time)
    for fmt in (
        "%H:%M:%S%.f",
        "%H:%M:%S",
        "%H:%M",
        "%I:%M %p",
        "%I:%M:%S %p",
        "%I %p",
        "%I:%M%p",
        "%I:%M:%S%p",
    ):
        try:
            parsed = src.str.to_time(fmt, strict=False)
        except Exception:
            continue
        result = _merge_series(result, parsed)
        if result.null_count() == 0:
            break
    # Fallback: datetime strings such as "1899-12-31 07:06:11" or ISO timestamps
    if result.null_count() > 0:
        try:
            dt_parsed = _parse_datetime_robust(series)
            if dt_parsed is not None and _is_polars_datetime(dt_parsed.dtype):
                result = _merge_series(result, dt_parsed.dt.time())
        except Exception:
            pass
    return result


def _parse_timedelta(series: pl.Series) -> pl.Series:
    """Parse a column of Durations, Times, Excel Datetimes, numbers, or duration strings into DURATION."""
    if _is_polars_duration(series.dtype):
        return series
    if series.dtype == pl.Time:
        return series.cast(pl.Int64, strict=False).cast(pl.Duration("ns"))
    if _is_polars_datetime(series.dtype):
        return series.dt.time().cast(pl.Int64, strict=False).cast(pl.Duration("ns"))
    try:
        if series.dtype.is_numeric():
            ns = (series.cast(pl.Float64, strict=False) * 1_000_000_000).round(0).cast(pl.Int64, strict=False)
            return ns.cast(pl.Duration("ns"))
    except Exception:
        pass

    # String duration parsing (Polars has no str.to_duration)
    src = series.cast(pl.Utf8).str.strip_chars()
    vals = src.to_list()
    try:
        import pandas as pd
        td = pd.to_timedelta(vals, errors="coerce")
        ns_list = [None if pd.isna(v) else int(v.value) for v in td]
        out = pl.Series(name=series.name, values=ns_list, dtype=pl.Int64).cast(pl.Duration("ns"))
        if out.null_count() < len(vals):
            return out
    except Exception:
        pass

    # Final fallback: try parsing as time-of-day / datetime strings -> duration since midnight
    try:
        t_parsed = _parse_time_of_day(series)
        if t_parsed is not None and t_parsed.null_count() < len(t_parsed):
            return t_parsed.cast(pl.Int64, strict=False).cast(pl.Duration("ns"))
    except Exception:
        pass
    return pl.Series(name=series.name, values=[None] * len(series), dtype=pl.Duration("ns"))


def _parse_bool(series: pl.Series) -> pl.Series:
    """Parse a column of truthy/falsy text into a BOOLEAN.

    Anything that is not a recognised truthy or falsy word becomes null --
    the same rule the old implementation used, where an unrecognised value
    was simply absent from the truth/false maps.
    """
    if series.dtype == pl.Boolean:
        return series
    src = series.cast(pl.Utf8).str.strip_chars().str.to_lowercase()
    truthy = src.is_in(["true", "1", "yes", "y", "t"])
    falsy = src.is_in(["false", "0", "no", "n", "f"])
    known = truthy | falsy
    return pl.DataFrame({"__known": known, "__truthy": truthy}).select(
        pl.when(pl.col("__known"))
        .then(pl.col("__truthy"))
        .otherwise(None)
        .alias("value")
    ).to_series()


def apply_dtype_conversion(
    df: pl.DataFrame,
    col: str,
    new_dtype: str,
    *,
    output_col: Optional[str] = None,
    allow_replace: bool = True,
) -> pl.DataFrame:
    """Apply a dtype conversion to *col* (in-place or into *output_col*)."""
    target_name = output_col if output_col is not None else col
    mode = "replace_column" if (target_name in df.columns and allow_replace) else "new_column"
    clean_name = validate_output_column_name(
        target_name, df.columns, mode=mode, allow_strip=True
    )
    result = preview_dtype_conversion(df[col], new_dtype)
    if "error" in result:
        raise ValueError(result["error"])
    return df.with_columns(result["converted"].alias(clean_name))


def classify_columns(df: pl.DataFrame) -> dict:
    """Auto-classify columns into numeric / categorical / datetime.

    A text column whose values parse as dates counts as datetime-family: a
    row-0-only probe misses columns whose first value is null or an outlier,
    so up to 20 non-null values per column are probed.
    """
    all_cols = list(df.columns)
    auto_dt: list[str] = []

    for col in df.columns:
        dtype = df[col].dtype
        if (hasattr(dtype, 'is_temporal') and dtype.is_temporal()) or dtype in (pl.Date, pl.Datetime, pl.Time, pl.Duration):
            auto_dt.append(col)
            continue
        if dtype != pl.Utf8:
            continue
        if _looks_temporal(df[col]):
            auto_dt.append(col)

    auto_num = [c for c in all_cols
                if df[c].dtype.is_numeric() and c not in auto_dt]
    auto_cat = [c for c in all_cols if c not in auto_num and c not in auto_dt]
    return {"numeric": auto_num, "categorical": auto_cat, "datetime": auto_dt}


def _looks_temporal(series: pl.Series) -> bool:
    """True if most non-null values in *series* are date/time-like."""
    non_null = series.drop_nulls()
    if non_null.is_empty():
        return False
    sample = non_null.head(20)
    hits = sum(1 for v in sample.to_list()
               if isinstance(v, (datetime.date, datetime.time, datetime.datetime)))
    if sample.len() and hits / sample.len() >= 0.5:
        return True
    # Fall back to a strict parse probe on strings: only trust it when
    # EVERY probed value parses (avoids false-positives on free text).
    if sample.dtype != pl.Utf8:
        return False
    parsed = sample.str.to_date("%Y-%m-%d", strict=False)
    return parsed.null_count() == 0


# =========================================================================
# Data Cleaner -- text clean, find/replace, validate, string ops, numeric
# =========================================================================

def text_clean_preview(series: Any, ops: dict) -> Any:
    """Apply the selected text-cleaning ops (see keys below) to *series*."""
    is_pandas = not isinstance(series, pl.Series)
    s = (pl.Series(series) if is_pandas else series).cast(pl.Utf8)
    if ops.get("strip"):    s = s.str.strip_chars()
    if ops.get("lower"):    s = s.str.to_lowercase()
    if ops.get("upper"):    s = s.str.to_uppercase()
    if ops.get("title"):    s = s.str.to_titlecase()
    if ops.get("rm_html"):  s = s.str.replace_all(r"<[^>]+>", "")
    if ops.get("unicode"):
        # Fast-path: skip Python loop completely when column is pure ASCII.
        try:
            has_non_ascii = bool(s.str.contains(r"[^\x00-\x7f]", literal=False).any())
        except Exception:
            has_non_ascii = True
        if has_non_ascii:
            n_rows = len(s)
            uniq = s.drop_nulls().unique()
            if n_rows > 0 and len(uniq) <= max(500, n_rows // 4):
                # Vectorized dictionary replacement: 10-50x faster on repeated categorical text
                mapping = {v: _strip_accents(v) for v in uniq.to_list()}
                s = s.replace(mapping)
            else:
                s = s.map_elements(
                    lambda v: _strip_accents(v) if v is not None else None,
                    return_dtype=pl.Utf8,
                )
    if ops.get("rm_newlines"): s = s.str.replace_all(r"[\r\n\t]", " ")
    if ops.get("rm_special"):  s = s.str.replace_all(r"[^a-zA-Z0-9\s]", "")
    if ops.get("alphanumeric"): s = s.str.replace_all(r"[^a-zA-Z0-9]", "")
    if ops.get("rm_digits"):  s = s.str.replace_all(r"\d", "")
    if ops.get("collapse_spaces"):
        s = s.str.replace_all(r"\s{2,}", " ").str.strip_chars()
    if ops.get("empty_to_na"):
        s = pl.DataFrame({"__value": s}).select(
            pl.when(pl.col("__value").is_in(["", "nan", "None"]))
            .then(None).otherwise(pl.col("__value")).alias("__value")
        ).to_series()
    return s.to_pandas() if is_pandas else s


def _strip_accents(value: str) -> str:
    """NFKD-normalise *value* and drop the combining marks."""
    try:
        return (unicodedata.normalize("NFKD", str(value))
                .encode("ascii", "ignore").decode("ascii"))
    except Exception:
        return str(value)


def find_replace_preview(series: Any, find: str, replace: str,
                         use_regex: bool = False,
                         case_insensitive: bool = False) -> Any:
    """Replace *find* with *replace* in *series*.

    Guards against the empty-find footgun (replacing "" inserts between
    every character) and handles the case-insensitive + literal combo, which
    a literal replace cannot express on its own.
    """
    find = "" if find is None else str(find)
    replace = "" if replace is None else str(replace)
    is_pandas = not isinstance(series, pl.Series)
    s = (pl.Series(series) if is_pandas else series).cast(pl.String)
    if not find:
        return s.to_pandas() if is_pandas else s
    if use_regex:
        pat = ("(?i)" + find) if case_insensitive else find
        res = s.str.replace_all(pat, replace)
    elif case_insensitive:
        res = s.str.replace_all("(?i)" + re.escape(find), replace)
    else:
        res = s.str.replace_all(find, replace, literal=True)
    return res.to_pandas() if is_pandas else res


VALIDATION_PATTERNS = {
    "Email address": r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$",
    "Phone (intl. +XX)": r"^\+?[0-9\s\-\(\)]{7,20}$",
    "UK postcode": r"^[A-Z]{1,2}[0-9][0-9A-Z]?\s?[0-9][A-Z]{2}$",
    "US ZIP code": r"^\d{5}(-\d{4})?$",
    "Integer number": r"^-?\d+$",
    "Decimal number": r"^-?\d+(\.\d+)?$",
    "Date (YYYY-MM-DD)": r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$",
    "Date (MM/DD/YYYY) — US": r"^(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])/\d{4}$",
    "Date (DD/MM/YYYY) — Europe": r"^(0[1-9]|[12]\d|3[01])/(0[1-9]|1[0-2])/\d{4}$",
    "Date (YYYY/MM/DD) — Asian": r"^\d{4}/(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])$",
    "Date (DD-MM-YYYY)": r"^(0[1-9]|[12]\d|3[01])-(0[1-9]|1[0-2])-\d{4}$",
    "Date (MM-DD-YYYY)": r"^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])-\d{4}$",
    "Date (DD.MM.YYYY)": r"^(0[1-9]|[12]\d|3[01])\.(0[1-9]|1[0-2])\.\d{4}$",
    "Date (any common format)": r"^(?:\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])|(?:0[1-9]|1[0-2])/(?:0[1-9]|[12]\d|3[01])/\d{4}|(?:0[1-9]|[12]\d|3[01])/(?:0[1-9]|1[0-2])/\d{4}|\d{4}/(?:0[1-9]|1[0-2])/(?:0[1-9]|[12]\d|3[01])|(?:0[1-9]|[12]\d|3[01])-(?:0[1-9]|1[0-2])-\d{4}|(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])-\d{4}|(?:0[1-9]|[12]\d|3[01])\.(?:0[1-9]|1[0-2])\.\d{4})$",
    "URL (http/https)": r"^https?://[^\s]+$",
    "UUID": r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
}


def validate_column(df: Any, col: str, pattern: str) -> dict:
    """Validate *col* against a regex *pattern*. Returns pass/fail counts + failing rows."""
    is_pandas = not isinstance(df, pl.DataFrame)
    pldf = pl.from_pandas(df) if is_pandas else df
    series = pldf[col]
    text = series.cast(pl.Utf8)
    # A null is a null, not a failure: the nulls are counted separately.
    mask_pass = (text.str.contains(pattern, literal=False) | text.is_null())
    mask_fail = ~mask_pass
    n_null = int(text.is_null().sum())
    n_fail = int(mask_fail.sum())
    n_pass = int(pldf.height - n_fail - n_null)
    if n_fail > 0:
        fail_positions = (
            pl.DataFrame({"__idx": pl.int_range(0, pldf.height, eager=True), "__fail": mask_fail})
            .filter(pl.col("__fail"))["__idx"]
            .to_list()
        )
        fail_rows_pl = pldf.filter(mask_fail).select(pl.col(col)).head(20)
    else:
        fail_positions = []
        fail_rows_pl = pldf.select(pl.col(col)).head(0)
    return {
        "n_pass": n_pass,
        "n_fail": n_fail,
        "n_null": n_null,
        "total": pldf.height,
        "fail_rows": fail_rows_pl.to_pandas() if is_pandas else fail_rows_pl,
        "fail_index": fail_positions,
    }


def validate_replace_failures_with_nan(df: Any, col: str,
                                      fail_index: list) -> Any:
    """Blank out the rows that failed validation (they become null)."""
    is_pandas = not isinstance(df, pl.DataFrame)
    pldf = pl.from_pandas(df) if is_pandas else df
    positions = [int(i) for i in (fail_index or [])
                 if 0 <= int(i) < pldf.height]
    if not positions:
        return df
    # Vectorized Polars index membership (no Python-length list per row)
    pos_series = pl.Series("__pos", positions, dtype=pl.Int64)
    res = (
        pldf.with_row_index("__ly_val_idx")
        .with_columns(
            pl.when(pl.col("__ly_val_idx").cast(pl.Int64).is_in(pos_series))
            .then(None)
            .otherwise(pl.col(col))
            .alias(col)
        )
        .drop("__ly_val_idx")
    )
    return res.to_pandas() if is_pandas else res


def validate_flag_column(
    df: Any,
    col: str,
    pattern: str,
    *,
    output_col: Optional[str] = None,
    allow_replace: bool = False,
) -> Any:
    """Add a boolean validation flag column marking passing rows (collision-checked)."""
    is_pandas = not isinstance(df, pl.DataFrame)
    pldf = pl.from_pandas(df) if is_pandas else df
    target = output_col or f"_valid_{col}"
    mode = "replace_column" if (allow_replace and target in pldf.columns) else "new_column"
    clean_name = validate_output_column_name(target, pldf.columns, mode=mode, allow_strip=True)
    text = pldf[col].cast(pl.Utf8)
    flag = (text.str.contains(pattern, literal=False)
            & text.is_not_null())
    res = pldf.with_columns(flag.alias(clean_name))
    return res.to_pandas() if is_pandas else res


def numeric_clean_with_report(
    series: Any,
    op: str,
    **kwargs,
) -> tuple[Any, list[str], dict[str, int], dict[str, int]]:
    """Apply a numeric-cleaning operation with separate Null/NaN/Inf handling & diagnostics.

    Always isolates finite values before computing summary stats (mean, median,
    std, quantiles) so IEEE NaN or +/-inf never poisons statistical thresholds.
    """
    is_pandas = not isinstance(series, pl.Series)
    s = (pl.Series(series) if is_pandas else series).cast(pl.Float64, strict=False)
    q_before = series_quality_counts(s)
    warnings: list[str] = []

    if len(s) == 0:
        out_empty = s.clone()
        return (out_empty.to_pandas() if is_pandas else out_empty), warnings, q_before, q_before

    # Isolate strictly finite values so NaN and +/-inf never corrupt quantiles/mean/std.
    finite_df = pl.DataFrame({"__v": s}).select(
        pl.when(pl.col("__v").is_finite()).then(pl.col("__v")).otherwise(None).alias("__fin")
    )
    s_finite = finite_df.get_column("__fin")

    def _finish(out_series: pl.Series):
        q_after = series_quality_counts(out_series)
        res_val = out_series.to_pandas() if is_pandas else out_series
        return res_val, warnings, q_before, q_after

    def _finite_stat(kind: str) -> Optional[float]:
        if s_finite.null_count() == len(s_finite):
            return None
        val = (
            s_finite.median() if kind == "median"
            else s_finite.mean() if kind == "mean"
            else s_finite.min() if kind == "min"
            else s_finite.max() if kind == "max"
            else s_finite.std()
        )
        if val is None:
            return None
        return float(val)

    def _replace_by_mask(mask_expr: pl.Expr, fill_val: Optional[float]) -> pl.Series:
        return pl.DataFrame({"__v": s}).select(
            pl.when(mask_expr)
            .then(pl.lit(fill_val, dtype=pl.Float64))
            .otherwise(pl.col("__v"))
            .alias("__v")
        ).get_column("__v")

    if op == "clamp":
        low = kwargs.get("min")
        high = kwargs.get("max")
        if low is not None and high is not None and float(low) > float(high):
            raise ValueError(f"Clamp minimum ({low}) cannot exceed maximum ({high}).")
        clipped = s
        if low is not None:
            clipped = clipped.clip(lower_bound=float(low))
        if high is not None:
            clipped = clipped.clip(upper_bound=float(high))
        out = pl.DataFrame({"orig": s, "clip": clipped}).select(
            pl.when(pl.col("orig").is_finite())
            .then(pl.col("clip"))
            .otherwise(pl.col("orig"))
            .alias("__v")
        ).get_column("__v")
        return _finish(out)

    if op in ("iqr_median", "iqr_mean"):
        if s_finite.null_count() == len(s_finite):
            warnings.append("Column contains no finite values; values left unchanged.")
            return _finish(s)
        mult = float(kwargs.get("iqr_multiplier", 1.5))
        q1 = s_finite.quantile(0.25)
        q3 = s_finite.quantile(0.75)
        if q1 is None or q3 is None:
            warnings.append("Could not compute quartiles; values left unchanged.")
            return _finish(s)
        iqr = float(q3) - float(q1)
        lo, hi = float(q1) - mult * iqr, float(q3) + mult * iqr
        fill = _finite_stat("median" if op == "iqr_median" else "mean")
        out = pl.DataFrame({"__v": s}).select(
            pl.when(pl.col("__v").is_finite() & ((pl.col("__v") < lo) | (pl.col("__v") > hi)))
            .then(pl.lit(fill, dtype=pl.Float64))
            .otherwise(pl.col("__v"))
            .alias("value")
        ).to_series()
        return _finish(out)

    if op == "round":
        decimals = max(0, min(12, int(kwargs.get("decimals", 2))))
        return _finish(s.round(decimals))

    if op == "minmax":
        constant_policy = str(kwargs.get("constant_policy", "zero")).lower()
        mn, mx = _finite_stat("min"), _finite_stat("max")
        if mx is None or mn is None:
            warnings.append("Column has no finite values for min-max scaling.")
            return _finish(s)
        if mx <= mn:
            warnings.append(f"Constant column (value={mn}); applied constant_policy='{constant_policy}'.")
            if constant_policy == "preserve":
                return _finish(s)
            if constant_policy == "null":
                return _finish(_replace_by_mask(pl.col("__v").is_finite(), None))
            return _finish(_replace_by_mask(pl.col("__v").is_finite(), 0.0))
        res = pl.DataFrame({"__v": s}).select(
            pl.when(pl.col("__v").is_finite())
            .then((pl.col("__v") - mn) / (mx - mn))
            .otherwise(pl.col("__v"))
            .alias("value")
        ).to_series()
        return _finish(res)

    if op == "zscore":
        constant_policy = str(kwargs.get("constant_policy", "zero")).lower()
        mean_v = _finite_stat("mean")
        std_v = _finite_stat("std")
        if mean_v is None or std_v is None:
            warnings.append("Column has insufficient finite values for z-score.")
            return _finish(s)
        if std_v == 0:
            warnings.append(f"Zero-variance constant column (mean={mean_v}); applied constant_policy='{constant_policy}'.")
            if constant_policy == "preserve":
                return _finish(s)
            if constant_policy == "null":
                return _finish(_replace_by_mask(pl.col("__v").is_finite(), None))
            return _finish(_replace_by_mask(pl.col("__v").is_finite(), 0.0))
        res = pl.DataFrame({"__v": s}).select(
            pl.when(pl.col("__v").is_finite())
            .then((pl.col("__v") - mean_v) / std_v)
            .otherwise(pl.col("__v"))
            .alias("value")
        ).to_series()
        return _finish(res)

    # Combined Null + IEEE NaN fill (fills BOTH null and NaN, fixing prior fill_null-only bug)
    if op in ("fillna_median", "fillna_mean", "fillna_value"):
        if op == "fillna_median":
            fill = _finite_stat("median")
        elif op == "fillna_mean":
            fill = _finite_stat("mean")
        else:
            fill = float(kwargs.get("value", 0.0))
        if fill is None:
            warnings.append("No finite values available to compute fill statistic.")
            return _finish(s)
        res = s.fill_nan(None).fill_null(fill)
        return _finish(res)

    if op == "fillna_ffill":
        return _finish(s.fill_nan(None).forward_fill())
    if op == "fillna_bfill":
        return _finish(s.fill_nan(None).backward_fill())

    # IEEE NaN ONLY (preserves Polars nulls)
    if op in ("fill_nan_median", "fill_nan_mean", "fill_nan_value"):
        fill = (
            _finite_stat("median") if op == "fill_nan_median"
            else _finite_stat("mean") if op == "fill_nan_mean"
            else float(kwargs.get("value", 0.0))
        )
        if fill is None:
            warnings.append("No finite values available to fill NaN.")
            return _finish(s)
        return _finish(_replace_by_mask(pl.col("__v").is_nan().fill_null(False), fill))

    if op == "nan_to_null":
        return _finish(s.fill_nan(None))

    # Polars Null ONLY (preserves IEEE NaN)
    if op in ("fill_null_median", "fill_null_mean", "fill_null_value"):
        fill = (
            _finite_stat("median") if op == "fill_null_median"
            else _finite_stat("mean") if op == "fill_null_mean"
            else float(kwargs.get("value", 0.0))
        )
        if fill is None:
            warnings.append("No finite values available to fill null.")
            return _finish(s)
        return _finish(_replace_by_mask(pl.col("__v").is_null(), fill))

    if op == "fill_null_ffill":
        return _finish(s.forward_fill())
    if op == "fill_null_bfill":
        return _finish(s.backward_fill())

    # Infinity handling
    if op == "inf_to_null":
        return _finish(_replace_by_mask(pl.col("__v").is_infinite().fill_null(False), None))
    if op == "inf_to_cap":
        pos_cap = kwargs.get("pos_cap")
        neg_cap = kwargs.get("neg_cap")
        if pos_cap is None:
            pos_cap = _finite_stat("max")
        if neg_cap is None:
            neg_cap = _finite_stat("min")
        if pos_cap is None or neg_cap is None:
            warnings.append("No finite bounds available to cap +/- infinity; converted to null.")
            return _finish(_replace_by_mask(pl.col("__v").is_infinite().fill_null(False), None))
        res = pl.DataFrame({"__v": s}).select(
            pl.when(pl.col("__v").is_infinite() & (pl.col("__v") > 0))
            .then(pl.lit(float(pos_cap), dtype=pl.Float64))
            .when(pl.col("__v").is_infinite() & (pl.col("__v") < 0))
            .then(pl.lit(float(neg_cap), dtype=pl.Float64))
            .otherwise(pl.col("__v"))
            .alias("__v")
        ).get_column("__v")
        return _finish(res)

    # Expanded Outlier Methods (IQR cap/null, Z-score cap/null, Modified Z-score MAD, Percentiles)
    if op in ("iqr_cap", "iqr_null"):
        if s_finite.null_count() == len(s_finite):
            warnings.append("Column contains no finite values; values left unchanged.")
            return _finish(s)
        mult = float(kwargs.get("iqr_multiplier", 1.5))
        q1, q3 = s_finite.quantile(0.25), s_finite.quantile(0.75)
        if q1 is None or q3 is None:
            return _finish(s)
        iqr = float(q3) - float(q1)
        lo, hi = float(q1) - mult * iqr, float(q3) + mult * iqr
        if op == "iqr_null":
            return _finish(_replace_by_mask(pl.col("__v").is_finite() & ((pl.col("__v") < lo) | (pl.col("__v") > hi)), None))
        out = pl.DataFrame({"__v": s}).select(
            pl.when(pl.col("__v").is_finite())
            .then(pl.col("__v").clip(lower_bound=lo, upper_bound=hi))
            .otherwise(pl.col("__v"))
            .alias("__v")
        ).get_column("__v")
        return _finish(out)

    if op in ("zscore_cap", "zscore_null"):
        mean_v, std_v = _finite_stat("mean"), _finite_stat("std")
        if mean_v is None or not std_v:
            warnings.append("Insufficient variance for Z-score outlier detection.")
            return _finish(s)
        thresh = float(kwargs.get("z_threshold", 3.0))
        lo, hi = mean_v - thresh * std_v, mean_v + thresh * std_v
        if op == "zscore_null":
            return _finish(_replace_by_mask(pl.col("__v").is_finite() & ((pl.col("__v") < lo) | (pl.col("__v") > hi)), None))
        out = pl.DataFrame({"__v": s}).select(
            pl.when(pl.col("__v").is_finite())
            .then(pl.col("__v").clip(lower_bound=lo, upper_bound=hi))
            .otherwise(pl.col("__v"))
            .alias("__v")
        ).get_column("__v")
        return _finish(out)

    if op in ("mad_cap", "mad_null"):
        med_v = _finite_stat("median")
        if med_v is None:
            return _finish(s)
        mad_v = (s_finite.drop_nulls() - med_v).abs().median()
        if mad_v is None or float(mad_v) == 0.0:
            warnings.append("Zero MAD scale; no outliers adjusted.")
            return _finish(s)
        thresh = float(kwargs.get("mad_threshold", 3.5))
        band = (thresh * float(mad_v)) / 0.6745
        lo, hi = med_v - band, med_v + band
        if op == "mad_null":
            return _finish(_replace_by_mask(pl.col("__v").is_finite() & ((pl.col("__v") < lo) | (pl.col("__v") > hi)), None))
        out = pl.DataFrame({"__v": s}).select(
            pl.when(pl.col("__v").is_finite())
            .then(pl.col("__v").clip(lower_bound=lo, upper_bound=hi))
            .otherwise(pl.col("__v"))
            .alias("__v")
        ).get_column("__v")
        return _finish(out)

    if op == "pct_cap":
        raw_lo = kwargs.get("low_pct", kwargs.get("lower_pct", 0.01))
        raw_hi = kwargs.get("high_pct", kwargs.get("upper_pct", 0.99))
        lo_p = float(raw_lo) / 100.0 if float(raw_lo) > 1.0 or "lower_pct" in kwargs else float(raw_lo)
        hi_p = float(raw_hi) / 100.0 if float(raw_hi) > 1.0 or "upper_pct" in kwargs else float(raw_hi)
        lo_p = max(0.0, min(0.49, lo_p))
        hi_p = max(0.51, min(1.0, hi_p))
        if s_finite.null_count() == len(s_finite):
            return _finish(s)
        lo = float(s_finite.quantile(lo_p, interpolation="linear"))
        hi = float(s_finite.quantile(hi_p, interpolation="linear"))
        out = pl.DataFrame({"__v": s}).select(
            pl.when(pl.col("__v").is_finite())
            .then(pl.col("__v").clip(lower_bound=lo, upper_bound=hi))
            .otherwise(pl.col("__v"))
            .alias("__v")
        ).get_column("__v")
        return _finish(out)

    raise ValueError(f"Unknown numeric_clean op: {op}")


def numeric_clean(series: Any, op: str, **kwargs) -> Any:
    """Apply a numeric-cleaning operation. See ``numeric_clean_with_report``."""
    res, _warnings, _qb, _qa = numeric_clean_with_report(series, op, **kwargs)
    return res


def standardize_missing_tokens(
    df: pl.DataFrame,
    col: str,
    *,
    tokens: tuple[str, ...] = ("", "na", "n/a", "null", "none", "nan", "-"),
) -> pl.DataFrame:
    """Convert common textual missing tokens and whitespace-only values in *col* to null."""
    if col not in df.columns:
        raise ValueError(f"Unknown column '{col}'.")
    norm_tokens = [t.strip().lower() for t in tokens]
    dt = df[col].dtype
    if dt in (pl.String, pl.Utf8):
        cleaned = pl.col(col).str.strip_chars().str.to_lowercase()
        expr = pl.when(cleaned.is_in(norm_tokens)).then(None).otherwise(pl.col(col))
        return df.with_columns(expr.alias(col))
    if dt in (pl.Float32, pl.Float64):
        return df.with_columns(pl.col(col).fill_nan(None).alias(col))
    return df


def detect_duplicates(
    df: pl.DataFrame,
    subset: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Count duplicate groups and extra duplicate rows over whole rows or *subset* keys."""
    if df is None or df.is_empty():
        return {"rows_total": 0, "duplicate_groups": 0, "extra_rows": 0, "flagged_rows": 0}
    keys = [c for c in (subset or df.columns) if c in df.columns] or list(df.columns)
    grp = df.group_by(keys).agg(pl.len().alias("__n")).filter(pl.col("__n") > 1)
    groups = int(grp.height)
    flagged = int(grp.select(pl.col("__n").sum()).item() or 0) if groups > 0 else 0
    extra = max(0, flagged - groups)
    return {
        "rows_total": df.height,
        "duplicate_groups": groups,
        "extra_rows": extra,
        "flagged_rows": flagged,
        "keys": keys,
    }


def deduplicate_frame(
    df: pl.DataFrame,
    subset: Optional[list[str]] = None,
    *,
    keep: str = "first",
    action: str = "remove",
    flag_col: str = "_is_duplicate",
    allow_replace: bool = False,
) -> tuple[pl.DataFrame, dict[str, Any]]:
    """Flag or remove duplicate rows by *subset* (preserving original row order)."""
    if df is None:
        raise ValueError("No dataset loaded.")
    keys = [c for c in (subset or df.columns) if c in df.columns] or list(df.columns)
    stats = detect_duplicates(df, keys)
    if action == "flag":
        mode = "replace_column" if (allow_replace and flag_col in df.columns) else "new_column"
        clean_flag = validate_output_column_name(flag_col, df.columns, mode=mode, allow_strip=True)
        dup_mask = df.select(pl.struct(keys).is_duplicated().alias(clean_flag)).get_column(clean_flag)
        return df.with_columns(dup_mask), stats
    keep_raw = str(keep).lower()
    if keep_raw == "none":
        out = df.filter(~pl.struct(keys).is_duplicated())
        return out, stats
    keep_mode = "last" if keep_raw == "last" else "first"
    out = df.unique(subset=keys, keep=keep_mode, maintain_order=True)
    return out, stats


def drop_rows_with_missing(
    df: pl.DataFrame,
    cols: Optional[list[str]] = None,
    *,
    how: str = "any",
) -> tuple[pl.DataFrame, int]:
    """Drop rows with null / NaN values across *cols* (``any`` or ``all``)."""
    target_cols = [c for c in (cols or df.columns) if c in df.columns]
    if not target_cols:
        return df, 0
    checks = []
    for c in target_cols:
        dt = df[c].dtype
        if dt in (pl.Float32, pl.Float64):
            checks.append(pl.col(c).is_null() | pl.col(c).is_nan().fill_null(False))
        else:
            checks.append(pl.col(c).is_null())
    bad = checks[0]
    for chk in checks[1:]:
        bad = (bad & chk) if how == "all" else (bad | chk)
    out = df.filter(~bad)
    return out, max(0, df.height - out.height)


def split_column_all_parts(
    df: pl.DataFrame,
    col: str,
    delim: str,
    *,
    prefix: Optional[str] = None,
    max_parts: int = 8,
    allow_replace: bool = False,
) -> tuple[pl.DataFrame, list[str]]:
    """Split string column *col* by *delim* into numbered columns ``prefix_1..prefix_k``."""
    if not delim:
        raise ValueError("Split delimiter cannot be empty.")
    if col not in df.columns:
        raise ValueError(f"Unknown column '{col}'.")
    base = (prefix or f"{col}_part").strip()
    split_s = df[col].cast(pl.String).str.split(delim)
    n_found = int(split_s.list.len().max() or 1)
    n_parts = max(1, min(max_parts, n_found))
    new_cols: list[str] = []
    exprs: list[pl.Expr] = []
    for i in range(n_parts):
        cname = f"{base}_{i + 1}"
        mode = "replace_column" if (allow_replace and cname in df.columns) else "new_column"
        validate_output_column_name(cname, df.columns + new_cols, mode=mode, allow_strip=True)
        new_cols.append(cname)
        exprs.append(split_s.list.get(i, null_on_oob=True).alias(cname))
    return df.with_columns(exprs), new_cols


SEMANTIC_VALIDATION_RULES: tuple[str, ...] = (
    "Not Null / Required",
    "Unique / Key Candidate",
    "Valid Calendar Date",
    "Numeric Range",
    "String Length",
    "Allowed Values (Domain)",
)


def validate_semantic_column(
    df: Any,
    col: str,
    rule: str,
    *,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
    allowed: Optional[list[str]] = None,
    pattern: Optional[str] = None,
) -> dict[str, Any]:
    """Validate *col* against semantic BI rules or regex, returning pass/fail/reasons."""
    is_pandas = not isinstance(df, pl.DataFrame)
    pldf = pl.from_pandas(df) if is_pandas else df
    if col not in pldf.columns:
        raise ValueError(f"Unknown column '{col}'.")

    s = pldf[col]
    n = pldf.height
    n_null = int(s.null_count())

    if rule == "Not Null / Required":
        if s.dtype in (pl.String, pl.Utf8):
            pass_mask = s.is_not_null() & (s.str.strip_chars() != "")
        elif s.dtype in (pl.Float32, pl.Float64):
            pass_mask = s.is_not_null() & (~s.is_nan().fill_null(False))
        else:
            pass_mask = s.is_not_null()
        fail_reason = "Null or blank"
    elif rule == "Unique / Key Candidate":
        is_dup = pldf.select(pl.col(col).is_duplicated()).to_series()
        pass_mask = s.is_not_null() & (~is_dup)
        fail_reason = "Duplicate or null key"
    elif rule == "Valid Calendar Date":
        if s.dtype in (pl.Date, pl.Datetime):
            pass_mask = s.is_not_null()
        else:
            parsed = _parse_datetime_robust(s)
            pass_mask = parsed.is_not_null()
        fail_reason = "Invalid calendar date"
    elif rule == "Numeric Range":
        num = s.cast(pl.Float64, strict=False)
        ok = num.is_finite().fill_null(False)
        if min_val is not None:
            ok = ok & (num >= float(min_val))
        if max_val is not None:
            ok = ok & (num <= float(max_val))
        pass_mask = ok
        fail_reason = f"Outside [{min_val if min_val is not None else '-inf'}, {max_val if max_val is not None else '+inf'}]"
    elif rule == "String Length":
        lens = s.cast(pl.String).str.len_chars()
        ok = s.is_not_null()
        if min_val is not None:
            ok = ok & (lens >= int(min_val))
        if max_val is not None:
            ok = ok & (lens <= int(max_val))
        pass_mask = ok
        fail_reason = "String length out of bounds"
    elif rule == "Allowed Values (Domain)":
        vals = [str(v).strip() for v in (allowed or []) if str(v).strip()]
        pass_mask = s.is_not_null() & s.cast(pl.String).str.strip_chars().is_in(vals)
        fail_reason = "Value not in allowed domain"
    elif pattern is not None:
        return validate_column(df, col, pattern)
    else:
        raise ValueError(f"Unsupported semantic validation rule '{rule}'.")

    if rule == "Not Null / Required":
        fail_mask = ~pass_mask
    else:
        fail_mask = (~pass_mask) & s.is_not_null()
    n_pass = int(pass_mask.fill_null(False).sum())
    n_fail = int(fail_mask.fill_null(False).sum())
    fail_indices = (
        pldf.with_row_index("__idx")
        .filter(fail_mask.fill_null(False))
        .get_column("__idx")
        .to_list()
    )
    return {
        "n_pass": n_pass,
        "n_fail": n_fail,
        "n_null": n_null,
        "fail_index": fail_indices,
        "reason": fail_reason,
    }


def apply_column_update(df: pl.DataFrame, col: str,
                         new_series: pl.Series) -> pl.DataFrame:
    """Return a copy of *df* with *col* replaced by *new_series* (generic apply helper)."""
    return df.with_columns(new_series.rename(col).alias(col))
