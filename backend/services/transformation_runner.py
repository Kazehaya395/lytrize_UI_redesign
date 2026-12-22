"""services/transformation_runner.py -- Unified transformation preview & apply executor.

Ensures Preview and Apply execute through one identical validation + Polars
expression compiler path, returns a consistent ``TransformationResult`` telemetry
contract, and enforces output-column collision and sampling transparency rules.
"""
from __future__ import annotations

import time
from typing import Any, Optional

import polars as pl

from services.expression_engine import (
    compile_formula,
    compile_node,
    expression_summary,
    formula_to_node,
)
from services.transform_service import (
    add_column_op,
    date_diff_column,
    evaluate_formula_with_diagnostics,
    extract_date_part,
    moving_average_column,
    preview_dtype_conversion,
)
from services.transformation_models import (
    OutputSpec,
    TransformationResult,
    TransformationSpec,
    frame_revision_token,
    sample_frame_deterministic,
    series_quality_counts,
    validate_output_column_name,
)


def _spec_to_expr_or_series(
    df: pl.DataFrame,
    spec: TransformationSpec,
) -> tuple[pl.Series, list[str], dict[str, Any]]:
    """Compile and execute *spec* against *df*, returning ``(series, warnings, metadata)``."""
    op = str(spec.operation or "").strip().lower()
    params = dict(spec.params or {})
    warnings: list[str] = []
    meta: dict[str, Any] = {}

    if spec.expr is not None:
        expr, w, m = compile_node(spec.expr, df.schema, df)
        warnings.extend(w)
        meta.update(m)
        meta.setdefault("summary", expression_summary(spec.expr))
        s = df.select(expr.alias("__ly_tr_out")).get_column("__ly_tr_out").rename("")
        return s, warnings, meta

    if op == "formula":
        formula = str(params.get("formula") or "").strip()
        node = formula_to_node(formula, df.columns)
        expr, w, m = compile_node(node, df.schema, df)
        warnings.extend(w)
        meta.update(m)
        meta["summary"] = formula
        s = df.select(expr.alias("__ly_tr_out")).get_column("__ly_tr_out").rename("")
        return s, warnings, meta

    if op == "column_arithmetic":
        s = add_column_op(df, params["col_a"], params["col_b"], params["op"])
        meta["summary"] = f"`{params['col_a']}` {params['op']} `{params['col_b']}`"
        return s, warnings, meta

    if op == "date_diff":
        s = date_diff_column(df, params["col_a"], params.get("col_b"), params.get("unit", "Days"))
        meta["summary"] = f"DATE_DIFF({params['col_a']}, {params.get('col_b') or 'TODAY'}, {params.get('unit', 'Days')})"
        return s, warnings, meta

    if op == "date_part":
        s = extract_date_part(df, params["col"], params["part"])
        meta["summary"] = f"{params.get('part', 'Year').upper()}({params['col']})"
        return s, warnings, meta

    if op == "moving_average":
        s = moving_average_column(
            df,
            params["col"],
            int(params.get("window", 7)),
            partition_by=params.get("partition_by"),
            order_by=params.get("order_by"),
            descending=bool(params.get("descending", False)),
        )
        if not params.get("order_by"):
            warnings.append("Moving average has no Order-By column; uses current dataset row order.")
        meta["summary"] = f"MOVING_AVG({params['col']}, w={params.get('window', 7)})"
        return s, warnings, meta

    if op in ("conditional", "switch", "concat", "format_text", "bucketize", "map_values", "window", "arithmetic"):
        node = dict(params)
        node["op"] = op
        expr, w, m = compile_node(node, df.schema, df)
        warnings.extend(w)
        meta.update(m)
        meta.setdefault("summary", expression_summary(node))
        s = df.select(expr.alias("__ly_tr_out")).get_column("__ly_tr_out").rename("")
        return s, warnings, meta

    if op == "expression" and isinstance(params.get("node"), dict):
        node = dict(params["node"])
        expr, w, m = compile_node(node, df.schema, df)
        warnings.extend(w)
        meta.update(m)
        meta.setdefault("summary", expression_summary(node))
        s = df.select(expr.alias("__ly_tr_out")).get_column("__ly_tr_out").rename("")
        return s, warnings, meta

    if op == "cast":
        col = str(params.get("col") or "")
        target = str(params.get("dtype") or "string")
        res = preview_dtype_conversion(df[col], target)
        if "error" in res:
            raise ValueError(res["error"])
        meta["summary"] = f"CAST({col} -> {target})"
        if res.get("new_nulls", 0) > 0:
            warnings.append(f"{res['new_nulls']:,} unconvertible value(s) became null.")
        return res["converted"].rename(""), warnings, meta

    raise ValueError(f"Unsupported transformation operation '{spec.operation}'.")


def _build_source_quality(df: pl.DataFrame, spec: TransformationSpec) -> dict[str, int]:
    """Identify primary source column metrics when applicable."""
    src_col = None
    if spec.expr and spec.expr.get("source"):
        src_col = spec.expr.get("source")
    elif spec.params.get("source"):
        src_col = spec.params.get("source")
    elif spec.params.get("col"):
        src_col = spec.params.get("col")
    if not src_col and spec.output.mode == "replace_column":
        src_col = spec.output.name
    if src_col and src_col in df.columns:
        return series_quality_counts(df[src_col])
    return {"null_count": 0, "nan_count": 0, "inf_count": 0}



def _resolve_source_column(
    spec: TransformationSpec,
    *,
    out_name: Optional[str] = None,
    columns: Optional[Any] = None,
) -> Optional[str]:
    """Resolve the primary source column referenced by *spec* for diff/quality metrics."""
    expr = spec.expr if isinstance(getattr(spec, "expr", None), dict) else {}
    params = spec.params if isinstance(getattr(spec, "params", None), dict) else {}
    out = getattr(spec, "output", None)
    candidates = [
        getattr(spec, "source_column", None),
        expr.get("source"),
        expr.get("column"),
        params.get("column"),
        params.get("source"),
        params.get("col"),
    ]
    if out is not None and getattr(out, "mode", None) == "replace_column":
        candidates.append(out_name or getattr(out, "name", None))
    elif out_name and columns is not None and out_name in columns:
        candidates.append(out_name)
    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            if columns is None or cand in columns:
                return cand
    return None


def _count_changed_rows(df_in: Any, source_col: Optional[str], out_series: Any) -> int:
    """Count rows whose value actually changed relative to source_col (or non-nulls for new columns)."""
    try:
        import polars as pl
        if source_col and source_col in df_in.columns:
            before = df_in[source_col]
            if len(before) == len(out_series):
                diff_null = before.is_null() != out_series.is_null()
                diff_val = (
                    before.cast(pl.String, strict=False)
                    != out_series.cast(pl.String, strict=False)
                ).fill_null(False)
                return int((diff_null | diff_val).sum())
        return int(out_series.len() - out_series.null_count())
    except Exception:
        return int(len(out_series))


def preview_transformation(
    df: Any,
    spec: TransformationSpec,
    *,
    max_preview_rows: int = 20_000,
    sample_rows_limit: int = 12,
    skip_name_collision: bool = False,
) -> TransformationResult:
    """Preview *spec* safely on a deterministic sample (without mutating *df*)."""
    t0 = time.perf_counter()
    if df is None:
        return TransformationResult(ok=False, error="No dataset loaded.")
    if not isinstance(df, pl.DataFrame):
        df = pl.from_pandas(df)

    rev = frame_revision_token(df)
    out = spec.output
    try:
        out_name = (
            str(out.name or "__preview_col").strip() or "__preview_col"
            if skip_name_collision
            else validate_output_column_name(
                out.name,
                df.columns,
                mode=out.mode,
                allow_strip=False,
            )
        )
    except ValueError as exc:
        return TransformationResult(
            ok=False,
            error=str(exc),
            transformation_id=spec.transformation_id,
            version=spec.version,
            input_revision=rev,
        )

    sample_df, is_sampled, total_rows = sample_frame_deterministic(df, max_preview_rows)
    try:
        series, warnings, meta = _spec_to_expr_or_series(sample_df, spec)
    except Exception as exc:
        return TransformationResult(
            ok=False,
            error=str(exc),
            transformation_id=spec.transformation_id,
            version=spec.version,
            input_revision=rev,
        )

    if is_sampled and total_rows > sample_df.height:
        op_low = str(spec.operation or "").strip().lower()
        expr_node = spec.expr if isinstance(spec.expr, dict) else (
            spec.params.get("node") if isinstance(spec.params.get("node"), dict) else {}
        )
        expr_op = str(expr_node.get("op") or "").strip().lower()
        effective_op = expr_op or op_low
        bucket_method = str(
            expr_node.get("method") or spec.params.get("method") or ""
        ).strip().lower()
        is_quantile_bucket = effective_op == "bucketize" and bucket_method in (
            "quantile", "quantiles", "equal_freq", "percentile"
        )
        if effective_op in ("window", "moving_average") or is_quantile_bucket:
            op_desc = (
                "Quantile bucketing"
                if is_quantile_bucket
                else ("Moving average" if effective_op == "moving_average" else "Window calculation")
            )
            warnings.append(
                f"{op_desc} preview is computed on a {sample_df.height:,}-row sample of "
                f"{total_rows:,} total rows; exact boundaries/values may differ when applied to the full dataset."
            )

    q_before = _build_source_quality(sample_df, spec)
    q_after = series_quality_counts(series)
    distinct_cnt: Optional[int] = None
    try:
        distinct_cnt = int(series.drop_nulls().n_unique())
    except Exception:
        distinct_cnt = None

    named_series = series.rename(out_name)
    preview_frame = sample_df.with_columns(named_series.alias(out_name))
    head_vals = [None if v is None else v for v in named_series.head(sample_rows_limit).to_list()]

    src_col = (
        (spec.expr or {}).get("source")
        or spec.params.get("source")
        or spec.params.get("col")
        or (out_name if out_name in sample_df.columns else None)
    )
    before_vals = (
        sample_df[src_col].head(sample_rows_limit).to_list()
        if src_col and src_col in sample_df.columns
        else []
    )
    unmapped_cnt = int(meta.get("unmapped_count") or 0)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return TransformationResult(
        ok=True,
        transformation_id=spec.transformation_id,
        version=spec.version,
        input_revision=rev,
        output_name=out_name,
        output_dtype=str(named_series.dtype),
        row_count_before=total_rows,
        row_count_after=total_rows,
        null_count_before=q_before["null_count"],
        null_count_after=q_after["null_count"],
        nan_count_before=q_before["nan_count"],
        nan_count_after=q_after["nan_count"],
        inf_count_before=q_before["inf_count"],
        inf_count_after=q_after["inf_count"],
        changed_count=_count_changed_rows(
            sample_df,
            _resolve_source_column(spec, out_name=out_name, columns=sample_df.columns),
            named_series,
        ),
        changed_is_estimate=is_sampled,
        unmapped_count=unmapped_cnt,
        distinct_count=distinct_cnt,
        is_sampled=is_sampled,
        sample_size=sample_df.height,
        total_rows=total_rows,
        warnings=warnings,
        duration_ms=elapsed_ms,
        sample_before=before_vals,
        sample_after=head_vals,
        series=named_series,
        df=preview_frame,
        metadata=meta,
    )


def apply_transformation(df: Any, spec: TransformationSpec) -> TransformationResult:
    """Validate and apply *spec* across the full DataFrame."""
    t0 = time.perf_counter()
    if df is None:
        return TransformationResult(ok=False, error="No dataset loaded.")
    if not isinstance(df, pl.DataFrame):
        df = pl.from_pandas(df)

    rev = frame_revision_token(df)
    out = spec.output
    try:
        out_name = validate_output_column_name(
            out.name,
            df.columns,
            mode=out.mode,
            allow_strip=False,
        )
    except ValueError as exc:
        return TransformationResult(
            ok=False,
            error=str(exc),
            transformation_id=spec.transformation_id,
            version=spec.version,
            input_revision=rev,
        )

    if out.mode == "replace_column" and out_name in df.columns and not out.replace_confirmed:
        return TransformationResult(
            ok=False,
            error=f"Replacing existing column '{out_name}' requires explicit confirmation.",
            transformation_id=spec.transformation_id,
            version=spec.version,
            input_revision=rev,
        )

    try:
        series, warnings, meta = _spec_to_expr_or_series(df, spec)
    except Exception as exc:
        return TransformationResult(
            ok=False,
            error=str(exc),
            transformation_id=spec.transformation_id,
            version=spec.version,
            input_revision=rev,
        )

    q_before = _build_source_quality(df, spec)
    q_after = series_quality_counts(series)
    distinct_cnt: Optional[int] = None
    try:
        distinct_cnt = int(series.drop_nulls().n_unique())
    except Exception:
        distinct_cnt = None

    named_series = series.rename(out_name)
    new_df = df.with_columns(named_series.alias(out_name))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return TransformationResult(
        ok=True,
        transformation_id=spec.transformation_id,
        version=spec.version,
        input_revision=rev,
        output_name=out_name,
        output_dtype=str(named_series.dtype),
        row_count_before=df.height,
        row_count_after=new_df.height,
        null_count_before=q_before["null_count"],
        null_count_after=q_after["null_count"],
        nan_count_before=q_before["nan_count"],
        nan_count_after=q_after["nan_count"],
        inf_count_before=q_before["inf_count"],
        inf_count_after=q_after["inf_count"],
        changed_count=_count_changed_rows(
            df,
            _resolve_source_column(spec, out_name=out_name, columns=df.columns),
            named_series,
        ),
        changed_is_estimate=False,
        unmapped_count=int(meta.get("unmapped_count") or 0),
        distinct_count=distinct_cnt,
        is_sampled=False,
        sample_size=new_df.height,
        total_rows=new_df.height,
        warnings=warnings,
        duration_ms=elapsed_ms,
        series=named_series,
        df=new_df,
        metadata=meta,
    )
