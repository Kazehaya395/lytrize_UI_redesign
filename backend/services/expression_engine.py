"""services/expression_engine.py -- Shared Polars expression compiler & safe formula engine.

Compiles guided UI transformation specifications (concatenation, IF/ELSE IF/ELSE,
SWITCH, numeric/date-to-text formatting, binning, categorical value recoding,
arithmetic, comparisons, and date/string functions) and whitelisted advanced
formulas directly into Polars ``pl.Expr`` trees. Zero ``eval()`` or arbitrary
Python execution is ever performed.
"""
from __future__ import annotations

import ast
import datetime
import math
import re
from typing import Any, Optional

import polars as pl

MAX_FORMULA_LEN = 4096
MAX_AST_NODES = 256
MAX_AST_DEPTH = 32
MAX_FUNC_ARGS = 32
_FLOAT64_EXACT_INT_MAX = 1 << 53

ALLOWED_FORMULA_FUNCTIONS: dict[str, str] = {
    "ABS": "ABS(x) — absolute value",
    "ROUND": "ROUND(x, decimals=0) — round numeric value",
    "CEIL": "CEIL(x) — smallest integer >= x",
    "FLOOR": "FLOOR(x) — largest integer <= x",
    "MIN": "MIN(a, b, ...) — row-wise minimum across arguments",
    "MAX": "MAX(a, b, ...) — row-wise maximum across arguments",
    "CLAMP": "CLAMP(x, low, high) — bound x within [low, high]",
    "POWER": "POWER(x, exp) — raise x to exponent",
    "SQRT": "SQRT(x) — square root (null if x < 0)",
    "LOG": "LOG(x, base=e) — logarithm (null if x <= 0)",
    "EXP": "EXP(x) — natural exponential e^x",
    "MOD": "MOD(a, b) — remainder (null if b == 0)",
    "DIVIDE": "DIVIDE(num, den, fallback=0) — safe division avoiding divide-by-zero",
    "RELATED": "RELATED(Table.Col) — reference a column from a linked lookup table",
    "COALESCE": "COALESCE(a, b, ...) — first non-null value",
    "IF": "IF(cond, then_val, else_val) — conditional value",
    "AND": "AND(c1, c2, ...) — all conditions true",
    "OR": "OR(c1, c2, ...) — any condition true",
    "NOT": "NOT(cond) — logical negation",
    "SWITCH": "SWITCH(val, k1, r1, ..., default) — exact match mapping",
    "CONCAT": "CONCAT(a, b, ...) — join values as text",
    "LOWER": "LOWER(s) — lowercase text",
    "UPPER": "UPPER(s) — uppercase text",
    "TRIM": "TRIM(s) — strip outer whitespace",
    "LENGTH": "LENGTH(s) — character length",
    "LEFT": "LEFT(s, n) — first n characters",
    "RIGHT": "RIGHT(s, n) — last n characters",
    "MID": "MID(s, start, length) — substring (0-based start)",
    "REPLACE": "REPLACE(s, old, new) — literal text replacement",
    "CONTAINS": "CONTAINS(s, sub) — true if sub is in s",
    "STARTS_WITH": "STARTS_WITH(s, prefix) — true if s begins with prefix",
    "ENDS_WITH": "ENDS_WITH(s, suffix) — true if s ends with suffix",
    "YEAR": "YEAR(d) — calendar year",
    "QUARTER": "QUARTER(d) — calendar quarter (1-4)",
    "MONTH": "MONTH(d) — month number (1-12)",
    "DAY": "DAY(d) — day of month (1-31)",
    "WEEK": "WEEK(d) — ISO week number",
    "WEEKDAY": "WEEKDAY(d) — weekday (1=Mon .. 7=Sun)",
    "HOUR": "HOUR(dt) — hour (0-23)",
    "DATE_DIFF": "DATE_DIFF(start, end, unit='days') — elapsed difference",
    "DATE_ADD": "DATE_ADD(d, amount, unit='days') — shift date",
    "DATE_TRUNC": "DATE_TRUNC(d, every='1mo') — truncate date/time",
}


def _dtype_is_numeric(dt: Optional[pl.DataType]) -> bool:
    """Perform dtype is numeric."""
    if dt is None or dt == pl.Boolean:
        return False
    try:
        return bool(dt.is_numeric())
    except Exception:
        return dt == pl.Decimal or str(dt).startswith("Decimal")


_CURRENCY_NUMBER_EXTRACT_RE = r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)"


def _dtype_is_string_like(dt: Optional[pl.DataType]) -> bool:
    """Return True when *dt* is a string/categorical/enum Polars dtype."""
    if dt is None:
        return False
    if dt in (pl.String, pl.Utf8, pl.Categorical, pl.Enum):
        return True
    s = str(dt)
    return s in ("String", "Utf8", "Categorical") or s.startswith("Enum")


def _to_numeric_expr(
    expr: pl.Expr,
    dt: Optional[pl.DataType],
    target: pl.DataType = pl.Float64,
) -> pl.Expr:
    """Cast *expr* to *target*, stripping currency symbols/ISO codes/commas for string columns."""
    if _dtype_is_numeric(dt):
        return expr.cast(target, strict=False)
    if _dtype_is_string_like(dt):
        raw = (
            expr.cast(pl.String, strict=False)
            .str.strip_chars()
            .str.replace_all(r"^\((.*)\)$", "-$1")
        )
        # Detect European decimals (e.g. '€1.234,56' or '12,34') before stripping commas.
        is_eu = raw.str.contains(r"^[^0-9]*-?\d{1,3}(?:\.\d{3})+,\d+\D*$") | (
            raw.str.contains(r"^[^0-9]*-?\d+,\d{1,2}\D*$") & ~raw.str.contains(r"\.")
        )
        s_eu = raw.str.replace_all(r"\.", "").str.replace_all(",", ".")
        s_us = raw.str.replace_all(",", "")
        s = pl.when(is_eu).then(s_eu).otherwise(s_us)
        is_neg = s.str.contains(r"^\s*-")
        val = s.str.extract(_CURRENCY_NUMBER_EXTRACT_RE, 1).cast(target, strict=False)
        return pl.when(is_neg & (val > 0)).then(-val).otherwise(val)
    return expr.cast(target, strict=False)


def _try_parse_float(val: Any) -> Optional[float]:
    """Return float(val) for numeric literals or numeric strings (excluding bools)."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = val.strip().replace(" ", "")
        if not s:
            return None
        if re.match(r"^[+-]?\d{1,3}(?:\.\d{3})+,\d+$", s) or (
            re.match(r"^[+-]?\d+,\d{1,2}$", s) and "." not in s
        ):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
        try:
            return float(s)
        except ValueError:
            return None
    return None


def _dtype_is_temporal(dt: Optional[pl.DataType]) -> bool:
    """Perform dtype is temporal."""
    if dt is None:
        return False
    try:
        return bool(dt.is_temporal())
    except Exception:
        return False


def _ensure_temporal_expr(expr: pl.Expr, dt: Optional[pl.DataType]) -> pl.Expr:
    """Ensure temporal expr."""
    if _dtype_is_temporal(dt):
        return expr
    # Parse ISO / common string dates cleanly when string columns are passed
    return expr.cast(pl.String, strict=False).str.to_datetime(strict=False)


def _coerce_literal_for_dtype(value: Any, target_dtype: Optional[pl.DataType]) -> Any:
    """Convert literal for dtype."""
    if value is None:
        return None
    if target_dtype is None:
        return value
    if _dtype_is_numeric(target_dtype) and isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            if target_dtype.is_integer() and "." not in s and "e" not in s.lower():
                return int(s)
            return float(s)
        except Exception as exc:
            raise ValueError(f"Expected numeric literal for comparison, got '{value}'.") from exc
    if target_dtype == pl.Boolean and isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "y"):
            return True
        if low in ("false", "0", "no", "n"):
            return False
    if _dtype_is_temporal(target_dtype) and isinstance(value, str):
        s = value.strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
            try:
                parsed = datetime.datetime.strptime(s, fmt)
                return parsed.date() if target_dtype == pl.Date else parsed
            except ValueError:
                continue
        raise ValueError(f"Expected date literal (e.g. YYYY-MM-DD), got '{value}'.")
    return value


def _cast_expr_to_dtype(expr: pl.Expr, dtype_name: Optional[str]) -> pl.Expr:
    """Perform cast expr to dtype."""
    if not dtype_name or str(dtype_name).lower() in ("auto", "default", ""):
        return expr
    dt = str(dtype_name).strip().lower()
    mapping: dict[str, pl.DataType] = {
        "string": pl.String,
        "text": pl.String,
        "utf8": pl.String,
        "int": pl.Int64,
        "int64": pl.Int64,
        "integer": pl.Int64,
        "float": pl.Float64,
        "float64": pl.Float64,
        "number": pl.Float64,
        "bool": pl.Boolean,
        "boolean": pl.Boolean,
        "date": pl.Date,
        "datetime": pl.Datetime,
        "category": pl.Categorical,
        "categorical": pl.Categorical,
    }
    target = mapping.get(dt)
    if target is None:
        raise ValueError(f"Unsupported target output dtype '{dtype_name}'.")
    return expr.cast(target, strict=False)


def _format_number_thousands_expr(int_str_expr: pl.Expr, sep: str = ",") -> pl.Expr:
    """Vectorized pure-Polars thousands grouping without Python row loops."""
    safe_sep = sep or ","
    padded = int_str_expr.str.pad_start(21, "\x00")
    return (
        padded.str.extract_all(r".{3}")
        .list.eval(pl.element().str.replace_all("\x00", ""))
        .list.filter(pl.element().str.len_chars() > 0)
        .list.join(safe_sep)
    )


def compile_format_text(
    col_name: str,
    schema: dict[str, pl.DataType],
    cfg: dict[str, Any],
) -> pl.Expr:
    """Compile a dedicated numeric/date/bool-to-text formatting expression."""
    if col_name not in schema:
        raise ValueError(f"Unknown column '{col_name}'.")
    dt = schema[col_name]
    mode = str(cfg.get("mode") or "cast").strip().lower()
    decimals = max(0, min(10, int(cfg.get("decimals", 2))))
    width = max(1, min(32, int(cfg.get("width", 2))))
    thousands_sep = str(cfg.get("thousands_sep", ","))
    decimal_sep = str(cfg.get("decimal_sep", "."))
    prefix = str(cfg.get("prefix") or "")
    suffix = str(cfg.get("suffix") or "")
    date_format = str(cfg.get("date_format") or "%Y-%m-%d")
    null_text = cfg.get("null_text")
    nan_text = cfg.get("nan_text", null_text)
    inf_text = cfg.get("inf_text", null_text)

    col_expr = pl.col(col_name)

    if mode == "date":
        temporal = _ensure_temporal_expr(col_expr, dt)
        formatted = temporal.dt.strftime(date_format)
    elif mode == "zero_pad":
        if _dtype_is_numeric(dt):
            num = col_expr.cast(pl.Float64, strict=False)
            rounded = num.round(0).cast(pl.Int64, strict=False)
            sign = pl.when(rounded < 0).then(pl.lit("-")).otherwise(pl.lit(""))
            digits = rounded.abs().cast(pl.String).str.zfill(width)
            formatted = pl.when(num.is_finite()).then(sign + digits).otherwise(None)
        else:
            formatted = col_expr.cast(pl.String).str.strip_chars().str.zfill(width)
    elif mode in ("fixed_decimals", "thousands", "currency", "percent"):
        num = col_expr.cast(pl.Float64, strict=False)
        if mode == "percent" and bool(cfg.get("scale_100", True)):
            num = num * 100.0
            if not suffix:
                suffix = "%"
        if mode == "currency" and not prefix:
            prefix = str(cfg.get("currency_symbol") or "$")

        rounded = num.round(decimals)
        sign = pl.when(rounded < 0).then(pl.lit("-")).otherwise(pl.lit(""))
        abs_val = rounded.abs()
        scale = 10 ** decimals
        # Multiply scaled integer rather than floor(abs_val) alone so 1.999 rounded to 2dp becomes 2.00
        scaled_int = (abs_val * scale).round(0).cast(pl.Int64, strict=False)
        int_part = (scaled_int // scale).cast(pl.String)
        if mode in ("thousands", "currency") or bool(cfg.get("use_thousands", False)):
            int_part = _format_number_thousands_expr(int_part, thousands_sep)

        if decimals > 0:
            frac_part = (scaled_int % scale).cast(pl.String).str.zfill(decimals)
            core = sign + int_part + pl.lit(decimal_sep) + frac_part
        else:
            core = sign + int_part
        formatted = pl.when(num.is_finite()).then(core).otherwise(None)
    elif mode == "scientific":
        num = col_expr.cast(pl.Float64, strict=False)
        # Compact vectorized fallback for scientific display using Polars math
        formatted = (
            pl.when(num.is_finite())
            .then(num.cast(pl.String))
            .otherwise(None)
        )
    else:
        formatted = col_expr.cast(pl.String, strict=False)

    if prefix or suffix:
        formatted = (
            pl.when(formatted.is_not_null())
            .then(pl.lit(prefix) + formatted + pl.lit(suffix))
            .otherwise(None)
        )

    # Apply explicit Null / NaN / Infinity text rules cleanly
    if _dtype_is_numeric(dt) and dt not in (pl.Int8, pl.Int16, pl.Int32, pl.Int64, pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64):
        fnum = col_expr.cast(pl.Float64, strict=False)
        if inf_text is not None:
            formatted = (
                pl.when(fnum.is_infinite().fill_null(False))
                .then(pl.lit(str(inf_text)))
                .otherwise(formatted)
            )
        if nan_text is not None:
            formatted = (
                pl.when(fnum.is_nan().fill_null(False))
                .then(pl.lit(str(nan_text)))
                .otherwise(formatted)
            )
    if null_text is not None:
        formatted = formatted.fill_null(str(null_text))
    return formatted


def compile_concat(
    node: dict[str, Any],
    schema: dict[str, pl.DataType],
) -> tuple[pl.Expr, list[str]]:
    """Compile multi-column + literal string concatenation with per-input formatting & null policy."""
    parts = list(node.get("parts") or [])
    if not parts:
        raise ValueError("Concatenation requires at least one column or literal part.")
    separator = str(node.get("separator") if node.get("separator") is not None else " ")
    null_policy = str(node.get("null_policy") or "ignore").strip().lower()
    null_repl = str(node.get("null_replacement") or "")
    trim_parts = bool(node.get("trim_parts", False))
    collapse_sep = bool(node.get("collapse_sep", False))
    warnings: list[str] = []

    part_exprs: list[pl.Expr] = []
    for p in parts:
        kind = str(p.get("kind") or ("column" if "name" in p else "literal")).lower()
        if kind == "literal":
            txt = str(p.get("value") if p.get("value") is not None else "")
            if trim_parts:
                txt = txt.strip()
            part_exprs.append(pl.lit(txt, dtype=pl.String))
        elif kind == "column":
            col = str(p.get("name") or "")
            if col not in schema:
                raise ValueError(f"Unknown source column '{col}' in concatenation.")
            fmt = p.get("format") or {}
            expr = compile_format_text(col, schema, fmt) if fmt else pl.col(col).cast(pl.String)
            if trim_parts:
                expr = expr.str.strip_chars()
            part_exprs.append(expr)
        else:
            raise ValueError(f"Unsupported concatenation part kind '{kind}'.")

    if null_policy == "propagate":
        joined = pl.concat_str(part_exprs, separator=separator, ignore_nulls=False)
    elif null_policy == "empty":
        filled = [e.fill_null("") for e in part_exprs]
        joined = pl.concat_str(filled, separator=separator, ignore_nulls=False)
    elif null_policy == "custom":
        filled = [e.fill_null(null_repl) for e in part_exprs]
        joined = pl.concat_str(filled, separator=separator, ignore_nulls=False)
    else:
        # 'ignore': omit nulls cleanly without leaving orphan separators
        joined = pl.concat_str(part_exprs, separator=separator, ignore_nulls=True)

    if collapse_sep and separator:
        esc_sep = re.escape(separator)
        joined = (
            joined.str.replace_all(f"(?:{esc_sep}){{2,}}", separator)
            .str.strip_chars(separator)
        )
    return joined, warnings


def _infer_comparison_expr(
    func: str,
    left_node: dict[str, Any],
    right_node: Optional[dict[str, Any]],
    right2_node: Optional[dict[str, Any]],
    schema: dict[str, pl.DataType],
    df: Optional[pl.DataFrame],
    case_sensitive: bool,
) -> tuple[pl.Expr, list[str]]:
    """Infer comparison expr."""
    left_expr, w1, meta_l = compile_node(left_node, schema, df)
    left_dtype = meta_l.get("dtype")
    warnings = list(w1)

    if func == "is_null":
        return left_expr.is_null(), warnings
    if func == "not_null":
        return left_expr.is_not_null(), warnings
    if func == "is_nan":
        return left_expr.cast(pl.Float64, strict=False).is_nan().fill_null(False), warnings
    if func == "not_nan":
        return ~left_expr.cast(pl.Float64, strict=False).is_nan().fill_null(False), warnings
    if func == "is_finite":
        return left_expr.cast(pl.Float64, strict=False).is_finite().fill_null(False), warnings

    def _compile_rhs(rnode: Optional[dict[str, Any]]) -> tuple[pl.Expr, Optional[pl.DataType]]:
        if rnode is None:
            raise ValueError(f"Operator '{func}' requires a comparison value.")
        if rnode.get("op") in ("literal", None) and "value" in rnode:
            coerced = _coerce_literal_for_dtype(rnode["value"], left_dtype)
            return pl.lit(coerced), left_dtype
        rexp, rw, rmeta = compile_node(rnode, schema, df)
        warnings.extend(rw)
        return rexp, rmeta.get("dtype")

    if func in ("in", "not_in"):
        if right_node is None:
            raise ValueError(f"Operator '{func}' requires a list of values.")
        raw_vals = right_node.get("values") if "values" in right_node else right_node.get("value", [])
        if isinstance(raw_vals, str):
            raw_vals = [x.strip() for x in raw_vals.split(",") if x.strip()]
        vals = [_coerce_literal_for_dtype(v, left_dtype) for v in (raw_vals or [])]
        if not case_sensitive and left_dtype in (pl.String, pl.Utf8, pl.Categorical):
            low_vals = [str(v).lower() for v in vals]
            res = left_expr.cast(pl.String).str.to_lowercase().is_in(low_vals)
        else:
            res = left_expr.is_in(vals)
        return (res if func == "in" else ~res), warnings

    rhs_expr, _rdt = _compile_rhs(right_node)

    if func in ("between", "outside"):
        rhs2_expr, _ = _compile_rhs(right2_node)
        if _dtype_is_temporal(left_dtype):
            left_expr = _ensure_temporal_expr(left_expr, left_dtype)
            rhs_expr = _ensure_temporal_expr(rhs_expr, left_dtype)
            rhs2_expr = _ensure_temporal_expr(rhs2_expr, left_dtype)
        in_rng = left_expr.is_between(rhs_expr, rhs2_expr)
        return (in_rng if func == "between" else ~in_rng), warnings

    if func in ("contains", "not_contains", "starts_with", "ends_with", "regex", "not_regex"):
        ls = left_expr.cast(pl.String)
        pat_raw = str((right_node or {}).get("value") or "")
        if func in ("regex", "not_regex"):
            try:
                re.compile(pat_raw)
            except re.error as exc:
                raise ValueError(f"Invalid regex '{pat_raw}': {exc}") from exc
            eff_pat = pat_raw if case_sensitive else f"(?i){pat_raw}"
            matched = ls.str.contains(eff_pat, literal=False)
            return (matched if func == "regex" else ~matched), warnings
        if not case_sensitive:
            ls = ls.str.to_lowercase()
            pat_raw = pat_raw.lower()
        if func == "contains":
            return ls.str.contains(pat_raw, literal=True), warnings
        if func == "not_contains":
            return ~ls.str.contains(pat_raw, literal=True), warnings
        if func == "starts_with":
            return ls.str.starts_with(pat_raw), warnings
        return ls.str.ends_with(pat_raw), warnings

    if func in ("date_before", "date_after"):
        lt = _ensure_temporal_expr(left_expr, left_dtype)
        rt = _ensure_temporal_expr(rhs_expr, left_dtype)
        return (lt < rt if func == "date_before" else lt > rt), warnings

    # Standard binary comparison
    _rhs_is_num_lit = (
        right_node is not None
        and right_node.get("op") in ("literal", None)
        and "value" in right_node
        and (
            (isinstance(right_node["value"], (int, float)) and not isinstance(right_node["value"], bool))
            or (func in ("gt", "gte", "lt", "lte") and _try_parse_float(right_node["value"]) is not None)
        )
    )
    if _dtype_is_string_like(left_dtype) and (_dtype_is_numeric(_rdt) or _rhs_is_num_lit):
        left_expr = _to_numeric_expr(left_expr, left_dtype, pl.Float64)
        if _rhs_is_num_lit:
            rhs_expr = pl.lit(_try_parse_float(right_node["value"]), dtype=pl.Float64)
        else:
            rhs_expr = _to_numeric_expr(rhs_expr, _rdt, pl.Float64)
    elif _dtype_is_numeric(left_dtype) and _dtype_is_string_like(_rdt):
        left_expr = _to_numeric_expr(left_expr, left_dtype, pl.Float64)
        rhs_expr = _to_numeric_expr(rhs_expr, _rdt, pl.Float64)
    elif not case_sensitive and _dtype_is_string_like(left_dtype):
        if right_node and right_node.get("op") in ("literal", None) and "value" in right_node:
            left_expr = left_expr.cast(pl.String).str.to_lowercase()
            rhs_expr = pl.lit(str(right_node["value"]).lower())
        elif _dtype_is_string_like(_rdt):
            left_expr = left_expr.cast(pl.String).str.to_lowercase()
            rhs_expr = rhs_expr.cast(pl.String).str.to_lowercase()

    if func == "eq":
        return left_expr == rhs_expr, warnings
    if func == "ne":
        return left_expr != rhs_expr, warnings
    if func == "gt":
        return left_expr > rhs_expr, warnings
    if func == "gte":
        return left_expr >= rhs_expr, warnings
    if func == "lt":
        return left_expr < rhs_expr, warnings
    if func == "lte":
        return left_expr <= rhs_expr, warnings
    raise ValueError(f"Unsupported comparison operator '{func}'.")


def compile_bucketize(
    node: dict[str, Any],
    schema: dict[str, pl.DataType],
    df: Optional[pl.DataFrame],
) -> tuple[pl.Expr, list[str], dict[str, Any]]:
    """Compile continuous numeric binning (equal-width, quantile, custom) with bin telemetry."""
    if df is None:
        raise ValueError("Binning requires the source DataFrame to compute bin boundaries.")
    col = str(node.get("source") or "")
    if col not in schema:
        raise ValueError(f"Unknown column '{col}'.")
    if not _dtype_is_numeric(schema[col]):
        raise ValueError(f"Numeric binning requires a numeric column ('{col}' is {schema[col]}).")

    method = str(node.get("method") or "equal_width").strip().lower()
    bins = max(2, min(50, int(node.get("bins") or 5)))
    inclusivity = str(node.get("inclusivity") or "left").strip().lower()  # 'left' => [lo, hi)
    under_mode = str(node.get("underflow_mode") or "null").strip().lower()
    under_lbl = str(node.get("underflow_label") or "Below")
    over_mode = str(node.get("overflow_mode") or "null").strip().lower()
    over_lbl = str(node.get("overflow_label") or "Above")
    null_label = node.get("null_label")
    warnings: list[str] = []

    fin_df = df.select(
        pl.when(pl.col(col).cast(pl.Float64, strict=False).is_finite())
        .then(pl.col(col).cast(pl.Float64, strict=False))
        .otherwise(None)
        .alias("__fin")
    )
    fin_s = fin_df.get_column("__fin").drop_nulls()

    if method == "custom":
        raw_thresh = [float(x) for x in (node.get("thresholds") or [])]
        if len(raw_thresh) < 2:
            raise ValueError("Custom binning requires at least 2 sorted threshold bounds.")
        for i in range(1, len(raw_thresh)):
            if raw_thresh[i] <= raw_thresh[i - 1]:
                raise ValueError(
                    f"Custom bin thresholds must be strictly increasing ({raw_thresh[i - 1]} >= {raw_thresh[i]})."
                )
        edges = raw_thresh
    elif fin_s.is_empty():
        raise ValueError(f"Column '{col}' contains no finite numeric values to bin.")
    elif method == "quantile":
        qs = [i / bins for i in range(bins + 1)]
        raw_edges = [float(fin_s.quantile(q)) for q in qs]
        deduped: list[float] = []
        for e in raw_edges:
            if not deduped or e > deduped[-1]:
                deduped.append(e)
        if len(deduped) < len(raw_edges):
            warnings.append(
                f"Collapsed duplicate quantile boundaries due to ties ({len(raw_edges) - 1} requested -> {max(1, len(deduped) - 1)} effective bins)."
            )
        if len(deduped) < 2:
            deduped = [deduped[0], deduped[0] + 1.0]
            warnings.append("Constant column: created single fallback bin.")
        edges = deduped
    else:
        lo = float(fin_s.min())
        hi = float(fin_s.max())
        if hi <= lo:
            edges = [lo, lo + 1.0]
            warnings.append(f"Constant column (value={lo}); created 1 bin.")
        else:
            step = (hi - lo) / bins
            edges = [lo + i * step for i in range(bins + 1)]
            edges[-1] = hi

    n_bins = max(1, len(edges) - 1)
    custom_labels = list(node.get("labels") or [])

    def _fmt_num(v: float) -> str:
        return f"{v:.4g}" if abs(v) >= 1e-3 or v == 0 else f"{v:.3e}"

    labels: list[str] = []
    intervals: list[tuple[float, float]] = []
    for i in range(n_bins):
        lo_e, hi_e = edges[i], edges[i + 1]
        intervals.append((lo_e, hi_e))
        if i < len(custom_labels) and str(custom_labels[i]).strip():
            labels.append(str(custom_labels[i]).strip())
        else:
            l_br = "[" if (inclusivity == "left" or i == 0) else "("
            r_br = "]" if (inclusivity == "right" or i == n_bins - 1) else ")"
            labels.append(f"{l_br}{_fmt_num(lo_e)}, {_fmt_num(hi_e)}{r_br}")

    num = pl.col(col).cast(pl.Float64, strict=False)
    is_fin = num.is_finite().fill_null(False)
    if method == "custom":
        if under_mode == "error":
            u_cnt = int(df.select((is_fin & (num < edges[0])).sum()).item() or 0)
            if u_cnt > 0:
                raise ValueError(f"{u_cnt:,} row(s) fell below minimum threshold {edges[0]}.")
        if over_mode == "error":
            o_cnt = int(df.select((is_fin & (num > edges[-1])).sum()).item() or 0)
            if o_cnt > 0:
                raise ValueError(f"{o_cnt:,} row(s) exceeded maximum threshold {edges[-1]}.")

    chain: Optional[Any] = None
    for i in range(n_bins):
        lo_e, hi_e = edges[i], edges[i + 1]
        if inclusivity == "right":
            cond = (num >= lo_e) & (num <= hi_e) if i == 0 else (num > lo_e) & (num <= hi_e)
        else:
            cond = (num >= lo_e) & (num <= hi_e) if i == n_bins - 1 else (num >= lo_e) & (num < hi_e)
        cond = is_fin & cond
        chain = pl.when(cond).then(pl.lit(labels[i])) if chain is None else chain.when(cond).then(pl.lit(labels[i]))

    if under_mode == "label":
        chain = chain.when(is_fin & (num < edges[0])).then(pl.lit(under_lbl))
    if over_mode == "label":
        chain = chain.when(is_fin & (num > edges[-1])).then(pl.lit(over_lbl))

    out_expr = chain.otherwise(pl.lit(str(null_label) if null_label is not None else None, dtype=pl.String))
    if bool(node.get("ordered_categorical", False)):
        enum_cats = list(labels)
        if under_mode == "label" and under_lbl not in enum_cats:
            enum_cats.insert(0, under_lbl)
        if over_mode == "label" and over_lbl not in enum_cats:
            enum_cats.append(over_lbl)
        if null_label is not None and str(null_label) not in enum_cats:
            enum_cats.append(str(null_label))
        out_expr = out_expr.cast(pl.Enum(enum_cats))

    # Compute per-bin count / min / max summary on df
    bin_stats: list[dict[str, Any]] = []
    empty_bins: list[str] = []
    try:
        agg_df = (
            df.select([num.alias("__val"), out_expr.cast(pl.String).alias("__bin")])
            .filter(pl.col("__val").is_finite().fill_null(False) & pl.col("__bin").is_not_null())
            .group_by("__bin")
            .agg([
                pl.len().alias("count"),
                pl.col("__val").min().alias("min"),
                pl.col("__val").max().alias("max"),
            ])
        )
        by_lbl = {r["__bin"]: r for r in agg_df.to_dicts()}
        total_valid = sum(r["count"] for r in by_lbl.values()) or 1
        for i, lbl in enumerate(labels):
            rec = by_lbl.get(lbl)
            cnt = int(rec["count"]) if rec else 0
            if cnt == 0:
                empty_bins.append(lbl)
            bin_stats.append({
                "label": lbl,
                "low": intervals[i][0],
                "high": intervals[i][1],
                "count": cnt,
                "pct": round(cnt * 100.0 / total_valid, 2),
                "min": rec["min"] if rec else None,
                "max": rec["max"] if rec else None,
            })
        if empty_bins:
            warnings.append(f"{len(empty_bins)} empty bin(s): {', '.join(empty_bins[:4])}.")
    except Exception:
        pass

    return out_expr, warnings, {
        "edges": edges,
        "labels": labels,
        "bin_stats": bin_stats,
        "empty_bins": empty_bins,
    }


def compile_map_values(
    node: dict[str, Any],
    schema: dict[str, pl.DataType],
    df: Optional[pl.DataFrame],
) -> tuple[pl.Expr, list[str], dict[str, Any]]:
    """Compile exact value mapping / grouped categorical recoding with unmapped diagnostics."""
    col = str(node.get("source") or "")
    if col not in schema:
        raise ValueError(f"Unknown column '{col}'.")
    dt = schema[col]
    groups = list(node.get("groups") or [])
    if not groups:
        raise ValueError("At least one value-mapping rule or group is required.")
    unmapped_mode = str(node.get("unmapped_mode") or "other").strip().lower()
    other_label = str(node.get("other_label") or "Other / Unmapped")
    case_insensitive = bool(node.get("case_insensitive", False))
    warnings: list[str] = []

    src_expr = pl.col(col)
    use_str = case_insensitive or not (_dtype_is_numeric(dt) or _dtype_is_temporal(dt))
    norm_expr = src_expr.cast(pl.String).str.strip_chars()
    if case_insensitive:
        norm_expr = norm_expr.str.to_lowercase()

    chain: Optional[Any] = None
    mapped_keys_str: set[str] = set()
    for g in groups:
        lbl = str(g.get("label") or "").strip()
        if not lbl:
            raise ValueError("Mapping group label cannot be empty.")
        vals = list(g.get("values") or [])
        if not vals:
            continue
        if use_str:
            str_vals = [str(v).strip().lower() if case_insensitive else str(v).strip() for v in vals]
            mapped_keys_str.update(str_vals)
            cond = norm_expr.is_in(str_vals)
        else:
            try:
                typed_vals = [_coerce_literal_for_dtype(v, dt) for v in vals]
                mapped_keys_str.update(str(v) for v in typed_vals)
                cond = src_expr.is_in(typed_vals)
            except ValueError:
                # Non-numeric / mixed / emoji values in source list: fall back to string comparison
                str_vals = [str(v).strip().lower() if case_insensitive else str(v).strip() for v in vals]
                mapped_keys_str.update(str_vals)
                cond = norm_expr.is_in(str_vals)
        chain = (
            pl.when(cond).then(pl.lit(lbl, dtype=pl.String))
            if chain is None
            else chain.when(cond).then(pl.lit(lbl, dtype=pl.String))
        )

    if chain is None:
        raise ValueError("Provide at least one source value inside a mapping group.")

    if unmapped_mode == "null":
        default_expr = pl.lit(None, dtype=pl.String)
    elif unmapped_mode == "keep":
        default_expr = src_expr.cast(pl.String)
    else:
        default_expr = pl.lit(other_label, dtype=pl.String)

    out_expr = chain.otherwise(default_expr)
    unmapped_count = 0
    unmapped_values: list[str] = []
    if df is not None and df.height > 0:
        try:
            probe = (
                df.select([
                    pl.col(col).cast(pl.String).alias("__raw"),
                    norm_expr.alias("__norm") if use_str else pl.col(col).cast(pl.String).alias("__norm"),
                ])
                .filter(pl.col("__raw").is_not_null())
            )
            unmapped_df = probe.filter(~pl.col("__norm").is_in(list(mapped_keys_str)))
            unmapped_count = int(unmapped_df.height)
            if unmapped_count > 0:
                unmapped_values = [
                    str(v)
                    for v in unmapped_df.select(pl.col("__raw").unique()).head(20).to_series().to_list()
                ]
                warnings.append(
                    f"{unmapped_count:,} row(s) had unmapped values (e.g. {', '.join(unmapped_values[:5])})."
                )
        except Exception:
            pass

    if bool(node.get("ordered_categorical", False)):
        cats = [str(g.get("label")).strip() for g in groups if str(g.get("label") or "").strip()]
        if unmapped_mode == "other" and other_label not in cats:
            cats.append(other_label)
        out_expr = out_expr.cast(pl.Enum(list(dict.fromkeys(cats)))) if unmapped_mode != "keep" else out_expr.cast(pl.Categorical)

    return out_expr, warnings, {
        "unmapped_count": unmapped_count,
        "unmapped_values": unmapped_values,
    }


def compile_node(
    node: dict[str, Any],
    schema: dict[str, pl.DataType],
    df: Optional[pl.DataFrame] = None,
) -> tuple[pl.Expr, list[str], dict[str, Any]]:
    """Compile any typed expression dict into ``(pl.Expr, warnings, metadata)``."""
    op = str(node.get("op") or "").strip().lower()
    warnings: list[str] = []
    meta: dict[str, Any] = {}

    if op in ("column", "columnref"):
        col = str(node.get("name") or "")
        if col not in schema:
            raise ValueError(f"Unknown column '{col}'.")
        return pl.col(col), warnings, {"dtype": schema[col]}

    if op in ("literal", "value"):
        val = node.get("value")
        if isinstance(val, bool):
            lit_dt: Optional[pl.DataType] = pl.Boolean
        elif isinstance(val, int):
            lit_dt = pl.Int64
        elif isinstance(val, float):
            lit_dt = pl.Float64
        elif isinstance(val, str):
            lit_dt = pl.String
        else:
            lit_dt = None
        return pl.lit(val), warnings, {"dtype": lit_dt}

    if op in ("arithmetic", "binaryarithmetic"):
        fn = str(node.get("func") or "add").lower()
        le, lw, lmeta = compile_node(node["left"], schema, df)
        rexp, rw, rmeta = compile_node(node["right"], schema, df)
        warnings.extend(lw + rw)
        ldt, rdt = lmeta.get("dtype"), rmeta.get("dtype")
        div_zero = str(node.get("div_by_zero") or "null").lower()
        both_int = bool(
            ldt is not None
            and rdt is not None
            and ldt.is_integer()
            and rdt.is_integer()
            and fn in ("add", "sub", "mul", "floordiv", "mod")
        )
        if not both_int:
            le = _to_numeric_expr(le, ldt, pl.Float64)
            rexp = _to_numeric_expr(rexp, rdt, pl.Float64)
        else:
            le = _to_numeric_expr(le, ldt, pl.Int64)
            rexp = _to_numeric_expr(rexp, rdt, pl.Int64)

        if fn == "add":
            return le + rexp, warnings, {"dtype": pl.Int64 if both_int else pl.Float64}
        if fn == "sub":
            return le - rexp, warnings, {"dtype": pl.Int64 if both_int else pl.Float64}
        if fn == "mul":
            return le * rexp, warnings, {"dtype": pl.Int64 if both_int else pl.Float64}
        if fn == "pow":
            return le.pow(rexp), warnings, {"dtype": pl.Float64}
        if fn in ("div", "floordiv", "mod"):
            zero_val = pl.lit(0, dtype=pl.Int64 if both_int else pl.Float64) if div_zero == "zero" else pl.lit(None)
            raw_res = (le / rexp) if fn == "div" else ((le // rexp) if fn == "floordiv" else (le % rexp))
            expr = pl.when(rexp == 0).then(zero_val).otherwise(raw_res)
            if df is not None and df.height > 0:
                try:
                    zc = int(df.select((rexp == 0).fill_null(False).sum()).item() or 0)
                    if zc > 0:
                        if div_zero == "error":
                            raise ValueError(f"Division/modulo by zero in {zc:,} row(s).")
                        warnings.append(f"Division by zero in {zc:,} row(s) replaced with {div_zero}.")
                except ValueError:
                    raise
                except Exception:
                    pass
            return expr, warnings, {"dtype": pl.Int64 if both_int else pl.Float64}
        raise ValueError(f"Unknown arithmetic operator '{fn}'.")

    if op in ("unary", "unaryarithmetic"):
        fn = str(node.get("func") or "pos").lower()
        oe, ow, ometa = compile_node(node["operand"], schema, df)
        warnings.extend(ow)
        odt = ometa.get("dtype")
        if _dtype_is_string_like(odt):
            oe = _to_numeric_expr(oe, odt, pl.Float64)
            ometa = {"dtype": pl.Float64}
        return (-oe if fn == "neg" else oe), warnings, ometa

    if op == "comparison":
        expr, cw = _infer_comparison_expr(
            str(node.get("func") or "eq").lower(),
            node["left"],
            node.get("right"),
            node.get("right2"),
            schema,
            df,
            bool(node.get("case_sensitive", False)),
        )
        return expr, cw, {"dtype": pl.Boolean}

    if op in ("logical", "logicaland", "logicalor", "logicalnot"):
        fn = str(node.get("func") or op.replace("logical", "")).lower()
        args = list(node.get("args") or [])
        if fn == "not":
            e, w, _ = compile_node(args[0], schema, df)
            return ~e.cast(pl.Boolean, strict=False), w, {"dtype": pl.Boolean}
        if not args:
            raise ValueError(f"Logical '{fn}' requires at least one condition.")
        compiled = []
        for a in args:
            e, w, _ = compile_node(a, schema, df)
            warnings.extend(w)
            compiled.append(e.cast(pl.Boolean, strict=False))
        res = compiled[0]
        for nxt in compiled[1:]:
            res = (res & nxt) if fn == "and" else (res | nxt)
        return res, warnings, {"dtype": pl.Boolean}

    if op in ("conditional", "ifelse", "casewhen"):
        branches = list(node.get("branches") or [])
        if not branches:
            raise ValueError("Conditional logic requires at least one IF rule.")
        chain = None
        output_dtype = node.get("output_dtype")
        inferred_kinds: set[str] = set()

        def _track_kind(vnode: dict[str, Any], vmeta: dict[str, Any]) -> None:
            if vnode.get("op") in ("literal", None) and "value" in vnode:
                v = vnode["value"]
                if v is None:
                    return
                if isinstance(v, bool):
                    inferred_kinds.add("bool")
                elif isinstance(v, (int, float)):
                    inferred_kinds.add("num")
                else:
                    inferred_kinds.add("str")
            elif vmeta.get("dtype") is not None:
                dt = vmeta["dtype"]
                if _dtype_is_numeric(dt):
                    inferred_kinds.add("num")
                elif dt == pl.Boolean:
                    inferred_kinds.add("bool")
                elif _dtype_is_temporal(dt):
                    inferred_kinds.add("date")
                else:
                    inferred_kinds.add("str")

        compiled_branches: list[tuple[pl.Expr, pl.Expr]] = []
        for br in branches:
            w_expr, ww, _ = compile_node(br["when"], schema, df)
            t_expr, tw, tm = compile_node(br["then"], schema, df)
            warnings.extend(ww + tw)
            _track_kind(br["then"], tm)
            compiled_branches.append((w_expr.cast(pl.Boolean, strict=False).fill_null(False), t_expr))

        oth_node = node.get("otherwise") or {"op": "literal", "value": None}
        oth_expr, ow, om = compile_node(oth_node, schema, df)
        warnings.extend(ow)
        _track_kind(oth_node, om)

        if len(inferred_kinds) > 1 and not output_dtype:
            # Align mixed literal branches cleanly to String while notifying user
            warnings.append(
                f"Branches mix {', '.join(sorted(inferred_kinds))} outputs; aligned output to String."
            )
            output_dtype = "string"

        if output_dtype and str(output_dtype).lower() != "auto":
            compiled_branches = [(w, _cast_expr_to_dtype(t, output_dtype)) for w, t in compiled_branches]
            oth_expr = _cast_expr_to_dtype(oth_expr, output_dtype)

        for w_expr, t_expr in compiled_branches:
            chain = pl.when(w_expr).then(t_expr) if chain is None else chain.when(w_expr).then(t_expr)
        return chain.otherwise(oth_expr), warnings, meta

    if op == "switch":
        src_col = str(node.get("source") or "")
        if src_col not in schema:
            raise ValueError(f"Unknown source column '{src_col}' in SWITCH.")
        dt = schema[src_col]
        case_ins = bool(node.get("case_insensitive", False))
        cases = list(node.get("cases") or [])
        if not cases:
            raise ValueError("SWITCH requires at least one value match case.")
        groups = []
        for cs in cases:
            then_node = cs.get("then")
            lbl = then_node.get("value") if isinstance(then_node, dict) else cs.get("label")
            groups.append({"label": str(lbl if lbl is not None else ""), "values": [cs.get("match")]})
        oth_node = node.get("otherwise") or {"op": "literal", "value": "Other"}
        oth_val = oth_node.get("value") if isinstance(oth_node, dict) else oth_node
        expr, mw, mmeta = compile_map_values(
            {
                "source": src_col,
                "groups": groups,
                "unmapped_mode": "null" if oth_val is None else "other",
                "other_label": str(oth_val or "Other"),
                "case_insensitive": case_ins,
            },
            schema,
            df,
        )
        return _cast_expr_to_dtype(expr, node.get("output_dtype")), mw, mmeta

    if op in ("concat", "stringconcat"):
        expr, cw = compile_concat(node, schema)
        return expr, cw, {"dtype": pl.String}

    if op in ("format_text", "formattext"):
        expr = compile_format_text(str(node.get("source") or ""), schema, node)
        return expr, warnings, {"dtype": pl.String}

    if op == "cast":
        inner, iw, _ = compile_node(node["expr"], schema, df)
        return _cast_expr_to_dtype(inner, node.get("dtype")), iw, {}

    if op == "bucketize":
        return compile_bucketize(node, schema, df)

    if op in ("map_values", "mapvalues"):
        return compile_map_values(node, schema, df)

    if op == "math_func":
        fn = str(node.get("func") or "").upper()
        args = [compile_node(a, schema, df) for a in (node.get("args") or [])]
        for _e, w, _m in args:
            warnings.extend(w)
        exprs = [e for e, _w, _m in args]
        num0 = _to_numeric_expr(exprs[0], args[0][2].get("dtype"), pl.Float64)
        if fn == "ABS":
            if _dtype_is_string_like(args[0][2].get("dtype")):
                return num0.abs(), warnings, {"dtype": pl.Float64}
            return exprs[0].abs(), warnings, {}
        if fn == "ROUND":
            dp = int((node.get("args") or [{}])[1].get("value", 0)) if len(exprs) > 1 else 0
            return num0.round(max(0, min(12, dp))), warnings, {"dtype": pl.Float64}
        if fn == "CEIL":
            return num0.ceil(), warnings, {"dtype": pl.Float64}
        if fn == "FLOOR":
            return num0.floor(), warnings, {"dtype": pl.Float64}
        if fn == "CLAMP":
            lo = float(node["args"][1]["value"])
            hi = float(node["args"][2]["value"])
            if lo > hi:
                raise ValueError(f"CLAMP lower bound ({lo}) > upper bound ({hi}).")
            return num0.clip(lower_bound=lo, upper_bound=hi), warnings, {"dtype": pl.Float64}
        if fn == "SQRT":
            return pl.when(num0 < 0).then(None).otherwise(num0.sqrt()), warnings, {"dtype": pl.Float64}
        if fn == "LOG":
            base = float(node["args"][1]["value"]) if len(exprs) > 1 else math.e
            if base <= 0 or base == 1:
                raise ValueError("LOG base must be positive and not equal to 1.")
            return pl.when(num0 <= 0).then(None).otherwise(num0.log(base=base)), warnings, {"dtype": pl.Float64}
        if fn == "EXP":
            return num0.exp(), warnings, {"dtype": pl.Float64}
        if fn == "MIN":
            return pl.min_horizontal(exprs), warnings, {}
        if fn == "MAX":
            return pl.max_horizontal(exprs), warnings, {}
        if fn == "DIVIDE":
            if len(exprs) < 2:
                raise ValueError("DIVIDE(num, den[, fallback]) requires at least 2 arguments.")
            den = _to_numeric_expr(exprs[1], args[1][2].get("dtype"), pl.Float64)
            fb = _to_numeric_expr(exprs[2], args[2][2].get("dtype"), pl.Float64) if len(exprs) >= 3 else pl.lit(0.0, dtype=pl.Float64)
            valid_div = den.is_not_null() & (~den.is_nan()) & (den != 0) & (~num0.is_nan())
            return pl.when(valid_div).then(num0 / den).otherwise(fb), warnings, {"dtype": pl.Float64}
        if fn == "COALESCE":
            return pl.coalesce(exprs), warnings, {}
        raise ValueError(f"Unsupported math function '{fn}'.")

    if op == "string_func":
        fn = str(node.get("func") or "").upper()
        args = [compile_node(a, schema, df) for a in (node.get("args") or [])]
        for _e, w, _m in args:
            warnings.extend(w)
        s0 = args[0][0].cast(pl.String)
        if fn == "LOWER":
            return s0.str.to_lowercase(), warnings, {"dtype": pl.String}
        if fn == "UPPER":
            return s0.str.to_uppercase(), warnings, {"dtype": pl.String}
        if fn == "TRIM":
            return s0.str.strip_chars(), warnings, {"dtype": pl.String}
        if fn == "LENGTH":
            return s0.str.len_chars(), warnings, {"dtype": pl.UInt32}
        if fn == "LEFT":
            n = max(0, int(node["args"][1]["value"]))
            return s0.str.slice(0, n), warnings, {"dtype": pl.String}
        if fn == "RIGHT":
            n = max(0, int(node["args"][1]["value"]))
            res_r = pl.when(s0.is_not_null()).then(pl.lit("")).otherwise(None) if n == 0 else s0.str.slice(-n)
            return res_r, warnings, {"dtype": pl.String}
        if fn == "MID":
            st = max(0, int(node["args"][1]["value"]))
            ln = max(0, int(node["args"][2]["value"])) if len(args) > 2 else None
            return s0.str.slice(st, ln), warnings, {"dtype": pl.String}
        if fn == "REPLACE":
            old_v = str(node["args"][1]["value"])
            new_v = str(node["args"][2]["value"])
            return s0.str.replace_all(old_v, new_v, literal=True), warnings, {"dtype": pl.String}
        if fn == "CONTAINS":
            return s0.str.contains(str(node["args"][1]["value"]), literal=True), warnings, {"dtype": pl.Boolean}
        if fn == "STARTS_WITH":
            return s0.str.starts_with(str(node["args"][1]["value"])), warnings, {"dtype": pl.Boolean}
        if fn == "ENDS_WITH":
            return s0.str.ends_with(str(node["args"][1]["value"])), warnings, {"dtype": pl.Boolean}
        if fn == "CONCAT":
            sep = str(node.get("separator", ""))
            return pl.concat_str([e.cast(pl.String) for e, _w, _m in args], separator=sep, ignore_nulls=True), warnings, {"dtype": pl.String}
        raise ValueError(f"Unsupported string function '{fn}'.")

    if op == "date_func":
        fn = str(node.get("func") or "").upper()
        args = [compile_node(a, schema, df) for a in (node.get("args") or [])]
        for _e, w, _m in args:
            warnings.extend(w)
        d0 = _ensure_temporal_expr(args[0][0], args[0][2].get("dtype"))
        if fn == "YEAR":
            return d0.dt.year(), warnings, {"dtype": pl.Int32}
        if fn == "QUARTER":
            return d0.dt.quarter(), warnings, {"dtype": pl.Int8}
        if fn == "MONTH":
            return d0.dt.month(), warnings, {"dtype": pl.Int8}
        if fn == "DAY":
            return d0.dt.day(), warnings, {"dtype": pl.Int8}
        if fn == "WEEK":
            return d0.dt.week(), warnings, {"dtype": pl.Int8}
        if fn == "WEEKDAY":
            return d0.dt.weekday(), warnings, {"dtype": pl.Int8}
        if fn == "HOUR":
            return d0.dt.hour(), warnings, {"dtype": pl.Int8}
        if fn == "DATE_TRUNC":
            every = str(node["args"][1]["value"]) if len(args) > 1 else "1mo"
            return d0.dt.truncate(every), warnings, {}
        if fn == "DATE_ADD":
            amt = int(node["args"][1]["value"])
            unit = str(node["args"][2]["value"]).lower() if len(args) > 2 else "days"
            offset = (
                f"{amt}d" if unit.startswith("day")
                else f"{amt}w" if unit.startswith("week")
                else f"{amt}mo" if unit.startswith("month")
                else f"{amt}y" if unit.startswith("year")
                else f"{amt}h"
            )
            return d0.dt.offset_by(offset), warnings, {}
        if fn == "DATE_DIFF":
            d1 = _ensure_temporal_expr(args[1][0], args[1][2].get("dtype")) if len(args) > 1 else pl.lit(datetime.datetime.now())
            unit = str(node["args"][2]["value"]).lower() if len(args) > 2 else "days"
            delta_s = (d1 - d0).dt.total_seconds().cast(pl.Float64)
            divisor = (
                86400.0 if unit.startswith("day")
                else 3600.0 if unit.startswith("hour")
                else 60.0 if unit.startswith("min")
                else 86400.0 * 30.4375 if unit.startswith("month")
                else 86400.0 * 365.25 if unit.startswith("year")
                else 86400.0
            )
            return (delta_s / divisor), warnings, {"dtype": pl.Float64}
        raise ValueError(f"Unsupported date function '{fn}'.")

    if op in ("window", "windowfunction", "aggregate"):
        col = str(node.get("source") or "")
        if col not in schema:
            raise ValueError(f"Unknown source column '{col}' for window calculation.")
        fn = str(node.get("func") or "cumsum").strip().lower()
        parts = [c for c in (node.get("partition_by") or []) if c in schema]
        order_col = node.get("order_by")
        desc = bool(node.get("descending", False))
        num_e = _to_numeric_expr(pl.col(col), schema.get(col), pl.Float64)
        if fn in ("sum", "mean", "avg", "min", "max", "count"):
            agg_e = (
                num_e.sum() if fn == "sum"
                else num_e.mean() if fn in ("mean", "avg")
                else num_e.min() if fn == "min"
                else num_e.max() if fn == "max"
                else pl.col(col).count()
            )
            return (agg_e.over(parts) if parts else agg_e), warnings, {}
        if fn == "pct_of_total":
            tot = num_e.sum().over(parts) if parts else num_e.sum()
            return pl.when(tot == 0).then(None).otherwise((num_e * 100.0) / tot), warnings, {"dtype": pl.Float64}
        if fn == "grouped_zscore":
            m_e = num_e.mean().over(parts) if parts else num_e.mean()
            s_e = num_e.std().over(parts) if parts else num_e.std()
            return pl.when(s_e == 0).then(0.0).otherwise((num_e - m_e) / s_e), warnings, {"dtype": pl.Float64}
        has_order = bool(order_col and order_col in schema)
        if fn in ("cumsum", "cummax", "cummin"):
            if has_order:
                perm = pl.col(order_col).arg_sort(descending=desc)
                sorted_num = num_e.gather(perm)
                cum_sorted = (
                    sorted_num.cum_sum() if fn == "cumsum"
                    else (sorted_num.cum_max() if fn == "cummax" else sorted_num.cum_min())
                )
                base_e = cum_sorted.gather(perm.arg_sort())
            else:
                base_e = num_e.cum_sum() if fn == "cumsum" else (num_e.cum_max() if fn == "cummax" else num_e.cum_min())
            return (base_e.over(parts) if parts else base_e), warnings, {"dtype": pl.Float64}
        if fn in ("rank", "dense_rank", "row_number"):
            if fn == "row_number":
                if has_order:
                    perm = pl.col(order_col).arg_sort(descending=desc)
                    r_e = pl.int_range(1, pl.len() + 1).gather(perm.arg_sort())
                else:
                    r_e = pl.int_range(1, pl.len() + 1)
                return (r_e.over(parts) if parts else r_e), warnings, {"dtype": pl.Int64}
            method = "dense" if fn == "dense_rank" else "min"
            rank_target = order_col if has_order else col
            r_e = pl.col(rank_target).rank(method=method, descending=desc)
            return (r_e.over(parts) if parts else r_e), warnings, {"dtype": pl.UInt32}
        if fn in ("lag", "lead", "diff_prev", "pct_change"):
            offset = max(1, int(node.get("offset", 1)))
            shift_n = -offset if fn == "lead" else offset
            if has_order:
                perm = pl.col(order_col).arg_sort(descending=desc)
                shifted = pl.col(col).gather(perm).shift(shift_n).gather(perm.arg_sort())
            else:
                shifted = pl.col(col).shift(shift_n)
            shifted_over = shifted.over(parts) if parts else shifted
            if fn in ("lag", "lead"):
                return shifted_over, warnings, {}
            prev_num = _to_numeric_expr(shifted_over, schema.get(col), pl.Float64)
            if fn == "diff_prev":
                return (num_e - prev_num), warnings, {"dtype": pl.Float64}
            return pl.when(prev_num.is_null() | prev_num.is_nan() | (prev_num == 0)).then(None).otherwise(((num_e - prev_num) * 100.0) / prev_num.abs()), warnings, {"dtype": pl.Float64}
        raise ValueError(f"Unsupported window function '{fn}'.")

    raise ValueError(f"Unsupported transformation node operation '{op}'.")


def formula_to_node(formula: str, columns: list[str]) -> dict[str, Any]:
    """Parse an advanced whitelisted formula string into a typed AST node tree."""
    raw = str(formula or "").strip()
    if not raw:
        raise ValueError("Formula is empty.")
    if len(raw) > MAX_FORMULA_LEN:
        raise ValueError(f"Formula exceeds maximum length ({MAX_FORMULA_LEN} chars).")

    col_set = set(columns)
    aliases: dict[str, str] = {}

    def _repl(match: re.Match) -> str:
        c = match.group(1)
        if c not in col_set:
            raise ValueError(f"Unknown column: '{c}'.")
        a = f"__ly_fcol_{len(aliases)}"
        aliases[a] = c
        return a

    # Support Lytrize Table[Column] references (e.g. RELATED(Products[UnitPrice]))
    def _repl_bracket_col(match: re.Match) -> str:
        cand = f"{match.group(1)}.{match.group(2).strip()}"
        if cand in col_set:
            a = f"__ly_fcol_{len(aliases)}"
            aliases[a] = cand
            return a
        return match.group(0)

    # Support Lytrize / DAX standalone [Column Name] references (skipping string literals)
    def _repl_standalone_bracket(match: re.Match) -> str:
        inner = match.group(2)
        if inner is None:
            return match.group(0)
        cand = inner.strip()
        if cand in col_set:
            a = f"__ly_fcol_{len(aliases)}"
            aliases[a] = cand
            return a
        return match.group(0)

    preprocessed = re.sub(r"`([^`]+)`", _repl, raw)
    preprocessed = re.sub(r"\b([A-Za-z_][A-Za-z0-9_]*)\[([^\]]+)\]", _repl_bracket_col, preprocessed)
    preprocessed = re.sub(
        r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|\[([^\[\]]+)\])',
        _repl_standalone_bracket,
        preprocessed,
    )
    try:
        tree = ast.parse(preprocessed, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid formula syntax (col {exc.offset}): {exc.msg}") from exc

    count = 0

    def _convert(node: ast.AST, depth: int) -> dict[str, Any]:
        nonlocal count
        count += 1
        if count > MAX_AST_NODES:
            raise ValueError(f"Formula exceeds max AST node budget ({MAX_AST_NODES}).")
        if depth > MAX_AST_DEPTH:
            raise ValueError(f"Formula exceeds max nesting depth ({MAX_AST_DEPTH}).")

        if isinstance(node, ast.Expression):
            return _convert(node.body, depth + 1)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float, str, bool)) or node.value is None:
                return {"op": "literal", "value": node.value}
            raise ValueError("Unsupported constant literal type in formula.")
        if isinstance(node, ast.Name):
            if node.id in aliases:
                return {"op": "column", "name": aliases[node.id]}
            if node.id in col_set:
                return {"op": "column", "name": node.id}
            up = node.id.upper()
            if up == "TRUE":
                return {"op": "literal", "value": True}
            if up == "FALSE":
                return {"op": "literal", "value": False}
            if up in ("NULL", "NONE"):
                return {"op": "literal", "value": None}
            raise ValueError(f"Unknown column or identifier: '{node.id}'.")
        if isinstance(node, ast.Attribute):
            # Support unquoted Table.Column references (e.g. Products.UnitPrice)
            parts: list[str] = []
            cur_n: ast.AST = node
            while isinstance(cur_n, ast.Attribute):
                parts.append(cur_n.attr)
                cur_n = cur_n.value
            if isinstance(cur_n, ast.Name):
                parts.append(aliases.get(cur_n.id, cur_n.id))
                qname = ".".join(reversed(parts))
                if qname in col_set:
                    return {"op": "column", "name": qname}
                low_q = qname.lower()
                for c in columns:
                    if c.lower() == low_q:
                        return {"op": "column", "name": c}
                raise ValueError(f"Unknown qualified column: '{qname}'.")
            raise ValueError("Unsupported attribute access in formula.")
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.UAdd):
                return {"op": "unary", "func": "pos", "operand": _convert(node.operand, depth + 1)}
            if isinstance(node.op, ast.USub):
                return {"op": "unary", "func": "neg", "operand": _convert(node.operand, depth + 1)}
            if isinstance(node.op, ast.Not):
                return {"op": "logical", "func": "not", "args": [_convert(node.operand, depth + 1)]}
            raise ValueError("Unsupported unary operator.")
        if isinstance(node, ast.BinOp):
            op_map = {
                ast.Add: "add", ast.Sub: "sub", ast.Mult: "mul",
                ast.Div: "div", ast.FloorDiv: "floordiv", ast.Mod: "mod", ast.Pow: "pow",
            }
            fn = op_map.get(type(node.op))
            if not fn:
                raise ValueError("Unsupported arithmetic operator.")
            return {
                "op": "arithmetic",
                "func": fn,
                "left": _convert(node.left, depth + 1),
                "right": _convert(node.right, depth + 1),
            }
        if isinstance(node, ast.BoolOp):
            fn = "and" if isinstance(node.op, ast.And) else "or"
            return {"op": "logical", "func": fn, "args": [_convert(v, depth + 1) for v in node.values]}
        if isinstance(node, ast.Compare):
            if len(node.ops) != 1 or len(node.comparators) != 1:
                raise ValueError("Chained comparisons are not supported; combine with AND/OR.")
            cmp_map = {
                ast.Eq: "eq", ast.NotEq: "ne", ast.Gt: "gt",
                ast.GtE: "gte", ast.Lt: "lt", ast.LtE: "lte",
            }
            fn = cmp_map.get(type(node.ops[0]))
            if not fn:
                raise ValueError("Unsupported comparison operator.")
            return {
                "op": "comparison",
                "func": fn,
                "left": _convert(node.left, depth + 1),
                "right": _convert(node.comparators[0], depth + 1),
            }
        if isinstance(node, ast.IfExp):
            return {
                "op": "conditional",
                "branches": [{"when": _convert(node.test, depth + 1), "then": _convert(node.body, depth + 1)}],
                "otherwise": _convert(node.orelse, depth + 1),
            }
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise ValueError("Only direct whitelisted function calls are allowed (no method/attribute calls).")
            if node.keywords:
                raise ValueError("Keyword arguments are not supported in formula calls.")
            if len(node.args) > MAX_FUNC_ARGS:
                raise ValueError(f"Function call exceeds max arguments ({MAX_FUNC_ARGS}).")
            fn = node.func.id.upper()
            if fn not in ALLOWED_FORMULA_FUNCTIONS:
                raise ValueError(f"Function '{node.func.id}' is not in the allowed formula whitelist.")
            cargs = [_convert(a, depth + 1) for a in node.args]
            if fn == "RELATED":
                if len(cargs) != 1 or cargs[0].get("op") != "column":
                    raise ValueError("RELATED(Table.Column) requires a single linked table column reference.")
                return cargs[0]
            if fn == "IF":
                if len(cargs) != 3:
                    raise ValueError("IF(condition, then_val, else_val) requires 3 arguments.")
                return {"op": "conditional", "branches": [{"when": cargs[0], "then": cargs[1]}], "otherwise": cargs[2]}
            if fn in ("AND", "OR"):
                return {"op": "logical", "func": fn.lower(), "args": cargs}
            if fn == "NOT":
                if len(cargs) != 1:
                    raise ValueError("NOT(condition) requires 1 argument.")
                return {"op": "logical", "func": "not", "args": cargs}
            if fn == "MOD":
                if len(cargs) != 2:
                    raise ValueError("MOD(a, b) requires 2 arguments.")
                return {"op": "arithmetic", "func": "mod", "left": cargs[0], "right": cargs[1]}
            if fn == "POWER":
                if len(cargs) != 2:
                    raise ValueError("POWER(x, exp) requires 2 arguments.")
                return {"op": "arithmetic", "func": "pow", "left": cargs[0], "right": cargs[1]}
            if fn == "SWITCH":
                if len(cargs) < 4 or cargs[0].get("op") != "column":
                    raise ValueError("SWITCH(`col`, match1, out1, ..., default) requires a column first.")
                pairs = cargs[1:]
                has_def = len(pairs) % 2 == 1
                default_node = pairs[-1] if has_def else {"op": "literal", "value": "Other"}
                limit = len(pairs) - (1 if has_def else 0)
                cases = []
                for idx in range(0, limit, 2):
                    cases.append({"match": pairs[idx].get("value"), "then": pairs[idx + 1]})
                return {"op": "switch", "source": cargs[0]["name"], "cases": cases, "otherwise": default_node}
            if fn in ("LOWER", "UPPER", "TRIM", "LENGTH", "LEFT", "RIGHT", "MID", "REPLACE", "CONTAINS", "STARTS_WITH", "ENDS_WITH", "CONCAT"):
                return {"op": "string_func", "func": fn, "args": cargs}
            if fn in ("YEAR", "QUARTER", "MONTH", "DAY", "WEEK", "WEEKDAY", "HOUR", "DATE_DIFF", "DATE_ADD", "DATE_TRUNC"):
                return {"op": "date_func", "func": fn, "args": cargs}
            return {"op": "math_func", "func": fn, "args": cargs}
        raise ValueError(f"Unsupported expression syntax '{type(node).__name__}'.")

    return _convert(tree, 0)


def compile_formula(formula: str, df: pl.DataFrame) -> tuple[pl.Expr, list[str], dict[str, Any]]:
    """Parse and compile a whitelisted formula string against *df* schema."""
    node = formula_to_node(formula, df.columns)
    return compile_node(node, df.schema, df)


def expression_summary(node: Optional[dict[str, Any]]) -> str:
    """Produce a concise, human-readable summary of a typed expression tree."""
    if not isinstance(node, dict):
        return ""
    op = str(node.get("op") or "").lower()
    if op == "column":
        return f"[{node.get('name', '')}]"
    if op == "literal":
        v = node.get("value")
        return "NULL" if v is None else (f'"{v}"' if isinstance(v, str) else str(v))
    if op == "arithmetic":
        sym = {"add": "+", "sub": "-", "mul": "×", "div": "÷", "floordiv": "//", "mod": "%", "pow": "^"}.get(
            str(node.get("func", "add")).lower(), "+"
        )
        return f"({expression_summary(node.get('left'))} {sym} {expression_summary(node.get('right'))})"
    if op == "comparison":
        return f"{expression_summary(node.get('left'))} {node.get('func', '=')} {expression_summary(node.get('right'))}"
    if op == "logical":
        fn = str(node.get("func") or "and").upper()
        parts = [expression_summary(a) for a in (node.get("args") or [])]
        return f"NOT ({parts[0]})" if fn == "NOT" and parts else f" {fn} ".join(parts)
    if op == "conditional":
        brs = node.get("branches") or []
        segs = [f"IF {expression_summary(b.get('when'))} THEN {expression_summary(b.get('then'))}" for b in brs[:2]]
        if len(brs) > 2:
            segs.append(f"... (+{len(brs) - 2} rules)")
        segs.append(f"ELSE {expression_summary(node.get('otherwise'))}")
        return " ".join(segs)
    if op == "switch":
        return f"SWITCH([{node.get('source', '')}], {len(node.get('cases') or [])} rule(s))"
    if op == "concat":
        p_txt = []
        for p in node.get("parts") or []:
            p_txt.append(f"[{p['name']}]" if p.get("kind") == "column" else repr(p.get("value", "")))
        return f"CONCAT({', '.join(p_txt)}, sep={repr(node.get('separator', ' '))})"
    if op == "format_text":
        return f"FORMAT([{node.get('source', '')}], mode={node.get('mode', 'cast')})"
    if op == "bucketize":
        return f"BIN([{node.get('source', '')}], method={node.get('method', 'equal_width')}, bins={node.get('bins', 5)})"
    if op == "map_values":
        return f"MAP([{node.get('source', '')}], {len(node.get('groups') or [])} group(s))"
    return op.upper()
