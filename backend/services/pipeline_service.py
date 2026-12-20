"""backend/services/pipeline_service.py -- Replayable transformation pipeline & undo/redo.

Maintains an ordered list of transformation steps (`PipelineStep`), a bounded
checkpoint history (`MAX_CHECKPOINTS = 5`) for instant Undo / Redo, JSON
serialization (`pipeline_json`) for session & draft persistence, and deterministic
replay (`replay()`) using `transform_service` / `transformation_runner`.
"""

from __future__ import annotations

import copy
import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import polars as pl

from services.transform_service import (
    apply_column_update,
    apply_dtype_conversion,
    deduplicate_frame,
    drop_rows_with_missing,
    find_replace_preview,
    numeric_clean,
    remove_column,
    rename_column,
    split_column_all_parts,
    standardize_missing_tokens,
    text_clean_preview,
    validate_column,
    validate_flag_column,
    validate_replace_failures_with_nan,
    validate_semantic_column,
)
from services.transformation_models import TransformationSpec
from services.transformation_runner import apply_transformation

MAX_CHECKPOINTS = 5
MAX_CHECKPOINT_BYTES = 256 * 1024 * 1024  # 256 MiB total across undo+redo stacks


@dataclass
class PipelineStep:
    """Single serializable step in the dataset preparation pipeline."""

    id: str
    step_type: str
    label: str
    params: Dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )
    last_error: Optional[str] = None
    table: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """Perform to dict."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "PipelineStep":
        """Perform from dict."""
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:10]),
            step_type=str(raw.get("step_type") or ""),
            label=str(raw.get("label") or raw.get("step_type") or "Step"),
            params=copy.deepcopy(raw.get("params") or {}),
            enabled=bool(raw.get("enabled", True)),
            created_at=str(
                raw.get("created_at")
                or datetime.now(timezone.utc).isoformat(timespec="seconds")
            ),
            last_error=raw.get("last_error"),
            table=str(raw.get("table") or (raw.get("params") or {}).get("table") or ""),
        )


KNOWN_STEP_TYPES = frozenset({
    "add_column_manual",
    "column_classification",
    "deduplicate",
    "drop_missing_rows",
    "dtype_convert",
    "excel_merge",
    "excel_sheet",
    "find_replace",
    "numeric_clean",
    "remove_columns",
    "rename_column",
    "standardize_missing",
    "string_op",
    "string_split_all",
    "text_clean",
    "transformation_spec",
    "validate",
})


def execute_pipeline_step(
    df: pl.DataFrame,
    step: PipelineStep,
    *,
    data_model: Any = None,
    active_table: str = "",
    skip_unknown: bool = False,
) -> pl.DataFrame:
    """Execute one ``PipelineStep`` cleanly against a Polars DataFrame.

    When *data_model* and *active_table* are supplied, cross-table calculated
    columns (referencing ``RelatedTable.Column``) are automatically evaluated on
    the enriched lookup frame and attached cleanly back to *df*.
    """
    st = step.step_type
    p = step.params or {}

    if st == "transformation_spec":
        spec = TransformationSpec.from_dict(p)
        if spec.output.name in df.columns and spec.output.mode == "replace_column":
            spec.output.replace_confirmed = True
        eval_df = df
        used_enriched = False
        res = apply_transformation(eval_df, spec)
        if (not res.ok) and data_model is not None and active_table and hasattr(data_model, "build_analysis_frame"):
            try:
                enriched = data_model.build_analysis_frame(
                    active_table, include_lookup_dims=True, qualify_linked_columns=True
                )
                if enriched is not None and enriched.height == df.height:
                    extra_cols = [c for c in enriched.columns if c not in df.columns]
                    if extra_cols:
                        eval_df = df.with_columns([enriched.get_column(c) for c in extra_cols])
                        used_enriched = True
                        res = apply_transformation(eval_df, spec)
            except Exception:
                pass
        if not res.ok or res.df is None:
            raise ValueError(res.error or f"Step '{step.label}' failed.")
        if used_enriched and spec.output.name in res.df.columns:
            return df.with_columns(res.df.get_column(spec.output.name))
        return res.df

    if st == "remove_columns":
        out = df
        for c in p.get("cols", []):
            if c in out.columns:
                out = remove_column(out, c)
        return out

    if st == "rename_column":
        return rename_column(df, p["old_name"], p["new_name"])

    if st == "dtype_convert":
        return apply_dtype_conversion(
            df,
            p["col"],
            p["target"],
            output_col=p.get("output_col"),
            allow_replace=bool(p.get("allow_replace", False)),
        )

    if st == "text_clean":
        col = p["col"]
        series = df[col].cast(pl.String)
        cleaned = text_clean_preview(series, p.get("ops", {}))
        return apply_column_update(df, col, cleaned)

    if st == "find_replace":
        col = p["col"]
        series = df[col].cast(pl.String)
        replaced = find_replace_preview(
            series,
            p["find"],
            p.get("replace", ""),
            use_regex=bool(p.get("use_regex", False)),
            case_insensitive=bool(p.get("ci", False)),
        )
        return apply_column_update(df, col, replaced)

    if st == "validate":
        col = p["col"]
        action = p.get("action", "none")
        if action == "none":
            return df
        if p.get("is_semantic"):
            res = validate_semantic_column(
                df,
                col,
                p["rule"],
                min_val=p.get("min_val"),
                max_val=p.get("max_val"),
                allowed=p.get("allowed"),
            )
            if action == "nan":
                return validate_replace_failures_with_nan(df, col, res["fail_index"])
            if action == "flag":
                fail_indices = [
                    int(i) for i in (res.get("fail_index") or [])
                    if 0 <= int(i) < df.height
                ]
                valid_expr = pl.col(col).is_not_null()
                if fail_indices:
                    is_fail = pl.int_range(0, pl.len()).is_in(fail_indices)
                    valid_expr = valid_expr & (~is_fail)
                return df.with_columns(
                    valid_expr.cast(pl.Boolean).alias(f"_valid_{col}")
                )
        else:
            pattern = p.get("pattern", "")
            res = validate_column(df, col, pattern)
            if action == "nan":
                return validate_replace_failures_with_nan(df, col, res["fail_index"])
            if action == "flag":
                return validate_flag_column(df, col, pattern, allow_replace=True)
        return df

    if st == "numeric_clean":
        col = p["col"]
        op_key = p["op_key"]
        kwargs = p.get("kwargs") or {}
        series = df[col].cast(pl.Float64, strict=False)
        cleaned = numeric_clean(series, op_key, **kwargs)
        return apply_column_update(df, col, cleaned)

    if st == "string_split_all":
        col = p["col"]
        spec = p.get("spec") or {}
        out_df, _cols = split_column_all_parts(
            df,
            col,
            spec["delim"],
            prefix=spec.get("new_col_name") or None,
            max_parts=int(spec.get("max_parts", 4)),
            allow_replace=True,
        )
        return out_df

    if st == "string_op":
        col = p["col"]
        op = p["op"]
        spec = p.get("spec") or {}
        series = df[col].cast(pl.String)
        new_col_name = spec.get("new_col_name") or None
        if "Trim" in op:
            length = int(spec["length"])
            side = spec["side"]
            new_series = (
                series.str.slice(0, length) if "Left" in side else series.str.slice(-length)
            )
        elif "Pad" in op:
            length = int(spec["length"])
            char = spec.get("char", " ")
            side = spec.get("side", "Left")
            new_series = (
                series.str.pad_end(length, fill_char=char)
                if side == "Right"
                else series.str.pad_start(length, fill_char=char)
            )
        elif "Substring" in op:
            start = int(spec["start"])
            end = int(spec["end"])
            length = end - start if end > start else None
            new_series = series.str.slice(start, length)
        elif "Split" in op:
            part_idx = 0 if "First" in spec.get("part", "") else 1
            new_series = series.str.split(spec["delim"]).list.get(part_idx, null_on_oob=True)
        elif "Concatenate" in op:
            new_series = df.select(
                pl.concat_str(
                    [pl.col(col).cast(pl.String), pl.col(spec["col2"]).cast(pl.String)],
                    separator=spec.get("sep", " "),
                )
            ).to_series()
        elif "Regex" in op:
            import re as _re
            pattern = spec["pattern"]
            try:
                group_idx = 1 if _re.compile(pattern).groups > 0 else 0
            except _re.error:
                group_idx = 0
            new_series = series.str.extract(pattern, group_idx)
        else:
            raise ValueError(f"Unsupported string_op '{op}' during replay.")
        if isinstance(new_series, pl.Expr):
            new_series = df.select(new_series).to_series()
        if new_col_name:
            return df.with_columns(new_series.alias(new_col_name))
        return apply_column_update(df, col, new_series)

    if st == "standardize_missing":
        return standardize_missing_tokens(df, p["col"])

    if st == "deduplicate":
        out_df, _info = deduplicate_frame(
            df,
            subset=p.get("subset"),
            keep=p.get("keep", "first"),
            action=p.get("action", "remove"),
            flag_col=p.get("flag_col", "_is_duplicate"),
            allow_replace=True,
        )
        return out_df

    if st == "drop_missing_rows":
        out_df, _n = drop_rows_with_missing(
            df, cols=p.get("cols"), how=p.get("how", "any")
        )
        return out_df

    # Metadata / source-selection audit steps that do not mutate DataFrame rows
    # during in-memory replay (preserving audit trail without breaking toggle/delete).
    if st in ("column_classification", "excel_sheet", "excel_merge", "add_column_manual"):
        return df

    if skip_unknown:
        import logging as _logging
        _logging.getLogger(__name__).warning("Skipping unknown future pipeline step type: %s", st)
        return df
    raise ValueError(f"Unknown pipeline step type: {st}")


class TransformationPipeline:
    """In-memory transformation log + bounded Undo/Redo + deterministic replay."""

    def __init__(self, max_checkpoints: int = MAX_CHECKPOINTS) -> None:
        """Initialize the instance and its state."""
        self.max_checkpoints = max(1, int(max_checkpoints))
        self.base_df: Optional[pl.DataFrame] = None
        self.base_dfs: Dict[str, pl.DataFrame] = {}
        self.base_classifications: Dict[str, Dict[str, List[str]]] = {}
        self.steps: List[PipelineStep] = []
        self.last_import_warnings: List[str] = []
        self.last_restored_table: str = ""
        # Each checkpoint stores (steps_copy, current_df, table_name)
        self._undo_stack: List[Tuple[List[PipelineStep], Optional[pl.DataFrame], str]] = []
        self._redo_stack: List[Tuple[List[PipelineStep], Optional[pl.DataFrame], str]] = []

    def reset(self, base_df: Optional[pl.DataFrame] = None) -> None:
        """Reset pipeline to a freshly uploaded base DataFrame."""
        self.base_df = base_df
        self.base_dfs.clear()
        self.base_classifications.clear()
        self.steps = []
        self.last_restored_table = ""
        self._undo_stack.clear()
        self._redo_stack.clear()

    def _snapshot_steps(self) -> List[PipelineStep]:
        """Perform snapshot steps."""
        return [PipelineStep.from_dict(s.to_dict()) for s in self.steps]

    @staticmethod
    def _unpack_checkpoint(
        entry: Tuple[Any, ...],
    ) -> Tuple[List[PipelineStep], Optional[pl.DataFrame], str]:
        """Unpack a 3-tuple (or legacy 2-tuple) checkpoint safely."""
        if len(entry) >= 3:
            return entry[0], entry[1], str(entry[2] or "")
        return entry[0], entry[1], ""

    @staticmethod
    def _df_bytes(df: Optional[pl.DataFrame]) -> int:
        if df is None:
            return 0
        try:
            return int(df.estimated_size())
        except Exception:
            return 0

    def _trim_checkpoints(self) -> None:
        """Enforce count and memory budget across undo + redo stacks (8 GB RAM safety)."""
        while len(self._undo_stack) > self.max_checkpoints:
            self._undo_stack.pop(0)
        while len(self._redo_stack) > self.max_checkpoints:
            self._redo_stack.pop(0)
        total = sum(self._df_bytes(self._unpack_checkpoint(e)[1]) for e in self._undo_stack) + sum(
            self._df_bytes(self._unpack_checkpoint(e)[1]) for e in self._redo_stack
        )
        while total > MAX_CHECKPOINT_BYTES and (len(self._undo_stack) > 1 or self._redo_stack):
            if self._redo_stack:
                _, dropped, _ = self._unpack_checkpoint(self._redo_stack.pop(0))
            elif len(self._undo_stack) > 1:
                _, dropped, _ = self._unpack_checkpoint(self._undo_stack.pop(0))
            else:
                break
            total -= self._df_bytes(dropped)

    def push_checkpoint(
        self,
        prev_df: Optional[pl.DataFrame],
        table: str = "",
    ) -> None:
        """Push a checkpoint onto the bounded undo stack and clear redo."""
        self._undo_stack.append((self._snapshot_steps(), prev_df, str(table or "")))
        self._redo_stack.clear()
        self._trim_checkpoints()

    def can_undo(self) -> bool:
        """Return whether undo."""
        return bool(self._undo_stack)

    def can_redo(self) -> bool:
        """Return whether redo."""
        return bool(self._redo_stack)

    def record_step(
        self,
        step_type: str,
        label: str,
        params: Dict[str, Any],
        prev_df: Optional[pl.DataFrame],
        *,
        table: str = "",
    ) -> PipelineStep:
        """Push previous state onto bounded undo stack and append the new step."""
        self.push_checkpoint(prev_df, table=table)
        step = PipelineStep(
            id=uuid.uuid4().hex[:10],
            step_type=step_type,
            label=label,
            params=copy.deepcopy(params or {}),
            enabled=True,
            table=str(table or ""),
        )
        self.steps.append(step)
        return step

    def undo(
        self,
        current_df: Optional[pl.DataFrame],
        *,
        table: str = "",
    ) -> Optional[pl.DataFrame]:
        """Restore the previous DataFrame + steps snapshot and push current to redo."""
        if not self._undo_stack:
            return None
        prev_steps, prev_df, restored_table = self._unpack_checkpoint(self._undo_stack.pop())
        self._redo_stack.append((self._snapshot_steps(), current_df, str(table or restored_table or "")))
        self._trim_checkpoints()
        self.steps = prev_steps
        self.last_restored_table = restored_table
        return prev_df

    def redo(
        self,
        current_df: Optional[pl.DataFrame],
        *,
        table: str = "",
    ) -> Optional[pl.DataFrame]:
        """Re-apply an undone snapshot."""
        if not self._redo_stack:
            return None
        next_steps, next_df, restored_table = self._unpack_checkpoint(self._redo_stack.pop())
        self._undo_stack.append((self._snapshot_steps(), current_df, str(table or restored_table or "")))
        self._trim_checkpoints()
        self.steps = next_steps
        self.last_restored_table = restored_table
        return next_df

    def toggle_step(self, step_id: str) -> Optional[bool]:
        """Toggle step."""
        for s in self.steps:
            if s.id == step_id:
                s.enabled = not s.enabled
                return s.enabled
        return None

    def rename_step(self, step_id: str, new_label: str) -> bool:
        """Rename step."""
        clean = str(new_label or "").strip()
        if not clean:
            return False
        for s in self.steps:
            if s.id == step_id:
                s.label = clean
                return True
        return False

    def delete_step(
        self,
        step_id: str,
        prev_df: Optional[pl.DataFrame] = None,
        *,
        table: str = "",
    ) -> bool:
        """Delete step."""
        idx = next((i for i, s in enumerate(self.steps) if s.id == step_id), -1)
        if idx < 0:
            return False
        if prev_df is not None:
            tbl = str(table or self.steps[idx].table or "")
            self.push_checkpoint(prev_df, table=tbl)
        self.steps.pop(idx)
        return True

    def replay(
        self,
        start_df: Optional[pl.DataFrame] = None,
        *,
        data_model: Any = None,
        active_table: str = "",
        target_table: str = "",
        skip_unknown: bool = False,
    ) -> Tuple[Optional[pl.DataFrame], List[Dict[str, str]]]:
        """Replay enabled steps (optionally filtered to *target_table*) from base_df."""
        tgt = str(target_table or "")
        if start_df is not None:
            cur = start_df
        elif tgt and tgt in self.base_dfs:
            cur = self.base_dfs[tgt]
        else:
            cur = self.base_df
        if cur is None:
            return None, [{"step_id": "", "label": "Pipeline", "error": "No base dataset available to replay."}]
        legacy_table = ""
        if data_model is not None and getattr(data_model, "tables", None):
            legacy_table = str(
                getattr(data_model, "default_table", "")
                or next(iter(data_model.tables.keys()), "")
            )
        elif self.base_dfs:
            legacy_table = str(active_table or next(iter(self.base_dfs.keys()), ""))

        errors: List[Dict[str, str]] = []
        for s in self.steps:
            if tgt:
                if s.table:
                    if s.table != tgt:
                        continue
                elif legacy_table and tgt != legacy_table:
                    continue
            s.last_error = None
            if not s.enabled:
                continue
            try:
                cur = execute_pipeline_step(
                    cur, s, data_model=data_model, active_table=active_table, skip_unknown=skip_unknown
                )
            except Exception as exc:
                msg = str(exc)
                s.last_error = msg
                errors.append({"step_id": s.id, "label": s.label, "error": msg})
                break
        return cur, errors

    def replay_classification(
        self, target_table: str = ""
    ) -> Optional[Dict[str, List[str]]]:
        """Deterministically recompute column classification buckets from baseline + enabled steps."""
        tgt = str(target_table or "")
        base = self.base_classifications.get(tgt)
        if base is None:
            return None
        buckets: Dict[str, List[str]] = {
            "numeric": list(base.get("numeric") or []),
            "categorical": list(base.get("categorical") or []),
            "datetime": list(base.get("datetime") or []),
        }
        role_map = {
            "numeric": "numeric",
            "categorical": "categorical",
            "date/time": "datetime",
            "datetime": "datetime",
        }
        for s in self.steps:
            if not s.enabled or s.step_type != "column_classification":
                continue
            if tgt and s.table and s.table != tgt:
                continue
            p = s.params or {}
            col = p.get("column")
            to_role = role_map.get(str(p.get("to_role") or "").strip().lower())
            if col and to_role:
                for rk in ("numeric", "categorical", "datetime"):
                    if col in buckets[rk]:
                        buckets[rk].remove(col)
                buckets[to_role].append(col)
            elif all(k in p for k in ("numeric", "categorical", "datetime")):
                buckets = {
                    "numeric": list(p.get("numeric") or []),
                    "categorical": list(p.get("categorical") or []),
                    "datetime": list(p.get("datetime") or []),
                }
        return buckets

    def verify_steps_against_state(
        self,
        active_df: Optional[pl.DataFrame],
        table_classifications: Optional[Dict[str, Dict[str, List[str]]]] = None,
        *,
        active_table: str = "",
        data_model: Any = None,
    ) -> Dict[str, str]:
        """Return ``{step_id: discrepancy_reason}`` for enabled steps out of sync with live state."""
        discrepancies: Dict[str, str] = {}
        cls_map = table_classifications or {}
        role_map = {
            "numeric": "numeric",
            "categorical": "categorical",
            "date/time": "datetime",
            "datetime": "datetime",
        }
        def _dtype_matches(actual_raw: Any, target_raw: str) -> bool:
            actual = str(actual_raw or "").strip().lower()
            target = str(target_raw or "").strip().lower()
            if target in ("int", "int64", "int32"):
                return "int" in actual
            if target in ("float", "float64", "float32"):
                return "float" in actual
            if target in ("str", "string", "object", "utf8"):
                return any(tok in actual for tok in ("string", "utf8", "str", "object"))
            if target in ("category", "categorical"):
                return any(tok in actual for tok in ("categorical", "cat", "enum"))
            if target in ("bool", "boolean"):
                return "bool" in actual
            if target == "date":
                return actual == "date" or (actual.startswith("date") and not actual.startswith("datetime"))
            if target in ("datetime", "datetime64[ns]"):
                return "datetime" in actual
            if target == "time":
                return actual == "time" or ("time" in actual and "datetime" not in actual and "timedelta" not in actual)
            if target in ("duration", "timedelta64[ns]", "timedelta"):
                return "duration" in actual or "timedelta" in actual
            return target in actual

        def _frame_for(tbl: str) -> Optional[pl.DataFrame]:
            if data_model is not None and tbl and hasattr(data_model, "get_frame"):
                try:
                    fr = data_model.get_frame(tbl)
                    if fr is not None:
                        return fr
                except Exception:
                    pass
            if not tbl or tbl == active_table:
                return active_df
            return None

        # Only check the latest enabled step per (table, column, step_type) so earlier
        # steps intentionally superseded by a later step on the same column are not flagged.
        latest_step_for: Dict[Tuple[str, str, str], str] = {}
        for s in self.steps:
            if not s.enabled:
                continue
            tbl = str(s.table or active_table or "")
            p = s.params or {}
            if s.step_type == "column_classification" and p.get("column"):
                latest_step_for[(tbl, str(p["column"]), "column_classification")] = s.id
            elif s.step_type == "dtype_convert":
                col = p.get("output_col") or p.get("col")
                if col:
                    latest_step_for[(tbl, str(col), "dtype_convert")] = s.id

        for s in self.steps:
            if not s.enabled:
                continue
            tbl = str(s.table or active_table or "")
            p = s.params or {}
            fr = _frame_for(tbl)

            if s.step_type == "column_classification":
                col = p.get("column")
                if col and latest_step_for.get((tbl, str(col), "column_classification")) != s.id:
                    continue
                to_role = role_map.get(str(p.get("to_role") or "").strip().lower())
                t_cls = cls_map.get(tbl)
                if col and to_role and isinstance(t_cls, dict):
                    if col not in (t_cls.get(to_role) or []):
                        cur_role = next(
                            (rk for rk in ("numeric", "categorical", "datetime") if col in (t_cls.get(rk) or [])),
                            "unassigned",
                        )
                        discrepancies[s.id] = f"Column '{col}' is currently '{cur_role}', expected '{to_role}'"
            elif s.step_type == "dtype_convert" and fr is not None:
                col = p.get("output_col") or p.get("col")
                if col and latest_step_for.get((tbl, str(col), "dtype_convert")) != s.id:
                    continue
                target = str(p.get("target") or "").strip().lower()
                if col and col in getattr(fr, "columns", []):
                    if not _dtype_matches(fr.schema.get(col, ""), target):
                        discrepancies[s.id] = f"Column '{col}' is {fr.schema.get(col)}, expected {target}"
            elif s.step_type == "rename_column" and fr is not None:
                old_name = p.get("old_name")
                new_name = p.get("new_name")
                cols = set(getattr(fr, "columns", []))
                if new_name and new_name not in cols and old_name in cols:
                    discrepancies[s.id] = f"Column '{old_name}' has not been renamed to '{new_name}'"
            elif s.step_type == "remove_columns" and fr is not None:
                cols = set(getattr(fr, "columns", []))
                still_present = [c for c in (p.get("cols") or []) if c in cols]
                if still_present:
                    discrepancies[s.id] = f"Removed column(s) still present: {', '.join(still_present[:3])}"
        return discrepancies

    RECIPE_FORMAT = "lytrize_recipe_v1"
    RECIPE_SCHEMA_VERSION = 1

    def to_json(self) -> str:
        """Serialize pipeline steps to compact JSON for DB storage."""
        return json.dumps([s.to_dict() for s in self.steps], ensure_ascii=False)

    def to_recipe_json(self) -> str:
        """Serialize pipeline steps into a versioned portable recipe envelope."""
        payload = {
            "format": self.RECIPE_FORMAT,
            "schema_version": self.RECIPE_SCHEMA_VERSION,
            "steps": [s.to_dict() for s in self.steps],
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)

    def load_json(
        self,
        raw_json: Optional[str],
        *,
        replace: bool = True,
        skip_unknown: bool = False,
    ) -> List[PipelineStep]:
        """Load steps from either a versioned recipe envelope or a legacy JSON list.

        Records non-fatal warnings in ``self.last_import_warnings`` when a recipe
        comes from a newer schema version or contains unknown step types; when
        ``skip_unknown=True``, unknown future step types are skipped instead of
        stored.
        """
        self.last_import_warnings = []
        if not raw_json:
            if replace:
                self.steps = []
            return self.steps
        if len(raw_json) > 25 * 1024 * 1024:
            raise ValueError("Pipeline JSON exceeds 25 MB safety limit.")
        data = json.loads(raw_json)
        if isinstance(data, dict):
            schema_ver = data.get("schema_version", 1)
            if isinstance(schema_ver, int) and not isinstance(schema_ver, bool) and schema_ver > self.RECIPE_SCHEMA_VERSION:
                self.last_import_warnings.append(
                    f"Recipe was created by a newer Lytrize version (schema v{schema_ver}, "
                    f"supported up to v{self.RECIPE_SCHEMA_VERSION}); unknown steps may be skipped."
                )
            steps_raw = data.get("steps")
            if not isinstance(steps_raw, list):
                raise ValueError("Versioned recipe JSON must contain a 'steps' list.")
            data = steps_raw
        if not isinstance(data, list):
            raise ValueError("Pipeline JSON must be a list of step objects.")
        parsed: List[PipelineStep] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            step = PipelineStep.from_dict(item)
            if step.step_type not in KNOWN_STEP_TYPES:
                self.last_import_warnings.append(
                    f"Unknown pipeline step type '{step.step_type}' (from a newer Lytrize version)."
                )
                if skip_unknown:
                    continue
            parsed.append(step)
        if replace:
            self.steps = parsed
            self._undo_stack.clear()
            self._redo_stack.clear()
        else:
            self.steps.extend(parsed)
        return self.steps
