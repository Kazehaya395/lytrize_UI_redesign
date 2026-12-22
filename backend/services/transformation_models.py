"""services/transformation_models.py -- Typed transformation specs, contracts, and safety validators.

Provides the shared data structures, deterministic sampling helpers,
column-name/collision validation, and NaN/Null/Infinity quality accounting used
across Column Manager, Data Cleaner, Dtype Transformer, and Transformation Runner.
"""
from __future__ import annotations

import hashlib
import random
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Sequence

import polars as pl

RESERVED_COLUMN_PREFIXES: tuple[str, ...] = (
    "__ly",
    "__formula_",
    "__pos",
    "__hx_",
    "__diag_",
    "__min_",
    "__max_",
)
MAX_COLUMN_NAME_LEN = 128

EXPRESSION_NODE_TYPES: tuple[str, ...] = (
    "ColumnRef",
    "Literal",
    "BinaryArithmetic",
    "UnaryArithmetic",
    "Comparison",
    "LogicalAnd",
    "LogicalOr",
    "LogicalNot",
    "IfElse",
    "CaseWhen",
    "Switch",
    "Cast",
    "FormatText",
    "StringConcat",
    "StringFunction",
    "DateFunction",
    "MathFunction",
    "MapValues",
    "Bucketize",
    "NullHandling",
    "Aggregate",
    "WindowFunction",
)


@dataclass
class OutputSpec:
    """Output destination contract for any column-producing transformation."""

    mode: Literal["new_column", "replace_column"] = "new_column"
    name: str = ""
    dtype: Optional[str] = None
    description: str = ""
    replace_confirmed: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Perform to dict."""
        return {
            "mode": self.mode,
            "name": self.name,
            "dtype": self.dtype,
            "description": self.description,
            "replace_confirmed": self.replace_confirmed,
        }

    @classmethod
    def from_dict(cls, raw: Optional[dict[str, Any]]) -> "OutputSpec":
        """Perform from dict."""
        d = dict(raw or {})
        mode = "replace_column" if d.get("mode") == "replace_column" else "new_column"
        return cls(
            mode=mode,
            name=str(d.get("name") or ""),
            dtype=d.get("dtype"),
            description=str(d.get("description") or ""),
            replace_confirmed=bool(d.get("replace_confirmed", False)),
        )


@dataclass
class TransformationSpec:
    """Serializable, versioned specification of a single data transformation step."""

    operation: str
    output: OutputSpec = field(default_factory=OutputSpec)
    params: dict[str, Any] = field(default_factory=dict)
    expr: Optional[dict[str, Any]] = None
    version: int = 1
    transformation_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def to_dict(self) -> dict[str, Any]:
        """Perform to dict."""
        return {
            "version": self.version,
            "transformation_id": self.transformation_id,
            "operation": self.operation,
            "output": self.output.to_dict(),
            "params": dict(self.params),
            "expr": dict(self.expr) if self.expr is not None else None,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TransformationSpec":
        """Perform from dict."""
        d = dict(raw or {})
        return cls(
            version=int(d.get("version") or 1),
            transformation_id=str(d.get("transformation_id") or str(uuid.uuid4())),
            operation=str(d.get("operation") or ""),
            output=OutputSpec.from_dict(d.get("output")),
            params=dict(d.get("params") or {}),
            expr=dict(d["expr"]) if isinstance(d.get("expr"), dict) else None,
        )

    def spec_fingerprint(self) -> str:
        """Stable hash binding preview and apply to identical inputs."""
        import json

        payload = json.dumps(
            {
                "version": self.version,
                "operation": self.operation,
                "output": self.output.to_dict(),
                "params": self.params,
                "expr": self.expr,
            },
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass
class TransformationResult:
    """Unified preview and apply outcome returned across Column Manager, Cleaner, and Dtype."""

    ok: bool = True
    error: Optional[str] = None
    transformation_id: str = ""
    version: int = 1
    input_revision: str = ""
    output_name: str = ""
    output_dtype: str = ""
    row_count_before: int = 0
    row_count_after: int = 0
    null_count_before: int = 0
    null_count_after: int = 0
    nan_count_before: int = 0
    nan_count_after: int = 0
    inf_count_before: int = 0
    inf_count_after: int = 0
    changed_count: int = 0
    changed_is_estimate: bool = False
    failed_count: int = 0
    unmapped_count: int = 0
    distinct_count: Optional[int] = None
    is_sampled: bool = False
    sample_size: int = 0
    total_rows: int = 0
    warnings: list[str] = field(default_factory=list)
    duration_ms: float = 0.0
    sample_before: list[Any] = field(default_factory=list)
    sample_after: list[Any] = field(default_factory=list)
    series: Optional[pl.Series] = None
    df: Optional[pl.DataFrame] = None
    metadata: dict[str, Any] = field(default_factory=dict)


def frame_revision_token(df: Any) -> str:
    """Cheap deterministic fingerprint for binding preview state to exact input frame."""
    if df is None:
        return "none"
    if isinstance(df, pl.DataFrame):
        sample_sig = ""
        dtype_sig = ",".join(f"{c}:{dt}" for c, dt in df.schema.items())
        if df.height > 0 and df.columns:
            try:
                if df.height <= 6:
                    sample_sig = repr(df.to_dicts())
                else:
                    mid = df.height // 2
                    sample_sig = repr(
                        df.head(3).to_dicts()
                        + df.slice(mid, 1).to_dicts()
                        + df.tail(2).to_dicts()
                    )
            except Exception:
                sample_sig = ""
        raw = f"{df.height}x{len(df.columns)}|{dtype_sig}|{sample_sig}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return hashlib.sha256(repr(type(df)).encode("utf-8")).hexdigest()[:16]


def validate_output_column_name(
    name: str,
    existing_columns: Sequence[str],
    *,
    mode: str = "new_column",
    allow_strip: bool = False,
) -> str:
    """Validate and check collisions for any output column name.

    Raises ``ValueError`` with user-friendly text on blank names, outer
    whitespace (unless *allow_strip*), reserved prefixes, excessive length,
    or duplicate collisions in ``new_column`` mode.
    """
    raw = str(name if name is not None else "")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Output column name cannot be blank.")
    if not allow_strip and raw != cleaned:
        raise ValueError(
            f"Column name '{raw}' has leading or trailing spaces. Remove extra spaces."
        )
    if len(cleaned) > MAX_COLUMN_NAME_LEN:
        raise ValueError(
            f"Column name exceeds {MAX_COLUMN_NAME_LEN} characters ({len(cleaned)} given)."
        )
    lower = cleaned.lower()
    for prefix in RESERVED_COLUMN_PREFIXES:
        if lower.startswith(prefix.lower()):
            raise ValueError(
                f"Column name '{cleaned}' uses reserved internal prefix '{prefix}'."
            )
    existing_set = {str(c) for c in existing_columns}
    if mode == "new_column":
        if cleaned in existing_set:
            raise ValueError(
                f"Column '{cleaned}' already exists. Choose another name or select Replace existing column."
            )
    elif mode == "replace_column":
        if cleaned not in existing_set:
            raise ValueError(
                f"Cannot replace '{cleaned}': column does not exist in dataset."
            )
    else:
        raise ValueError(f"Unsupported output mode '{mode}'.")
    return cleaned


def sample_frame_deterministic(
    df: Any,
    max_rows: int = 20_000,
    *,
    seed: int = 42,
) -> tuple[Any, bool, int]:
    """Return ``(slice_df, is_sampled, total_rows)`` deterministically.

    Combines head, tail, and deterministically shuffled interior picks so
    periodic tables cannot alias with a fixed stride while keeping repeatable
    row order on repeated previews.
    """
    if isinstance(df, pl.DataFrame):
        total = df.height
        if total <= max_rows or max_rows <= 0:
            return df, False, total
        head_n = min(max_rows // 5, total)
        tail_n = min(max_rows // 10, max(0, total - head_n))
        mid_budget = max(0, max_rows - head_n - tail_n)
        indices: list[int] = list(range(head_n))
        mid_start = head_n
        mid_end = total - tail_n
        if mid_budget > 0 and mid_end > mid_start:
            pool_len = mid_end - mid_start
            if pool_len <= mid_budget:
                indices.extend(range(mid_start, mid_end))
            else:
                # Stratified uniform segments with deterministic jitter avoid both
                # periodic stride collisions and full O(N) Python lists on 10M+ rows.
                rng = random.Random(seed)
                step = pool_len / mid_budget
                prev = -1
                for i in range(mid_budget):
                    lo = int(i * step)
                    hi = max(lo + 1, int((i + 1) * step))
                    pick = mid_start + rng.randrange(lo, min(pool_len, hi))
                    if pick > prev:
                        indices.append(pick)
                        prev = pick
        if tail_n > 0:
            indices.extend(range(max(mid_end, (indices[-1] + 1) if indices else 0), total))
        return df[indices], True, total

    total = len(df)
    if total <= max_rows or max_rows <= 0:
        return df, False, total
    step = max(1, total // max_rows)
    return df.iloc[::step].head(max_rows), True, total


def series_quality_counts(series: pl.Series) -> dict[str, int]:
    """Count total, Polars null, IEEE NaN, and +/- infinity separately."""
    total = int(len(series))
    null_count = int(series.null_count())
    nan_count = 0
    pos_inf_count = 0
    neg_inf_count = 0
    if total > 0 and series.dtype in (pl.Float32, pl.Float64):
        try:
            nan_count = int(series.is_nan().fill_null(False).sum())
            inf_mask = series.is_infinite().fill_null(False)
            pos_inf_count = int((inf_mask & (series > 0)).fill_null(False).sum())
            neg_inf_count = int((inf_mask & (series < 0)).fill_null(False).sum())
        except Exception:
            nan_count = 0
    inf_count = pos_inf_count + neg_inf_count
    finite_count = max(0, total - null_count - nan_count - inf_count)
    return {
        "total": total,
        "null_count": null_count,
        "nan_count": nan_count,
        "pos_inf_count": pos_inf_count,
        "neg_inf_count": neg_inf_count,
        "inf_count": inf_count,
        "finite_count": finite_count,
        "non_null_count": max(0, total - null_count),
    }
