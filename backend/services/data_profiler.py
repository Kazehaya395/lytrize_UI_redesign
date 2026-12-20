"""services/data_profiler.py -- Polars-native column quality, distribution & profile metrics.

Computes Power Query-style column quality, cardinality, top/rare frequencies,
histograms, and numeric/text/temporal summary profiles over either a bounded
deterministic sample or the full dataset without row-by-row Python loops.
"""
from __future__ import annotations

import math
from typing import Any, Optional

import polars as pl

from services.transformation_models import (
    sample_frame_deterministic,
    series_quality_counts,
)


def profile_column(
    df: Any,
    col: str,
    *,
    sample_max: Optional[int] = 20_000,
    top_limit: int = 500,
) -> dict[str, Any]:
    """Profile a single column of *df* over either a sample or full dataset."""
    if df is None:
        raise ValueError("No dataset loaded.")
    if not isinstance(df, pl.DataFrame):
        df = pl.from_pandas(df)
    if col not in df.columns:
        raise ValueError(f"Unknown column '{col}'.")

    total_rows = df.height
    if sample_max is not None and total_rows > sample_max:
        work_df, is_sampled, _ = sample_frame_deterministic(df, sample_max)
    else:
        work_df, is_sampled = df, False

    s = work_df[col]
    n = len(s)
    dtype_str = str(s.dtype)
    q = series_quality_counts(s)

    empty_count = 0
    ws_count = 0
    zero_count = 0
    neg_count = 0

    is_num = False
    is_temp = False
    try:
        is_num = bool(s.dtype.is_numeric() and s.dtype != pl.Boolean)
    except Exception:
        is_num = False
    try:
        is_temp = bool(s.dtype.is_temporal())
    except Exception:
        is_temp = False

    if s.dtype in (pl.String, pl.Utf8):
        empty_count = int((s == "").fill_null(False).sum())
        ws_count = int((s.str.strip_chars() == "").fill_null(False).sum()) - empty_count
    elif is_num:
        fin = work_df.select(
            pl.when(pl.col(col).cast(pl.Float64, strict=False).is_finite())
            .then(pl.col(col).cast(pl.Float64, strict=False))
            .otherwise(None)
            .alias("__f")
        ).get_column("__f")
        zero_count = int((fin == 0).fill_null(False).sum())
        neg_count = int((fin < 0).fill_null(False).sum())

    valid_count = max(
        0,
        q["finite_count"] - empty_count - ws_count
        if s.dtype in (pl.String, pl.Utf8)
        else q["finite_count"],
    )

    non_null = s.drop_nulls()
    distinct_count = int(non_null.n_unique()) if n > 0 else 0
    distinct_pct = round((distinct_count * 100.0 / max(1, n)), 2)

    top_values: list[dict[str, Any]] = []
    rare_count = 0
    is_complete_unique = True
    if n > 0 and distinct_count > 0:
        try:
            vc = (
                work_df.select(pl.col(col).cast(pl.String).alias("__v"))
                .filter(pl.col("__v").is_not_null())
                .group_by("__v")
                .agg(pl.len().alias("count"))
                .sort("count", descending=True)
            )
            rare_count = int(vc.filter(pl.col("count") == 1).height)
            non_null_total = max(1, int(non_null.len()))
            is_complete_unique = vc.height <= int(top_limit)
            for r in vc.head(int(top_limit)).to_dicts():
                cnt = int(r["count"])
                top_values.append({
                    "value": r["__v"],
                    "count": cnt,
                    "pct": round(cnt * 100.0 / max(1, n), 2),
                    "non_null_pct": round(cnt * 100.0 / non_null_total, 2),
                })
        except Exception:
            pass

    stats: dict[str, Any] = {}
    histogram: list[dict[str, Any]] = []
    if is_num and q["finite_count"] > 0:
        fin_expr = (
            pl.when(pl.col(col).cast(pl.Float64, strict=False).is_finite())
            .then(pl.col(col).cast(pl.Float64, strict=False))
            .otherwise(None)
        )
        row = work_df.select([
            fin_expr.min().alias("min"),
            fin_expr.max().alias("max"),
            fin_expr.mean().alias("mean"),
            fin_expr.median().alias("median"),
            fin_expr.std().alias("std"),
            fin_expr.quantile(0.05).alias("p05"),
            fin_expr.quantile(0.25).alias("q25"),
            fin_expr.quantile(0.75).alias("q75"),
            fin_expr.quantile(0.95).alias("p95"),
        ]).to_dicts()[0]
        stats = {
            k: (round(float(v), 4) if v is not None and math.isfinite(float(v)) else None)
            for k, v in row.items()
        }
        stats["zeros"] = zero_count
        stats["negatives"] = neg_count

        raw_mn, raw_mx = row.get("min"), row.get("max")
        mn = float(raw_mn) if raw_mn is not None and math.isfinite(float(raw_mn)) else None
        mx = float(raw_mx) if raw_mx is not None and math.isfinite(float(raw_mx)) else None
        if mn is not None and mx is not None and mx > mn:
            n_bins = 8
            width = (mx - mn) / n_bins
            fin_vals = work_df.select(fin_expr.alias("__v")).filter(pl.col("__v").is_not_null())
            try:
                binned = fin_vals.select(
                    (((pl.col("__v") - mn) / width).floor().clip(0, n_bins - 1)).cast(pl.Int32).alias("__b")
                ).group_by("__b").agg(pl.len().alias("c"))
                counts = {int(r["__b"]): int(r["c"]) for r in binned.to_dicts()}
                for bi in range(n_bins):
                    b_lo = mn + bi * width
                    b_hi = mn + (bi + 1) * width
                    histogram.append({
                        "range": f"{b_lo:.2f}..{b_hi:.2f}",
                        "count": counts.get(bi, 0),
                    })
            except Exception:
                pass
    elif s.dtype in (pl.String, pl.Utf8):
        lens = s.drop_nulls().str.len_chars()
        if len(lens) > 0:
            stats = {
                "min_len": int(lens.min()),
                "max_len": int(lens.max()),
                "avg_len": round(float(lens.mean()), 2),
                "empty_strings": empty_count,
                "whitespace_only": ws_count,
            }
    elif is_temp and n > q["null_count"]:
        nn = s.drop_nulls()
        stats = {
            "earliest": str(nn.min()),
            "latest": str(nn.max()),
        }

    return {
        "column": col,
        "dtype": dtype_str,
        "scope": "sample" if is_sampled else "full",
        "is_sampled": is_sampled,
        "analyzed_rows": n,
        "total_rows": total_rows,
        "quality": {
            "valid": valid_count,
            "null": q["null_count"],
            "nan": q["nan_count"],
            "inf": q["inf_count"],
            "empty_string": empty_count,
            "whitespace_only": ws_count,
            "valid_pct": round(valid_count * 100.0 / max(1, n), 1),
            "missing_pct": round((n - valid_count) * 100.0 / max(1, n), 1),
        },
        "distribution": {
            "distinct_count": distinct_count,
            "distinct_pct": distinct_pct,
            "rare_count": rare_count,
            "top_values": top_values,
            "is_complete_unique": is_complete_unique,
        },
        "stats": stats,
        "histogram": histogram,
    }


def profile_dataset_overview(
    df: Any,
    *,
    sample_max: Optional[int] = 20_000,
) -> dict[str, Any]:
    """Summarize column quality across all columns of *df*."""
    if df is None:
        return {"rows": 0, "cols": 0, "columns": []}
    if not isinstance(df, pl.DataFrame):
        df = pl.from_pandas(df)
    work_df, is_sampled, total_rows = (
        sample_frame_deterministic(df, sample_max)
        if sample_max is not None and df.height > sample_max
        else (df, False, df.height)
    )
    cols_summary = []
    for c in work_df.columns:
        s = work_df[c]
        q = series_quality_counts(s)
        cols_summary.append({
            "column": c,
            "dtype": str(s.dtype),
            "null": q["null_count"],
            "nan": q["nan_count"],
            "inf": q["inf_count"],
            "distinct": int(s.drop_nulls().n_unique()) if len(s) > 0 else 0,
        })
    return {
        "rows": total_rows,
        "analyzed_rows": work_df.height,
        "is_sampled": is_sampled,
        "cols": len(df.columns),
        "columns": cols_summary,
    }
