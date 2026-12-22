"""services/filter_service.py -- Pure filter algebra for dashboard slicers (Polars-native).

A slicer is a *filter state*, and a filter state has to be applied in three
places that must never disagree: the live Qt canvas, the regenerated report,
and (later) the in-browser export. So the filter maths lives here, on its own,
with no Qt, no session state and no Plotly, and is written once.

It is deliberately small. It builds **boolean masks**; it never mutates the
DataFrame and never re-runs an analysis. Deciding *which* charts to re-run is
``services.slicer_service``'s job, and re-running them is
``services.chart_service.run_chart_recipe``'s.

Two design rules worth stating, because both were learned the hard way in this
codebase:

1. **Columns are sourced from ``services.column_roles``, never from
   ``modules.charts.cat_cols``.** The latter is ``select_dtypes("object")``,
   which silently omits ``category`` dtype -- and ``perf.optimize_dtypes``
   converts exactly the low-cardinality text columns users filter on. A slicer
   column picker built on it would show an empty list for a perfectly good
   column.

2. **A missing column degrades, it does not raise.** ``kpi_service.recompute``
   established the precedent: a renamed column should read as "pick a new one",
   never as a crash that blanks the report. Every public function here follows
   the same rule and says so in the result rather than blowing up.
"""
from __future__ import annotations

import re

import datetime
import logging
from typing import Any, Dict, Optional, Sequence

import polars as pl

log = logging.getLogger(__name__)

# Kinds this module understands. Anything else is reported as ``unknown``
# rather than raised, so a slicer saved by a newer build degrades to a no-op
# in an older one instead of taking the report down with it.
KINDS = ("in", "not_in", "range", "search", "top_n")

# Date formats tried, in order, when a TEXT column has to be compared as a
# date. The first two cover the CSV shapes this app actually sees ("2019-04-22
# 16:02:01", "2019-04-22"); the rest are the common European variants.
# 2b: rows sampled before a text column is parsed in full when looking for
# a datetime range. Matches the sample _series_is_datetime_text already uses.
_BOUNDS_PROBE_ROWS = 200

_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
    "%m/%d/%Y %I:%M:%S %p",
    "%-m/%-d/%Y %-I:%M:%S %p",
    "%m/%d/%Y %H:%M:%S",
    "%-m/%-d/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
    "%-d/%-m/%Y %H:%M:%S",
    "%m/%d/%Y",
    "%-m/%-d/%Y",
    "%d/%m/%Y",
    "%-d/%-m/%Y",
    "%Y/%m/%d",
    "%d-%m-%Y",
    "%m-%d-%Y",
    "%d.%m.%Y",
)

_DATE_TEXT_REGEX = (
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}"
    r"|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
    r"|\d{1,2}\.\d{1,2}\.\d{4}"
    r"|T\d{2}:"
)


def _normalise_values(values: Any) -> list:
    """Coerce a stored filter's ``values`` into a real list."""
    if values is None:
        return []
    if isinstance(values, (list, tuple, set)):
        return list(values)
    return [values]


def _coerce_df(df: Any) -> Optional[pl.DataFrame]:
    """Coerce a PolarsDataset or pandas DataFrame into a ``pl.DataFrame``."""
    if df is None or isinstance(df, pl.DataFrame):
        return df
    if isinstance(df, pl.LazyFrame):
        return df.collect()
    frame_attr = getattr(df, "frame", None)
    if isinstance(frame_attr, pl.LazyFrame):
        return frame_attr.collect()
    if isinstance(frame_attr, pl.DataFrame):
        return frame_attr
    try:
        return pl.from_pandas(df)
    except Exception:
        return None


def _as_series(df: pl.DataFrame, column: str) -> Optional[pl.Series]:
    """Return *column* as a Series, or None when it is not in *df*."""
    df = _coerce_df(df)
    if df is None or column is None:
        return None
    if column not in df.columns:
        return None
    return df[column]


# 1990-01-01 .. 2100-01-01 in epoch milliseconds. A number inside this window
# is far more likely to be a slider position than a genuine measure.
_EPOCH_MS_RANGE = (631152000000, 4102444800000)


def _from_epoch_number(value):
    """Epoch milliseconds -> datetime, or None when *value* is not one."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not _EPOCH_MS_RANGE[0] <= number <= _EPOCH_MS_RANGE[1]:
        return None
    try:
        return datetime.datetime.fromtimestamp(number / 1000.0,
                                              datetime.timezone.utc
                                              ).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return None


def _to_datetime_safe(value):
    """Coerce a value to a datetime for comparison.

    Range filters on a datetime column arrive as ISO strings from JSON, so
    the bound has to be coerced before it can be compared to real timestamps.
    A bound we cannot parse is returned unchanged; the comparison then yields
    no rows and the filter reports itself as ineffective rather than raising.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, datetime.date):
        return datetime.datetime(value.year, value.month, value.day)
    # A TEMPORAL SLIDER sends epoch milliseconds, because an <input
    # type="range"> can only travel over numbers. Without this the bound came
    # back unchanged and was compared to real datetimes, so the slider moved
    # and filtered nothing. Anything in the plausible epoch range (1990..2100
    # in ms) is read as an instant; smaller integers stay untouched so a
    # genuine numeric slice is never mistaken for a date.
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        moment = _from_epoch_number(value)
        return moment if moment is not None else value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        for fmt in _DATE_FORMATS:
            try:
                return datetime.datetime.strptime(text, fmt)
            except ValueError:
                continue
        try:
            return datetime.datetime.fromisoformat(text)
        except ValueError:
            pass
        # An epoch arriving as a numeric STRING (the browser's input.value is
        # always a string, even for type="range").
        if text.replace("-", "", 1).replace(".", "", 1).isdigit():
            moment = _from_epoch_number(float(text))
            if moment is not None:
                return moment
        return value
    return value


def _is_text_like_dtype(dtype) -> bool:
    """Return whether text like dtype."""
    return dtype in (pl.Utf8, pl.String, pl.Categorical) or str(dtype).startswith("Enum")


def _parse_numeric_text_scalar(val: Any) -> Optional[float]:
    """Parse a formatted numeric/currency string (e.g. '€130,170.82', '(€120.25)', '42.5%') to float."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        import math
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip()
    if not s:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")") and len(s) > 2:
        neg = True
        s = s[1:-1].strip()
    # Strip common currency symbols, ISO prefixes, spaces, commas, and trailing %
    for tok in ("USD", "EUR", "GBP", "INR", "JPY", "CHF", "AUD", "CAD"):
        if s.upper().startswith(tok):
            s = s[len(tok):].strip()
    s = s.lstrip("$€£₹¥₩₽+- ").rstrip("% ").replace(" ", "")
    if re.match(r"^\d{1,3}(?:\.\d{3})+,\d+$", s) or (
        re.match(r"^\d+,\d{1,2}$", s) and "." not in s
    ):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    raw_orig = str(val).strip()
    if not neg and (raw_orig.startswith("-") or raw_orig.lstrip("$€£₹¥₩₽ ").startswith("-")):
        neg = True
    if not s:
        return None
    try:
        import math
        v = float(s)
        if not math.isfinite(v):
            return None
        return -abs(v) if neg else v
    except ValueError:
        return None


def _numeric_text_expr(column: str) -> "pl.Expr":
    """Polars expression parsing formatted numeric/currency/accounting-negative text to Float64."""
    base = pl.col(column).cast(pl.Utf8, strict=False).str.strip_chars()
    is_acct_neg = base.str.starts_with("(") & base.str.ends_with(")")
    stripped = (
        base
        .str.replace_all(r"^[(\s]+|[)\s%]+$", "")
        .str.replace_all(r"(?i)^(USD|EUR|GBP|INR|JPY|CHF|AUD|CAD)\s*", "")
        .str.replace_all(r"[$€£₹¥₩₽\s]", "")
    )
    is_eu = stripped.str.contains(r"^-?\d{1,3}(?:\.\d{3})+,\d+$") | (
        stripped.str.contains(r"^-?\d+,\d{1,2}$") & ~stripped.str.contains(r"\.")
    )
    cleaned = pl.when(is_eu).then(
        stripped.str.replace_all(r"\.", "").str.replace_all(",", ".")
    ).otherwise(
        stripped.str.replace_all(",", "")
    )
    num = cleaned.cast(pl.Float64, strict=False)
    return pl.when(is_acct_neg).then(-num.abs()).otherwise(num)


def _series_is_numeric_text(s: "pl.Series") -> bool:
    """Return True when >=80% of sampled non-null text values parse as finite numbers/currency."""
    if s is None or len(s) == 0:
        return False
    if not _is_text_like_dtype(s.dtype):
        return False
    try:
        sample = s.drop_nulls().head(_BOUNDS_PROBE_ROWS)
        if sample.is_empty():
            return False
        vals = sample.to_list()
        if not vals:
            return False
        parsed_ok = sum(1 for v in vals if _parse_numeric_text_scalar(v) is not None)
        return (parsed_ok / len(vals)) >= 0.8
    except Exception:
        return False


def _detect_date_format(s: pl.Series) -> Optional[str]:
    """Return the best matching strftime format for a text/categorical date Series, or None."""
    if s is None or len(s) == 0:
        return None
    dtype = s.dtype
    if not _is_text_like_dtype(dtype):
        return None
    try:
        sample = s.drop_nulls().head(_BOUNDS_PROBE_ROWS)
        if sample.is_empty():
            return None
        if dtype != pl.Utf8:
            sample = sample.cast(pl.Utf8)
        sample = sample.str.strip_chars()
        sep = sample.str.contains(_DATE_TEXT_REGEX, literal=False)
        if float(sep.mean() or 0.0) < 0.8:
            return None
        n = len(sample)
        best_fmt: Optional[str] = None
        best_valid = 0
        for fmt in _DATE_FORMATS:
            try:
                parsed = sample.str.to_datetime(fmt, strict=False)
            except Exception:
                continue
            valid = n - int(parsed.null_count())
            if valid >= n * 0.8 and valid > best_valid:
                best_valid = valid
                best_fmt = fmt
                if valid == n:
                    break
        return best_fmt
    except Exception as exc:
        log.debug("_detect_date_format failed: %s", exc)
        return None


def _series_is_datetime_text(s: pl.Series) -> bool:
    """True when *s* is a text/categorical column that parses cleanly as datetimes."""
    if s is None or len(s) == 0:
        return False
    dtype = s.dtype
    if dtype in (pl.Date, pl.Datetime):
        return True
    return _detect_date_format(s) is not None


def _datetime_expr(column: str, fmt: Optional[str] = None):
    """An expression casting a text/categorical *column* to datetime using *fmt*."""
    base = pl.col(column).cast(pl.Utf8).str.strip_chars()
    if fmt:
        return base.str.to_datetime(fmt, strict=False)
    return base.str.to_datetime(strict=False)


def _specs_signature(specs: Sequence[dict]) -> Optional[str]:
    """A stable fingerprint of a spec list, for the mask cache."""
    try:
        parts = []
        for spec in specs or []:
            if not spec:
                continue
            parts.append(repr(sorted(
                (str(k), repr(v)) for k, v in spec.items())))
        return "|".join(parts)
    except Exception:
        return None


def _mask_in(df: pl.DataFrame, spec: dict, *, negate: bool = False) -> pl.DataFrame:
    """Membership test. An empty selection is a no-op, not "match nothing"."""
    values = _normalise_values(spec.get("values"))
    if not values:
        return df
    column = spec.get("column")
    dtype = df[column].dtype
    includes_null = any(v is None for v in values)
    non_null_values = [v for v in values if v is not None]
    if not non_null_values:
        expr = pl.col(column).is_null()
    else:
        if dtype == pl.Utf8 and all(isinstance(v, str) for v in non_null_values):
            expr = pl.col(column).is_in(non_null_values)
        else:
            # 2b: coerce the VALUES to the column's own dtype and test natively.
            # Casting the whole COLUMN to Utf8 allocated a full-length string
            # vector for every membership test; casting a handful of values costs
            # nothing. Falls back to the string comparison only when a value cannot
            # be coerced (a genuinely mixed-type spec).
            coerced = None
            try:
                if dtype.is_numeric():
                    coerced = [float(v) if isinstance(v, (int, float, str)) else v
                               for v in non_null_values]
                    if dtype.is_integer():
                        coerced = [int(float(v)) for v in coerced]
                elif dtype == pl.Boolean:
                    def _to_bool(v):
                        if isinstance(v, bool):
                            return v
                        s_low = str(v).strip().lower()
                        if s_low in ("true", "1", "yes", "y", "t"):
                            return True
                        if s_low in ("false", "0", "no", "n", "f"):
                            return False
                        raise ValueError(f"Non-boolean token: {v!r}")
                    coerced = [_to_bool(v) for v in non_null_values]
            except (TypeError, ValueError):
                coerced = None
            if coerced:
                expr = pl.col(column).is_in(coerced)
            else:
                str_values = [str(v) for v in non_null_values]
                expr = pl.col(column).cast(pl.Utf8).is_in(str_values)
        expr = expr.fill_null(False)
        if includes_null:
            expr = expr | pl.col(column).is_null()
    if negate:
        return df.filter(~expr)
    return df.filter(expr)


def _mask_range(df: pl.DataFrame, spec: dict) -> pl.DataFrame:
    """Inclusive range test; an absent bound leaves that side unconstrained."""
    low = spec.get("low")
    high = spec.get("high")
    if (low in (None, "")) and (high in (None, "")):
        return df

    column = spec.get("column")
    s = df[column]
    dtype = s.dtype

    if dtype == pl.Date or (hasattr(dtype, "is_temporal") and dtype.is_temporal() and dtype not in (pl.Time, pl.Duration)):
        col_expr = pl.col(column).cast(pl.Datetime) if dtype == pl.Date else pl.col(column).dt.replace_time_zone(None)
        conds = []
        if low not in (None, ""):
            lo = _to_datetime_safe(low)
            if not isinstance(lo, datetime.datetime):
                return df
            conds.append(col_expr >= pl.lit(lo))
        if high not in (None, ""):
            hi = _to_datetime_safe(high)
            if not isinstance(hi, datetime.datetime):
                return df
            # Date-only upper bound (YYYY-MM-DD, midnight) includes the whole day
            if isinstance(high, str) and len(high.strip()) == 10 and hi.hour == 0 and hi.minute == 0 and hi.second == 0:
                hi = hi.replace(hour=23, minute=59, second=59, microsecond=999999)
            conds.append(col_expr <= pl.lit(hi))
        if not conds:
            return df
        mask = conds[0]
        for c in conds[1:]:
            mask = mask & c
        return df.filter(mask.fill_null(False))

    detected_fmt = _detect_date_format(s) if _is_text_like_dtype(dtype) else None
    if detected_fmt is not None:
        # Date-as-TEXT/Categorical column: coerce using the detected format
        # so a range slider or date_range slicer filters accurately.
        col_expr = _datetime_expr(column, detected_fmt)
        conds = []
        if low not in (None, ""):
            lo = _to_datetime_safe(low)
            if not isinstance(lo, datetime.datetime):
                return df
            conds.append(col_expr >= pl.lit(lo))
        if high not in (None, ""):
            hi = _to_datetime_safe(high)
            if not isinstance(hi, datetime.datetime):
                return df
            if isinstance(high, str) and len(high.strip()) == 10 and hi.hour == 0 and hi.minute == 0 and hi.second == 0:
                hi = hi.replace(hour=23, minute=59, second=59, microsecond=999999)
            conds.append(col_expr <= pl.lit(hi))
        if not conds:
            return df
        mask = col_expr.is_not_null()
        for c in conds:
            mask = mask & c
        return df.filter(mask)

    # Numeric (or currency/numeric-text) column.
    expr = pl.col(column)
    if _is_text_like_dtype(dtype):
        expr = _numeric_text_expr(column)
    elif not dtype.is_numeric():
        try:
            expr = expr.cast(pl.Float64, strict=False)
        except Exception:
            return df
    conds = []
    if low not in (None, ""):
        try:
            lo = float(low)
        except (TypeError, ValueError):
            return df
        conds.append(expr >= pl.lit(lo))
    if high not in (None, ""):
        try:
            hi = float(high)
        except (TypeError, ValueError):
            return df
        conds.append(expr <= pl.lit(hi))
    if not conds:
        return df
    mask = expr.is_not_null()
    for c in conds:
        mask = mask & c
    return df.filter(mask)


def _mask_search(df: pl.DataFrame, spec: dict) -> pl.DataFrame:
    """Flexible search match: substring, ``/regex/[i]`` or regex tokens, and numeric ops/ranges."""
    import re as _re

    needle = spec.get("value")
    if needle in (None, ""):
        needle = spec.get("values")
        if isinstance(needle, (list, tuple)):
            needle = needle[0] if needle else None
    if needle in (None, ""):
        return df
    raw = str(needle).strip()
    if not raw:
        return df
    column = spec.get("column")
    if column not in df.columns:
        return df

    # 1. Explicit numeric operator / range syntax: ">=100", "<50", "=42", "10..50"
    num_op = _re.match(r"^(>=|<=|!=|==|=|>|<)\s*([+-]?\d+(?:\.\d+)?)$", raw)
    num_rng = _re.match(r"^([+-]?\d+(?:\.\d+)?)\s*\.\.\s*([+-]?\d+(?:\.\d+)?)$", raw)
    if num_op or num_rng:
        num_expr = pl.col(column).cast(pl.Float64, strict=False)
        if num_op:
            op_sym, rhs_s = num_op.group(1), num_op.group(2)
            rhs = float(rhs_s)
            cond = {
                ">": num_expr > rhs,
                ">=": num_expr >= rhs,
                "<": num_expr < rhs,
                "<=": num_expr <= rhs,
                "=": num_expr == rhs,
                "==": num_expr == rhs,
                "!=": num_expr != rhs,
            }[op_sym]
            return df.filter(num_expr.is_not_null() & cond)
        lo_v, hi_v = float(num_rng.group(1)), float(num_rng.group(2))
        if lo_v > hi_v:
            lo_v, hi_v = hi_v, lo_v
        return df.filter(num_expr.is_not_null() & (num_expr >= lo_v) & (num_expr <= hi_v))

    # 2. Explicit /pattern/flags or regex metacharacter pattern (with safe fallback)
    slash_rx = _re.match(r"^/(.+)/([a-zA-Z]*)$", raw)
    if slash_rx:
        pat, flags = slash_rx.group(1), slash_rx.group(2).lower()
        prefix = "(?i)" if ("i" in flags or not flags) else ""
        try:
            _re.compile(pat)
            return df.filter(
                pl.col(column).cast(pl.Utf8)
                .str.contains(prefix + pat, literal=False)
                .fill_null(False)
            )
        except Exception:
            pass
    elif any(tok in raw for tok in ("^", "$", ".*", ".+", "\\d", "\\w", "|", "[")):
        try:
            _re.compile(raw)
            return df.filter(
                pl.col(column).cast(pl.Utf8)
                .str.contains("(?i)" + raw, literal=False)
                .fill_null(False)
            )
        except Exception:
            pass

    # 3. Default: fast case-insensitive literal substring match (works for strings & numbers)
    needle_l = raw.lower()
    return df.filter(
        pl.col(column).cast(pl.Utf8)
        .str.to_lowercase()
        .str.contains(needle_l, literal=True)
        .fill_null(False)
    )

def _mask_top_n(df: pl.DataFrame, spec: dict) -> Optional[pl.DataFrame]:
    """Keep the N largest (default) or smallest rows of ``spec['column']``.

    Unlike the other kinds this ranks *rows*, so it needs the frame and not
    just one column. Returns None when the ranking column is absent.
    """
    column = spec.get("column")
    if column is None or column not in df.columns:
        return None
    try:
        n = int(spec.get("n", 10) or 10)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return df

    s = df[column]
    expr = pl.col(column)
    if not s.dtype.is_numeric() and s.dtype != pl.Utf8:
        expr = expr.cast(pl.Float64, strict=False)
    try:
        ranked = df.sort(expr, descending=not bool(spec.get("least", False)),
                         nulls_last=True)
        return ranked.head(n)
    except Exception as exc:
        log.debug("top_n on %r is not orderable: %s", column, exc)
        return None


def apply_spec(df: pl.DataFrame, spec: dict) -> pl.DataFrame:
    """Apply one spec and return the surviving rows.

    An unusable spec (unknown kind, missing column) is a **no-op**, not an
    error. A slicer pointing at a column the current dataset does not have
    must not empty the whole dashboard; the caller reports it via
    :func:`describe_spec` and shows "column missing" instead.
    """
    df = _coerce_df(df)
    if df is None or df.height == 0 or not spec:
        return df

    kind = str(spec.get("kind") or "").strip().lower()
    column = spec.get("column")

    if kind == "top_n":
        out = _mask_top_n(df, spec)
        return df if out is None else out

    if column is None or column not in df.columns:
        return df

    try:
        if kind == "in":
            return _mask_in(df, spec)
        if kind == "not_in":
            return _mask_in(df, spec, negate=True)
        if kind == "range":
            return _mask_range(df, spec)
        if kind == "search":
            return _mask_search(df, spec)
    except Exception as exc:
        log.debug("apply_spec: spec %r failed (%s); skipped", spec, exc)
        return df

    log.debug("apply_spec: unknown filter kind %r", kind)
    return df


def apply_specs(df: pl.DataFrame, specs: Optional[Sequence[dict]]) -> pl.DataFrame:
    """Apply every spec (AND) and return the filtered rows.

    Exclusions run after inclusions. With a single left-to-right pass an
    exclusion that precedes its inclusion is computed against rows the
    inclusion was about to drop, and "include NA, exclude Europe" quietly
    keeps Europe back.

    The result is memoised per (frame, spec-signature): the universal
    whole-report slicer re-aggregates EVERY chart, and a geometry drag or a
    preview+export pair re-runs the SAME filter set again.
    """
    df = _coerce_df(df)
    if df is None:
        return df
    if df.height == 0:
        return df

    specs = [s for s in (specs or []) if s]
    if not specs:
        return df

    sig = _specs_signature(specs)
    if sig is not None:
        cached = _mask_cache_get(df, sig)
        if cached is not None:
            return cached

    inclusions = [s for s in specs
                  if str(s.get("kind") or "").strip().lower() != "not_in"]
    exclusions = [s for s in specs
                  if str(s.get("kind") or "").strip().lower() == "not_in"]

    result = df
    for spec in inclusions:
        result = apply_spec(result, spec)
    for spec in exclusions:
        result = apply_spec(result, spec)

    if sig is not None:
        _mask_cache_put(df, sig, result)
    return result


# ── Mask cache for repeated filter applications ────────────────────────────
# The universal whole-report slicer re-aggregates EVERY chart, and a geometry
# drag or a preview+export pair re-runs the SAME filter set again --
# recomputing the masks and the filtered copy each time is pure repetition.
# Bounded + frame-held (STRONGLY, so ``id()`` cannot be recycled onto a
# different object while the entry is live), like the distinct cache below.
import threading
from collections import OrderedDict

_MASK_CACHE_LOCK = threading.RLock()
_MASK_CACHE: OrderedDict = OrderedDict()   # key -> (df, filtered)


def _mask_cache_key(df: pl.DataFrame, sig: str) -> Optional[tuple]:
    """Hide cache key."""
    if sig is None:
        return None
    try:
        shape = df.shape
    except Exception:
        return None
    return (id(df), shape, str(sig))


def _mask_cache_get(df: pl.DataFrame, sig: str) -> Optional[pl.DataFrame]:
    """Hide cache get with true LRU promotion."""
    key = _mask_cache_key(df, sig)
    if key is None:
        return None
    with _MASK_CACHE_LOCK:
        hit = _MASK_CACHE.get(key)
        if hit is not None and hit[0] is df:
            _MASK_CACHE.move_to_end(key)
            return hit[1]
    return None


_MASK_CACHE_MAX_ENTRIES = 4
_MASK_CACHE_MAX_BYTES = 192 * 1024 * 1024  # 192 MiB ceiling for 8 GB RAM laptops


def _df_est_bytes(frame: pl.DataFrame) -> int:
    try:
        return int(frame.estimated_size())
    except Exception:
        return 0


def _mask_cache_put(df: pl.DataFrame, sig: str, out: pl.DataFrame) -> None:
    """Hide cache put (bounded by entry count and memory budget for 8 GB RAM, true LRU)."""
    key = _mask_cache_key(df, sig)
    if key is None:
        return
    est_out = _df_est_bytes(out)
    if est_out > _MASK_CACHE_MAX_BYTES:
        return
    with _MASK_CACHE_LOCK:
        if key in _MASK_CACHE:
            _MASK_CACHE.pop(key, None)
        total = sum(_df_est_bytes(v[1]) for v in _MASK_CACHE.values())
        while _MASK_CACHE and (len(_MASK_CACHE) >= _MASK_CACHE_MAX_ENTRIES or total + est_out > _MASK_CACHE_MAX_BYTES):
            _, (_, old_out) = _MASK_CACHE.popitem(last=False)
            total -= _df_est_bytes(old_out)
        _MASK_CACHE[key] = (df, out)
        _MASK_CACHE.move_to_end(key)


def filterable_columns(df: pl.DataFrame,
                       roles: Optional[dict] = None) -> list:
    """Columns a slicer may be built on, dimensions first.

    Sourced from ``services.column_roles`` (never ``modules.charts.cat_cols``,
    which is text-only and misses every ``Categorical`` column), so a dataset
    that has been through the dtype optimiser offers its real dimensions
    instead of an empty list.

    *roles* may be supplied when the caller already resolved them; otherwise
    the families are derived from the frame itself.
    """
    df = _coerce_df(df)
    if df is None:
        return []
    from services.column_roles import (dimension_columns, metric_columns,
                                       resolve_roles)
    try:
        resolved = roles if roles is not None else resolve_roles(df)
        dims = dimension_columns(resolved) if resolved else []
        nums = metric_columns(resolved) if resolved else []
        if not dims and not nums:
            # No role information at all (an empty frame, or a frame whose
            # families resolved to nothing): fall back to raw dtypes so the
            # slicer dialog is never handed an empty column list.
            dims = [c for c in df.columns
                    if str(df[c].dtype) in ("Utf8", "String", "Categorical")]
            nums = [c for c in df.columns if df[c].dtype.is_numeric()]
    except Exception as exc:
        log.warning("filterable_columns: role resolution failed (%s); "
                    "falling back to raw dtypes", exc)
        dims = [c for c in df.columns
                if str(df[c].dtype) in ("Utf8", "String", "Categorical")]
        nums = [c for c in df.columns if df[c].dtype.is_numeric()]

    # De-duplicated, order preserved: a range slider is offered on the numeric
    # tail, a list/dropdown on the dimensions above it.
    out, seen = [], set()
    for name in list(dims) + list(nums):
        if name and name not in seen and name in df.columns:
            seen.add(name)
            out.append(name)
    return out


def _lazy_frame_and_schema(df: Any):
    """Return ``(LazyFrame, schema_dict)`` without materializing all columns, or ``(None, None)``."""
    if df is None:
        return None, None
    lf = None
    if isinstance(df, pl.LazyFrame):
        lf = df
    else:
        frame_attr = getattr(df, "frame", None)
        if isinstance(frame_attr, pl.LazyFrame):
            lf = frame_attr
    if lf is None:
        return None, None
    schema = getattr(df, "schema", None)
    if schema is None:
        try:
            schema = lf.collect_schema()
        except Exception:
            schema = lf.schema
    return lf, schema


def numeric_bounds(df: pl.DataFrame, column: str) -> dict:
    """Return ``{"min", "max", "kind"}`` for a range slider, or ``{}`` if unusable.

    Uses single-column lazy projection when given a LazyFrame or PolarsDataset
    so large datasets do not materialize unrelated columns.
    """
    lf, schema = _lazy_frame_and_schema(df)
    if lf is not None and schema is not None:
        if column not in schema:
            return {}
        dtype = schema[column]
        try:
            if dtype in (pl.Date, pl.Datetime, pl.Time):
                res = lf.select(
                    pl.col(column).min().alias("lo"),
                    pl.col(column).max().alias("hi"),
                ).collect()
                lo, hi = res["lo"][0], res["hi"][0]
                if lo is None or hi is None:
                    return {}
                return {"min": str(lo), "max": str(hi), "kind": "datetime"}
            if dtype.is_numeric():
                res = lf.select(
                    pl.col(column).min().alias("lo"),
                    pl.col(column).max().alias("hi"),
                ).collect()
                lo, hi = res["lo"][0], res["hi"][0]
                if lo is None or hi is None:
                    return {}
                return {"min": float(lo), "max": float(hi), "kind": "numeric"}
        except Exception as exc:
            log.debug("lazy numeric_bounds failed on %r: %s", column, exc)
            return {}
        # Text date fallback: project only the target column
        try:
            df = lf.select(pl.col(column)).collect()
        except Exception:
            return {}
    else:
        df = _coerce_df(df)
    s = _as_series(df, column)
    if s is None:
        return {}
    try:
        dtype = s.dtype
        if dtype in (pl.Date, pl.Datetime, pl.Time):
            clean = s.drop_nulls()
            if clean.is_empty():
                return {}
            return {"min": str(clean.min()), "max": str(clean.max()),
                    "kind": "datetime"}
        if dtype.is_numeric():
            clean = s.drop_nulls()
            if clean.is_empty():
                return {}
            return {"min": float(clean.min()), "max": float(clean.max()),
                    "kind": "numeric"}
        # Text or Categorical column: check dates first, then formatted numbers/currency
        if _is_text_like_dtype(dtype):
            fmt = _detect_date_format(s)
            if fmt:
                try:
                    parsed = _datetime_expr(column, fmt)
                    clean = df.select(parsed.alias("parsed")).drop_nulls()["parsed"]
                    if not clean.is_empty():
                        return {
                            "min": str(clean.min()),
                            "max": str(clean.max()),
                            "kind": "datetime",
                        }
                except Exception:
                    return {}
            if _series_is_numeric_text(s):
                try:
                    parsed_num = _numeric_text_expr(column)
                    clean_num = df.select(parsed_num.alias("parsed")).drop_nulls()["parsed"]
                    if not clean_num.is_empty():
                        return {
                            "min": float(clean_num.min()),
                            "max": float(clean_num.max()),
                            "kind": "numeric",
                        }
                except Exception:
                    return {}
            return {}
        return {}
    except Exception as exc:
        log.debug("numeric_bounds failed on %r: %s", column, exc)
        return {}


def describe_spec(spec: dict, df: Optional[pl.DataFrame] = None) -> dict:
    """Explain what happened to *spec* -- used to show "column missing".

    Returns ``{ok, kind, column, reason}``. Never raises, so the UI can render
    the result of every slicer unconditionally.
    """
    kind = str((spec or {}).get("kind") or "").strip().lower()
    column = (spec or {}).get("column")
    out = {"ok": True, "kind": kind, "column": column, "reason": ""}

    if not kind:
        out.update(ok=False, reason="no filter kind")
        return out
    if kind not in KINDS:
        out.update(ok=False, reason=f"unknown filter kind '{kind}'")
        return out
    lf, schema = _lazy_frame_and_schema(df)
    if schema is not None:
        if column not in schema:
            out.update(ok=False, reason=f"column '{column}' is missing")
    else:
        coerced = _coerce_df(df) if df is not None else None
        if coerced is not None and column not in coerced.columns:
            out.update(ok=False, reason=f"column '{column}' is missing")
    return out


def active_columns(specs) -> set:
    """Every column the given specs touch.

    This is the propagation primitive: a chart needs re-running only when one
    of the columns it plots is in here, which is what keeps a slicer
    interaction from re-executing all 13 analysis types on every click.
    """
    out = set()
    for spec in specs or []:
        column = (spec or {}).get("column")
        if column:
            out.add(str(column))
    return out



def distinct_values(df: pl.DataFrame, column: str, *,
                    limit: int = 5000) -> list:
    """Distinct values of *column*, capped at *limit*.

    Ordering is by kind, and deliberately not alphabetical: text columns come
    back most-frequent-first, because that is what a slicer should show --
    the common values are the ones worth clicking. Numeric and datetime
    columns come back ascending, since their order is meaningful. Callers
    that need a specific order sort at the presentation layer; the order here
    is a UX default, not a contract.

    This is the slicer's hot path and the one place a SQL engine would earn
    its keep -- ``SELECT DISTINCT`` with an index beats a full unique() scan
    over millions of rows. It is isolated in a single function precisely so a
    DuckDB/SQLite adapter can replace it without touching the rest of the
    filter path.

    Nulls are dropped: they are not a selectable value, and every slicer UI
    shows an explicit "missing" affordance instead.

    Memoised per (frame, column, limit) -- see the cache block below. The
    common call pattern is the same question asked again on every report
    rebuild, which is exactly what a cache is for.
    """
    cached = _distinct_cache_get(df, column, limit)
    if cached is not None:
        return cached
    lf, schema = _lazy_frame_and_schema(df)
    if lf is not None and schema is not None:
        if column not in schema:
            return []
        dt = schema[column]
        try:
            if dt == pl.Boolean:
                values = [True, False]
            elif dt.is_numeric() or dt in (pl.Date, pl.Datetime) or isinstance(dt, pl.Datetime):
                q = lf.select(pl.col(column)).drop_nulls().unique().sort(column)
                if limit:
                    q = q.head(limit)
                values = q.collect().get_column(column).to_list()
            elif dt in (pl.Utf8, pl.String):
                q = (
                    lf.select(pl.col(column))
                    .drop_nulls()
                    .group_by(column)
                    .agg(pl.len().alias("__ly_cnt__"))
                    .sort("__ly_cnt__", descending=True)
                    .select(column)
                )
                if limit:
                    q = q.head(limit)
                values = q.collect().get_column(column).to_list()
            else:
                q = lf.select(pl.col(column)).drop_nulls().unique()
                if limit:
                    q = q.head(limit)
                values = q.collect().get_column(column).to_list()
            _distinct_cache_put(df, column, limit, values)
            return list(values)
        except Exception as exc:
            log.debug("lazy distinct_values pushdown failed on %r: %s", column, exc)
            return []
    else:
        s = _as_series(df, column)
    if s is None:
        return []
    try:
        if s.dtype == pl.Boolean:
            values = [True, False]
        elif s.dtype.is_numeric() or s.dtype in (pl.Date, pl.Datetime):
            uniq = s.drop_nulls().unique().sort()
            values = (uniq.head(limit) if limit else uniq).to_list()
        elif s.dtype == pl.Utf8:
            counts = s.drop_nulls().value_counts(sort=True)
            col_s = counts.get_column(s.name)
            values = (col_s.head(limit) if limit else col_s).to_list()
        else:
            uniq = s.drop_nulls().unique()
            values = (uniq.head(limit) if limit else uniq).to_list()
    except Exception as exc:
        log.debug("distinct_values failed on %r: %s", column, exc)
        return []
    _distinct_cache_put(df, column, limit, values)
    return list(values)


# -- Distinct-value memo ----------------------------------------------------
# The slicer's hot path, called for every list/dropdown slicer on EVERY
# report rebuild (canvas preview, PNG export, HTML export) and again from the
# slicer and KPI dialogs. A value_counts over a multi-million-row column is
# tens of milliseconds each, so a rebuild of a board with three list slicers
# was hundreds of ms of pure repetition on the UI thread.
#
# One entry per (frame, column): the session holds one live frame, and the
# key includes the column + limit so a dialog asking a different question
# still gets its own answer. The frame is held STRONGLY so ``id()`` cannot be
# recycled onto a different object while the entry is live.
_DISTINCT_CACHE_LOCK = threading.RLock()
_DISTINCT_CACHE: OrderedDict = OrderedDict()   # key -> (df, values)


def clear_distinct_cache() -> None:
    """Drop every memoised distinct list (called when the DataFrame changes)."""
    with _DISTINCT_CACHE_LOCK:
        _DISTINCT_CACHE.clear()


def _distinct_cache_key(df: pl.DataFrame, column: str, limit):
    """Perform distinct cache key."""
    try:
        shape = df.shape
    except Exception:
        return None
    if shape[1] > 10_000:                  # absurd width: don't hold a frame
        return None
    return (id(df), shape, str(column), int(limit or 0))


def _distinct_cache_get(df, column, limit):
    """Perform distinct cache get."""
    key = _distinct_cache_key(df, column, limit)
    if key is None:
        return None
    with _DISTINCT_CACHE_LOCK:
        hit = _DISTINCT_CACHE.get(key)
        if hit is not None and hit[0] is df:
            _DISTINCT_CACHE.move_to_end(key)
            return list(hit[1])
    return None


def _distinct_cache_put(df, column, limit, values) -> None:
    """Perform distinct cache put."""
    key = _distinct_cache_key(df, column, limit)
    if key is None:
        return
    with _DISTINCT_CACHE_LOCK:
        _DISTINCT_CACHE[key] = (df, list(values))
        _DISTINCT_CACHE.move_to_end(key)
        while len(_DISTINCT_CACHE) > 32:
            _DISTINCT_CACHE.popitem(last=False)


def clear_mask_cache() -> None:
    """Drop every memoised filtered frame (called when the DataFrame changes)."""
    with _MASK_CACHE_LOCK:
        _MASK_CACHE.clear()
