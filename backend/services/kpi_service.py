"""services/kpi_service.py -- Headless KPI card computation (Polars-native).

The dashboard's KPI cards compute aggregations over the dataset. Every result
carries a ``_recipe`` -- the exact parameters used -- so a card can be
recomputed against a freshly re-uploaded dataset without the caller having
to remember which drop-downs the user had touched.

Nothing here touches Qt, Streamlit or session state, so the desktop page
and the export path can both use it.
"""
from __future__ import annotations

import re

import logging
import math
import uuid
from typing import Any, Optional

import polars as pl

log = logging.getLogger(__name__)


def new_kpi_uid() -> str:
    """Short, collision-resistant KPI card identifier (prefixed ``k_``)."""
    return f"k_{uuid.uuid4().hex[:8]}"

# =========================================================================
# The type catalogue
# =========================================================================
# Each entry is (key, label, icon, fields). ``fields`` drives the form the
# dialog builds, so the type list, the form and the calculation can never
# disagree.

KPI_SPECS: list[dict[str, Any]] = [
    {"key": "sum", "label": "Total (Sum)", "icon": "\U0001F4DC", "fields": ["col"]},
    {"key": "mean", "label": "Average (Mean)", "icon": "\U0001F4CA", "fields": ["col"]},
    {"key": "median", "label": "Median", "icon": "\U0001F4D0", "fields": ["col"]},
    {"key": "count", "label": "Count (Rows)", "icon": "\U0001F522", "fields": []},
    {"key": "count_nonnull", "label": "Count (non-empty values)", "icon": "\u2705", "fields": ["col"]},
    {"key": "min", "label": "Minimum Value", "icon": "\u2B07\uFE0F", "fields": ["col"]},
    {"key": "max", "label": "Maximum Value", "icon": "\u2B06\uFE0F", "fields": ["col"]},
    {"key": "std", "label": "Std Deviation", "icon": "\U0001F4CF", "fields": ["col"]},
    {"key": "nunique", "label": "Unique Values Count", "icon": "\U0001F50D", "fields": ["col_any"]},
    {"key": "missing", "label": "Missing Values Count", "icon": "\u26A0\uFE0F", "fields": ["col_any"]},
    {"key": "date_range", "label": "Date Range", "icon": "\U0001F4C5", "fields": ["col_date"]},
    {"key": "share", "label": "% of Total (category share)", "icon": "\U0001F4C8",
     "fields": ["col", "group_col", "filter_val"]},
    {"key": "top_cat", "label": "Top Category \u2192 Value", "icon": "\U0001F3C6",
     "fields": ["group_col", "metric_col"]},
    {"key": "bottom_cat", "label": "Bottom Category \u2192 Value", "icon": "\U0001F4C9",
     "fields": ["group_col", "metric_col"]},
    {"key": "mom", "label": "% Change (Latest Month vs Prev Month)", "icon": "\U0001F4C5",
     "fields": ["filter_col", "col"]},
    {"key": "yoy", "label": "% Change (Latest Year vs Prev Year)", "icon": "\U0001F4C5",
     "fields": ["filter_col", "col"]},
    {"key": "mom_given", "label": "% Change (vs a chosen month)", "icon": "\U0001F4C8",
     "fields": ["filter_col", "col", "baseline_period"]},
    {"key": "running", "label": "Running Total (up to latest date)", "icon": "\U0001F501",
     "fields": ["col", "filter_col"]},
    {"key": "vs_mean", "label": "% vs Column Average", "icon": "\u2696\uFE0F",
     "fields": ["col", "group_col", "filter_val"]},
    {"key": "metric", "label": "Model Metric", "icon": "\U0001F4D0",
     "fields": ["metric_id"]},
    {"key": "custom", "label": "Custom Expression", "icon": "\u270F\uFE0F",
     "fields": ["formula"]},
]

KPI_TYPES: list[str] = [k["label"] for k in KPI_SPECS]
KPI_ICONS: dict[str, str] = {k["label"]: k["icon"] for k in KPI_SPECS}
_SPEC_BY_LABEL: dict[str, dict] = {k["label"]: k for k in KPI_SPECS}
_SPEC_BY_KEY: dict[str, dict] = {k["key"]: k for k in KPI_SPECS}


def kpi_spec(kpi_type: str) -> dict:
    """The spec for a KPI type, by label or by key. Never None."""
    if kpi_type in _SPEC_BY_LABEL:
        return _SPEC_BY_LABEL[kpi_type]
    return _SPEC_BY_KEY.get(str(kpi_type or "").strip().lower(), _SPEC_BY_KEY["sum"])


def kpi_icons() -> dict[str, str]:
    """Copy of the label -> icon map (callers must not mutate the original)."""
    return dict(KPI_ICONS)


def _require_col(df: pl.DataFrame, col: Optional[str]) -> Optional[str]:
    """Perform require col."""
    if col is None or col not in df.columns:
        return None
    return col


def _is_date_or_datetime(dtype: Any) -> bool:
    """Return True for pl.Date or any parameterized/tz-aware pl.Datetime."""
    if dtype is None:
        return False
    if dtype == pl.Date or isinstance(dtype, pl.Datetime):
        return True
    try:
        return bool(dtype.is_temporal() and dtype not in (pl.Time, pl.Duration))
    except Exception:
        return False


def _numeric_expr(col: str, df: Optional[pl.DataFrame] = None, *, dtype: Any = None) -> pl.Expr:
    """Cast *col* to Float64 with currency-string support and NaN->null sanitization."""
    if dtype is None and df is not None and col in getattr(df, "columns", []):
        try:
            dtype = df.schema[col]
        except Exception:
            dtype = None
    if dtype is not None:
        from services.expression_engine import _to_numeric_expr
        return _to_numeric_expr(pl.col(col), dtype, pl.Float64).fill_nan(None)
    return pl.col(col).cast(pl.Float64, strict=False).fill_nan(None)


# Unit suffixes a KPI value can be shown in.
#
# "auto" is the historical behaviour -- a full number with thousands
# separators. A fixed unit shortens a headline that would otherwise run off a
# card: 73,937,969.98 is 12 characters and unreadable at a glance, 73.94M is 6.
#
# The trade is deliberate: a shortened number is APPROXIMATE, so it is rounded
# to a precision that keeps the leading digits honest, and the exact value is
# always available on the card's title attribute (see the renderers).
KPI_UNITS = ("auto", "K", "M", "B", "T")
_UNIT_STEPS = (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3))


def _shorten(f: float, unit: str) -> str:
    """Render ``f`` in ``unit`` ('K'/'M'/'B'/'T'), or "" if no unit applies.

    Two corrections keep the label honest, because a suffix that is WRONG by
    orders of magnitude is worse than no suffix at all:

      - too SMALL a unit (73,937,969 in "K" -> "73,938K") is promoted to the
        largest unit that still reads as a handful of digits;
      - too LARGE a unit (73,937,969 in "B" -> "0.07B", or a loss rendering as
        "-0.00B") is demoted, since a rounded "0.00" is not a number any more.
    """
    want = str(unit or "auto").strip().upper()
    if want == "AUTO" or not want:
        return ""
    order = [n for n, _ in _UNIT_STEPS]              # T, B, M, K  (largest first)
    if want not in order:
        return ""
    scale = dict(_UNIT_STEPS)[want]
    a = abs(f) / scale
    if a >= 1e4:
        # Too many digits to read: step UP only as far as needed, never past
        # the unit the user asked for. "K" on 73,937,969 gives "73,938K",
        # because that is what "K" means -- not "73.94M".
        for name, sc in _UNIT_STEPS:                 # T, B, M, K
            if name == want:
                break
            if abs(f) / sc <= 9999:
                want, scale, a = name, sc, abs(f) / sc
                break
    if a < 1.0:                                      # unit bigger than the value
        for name, sc in reversed(_UNIT_STEPS):       # K, M, B, T
            if abs(f) / sc >= 1.0:
                want, scale, a = name, sc, abs(f) / sc
                break
        else:
            return ""                                # smaller than 1K: no suffix
    scaled = f / scale
    # 2 decimals below 100 (73.94M), 1 below 1000 (734.0M), none above -- enough
    # to keep the leading digits, never a wall of decimals.
    if a >= 1000:
        return f"{scaled:,.0f}{want}"
    if a >= 100:
        return f"{scaled:,.1f}{want}"
    return f"{scaled:,.2f}{want}"


def fmt_num(v, unit: str = None) -> str:
    """Format a number for a KPI tile.

    Precision is chosen from the magnitude and from whether the value is
    actually integral, so a count stays a count ("1,234") and a small decimal
    survives ("0.0123") instead of being flattened to two decimals.

    ``unit`` shortens to K/M/B/T; see ``KPI_UNITS``. A caller that wants the
    exact digits leaves it on "auto", which is the old behaviour verbatim.
    """
    if v is None:
        return "--"
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if math.isnan(f):
        return "--"
    if math.isinf(f):
        return "\u221e" if f > 0 else "-\u221e"
    shortened = _shorten(f, _CURRENT_UNIT if unit is None else unit)
    if shortened:
        return shortened
    if f.is_integer() and abs(f) < 1e15:
        return f"{int(f):,}"
    a = abs(f)
    if a >= 1000:
        return f"{f:,.0f}"
    if a >= 100:
        return f"{f:,.1f}"
    if a >= 1:
        return f"{f:,.2f}"
    if a >= 0.001:
        return f"{f:,.4f}"
    return f"{f:.2e}"


def fmt_pct(p) -> str:
    """A signed percentage, e.g. ``+12.4`` / ``-3.0``.

    The sign carries the direction, so the card does not need a separate arrow
    glyph to be readable -- which leaves the arrow free to mean "versus the
    prior period" instead of restating the sign.
    """
    try:
        f = float(p)
    except (TypeError, ValueError):
        return "--"
    if math.isnan(f) or math.isinf(f):
        return "--"
    return f"{'+' if f >= 0 else ''}{f:.1f}"


# The private aliases the rest of the module (and older callers) used.
_fmt_num = fmt_num
_fmt_pct = fmt_pct


# =========================================================================
# Column helpers
# =========================================================================

def _as_frame(df):
    """Normalize a PolarsDataset / pandas / eager frame to a Polars DataFrame.

    Restored sessions hand back whatever ``load_dataset`` produced -- a pandas
    DataFrame -- and pandas has no ``.height``, which turned every KPI card
    into ``Err: ... has no attribute 'height'``. Convert at this one seam so
    both worlds reach the polars-native computations below.
    """
    if df is None:
        return None
    if hasattr(df, "frame") and getattr(df, "frame", None) is not df:
        try:
            frame = df.frame
            if hasattr(frame, "collect"):
                return frame.collect()
            return frame
        except Exception:
            return None
    if isinstance(df, pl.DataFrame):
        return df
    if isinstance(df, pl.LazyFrame):
        try:
            return df.collect()
        except Exception:
            return None
    try:
        import pandas as pd
        if isinstance(df, pd.DataFrame):
            try:
                return pl.from_pandas(df, include_index=False)
            except Exception:
                # pyarrow missing (or an object column it cannot map): a
                # column-by-column materialization always works.
                try:
                    return pl.DataFrame(
                        {str(c): df[c].tolist() for c in df.columns})
                except Exception:
                    return pl.DataFrame(
                        {str(c): [None if v is None else str(v)
                                  for v in df[c].tolist()]
                         for c in df.columns})
    except Exception:
        pass
    return df


def numeric_columns(df):
    """Perform numeric columns."""
    frame = _as_frame(df)
    if frame is None:
        try:
            cols = getattr(df, "columns", None)
            if cols is not None:
                return [str(c) for c in cols]
        except Exception:
            return []
        return []
    out = []
    for c in frame.columns:
        try:
            if frame[c].dtype.is_numeric():
                out.append(str(c))
        except Exception:
            continue
    return out


def category_columns(df):
    """Perform category columns."""
    frame = _as_frame(df)
    if frame is None:
        try:
            cols = getattr(df, "columns", None)
            if cols is not None:
                return [str(c) for c in cols]
        except Exception:
            return []
        return []
    out = []
    for c in frame.columns:
        try:
            if not frame[c].dtype.is_numeric():
                out.append(str(c))
        except Exception:
            out.append(str(c))
    return out


def _fmt_eu_date(value: Any) -> str:
    """Format a date/datetime value in unambiguous European DD Mon YYYY form."""
    if value is None:
        return "--"
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%d %b %Y")
        except Exception:
            pass
    raw = str(value).strip()
    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        try:
            from datetime import datetime as _dt
            return _dt.strptime(raw[:10], "%Y-%m-%d").strftime("%d %b %Y")
        except Exception:
            pass
    return raw


def _is_time_only_column(frame: Any, col: str) -> bool:
    """True when *col* stores only clock times (pl.Time or Excel 1899-12-31 sentinel)."""
    try:
        dtype = frame[col].dtype
        if getattr(pl, "Time", None) is not None and dtype == pl.Time:
            return True
        if _is_date_or_datetime(dtype):
            min_v, max_v = frame.select(
                pl.col(col).min().alias("__min"),
                pl.col(col).max().alias("__max"),
            ).row(0)
            if min_v is not None and max_v is not None:
                min_yr = getattr(min_v, "year", None)
                max_yr = getattr(max_v, "year", None)
                if min_yr is not None and max_yr is not None and min_yr <= 1900 and max_yr <= 1900:
                    return True
    except Exception:
        pass
    low = str(col).strip().lower()
    if (low == "time" or low.endswith("_time") or low.endswith(" time")) and "date" not in low:
        return True
    return False


def date_columns(df):
    """Return real date/datetime columns, excluding clock-time-only columns."""
    frame = _as_frame(df)
    if frame is None:
        try:
            cols = getattr(df, "columns", None)
            if cols is not None:
                return [
                    str(c) for c in cols
                    if not (
                        str(c).strip().lower() == "time"
                        or str(c).strip().lower().endswith("_time")
                        or str(c).strip().lower().endswith(" time")
                    )
                ]
        except Exception:
            return []
        return []
    out = []
    for c in frame.columns:
        try:
            if _is_date_or_datetime(frame[c].dtype) and not _is_time_only_column(frame, c):
                out.append(str(c))
        except Exception:
            continue
    for c in frame.columns:
        c = str(c)
        if c in out or _is_time_only_column(frame, c):
            continue
        low = c.lower()
        if any(k in low for k in ("date", "dt", "day", "month", "year", "period", "week")):
            out.append(c)
    return out


def distinct_values(df, col, limit=2000):
    """Perform distinct values."""
    frame = _as_frame(df)
    if frame is None:
        return []
    if col is None or col not in getattr(frame, "columns", []):
        return []
    try:
        s = frame[col].drop_nulls()
        if s.n_unique() > limit:
            return s.unique().head(limit).to_list()
        return s.unique().to_list()
    except Exception:
        return []


# =========================================================================
# Individual KPI computations (Polars-native)
# =========================================================================

def _kpi_sum(df: pl.DataFrame, col: str) -> Any:
    """Perform kpi sum."""
    return df.select(_numeric_expr(col, df).sum()).item()


def _kpi_mean(df: pl.DataFrame, col: str) -> Any:
    """Perform kpi mean."""
    return df.select(_numeric_expr(col, df).mean()).item()


def _kpi_median(df: pl.DataFrame, col: str) -> Any:
    """Perform kpi median."""
    return df.select(_numeric_expr(col, df).median()).item()


def _kpi_count(df: pl.DataFrame) -> Any:
    """Perform kpi count."""
    return df.height


def _kpi_count_nonnull(df: pl.DataFrame, col: str) -> Any:
    # 2b: .count() counts non-null values directly; .drop_nulls().len()
    # materialises a filtered copy of the column first.
    """Perform kpi count nonnull."""
    return df.select(pl.col(col).count()).item()


def _kpi_min(df: pl.DataFrame, col: str) -> Any:
    """Perform kpi min."""
    return df.select(_numeric_expr(col, df).min()).item()


def _kpi_max(df: pl.DataFrame, col: str) -> Any:
    """Perform kpi max."""
    return df.select(_numeric_expr(col, df).max()).item()


def _kpi_std(df: pl.DataFrame, col: str) -> Any:
    """Perform kpi std."""
    return df.select(_numeric_expr(col, df).std()).item()


def _kpi_nunique(df: pl.DataFrame, col: str) -> Any:
    """Perform kpi nunique."""
    return df.select(pl.col(col).n_unique()).item()


def _kpi_missing(df: pl.DataFrame, col: str) -> Any:
    """Perform kpi missing."""
    return df.select(pl.col(col).null_count()).item()


def _kpi_date_range(df: pl.DataFrame, col: str) -> Any:
    """Perform kpi date range."""
    if _is_date_or_datetime(df[col].dtype):
        min_v = df.select(pl.col(col).min()).item()
        max_v = df.select(pl.col(col).max()).item()
        if min_v is None or max_v is None:
            return "--"
        return f"{_fmt_eu_date(min_v)} → {_fmt_eu_date(max_v)}"
    return "--"


def _filtered(df: pl.DataFrame, col: Optional[str], val: Any) -> pl.DataFrame:
    """The rows whose *col* equals *val*.

    Compared as text on purpose: the value came out of a combo populated from
    the column itself, but it may have round-tripped through JSON, where the
    int 3 comes back as the string "3". A plain ``==`` would then match
    nothing.
    """
    if not col or col not in df.columns or val is None or val == "":
        return df
    return df.filter(pl.col(col).cast(pl.Utf8) == str(val))


def _kpi_share(df: pl.DataFrame, col: str, group_col: str, filter_val: Any) -> Any:
    """Perform kpi share."""
    if group_col and group_col in df.columns:
        total = df.select(_numeric_expr(col, df).sum()).item()
        if total == 0 or total is None:
            return 0.0
        if filter_val is not None:
            if filter_val == "":
                sub = df.filter(pl.col(group_col).cast(pl.Utf8) == "")
            else:
                sub = _filtered(df, group_col, filter_val)
            sub_sum = sub.select(_numeric_expr(col, sub).sum()).item()
        else:
            sub_sum = 0.0
        return (sub_sum or 0) / total * 100
    return 0.0


def _kpi_top_cat(df: pl.DataFrame, group_col: str, metric_col: str) -> Any:
    """Perform kpi top cat."""
    return _kpi_extreme_cat(df, group_col, metric_col, top=True)


def _kpi_bottom_cat(df: pl.DataFrame, group_col: str, metric_col: str) -> Any:
    """Perform kpi bottom cat."""
    return _kpi_extreme_cat(df, group_col, metric_col, top=False)


def _kpi_extreme_cat(df: pl.DataFrame, group_col: str, metric_col: str,
                     *, top: bool) -> Any:
    """``"<category>: <value>"`` for the highest (or lowest) category total.

    The metric is SUMMED per category and the category with the largest (or
    smallest) total is reported together with that total. Returning only the
    category name -- which is what the stub did -- loses the number the card
    is supposed to show, so both halves are rendered here.
    """
    if group_col not in df.columns or metric_col not in df.columns:
        return "--"
    try:
        result = (df.group_by(group_col)
                  .agg(_numeric_expr(metric_col, df).sum().alias("total"))
                  .filter(pl.col("total").is_not_null())
                  .sort("total", descending=top)
                  .head(1))
    except Exception as exc:
        log.debug("_kpi_extreme_cat failed on %r: %s", group_col, exc)
        return "--"
    if result.height == 0:
        return "--"
    category, total = result.row(0)
    return f"{category}: {fmt_num(total)}"


def _kpi_mom(df: pl.DataFrame, filter_col: str, col: str) -> Any:
    """Latest month vs the month before it, as a percentage change."""
    return _kpi_period_change(df, filter_col, col, period="month")


def _kpi_yoy(df: pl.DataFrame, filter_col: str, col: str) -> Any:
    """Latest year vs the year before it, as a percentage change."""
    return _kpi_period_change(df, filter_col, col, period="year")


def _kpi_period_change(df: pl.DataFrame, filter_col: str, col: str, *,
                       period: str = "month") -> Any:
    """Percentage change of the latest period against the one before it.

    The two periods are the immediately preceding calendar month (or year), so
    an intervening period that is absent from the dataset does not shift the
    comparison -- which is what ``polars_engine.period_change`` does too.

    Only rows that survived BOTH the date parse and the numeric parse take
    part: aligning two differently-dropped series silently pairs the wrong
    period with the wrong value, which is worse than showing no answer.
    """
    if filter_col not in df.columns or col not in df.columns:
        return None
    try:
        frame = df.with_columns(_date_expr(df, filter_col).alias("__date")).filter(
            pl.col("__date").is_not_null())
        if frame.height == 0:
            return None
        interval = "1mo" if period == "month" else "1y"
        totals = (frame.with_columns(pl.col("__date").dt.truncate(interval)
                                     .alias("__period"))
                  .group_by("__period")
                  .agg(_numeric_expr(col, df).sum().alias("__total")))
        if totals.height < 2:
            return None
        ordered = totals.sort("__period")
        periods = ordered.get_column("__period").to_list()
        values = ordered.get_column("__total").to_list()
        latest, previous = values[-1], values[-2]
        # The two periods must be CONSECUTIVE. If the dataset skips a month,
        # the two newest buckets are not a MoM pair, and reporting their
        # ratio as a month-over-month change would be a lie.
        latest_period, previous_period = periods[-1], periods[-2]
        if period == "month":
            expected = (latest_period.year - 1, 12) \
                if latest_period.month == 1 else (latest_period.year,
                                                 latest_period.month - 1)
        else:
            expected = (latest_period.year - 1, latest_period.month)
        if (previous_period.year, previous_period.month) != expected:
            return None
        if previous is None or previous == 0:
            return None
        return (latest - previous) / abs(previous) * 100
    except Exception as exc:
        log.debug("_kpi_period_change failed on %r/%r: %s", filter_col, col, exc)
        return None


def _detect_column_dayfirst(frame: Any, column: str, sample_size: int = 200) -> bool:
    """Infer column-level DD/MM vs MM/DD slash order so day<=12 rows are never swapped."""
    if frame is None or not column:
        return False
    try:
        if isinstance(frame, pl.LazyFrame):
            s = frame.select(pl.col(column)).drop_nulls().head(sample_size).collect().to_series()
        else:
            s = frame[column].drop_nulls().head(sample_size)
        vals = [str(v).strip() for v in s.to_list() if v is not None]
    except Exception:
        return False
    for raw in vals:
        m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})(?:[\sT].*)?$", raw)
        if not m:
            continue
        first, second = int(m.group(1)), int(m.group(2))
        if first > 12 and 1 <= second <= 12:
            return True
        if second > 12 and 1 <= first <= 12:
            return False
    return False


def _date_expr(df: pl.DataFrame, column: str) -> pl.Expr:
    """An expression parsing *column* as a datetime (best effort).

    A column that already IS a datetime is used as-is; a text column detects
    column-level DD/MM vs MM/DD ordering so slash dates never swap day<=12 rows.
    """
    dtype = df[column].dtype
    if _is_date_or_datetime(dtype):
        return pl.col(column).cast(pl.Datetime)
    if dtype in (pl.Utf8, pl.String):
        dayfirst = _detect_column_dayfirst(df, column)
        slash_fmt = "%d/%m/%Y" if dayfirst else "%m/%d/%Y"
        slash_dt_fmt = "%d/%m/%Y %H:%M:%S" if dayfirst else "%m/%d/%Y %H:%M:%S"
        stripped = pl.col(column).str.strip_chars()
        return pl.coalesce(
            stripped.str.to_datetime("%Y-%m-%d %H:%M:%S", strict=False),
            stripped.str.to_datetime("%Y-%m-%dT%H:%M:%S", strict=False),
            stripped.str.to_datetime("%Y-%m-%d", strict=False),
            stripped.str.to_datetime(slash_dt_fmt, strict=False),
            stripped.str.to_datetime(slash_fmt, strict=False),
            stripped.str.to_datetime(strict=False),
        )
    return pl.col(column).cast(pl.Datetime, strict=False)


_KPI_CALCS = {
    "sum": _kpi_sum,
    "mean": _kpi_mean,
    "median": _kpi_median,
    "count": _kpi_count,
    "count_nonnull": _kpi_count_nonnull,
    "min": _kpi_min,
    "max": _kpi_max,
    "std": _kpi_std,
    "nunique": _kpi_nunique,
    "missing": _kpi_missing,
    "date_range": _kpi_date_range,
    "share": _kpi_share,
    "top_cat": _kpi_top_cat,
    "bottom_cat": _kpi_bottom_cat,
    "mom": _kpi_mom,
    "yoy": _kpi_yoy,
}


def _extreme_label(key: str, group_col: Optional[str]) -> str:
    """Perform extreme label."""
    word = "Top" if key == "top_cat" else "Bottom"
    return f"{word} {group_col}" if group_col else word


def _period_label(key: str, col: Optional[str], baseline_period: str) -> str:
    """Perform period label."""
    if key == "yoy":
        return f"YoY {col}"
    if key == "mom_given" and baseline_period:
        return f"{baseline_period} vs {col}"
    return f"MoM {col}"


def _headline_is_negative(result: dict) -> bool:
    """True when the KPI's own displayed headline number or change is negative."""
    change = result.get("change_pct")
    if change is not None:
        try:
            if float(change) < 0:
                return True
        except (TypeError, ValueError):
            pass
    raw_val = str(result.get("value") or "").strip()
    if raw_val.startswith("-") or raw_val.startswith("\u2212"):
        return True
    return False


_GRANULARITY_BUCKET = {
    "day": ("1d", 60),
    "week": ("1w", 52),
    "month": ("1mo", 24),
    "quarter": ("1q", 16),
    "year": ("1y", 15),
}


def _date_col_expr_for_schema(
    date_col: str,
    dtype: Any,
    *,
    dayfirst: Optional[bool] = None,
    frame: Any = None,
) -> pl.Expr:
    """Perform date col expr for schema with consistent column-level slash ordering."""
    if dtype == pl.Date:
        return pl.col(date_col).cast(pl.Datetime)
    if dtype in (pl.Utf8, pl.String):
        is_df = _detect_column_dayfirst(frame, date_col) if dayfirst is None else bool(dayfirst)
        slash_fmt = "%d/%m/%Y" if is_df else "%m/%d/%Y"
        slash_dt_fmt = "%d/%m/%Y %H:%M:%S" if is_df else "%m/%d/%Y %H:%M:%S"
        stripped = pl.col(date_col).str.strip_chars()
        return pl.coalesce(
            stripped.str.to_datetime("%Y-%m-%d %H:%M:%S", strict=False),
            stripped.str.to_datetime("%Y-%m-%dT%H:%M:%S", strict=False),
            stripped.str.to_datetime("%Y-%m-%d", strict=False),
            stripped.str.to_datetime(slash_dt_fmt, strict=False),
            stripped.str.to_datetime(slash_fmt, strict=False),
            stripped.str.to_datetime(strict=False),
        )
    return pl.col(date_col).cast(pl.Datetime, strict=False)


def _infer_date_col(frame, schema: dict, preferred: Optional[str]) -> Optional[str]:
    """Infer date col."""
    if preferred and preferred in schema:
        return preferred
    temporal = [name for name, dtype in schema.items()
                if _is_date_or_datetime(dtype)]
    if len(temporal) >= 1:
        return temporal[0]
    # Also detect date-shaped string columns (e.g. CSV "trans_date_trans_time"
    # before Dtype Transformer runs) by name hint + lightweight sample check.
    candidates = [
        name for name, dtype in schema.items()
        if dtype in (pl.Utf8, pl.String)
        and any(tok in name.lower() for tok in ("date", "time", "timestamp", "dt", "month", "year"))
    ]
    for name in candidates:
        try:
            sample = (frame.select(pl.col(name).drop_nulls().head(32)).collect()[name]
                      if isinstance(frame, pl.LazyFrame)
                      else frame[name].drop_nulls().head(32))
            if sample.len() > 0:
                parsed = sample.str.strip_chars().str.to_datetime(strict=False)
                if parsed.null_count() <= sample.len() * 0.3:
                    return name
        except Exception:
            continue
    return None


def _attach_trend(result: dict, data, kpi_type: str, kwargs: dict) -> dict:
    """Attach an accurate, recipe-scoped sparkline trend & delta to *result*."""
    spark_cfg = dict(kwargs.get("sparkline") or result.get("sparkline") or {})
    if spark_cfg:
        result["sparkline"] = dict(spark_cfg)
    recipe_ref = result.get("_recipe")
    if isinstance(recipe_ref, dict):
        if kwargs.get("trend_date_col") or spark_cfg.get("date_col"):
            recipe_ref["trend_date_col"] = spark_cfg.get("date_col") or kwargs.get("trend_date_col")
        gran_val = spark_cfg.get("granularity") or kwargs.get("trend_granularity")
        if gran_val and str(gran_val).strip().lower() != "auto":
            recipe_ref["trend_granularity"] = str(gran_val).strip().lower()
        if spark_cfg:
            recipe_ref["sparkline"] = dict(spark_cfg)

    key = kpi_spec(kpi_type)["key"]
    if spark_cfg.get("enabled") is False:
        result.pop("trend", None)
        if spark_cfg.get("show_delta") is False:
            result.pop("delta", None)
        return result

    try:
        from services.polars_engine import PolarsDataset
    except Exception:
        try:
            from .polars_engine import PolarsDataset
        except Exception:
            PolarsDataset = ()
    if isinstance(data, PolarsDataset):
        frame = data.frame
        schema = data.schema
    else:
        frame = _as_frame(data)
        if frame is None:
            return result
        schema = {name: frame.schema[name] for name in frame.columns}

    preferred_date = (spark_cfg.get("date_col")
                      or kwargs.get("trend_date_col")
                      or kwargs.get("filter_col")
                      or (kwargs.get("col") if key == "date_range" else None))
    date_col = _infer_date_col(frame, schema, preferred_date)
    if not date_col or date_col not in schema:
        return result

    gran = str(spark_cfg.get("granularity") or kwargs.get("trend_granularity") or "auto").strip().lower()
    if gran == "auto":
        gran = "year" if key == "yoy" else "month"
    interval, tail_cap = _GRANULARITY_BUCKET.get(gran, ("1mo", 24))

    measure = kwargs.get("col") or kwargs.get("metric_col")
    group_col = kwargs.get("group_col")
    filter_val = kwargs.get("filter_val")

    if key not in ("count", "date_range") and (not measure or measure not in schema):
        if key == "custom":
            formula = str(kwargs.get("formula") or "").strip()
            if not formula:
                return result
        else:
            return result

    date_expr = _date_col_expr_for_schema(date_col, schema[date_col], frame=frame)
    scoped = frame.with_columns(date_expr.alias("__trend_date")).filter(
        pl.col("__trend_date").is_not_null())

    # Scope the trend series to the KPI's actual semantics so two different
    # KPIs on the same metric column never render identical misleading curves.
    if key in {"top_cat", "bottom_cat"}:
        val_text = str(result.get("value") or "")
        if not group_col or group_col not in schema or ": " not in val_text or val_text == "--":
            return result
        winning_cat = val_text.split(": ", 1)[0]
        scoped = scoped.filter(pl.col(group_col).cast(pl.Utf8) == str(winning_cat))

    bucket_col = pl.col("__trend_date").dt.truncate(interval).alias("__period")
    metric_expr = None
    if measure and measure in schema:
        metric_expr = _numeric_expr(measure, dtype=schema.get(measure))
        if hasattr(schema[measure], "is_float") and schema[measure].is_float():
            metric_expr = metric_expr.fill_nan(None)

    trend: list[list[Any]] = []
    if key == "share":
        if not group_col or group_col not in schema or filter_val in (None, "") or metric_expr is None:
            return result
        cat_match = pl.col(group_col).cast(pl.Utf8) == str(filter_val)
        grouped = (scoped.group_by(bucket_col)
                   .agg([
                       metric_expr.sum().alias("__tot"),
                       metric_expr.filter(cat_match).sum().alias("__sub"),
                   ])
                   .sort("__period").tail(tail_cap))
        if isinstance(grouped, pl.LazyFrame):
            grouped = grouped.collect()
        for period, tot, sub in grouped.iter_rows():
            if period is not None and tot not in (None, 0) and math.isfinite(float(tot)):
                pct_v = (float(sub or 0.0) / float(tot)) * 100.0
                if math.isfinite(pct_v):
                    trend.append([str(period), pct_v])
    elif key == "vs_mean":
        if not group_col or group_col not in schema or filter_val in (None, "") or metric_expr is None:
            return result
        cat_match = pl.col(group_col).cast(pl.Utf8) == str(filter_val)
        grouped = (scoped.group_by(bucket_col)
                   .agg([
                       metric_expr.mean().alias("__avg"),
                       metric_expr.filter(cat_match).mean().alias("__sel"),
                   ])
                   .sort("__period").tail(tail_cap))
        if isinstance(grouped, pl.LazyFrame):
            grouped = grouped.collect()
        for period, avg_v, sel_v in grouped.iter_rows():
            if (period is not None and avg_v not in (None, 0)
                    and sel_v is not None and math.isfinite(float(avg_v))
                    and math.isfinite(float(sel_v))):
                rel = (float(sel_v) - float(avg_v)) / abs(float(avg_v)) * 100.0
                if math.isfinite(rel):
                    trend.append([str(period), rel])
    else:
        if key in ("count", "date_range"):
            agg_expr = pl.len().cast(pl.Float64).alias("__value")
        elif key == "count_nonnull":
            agg_expr = pl.col(measure).is_not_null().sum().cast(pl.Float64).alias("__value")
        elif key == "nunique":
            agg_expr = pl.col(measure).drop_nulls().n_unique().cast(pl.Float64).alias("__value")
        elif key == "missing":
            miss = pl.col(measure).is_null()
            if hasattr(schema[measure], "is_float") and schema[measure].is_float():
                miss = miss | pl.col(measure).is_nan()
            agg_expr = miss.sum().cast(pl.Float64).alias("__value")
        elif key in ("metric", "custom"):
            _expr_text = str(kwargs.get("metric_id") or "") if key == "metric" else str(kwargs.get("formula") or "")
            _use_semantic = (key == "metric")
            if not _use_semantic and _expr_text.strip():
                try:
                    from services.metric_engine import has_aggregate_syntax
                    _use_semantic = has_aggregate_syntax(_expr_text)
                except Exception:
                    _use_semantic = False
            if _use_semantic and _expr_text.strip():
                try:
                    from services.semantic_query_planner import AnalyticalQuery, execute_semantic_query
                    _src_frame = scoped.collect() if isinstance(scoped, pl.LazyFrame) else scoped
                    _qres = execute_semantic_query(
                        _src_frame,
                        AnalyticalQuery(
                            metrics=[_expr_text],
                            dimensions=[bucket_col],
                            sort_by=bucket_col,
                            descending=False,
                        ),
                        catalog=kwargs.get("semantic_catalog"),
                    )
                    if _qres.df is not None and _qres.df.height > 0:
                        _mcol = _qres.metric_columns[0]
                        _pts = [
                            [str(row[0]), float(row[1])]
                            for row in _qres.df.select([bucket_col, _mcol]).iter_rows()
                            if row[0] is not None and row[1] is not None and math.isfinite(float(row[1]))
                        ]
                        trend = _pts[-tail_cap:]
                except Exception:
                    log.debug("Semantic trend failed for %r", _expr_text, exc_info=True)
                    return result
            from services.polars_engine import compile_numeric_formula
            agg_expr = compile_numeric_formula(scoped, str(kwargs.get("formula") or "")).sum().alias("__value")
        elif key == "mean":
            agg_expr = metric_expr.mean().alias("__value")
        elif key == "median":
            agg_expr = metric_expr.median().alias("__value")
        elif key == "min":
            agg_expr = metric_expr.min().alias("__value")
        elif key == "max":
            agg_expr = metric_expr.max().alias("__value")
        elif key == "std":
            agg_expr = metric_expr.std().alias("__value")
        else:
            agg_expr = metric_expr.sum().alias("__value")

        if not trend:
            grouped = (scoped.group_by(bucket_col)
                       .agg(agg_expr)
                       .sort("__period").tail(tail_cap + (1 if key in {"mom", "yoy"} else 0)))
            if isinstance(grouped, pl.LazyFrame):
                grouped = grouped.collect()
            raw_pts = [[str(period), float(value)] for period, value in grouped.iter_rows()
                       if period is not None and value is not None and math.isfinite(float(value))]
            if key == "running" and raw_pts:
                acc = 0.0
                for p_lbl, v_num in raw_pts:
                    acc += v_num
                    trend.append([p_lbl, acc])
            elif key in {"mom", "yoy"} and len(raw_pts) >= 3:
                for idx_p in range(1, len(raw_pts)):
                    prev_v = raw_pts[idx_p - 1][1]
                    cur_v = raw_pts[idx_p][1]
                    if prev_v != 0:
                        trend.append([raw_pts[idx_p][0], (cur_v - prev_v) / abs(prev_v) * 100.0])
            else:
                trend = raw_pts[-tail_cap:]

    if date_col:
        result["trend_date_col"] = date_col
    color_mode = str(spark_cfg.get("color_mode") or "auto").strip().lower()
    inverted = (color_mode == "invert") or bool(spark_cfg.get("invert_polarity"))

    if len(trend) >= 2:
        result["trend"] = trend
        first, last = trend[0][1], trend[-1][1]
        headline_change = result.get("change_pct")
        if headline_change is not None:
            try:
                pct = float(headline_change)
            except (TypeError, ValueError):
                pct = ((last - first) / abs(first) * 100.0) if first else None
        else:
            pct = ((last - first) / abs(first) * 100.0) if first else None

        is_flat = (pct is not None and abs(pct) < 1e-6) or (pct is None and abs(last - first) < 1e-9)
        numeric_up = (pct > 0) if pct is not None else (last > first)
        if is_flat:
            result["trend_polarity"] = "neutral"
            result["trend_direction"] = "flat"
        else:
            is_good = (not numeric_up) if inverted else numeric_up
            result["trend_polarity"] = "good" if is_good else "bad"
            result["trend_direction"] = "up" if is_good else "down"
        result["trend_change_pct"] = pct
        if spark_cfg.get("show_delta") is False:
            result["delta"] = ""
        elif is_flat:
            result["delta"] = "\u2014 0.0%"
        elif key in {"mom", "yoy", "mom_given", "vs_mean"} and headline_change is not None:
            arrow = "\u25b2" if numeric_up else "\u25bc"
            result["delta"] = f"{arrow} {abs(float(headline_change)):.1f}%"
        elif pct is not None:
            arrow = "\u25b2 " if numeric_up else "\u25bc "
            result["delta"] = arrow + f"{abs(pct):.1f}%"
        else:
            result["delta"] = "\u25b2 New" if numeric_up else "\u25bc \u2014"
    elif _headline_is_negative(result):
        is_good = inverted
        result["trend_polarity"] = "good" if is_good else "bad"
        result["trend_direction"] = "up" if is_good else "down"
    return result


def calc_kpi(df, kpi_type: str, **kwargs) -> dict:
    """Compute one KPI from *df*.

    Dispatches ``PolarsDataset`` to ``calc_polars_kpi`` and handles eager
    ``pl.DataFrame`` directly.  A failure never raises: the card shows the
    error text.  A dashboard with one bad KPI should still render the other
    nine.
    """
    # Semantic Layer fast-path: saved Model Metrics and aggregate custom formulas
    # (e.g. SUM(Exited) / COUNT_ROWS() * 100) route through the relationship-aware
    # semantic query planner so ratios never suffer from sum-of-ratios distortion.
    _early_spec = kpi_spec(kpi_type)
    _early_key = _early_spec["key"]
    _early_formula = str(kwargs.get("formula") or "").strip()
    _early_metric_id = str(kwargs.get("metric_id") or "").strip()
    _route_semantic = (_early_key == "metric")
    if not _route_semantic and _early_key == "custom" and _early_formula:
        try:
            from services.metric_engine import has_aggregate_syntax
            _route_semantic = has_aggregate_syntax(_early_formula)
        except Exception:
            _route_semantic = False
    if _route_semantic:
        return _calc_semantic_kpi(df, kpi_type, _early_spec, kwargs)

    # Explicitly dispatch PolarsDataset to the Polars-native implementation.
    # This must come before any access to df.height in _evaluate().
    if hasattr(df, "frame") and getattr(df, "frame", None) is not None and getattr(df, "frame") is not df:
        try:
            from .polars_engine import PolarsDataset, calc_polars_kpi
        except Exception:
            PolarsDataset = None
            calc_polars_kpi = None
            log.error("polars_engine unavailable for KPI %r", kpi_type, exc_info=True)
        if PolarsDataset is not None and isinstance(df, PolarsDataset):
            try:
                res = _attach_trend(calc_polars_kpi(df, kpi_type, **kwargs), df,
                                    kpi_type, kwargs)
                if not res.get("uid"):
                    res["uid"] = str(kwargs.get("uid") or new_kpi_uid())
                # 1f: calc_polars_kpi returns "_recipe" (leading underscore),
                # the same key validate_chart_model uses. Reading "recipe"
                # here always missed, so sparkline and invert_polarity were
                # silently never written back on the Polars path -- the card
                # drew no trend line and ignored the polarity flip.
                if isinstance(kwargs.get("sparkline"), dict):
                    res["sparkline"] = dict(kwargs["sparkline"])
                    recipe_ref = res.get("_recipe")
                    if not isinstance(recipe_ref, dict):
                        recipe_ref = res["_recipe"] = {}
                    recipe_ref["sparkline"] = dict(kwargs["sparkline"])
                if kwargs.get("invert_polarity") is not None:
                    recipe_ref = res.get("_recipe")
                    if not isinstance(recipe_ref, dict):
                        recipe_ref = res["_recipe"] = {}
                    recipe_ref["invert_polarity"] = bool(kwargs["invert_polarity"])
                return res
            except Exception:
                # Never let the real exception collapse into the eager path
                # silently: log it, then answer with the snapshot materialized.
                log.error("Polars-native KPI %r failed; using eager fallback",
                          kpi_type, exc_info=True)
                materialized = _as_frame(df)
                if materialized is not None:
                    df = materialized

    spec = kpi_spec(kpi_type)
    key = spec["key"]
    label = kwargs.get("label")
    out_label = label or spec["label"]
    prefix = suffix = ""
    value: Any = "--"
    change_pct: Optional[float] = None

    col = kwargs.get("col")
    group_col = kwargs.get("group_col")
    metric_col = kwargs.get("metric_col")
    filter_col = kwargs.get("filter_col")
    filter_val = kwargs.get("filter_val")
    formula = kwargs.get("formula", "") or ""
    baseline_period = kwargs.get("baseline_period", "") or ""

    recipe = {
        "kpi_type": kpi_type, "kpi_key": key, "col": col,
        "group_col": group_col, "metric_col": metric_col,
        "filter_col": filter_col, "filter_val": filter_val,
        "label": label, "formula": formula,
        "baseline_period": baseline_period,
        "unit": str(kwargs.get("unit") or "auto"),
    }

    global _CURRENT_UNIT
    _prev_unit = _CURRENT_UNIT
    _CURRENT_UNIT = str(kwargs.get("unit") or "auto")
    try:
        value, out_label, prefix, suffix, change_pct = _evaluate(
            df, key, col, group_col, metric_col, filter_col, filter_val,
            label, formula, baseline_period)
    except Exception as exc:              # noqa: BLE001 - a KPI never breaks the page
        log.debug("KPI %r failed", kpi_type, exc_info=True)
        value = "Err: %s" % (str(exc)[:60] or exc.__class__.__name__)
    finally:
        _CURRENT_UNIT = _prev_unit

    result = {"icon": spec["icon"], "label": out_label, "value": value,
            "prefix": prefix, "suffix": suffix, "change_pct": change_pct,
            "_recipe": recipe}
    try:
        return _attach_trend(result, df, kpi_type, kwargs)
    except Exception:
        # The trend line is decorative; it must never take the card down.
        log.error("Attaching trend to KPI %r failed; returning value without trend",
                  kpi_type, exc_info=True)
        return result


# The unit in force for the evaluation currently running.
#
# fmt_num() is called from a dozen places inside _evaluate and threading a
# parameter through all of them would touch every KPI type for one formatting
# decision. A module-local set for the duration of one evaluation is the same
# trade the codebase already makes for the report style, and it is reset in a
# finally so a failure cannot leak a unit into the next card.
def _calc_semantic_kpi(df, kpi_type: str, spec: dict, kwargs: dict) -> dict:
    """Evaluate a saved Model Metric or aggregate custom expression via the semantic planner."""
    from services.semantic_model import format_scalar
    from services.semantic_query_planner import evaluate_metric_scalar

    key = spec["key"]
    metric_id = str(kwargs.get("metric_id") or "").strip()
    formula = str(kwargs.get("formula") or "").strip()
    label = kwargs.get("label")
    unit = str(kwargs.get("unit") or "auto")
    data_model = kwargs.get("data_model")
    catalog = kwargs.get("semantic_catalog")
    if catalog is None and data_model is not None and hasattr(data_model, "semantic_catalog"):
        catalog = data_model.semantic_catalog
    active_filters = kwargs.get("active_filters")

    target_ref = metric_id if key == "metric" else formula
    metric_spec = catalog.get_metric(metric_id) if (key == "metric" and catalog is not None and metric_id) else None
    out_label = label or (metric_spec.name if metric_spec is not None else spec["label"])

    recipe = {
        "kpi_type": kpi_type,
        "kpi_key": key,
        "metric_id": metric_id,
        "formula": formula,
        "label": label,
        "unit": unit,
        "trend_date_col": kwargs.get("trend_date_col"),
    }
    if isinstance(kwargs.get("sparkline"), dict):
        recipe["sparkline"] = dict(kwargs["sparkline"])
    if kwargs.get("invert_polarity") is not None:
        recipe["invert_polarity"] = bool(kwargs["invert_polarity"])

    prefix = ""
    suffix = ""
    value_text = "--"
    try:
        if not target_ref:
            raise ValueError("Select a Model Metric" if key == "metric" else "Enter a formula")
        source = data_model if data_model is not None else _as_frame(df)
        scalar = evaluate_metric_scalar(
            source,
            target_ref,
            filters=active_filters,
            catalog=catalog,
        )
        effective_spec = metric_spec
        if effective_spec is not None and not label:
            out_label = effective_spec.name
        if scalar is None:
            value_text = "--"
        elif effective_spec is not None:
            eff_unit = unit if unit != "auto" else (effective_spec.unit or "auto")
            value_text = format_scalar(
                scalar,
                fmt=effective_spec.number_format,
                decimals=effective_spec.decimals,
                unit=eff_unit,
                prefix=effective_spec.prefix,
                suffix=effective_spec.suffix,
            )
        else:
            global _CURRENT_UNIT
            _prev_u = _CURRENT_UNIT
            _CURRENT_UNIT = unit
            try:
                value_text = fmt_num(scalar)
            finally:
                _CURRENT_UNIT = _prev_u
    except Exception as exc:
        log.debug("Semantic KPI %r failed: %s", target_ref, exc, exc_info=True)
        value_text = "Err: %s" % (str(exc)[:60] or exc.__class__.__name__)

    result = {
        "uid": str(kwargs.get("uid") or new_kpi_uid()),
        "icon": spec["icon"],
        "label": out_label,
        "value": value_text,
        "prefix": prefix,
        "suffix": suffix,
        "change_pct": None,
        "_recipe": recipe,
    }
    if isinstance(kwargs.get("sparkline"), dict):
        result["sparkline"] = dict(kwargs["sparkline"])
    try:
        return _attach_trend(result, df, kpi_type, kwargs)
    except Exception:
        return result


_CURRENT_UNIT = "auto"


def _evaluate(df: pl.DataFrame, key: str, col, group_col, metric_col,
              filter_col, filter_val, label, formula, baseline_period):
    """Dispatch one KPI type. Returns (value, label, prefix, suffix, change)."""
    # Tolerate a lazy/PolarsDataset snapshot being handed in by mistake:
    # materialize it instead of dying on df.height with a cryptic error.
    df = _as_frame(df)
    if df is None or df.height == 0:
        return "--", label or kpi_spec(key)["label"], "", "", None

    def _require(name, message="Pick a column"):
        if not name or name not in df.columns:
            raise ValueError(message)
        return name

    # -- Whole-frame aggregates -------------------------------------------
    if key == "count":
        return fmt_num(df.height), label or "Total Records", "", "", None
    if key == "count_nonnull":
        name = _require(col)
        n = df.select(pl.col(name).count()).item()
        return fmt_num(n), label or f"Count {name}", "", "", None
    if key == "nunique":
        name = _require(col)
        n = df.select(pl.col(name).drop_nulls().n_unique()).item()
        return fmt_num(n), label or f"Unique {name}", "", "", None
    if key == "missing":
        name = _require(col)
        expr = pl.col(name).is_null()
        if df[name].dtype.is_float():
            expr = expr | pl.col(name).is_nan()
        n = df.select(expr.sum()).item() or 0
        pct = n / max(1, df.height) * 100
        return (fmt_num(n), label or f"Missing {name}",
                "", f" ({pct:.1f}%)", None)
    if key == "std":
        name = _require(col)
        return (fmt_num(df.select(_numeric_expr(name, df).std()).item()),
                label or f"Std dev {name}", "", "", None)

    # -- Simple numeric aggregates ----------------------------------------
    if key in ("sum", "mean", "median", "min", "max"):
        name = _require(col)
        aggregate = {"sum": "sum", "mean": "mean", "median": "median",
                     "min": "min", "max": "max"}[key]
        v = df.select(getattr(_numeric_expr(name, df), aggregate)()).item()
        short = {"sum": "Total", "mean": "Avg", "median": "Median",
                 "min": "Min", "max": "Max"}[key]
        return fmt_num(v), label or f"{short} {name}", "", "", None

    if key == "date_range":
        name = _require(col, "Pick a date column")
        if not _is_date_or_datetime(df[name].dtype):
            return "--", label or f"Range of {name}", "", "", None
        low, high = df.select(pl.col(name).min().alias("__min"),
                              pl.col(name).max().alias("__max")).row(0)
        if low is None or high is None:
            return "--", label or f"Range of {name}", "", "", None
        return (f"{_fmt_eu_date(low)} \u2192 {_fmt_eu_date(high)}", label or f"Range of {name}", "", "", None)

    # -- Share of a total --------------------------------------------------
    if key == "share":
        name = _require(col)
        total = df.select(_numeric_expr(name, df).sum()).item()
        if not total:
            return "0.0", label or f"{filter_val} share", "", "%", None
        sub = _filtered(df, group_col, filter_val)
        sub_sum = sub.select(_numeric_expr(name, sub).sum()).item() or 0
        return (fmt_pct(sub_sum / total * 100),
                label or f"{filter_val} share of {name}", "", "%", None)

    if key == "vs_mean":
        name = _require(col)
        avg = df.select(_numeric_expr(name, df).mean()).item()
        if not avg:
            return "--", label or f"{filter_val} vs avg {name}", "", "%", None
        sub = _filtered(df, group_col, filter_val)
        v = sub.select(_numeric_expr(name, sub).mean()).item()
        if v is None:
            return "--", label or f"{filter_val} vs avg {name}", "", "%", None
        pct = (v - avg) / abs(avg) * 100
        return (fmt_pct(pct), label or f"{filter_val} vs avg {name}",
                "", "%", float(pct))

    # -- Category extremes -------------------------------------------------
    if key in ("top_cat", "bottom_cat"):
        lbl = label or _extreme_label(key, group_col)
        _require(group_col, "Pick a category column")
        _require(metric_col, "Pick a metric column")
        text = _kpi_extreme_cat(df, group_col, metric_col,
                                top=(key == "top_cat"))
        return text, lbl, "", "", None

    # -- Period over period -------------------------------------------------
    if key in ("mom", "mom_given", "yoy"):
        lbl = label or _period_label(key, col, baseline_period)
        if key == "mom_given":
            baseline_val, after_val = _kpi_month_pair(df, filter_col, col,
                                                       baseline_period)
            if baseline_val is None or after_val is None or not baseline_val:
                return "--", lbl, "", "%", None
            pct = (after_val - baseline_val) / abs(baseline_val) * 100
            return fmt_pct(pct), lbl, "", "%", float(pct)
        pct = _kpi_period_change(
            df, filter_col, col,
            period="year" if key == "yoy" else "month")
        if pct is None:
            return "--", lbl, "", "%", None
        return fmt_pct(pct), lbl, "", "%", float(pct)

    # -- Running total -----------------------------------------------------
    if key == "running":
        name = _require(col)
        date_name = _require(filter_col, "Pick a date column")
        frame = df.with_columns(_date_expr(df, date_name).alias("__date")).filter(
            pl.col("__date").is_not_null())
        if frame.height == 0:
            return "--", label or f"Running total {name}", "", "", None
        total, latest = frame.select(
            _numeric_expr(name, frame).sum(), pl.col("__date").max()).row(0)
        return (fmt_num(total), label or f"Running total {name}",
                "", "" if latest is None else f" to {latest:%d %b %y}", None)

    # -- Custom expression -------------------------------------------------
    if key == "custom":
        if not str(formula or "").strip():
            raise ValueError("Enter a formula, e.g. `Revenue` / `Units`")
        from services.polars_engine import compile_numeric_formula
        total = df.select(compile_numeric_formula(df, formula).sum()).item()
        return fmt_num(total), label or "Custom", "", "", None

    return "--", label or kpi_spec(key)["label"], "", "", None


def _kpi_month_pair(df: pl.DataFrame, filter_col, col, baseline_period):
    """(value of the baseline month, value of the month after it)."""
    if filter_col not in df.columns or col not in df.columns:
        return None, None
    text = str(baseline_period or "").strip()
    if not text:
        return None, None
    try:
        year_text, month_text = text.split("-", 1)
        year, month = int(year_text), int(month_text)
        if month not in range(1, 13):
            raise ValueError
    except (TypeError, ValueError):
        return None, None
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    try:
        frame = df.with_columns(_date_expr(df, filter_col).alias("__date")).filter(
            pl.col("__date").is_not_null())
        if frame.height == 0:
            return None, None

        def _sum(y, m):
            return frame.filter((pl.col("__date").dt.year() == y)
                                & (pl.col("__date").dt.month() == m)) \
                .select(_numeric_expr(col, frame).sum()).item()

        return _sum(year, month), _sum(next_year, next_month)
    except Exception as exc:
        log.debug("_kpi_month_pair failed on %r: %s", filter_col, exc)
        return None, None


def recompute(
    recipe: dict,
    df: pl.DataFrame,
    *,
    data_model: Any = None,
    semantic_catalog: Any = None,
    active_filters: Any = None,
) -> dict:
    """Recompute a KPI from its stored ``_recipe`` against *df* or *data_model*.

    This is the "re-open a saved dashboard after re-uploading the file" path.
    A column that no longer exists is dropped from the recipe rather than
    raising, so a renamed column degrades to "pick a new one" instead of
    taking the dashboard down.
    """
    r = dict(recipe or {})
    cols = set(str(c) for c in df.columns) if df is not None and hasattr(df, "columns") else set()

    def _alive(name):
        return name if (name and str(name) in cols) else None

    is_metric = str(r.get("kpi_key") or "").lower() == "metric" or str(r.get("kpi_type") or "") == "Model Metric"
    stale = [] if is_metric else [
        str(r.get(k)) for k in ("col", "group_col", "metric_col", "filter_col")
        if r.get(k) and str(r.get(k)) not in cols
    ]

    out = calc_kpi(
        df,
        r.get("kpi_type") or "Total (Sum)",
        col=_alive(r.get("col")),
        group_col=_alive(r.get("group_col")),
        metric_col=_alive(r.get("metric_col")),
        filter_col=_alive(r.get("filter_col")),
        filter_val=r.get("filter_val"),
        label=r.get("label"),
        formula=r.get("formula", ""),
        metric_id=r.get("metric_id", ""),
        baseline_period=r.get("baseline_period", ""),
        unit=r.get("unit", "auto"),
        trend_date_col=_alive(r.get("trend_date_col")),
        sparkline=r.get("sparkline"),
        invert_polarity=r.get("invert_polarity"),
        data_model=data_model,
        semantic_catalog=semantic_catalog,
        active_filters=active_filters,
    )
    if stale:
        out["stale"] = ", ".join(stale)
        out["value"] = "--"
        out["_recipe"] = r
    return out


def recompute_all(
    kpis: list,
    df: pl.DataFrame,
    *,
    data_model: Any = None,
    semantic_catalog: Any = None,
    active_filters: Any = None,
) -> list:
    """Recompute a whole KPI list."""
    out = []
    for k in list(kpis or []):
        k = dict(k or {})
        recipe = dict(k.get("_recipe") or {}) if isinstance(k.get("_recipe"), dict) else None
        if recipe is not None:
            if k.get("sparkline") and "sparkline" not in recipe:
                recipe["sparkline"] = dict(k["sparkline"])
            try:
                fresh = recompute(
                    recipe,
                    df,
                    data_model=data_model,
                    semantic_catalog=semantic_catalog,
                    active_filters=active_filters,
                )
                if k.get("label"):
                    fresh["label"] = k["label"]
                if k.get("style"):
                    fresh["style"] = dict(k["style"])
                if k.get("sparkline"):
                    fresh["sparkline"] = dict(k["sparkline"])
                if k.get("uid"):
                    fresh["uid"] = k["uid"]
                out.append(fresh)
                continue
            except Exception:
                log.debug("could not recompute a KPI card", exc_info=True)
        out.append(k)
    return out
