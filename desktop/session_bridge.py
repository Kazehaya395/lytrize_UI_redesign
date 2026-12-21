"""desktop/session_bridge.py -- Qt signal bridge for the headless SessionManager (Polars-native).

Wraps ``services.session_service.SessionManager`` in a ``QObject`` so the Qt
UI can subscribe to state changes via signals instead of manually polling
``st.session_state``.

Threading rule: the SessionManager is owned by the main (GUI) thread. Worker
threads must NOT touch it directly -- they should compute results and emit
signals to the main thread, which then applies the result.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

import polars as pl
from PySide6.QtCore import QObject, Signal

from services.session_service import SessionManager
from services.pipeline_service import TransformationPipeline

log = logging.getLogger(__name__)


def ensure_dataset(data: Any, *, source: str = "session-bridge"):
    """Polymorphically convert input to PolarsDataset."""
    from services.polars_engine import ensure_dataset as _ensure
    return _ensure(data, source=source)


class SessionBridge(QObject):
    """QObject wrapper around the headless SessionManager (Polars-native)."""

    # -- Signals emitted when session state changes --
    df_changed = Signal(object)        # emits pl.DataFrame
    charts_changed = Signal(object)    # emits list of (uid, title, chart_model)
    state_changed = Signal(str, object)  # emits key, value
    user_changed = Signal(object)      # emits user_id int
    theme_changed = Signal(str)        # emits theme_mode ("dark" | "light")
    pipeline_changed = Signal()        # emits whenever pipeline steps or undo/redo state changes
    data_model_changed = Signal(object)  # emits Optional[RelationshipModel]
    semantic_catalog_changed = Signal(object)  # emits SemanticCatalog

    def __init__(self, manager: Optional[SessionManager] = None, parent=None) -> None:
        """Initialize the instance and its state."""
        super().__init__(parent)
        self._manager = manager or SessionManager()

        # Bridge manager callbacks to Qt signals
        self._manager.on_df_changed(self._on_df_changed)
        self._manager.on_state_changed(self._on_state_changed)

        # Internal mirror to avoid emitting the same df twice
        self._last_df: Optional[pl.DataFrame] = None
        self._polars_dataset = None
        self._data_model = None
        from services.semantic_model import SemanticCatalog
        self._semantic_catalog = SemanticCatalog()
        self.pipeline = TransformationPipeline()
        # Per-table pipelines for multi-table Relationship Models so switching
        # tables in Data Studio preserves each table's Applied Steps independently.
        self._table_pipelines: dict[str, TransformationPipeline] = {}
        # Canonical work-state fingerprint for Track 5 (Saved Session vs Resume Work):
        # None means unsaved / fresh work; set to compute_work_fingerprint() when
        # a session is saved or hydrated from the DB so unchanged saved sessions
        # never re-create a draft row or trigger 'Resume Work' on next launch.
        self._last_saved_fingerprint: Optional[str] = None
        self._df_rev: int = 0

        # save_draft() is synchronous: the SQLite write is small enough
        # that handing it to a background thread was not worth the race
        # (autosave could land after the app closed and lose the draft).
        # Tests can call save_draft() and read the row back immediately.
    # -- Access to the underlying manager --
    @property
    def manager(self) -> SessionManager:
        """Perform manager."""
        return self._manager

    # -- Python callbacks -> Qt signals --
    def _on_df_changed(self, df: pl.DataFrame) -> None:
        """Handle the df changed event."""
        self._last_df = df
        self._df_rev = getattr(self, "_df_rev", 0) + 1
        # DataFrame edits still originate in legacy pages. Invalidate the
        # separate Polars snapshot so the next native operation rebuilds it
        # from the edited frame instead of silently using stale CSV rows.
        self._polars_dataset = None
        # A new frame invalidates every cache keyed on the old one's identity:
        # column roles and the slicer's distinct-value lists are memoised per
        # frame (see services.column_roles / services.filter_service), and
        # leaving them alive would answer from the dataset the user just left.
        try:
            from services.column_roles import clear_roles_cache
            from services.filter_service import clear_distinct_cache, clear_mask_cache
            clear_roles_cache()
            clear_distinct_cache()
            clear_mask_cache()
        except Exception:                 # caching must never break a load
            pass
        try:
            from modules.report_data import clear_payload_caches
            clear_payload_caches()
        except Exception:
            pass
        try:
            from modules.echarts_export import clear_export_caches
            clear_export_caches()
        except Exception:
            pass
        self.df_changed.emit(df)

    def _on_state_changed(self, key: str, value: Any) -> None:
        """Handle the state changed event."""
        self.state_changed.emit(key, value)

    # -- Polars DataFrame access --
    @property
    def df(self) -> Optional[pl.DataFrame]:
        """Perform df."""
        return self._manager.df

    @df.setter
    def df(self, value: Optional[pl.DataFrame]) -> None:
        """Perform df."""
        self._manager.df = value

    def set_df(self, df: Optional[pl.DataFrame], *, reset_pipeline: bool = True) -> None:
        """Store a Polars DataFrame and emit df_changed.

        The frame is coerced to Polars at this boundary. Every consumer of
        ``bridge.df`` is written for Polars (``.height``, ``.columns``,
        ``scan``), and a pandas frame reaching them raised

            AttributeError: 'DataFrame' object has no attribute 'height'

        which aborted a saved-session restore. The coercion is a safety net,
        not the fix -- callers should hand over Polars -- but a boundary that
        silently accepts the wrong type only moves the crash to a random later
        point in the UI, where it is much harder to attribute.
        """
        df = self._coerce_polars(df)
        if reset_pipeline:
            self._table_pipelines.clear()
            self.pipeline.reset(df)
            self.pipeline_changed.emit()
        self._manager.set_df(df)

    def switch_table_pipeline(
        self,
        prev_table: str,
        new_table: str,
        new_frame: Optional[pl.DataFrame],
    ) -> None:
        """Switch active table frame while keeping ONE unified Applied Steps timeline across all relational tables."""
        new_frame = self._coerce_polars(new_frame)
        if prev_table and self._manager.df is not None and prev_table not in self.pipeline.base_dfs:
            self.pipeline.base_dfs[str(prev_table)] = self._manager.df
        key = str(new_table or "")
        if key and new_frame is not None and key not in self.pipeline.base_dfs:
            self.pipeline.base_dfs[key] = new_frame
        self._manager.set_df(new_frame)
        self.pipeline_changed.emit()

    def record_pipeline_step(
        self,
        step_type: str,
        label: str,
        params: dict,
        new_df: Optional[pl.DataFrame],
        *,
        emit_df_changed: bool = True,
        table: str = "",
    ) -> None:
        """Record a transformation step into the unified timeline and apply ``new_df``."""
        new_df = self._coerce_polars(new_df)
        _dm = getattr(self, "data_model", None)
        _is_multi = bool(_dm is not None and getattr(_dm, "tables", None) and len(_dm.tables) > 1)
        _act_tbl = str(table or self.get("active_model_table", "") or (getattr(_dm, "default_table", "") if _dm else "") or "")
        if self.pipeline.base_df is None and self._manager.df is not None and not self.pipeline.steps:
            self.pipeline.base_df = self._manager.df
        if _act_tbl and self._manager.df is not None and _act_tbl not in self.pipeline.base_dfs:
            self.pipeline.base_dfs[_act_tbl] = self._manager.df
        display_label = str(label or step_type)
        if _is_multi and _act_tbl and not display_label.startswith(f"[{_act_tbl}]"):
            display_label = f"[{_act_tbl}] {display_label}"
        self.pipeline.record_step(step_type, display_label, params, self._manager.df, table=_act_tbl)
        if emit_df_changed:
            self._manager.set_df(new_df)
        self.pipeline_changed.emit()

    def _frame_for_table(self, table_name: str) -> Optional[pl.DataFrame]:
        """Return the current DataFrame for *table_name* (from RelationshipModel or active df)."""
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(
            self.get("active_model_table", "")
            or (getattr(_dm, "default_table", "") if _dm else "")
            or ""
        )
        if _dm is not None and table_name and table_name != _act_tbl and hasattr(_dm, "get_frame"):
            try:
                f = _dm.get_frame(table_name)
                if f is not None:
                    return f
            except Exception:
                pass
        return self._manager.df

    def undo_pipeline(self) -> bool:
        """Restore the previous DataFrame checkpoint from the bounded undo stack."""
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(
            self.get("active_model_table", "")
            or (getattr(_dm, "default_table", "") if _dm else "")
            or ""
        )
        peek_tbl = _act_tbl
        if getattr(self.pipeline, "_undo_stack", None):
            try:
                _, _, cp_tbl = self.pipeline._unpack_checkpoint(self.pipeline._undo_stack[-1])
                if cp_tbl:
                    peek_tbl = cp_tbl
            except Exception:
                pass
        cur_df = self._frame_for_table(peek_tbl)
        prev_df = self.pipeline.undo(cur_df, table=peek_tbl)
        if prev_df is None:
            return False
        restored_tbl = str(getattr(self.pipeline, "last_restored_table", "") or _act_tbl)
        self._propagate_table_replay(restored_tbl, prev_df)
        self.pipeline_changed.emit()
        return True

    def redo_pipeline(self) -> bool:
        """Re-apply an undone transformation checkpoint."""
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(
            self.get("active_model_table", "")
            or (getattr(_dm, "default_table", "") if _dm else "")
            or ""
        )
        peek_tbl = _act_tbl
        if getattr(self.pipeline, "_redo_stack", None):
            try:
                _, _, cp_tbl = self.pipeline._unpack_checkpoint(self.pipeline._redo_stack[-1])
                if cp_tbl:
                    peek_tbl = cp_tbl
            except Exception:
                pass
        cur_df = self._frame_for_table(peek_tbl)
        next_df = self.pipeline.redo(cur_df, table=peek_tbl)
        if next_df is None:
            return False
        restored_tbl = str(getattr(self.pipeline, "last_restored_table", "") or _act_tbl)
        self._propagate_table_replay(restored_tbl, next_df)
        self.pipeline_changed.emit()
        return True

    def _sync_classification_after_replay(self, target_table: str) -> None:
        """Recompute and propagate column classifications after a pipeline toggle/delete."""
        recomputed = self.pipeline.replay_classification(target_table)
        if recomputed is None:
            return
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(
            self.get("active_model_table", "")
            or (getattr(_dm, "default_table", "") if _dm else "")
            or ""
        )
        all_cls = dict(self.get("table_classifications") or {})
        all_cls[str(target_table or "")] = recomputed
        self.set("table_classifications", all_cls)
        if not target_table or target_table == _act_tbl:
            self.set("num_cols", list(recomputed["numeric"]))
            self.set("cat_cols", list(recomputed["categorical"]))
            self.set("dt_cols", list(recomputed["datetime"]))

    def _propagate_table_replay(self, target_table: str, out_df: Optional[pl.DataFrame]) -> None:
        """Apply replayed frame and notify Data Studio, Visual Lab, and Board Canvas."""
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(
            self.get("active_model_table", "")
            or (getattr(_dm, "default_table", "") if _dm else "")
            or ""
        )
        if _dm is not None and target_table and target_table in getattr(_dm, "tables", {}):
            try:
                _dm.set_frame(target_table, out_df)
                _tmeta = _dm.tables.get(target_table)
                if _tmeta is not None and not getattr(_tmeta, "is_derived", False):
                    from services.derived_table_service import recompute_derived_tables
                    recompute_derived_tables(_dm)
            except Exception:
                pass
        if _dm is None or not target_table or target_table == _act_tbl:
            self._manager.set_df(out_df)
        self._sync_classification_after_replay(target_table)
        if _dm is not None and target_table:
            self.data_model_changed.emit(_dm)
            self.state_changed.emit("model_table_updated", target_table)

    def toggle_pipeline_step(self, step_id: str) -> tuple[bool, str]:
        """Toggle a step's enabled state and deterministically replay from base_df."""
        step = next((s for s in self.pipeline.steps if s.id == step_id), None)
        if step is None:
            return False, "Step not found."
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(self.get("active_model_table", "") or (getattr(_dm, "default_table", "") if _dm else "") or "")
        _tgt_tbl = str(getattr(step, "table", "") or _act_tbl)
        _base = self.pipeline.base_dfs.get(_tgt_tbl) if _tgt_tbl else None
        if _base is None:
            _base = self.pipeline.base_df
        if _base is None:
            return False, (
                "Cannot toggle this step because the original pre-transform dataset is "
                "not available in this restored session. Steps are preserved for "
                "audit/export only."
            )
        previous = bool(step.enabled)
        cur_df = self._frame_for_table(_tgt_tbl)
        prev_undo_len = len(getattr(self.pipeline, "_undo_stack", []))
        self.pipeline.push_checkpoint(cur_df, table=_tgt_tbl)
        step.enabled = not previous
        out_df, errors = self.pipeline.replay(
            _base, data_model=_dm, active_table=_tgt_tbl, target_table=_tgt_tbl
        )
        if errors:
            step.enabled = previous
            if len(getattr(self.pipeline, "_undo_stack", [])) > prev_undo_len:
                self.pipeline._undo_stack.pop()
            self.pipeline_changed.emit()
            return False, errors[0]["error"]
        self._propagate_table_replay(_tgt_tbl, out_df)
        self.pipeline_changed.emit()
        return True, ""

    def delete_pipeline_step(self, step_id: str) -> tuple[bool, str]:
        """Remove a step and replay from base_df (keeps Undo checkpoint)."""
        step = next((s for s in self.pipeline.steps if s.id == step_id), None)
        if step is None:
            return False, "Step not found."
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(self.get("active_model_table", "") or (getattr(_dm, "default_table", "") if _dm else "") or "")
        _tgt_tbl = str(getattr(step, "table", "") or _act_tbl)
        _base = self.pipeline.base_dfs.get(_tgt_tbl) if _tgt_tbl else None
        if _base is None:
            _base = self.pipeline.base_df
        if _base is None:
            return False, (
                "Cannot delete/replay this step because the original pre-transform "
                "dataset is not available in this restored session. Steps are "
                "preserved for audit/export only."
            )
        prev_steps_snapshot = self.pipeline._snapshot_steps()
        prev_undo_len = len(self.pipeline._undo_stack)
        ok = self.pipeline.delete_step(step_id, prev_df=self._frame_for_table(_tgt_tbl))
        if not ok:
            return False, "Step not found."
        out_df, errors = self.pipeline.replay(
            _base, data_model=_dm, active_table=_tgt_tbl, target_table=_tgt_tbl
        )
        if errors:
            self.pipeline.steps = prev_steps_snapshot
            if len(self.pipeline._undo_stack) > prev_undo_len:
                self.pipeline._undo_stack.pop()
            self.pipeline_changed.emit()
            return False, errors[0]["error"]
        self._propagate_table_replay(_tgt_tbl, out_df)
        self.pipeline_changed.emit()
        return True, ""

    def verify_pipeline_sync(self) -> Dict[str, str]:
        """Verify enabled Applied Steps against current frames and column classifications."""
        if not self.pipeline.steps:
            return {}
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(
            self.get("active_model_table", "")
            or (getattr(_dm, "default_table", "") if _dm else "")
            or ""
        )
        all_cls = dict(self.get("table_classifications") or {})
        if _act_tbl and _act_tbl not in all_cls:
            all_cls[_act_tbl] = {
                "numeric": list(self.get("num_cols") or []),
                "categorical": list(self.get("cat_cols") or []),
                "datetime": list(self.get("dt_cols") or []),
            }
        return self.pipeline.verify_steps_against_state(
            self._manager.df,
            all_cls,
            active_table=_act_tbl,
            data_model=_dm,
        )

    def apply_steps_to_current_data(self) -> tuple[bool, str, int]:
        """Re-apply enabled Applied Steps and classifications onto current live/updated data."""
        if not self.pipeline.steps:
            return False, "No Applied Steps to apply.", 0
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(
            self.get("active_model_table", "")
            or (getattr(_dm, "default_table", "") if _dm else "")
            or ""
        )
        discrepancies = self.verify_pipeline_sync()
        if not discrepancies:
            return True, "All enabled Applied Steps are already in sync with the current data.", 0

        from services.pipeline_service import execute_pipeline_step
        applied_count = 0
        errors: list[str] = []

        # Group target tables from enabled out-of-sync or all steps
        tables_to_sync: list[str] = []
        for s in self.pipeline.steps:
            if not s.enabled:
                continue
            t = str(s.table or _act_tbl or "")
            if t not in tables_to_sync:
                tables_to_sync.append(t)

        all_cls = dict(self.get("table_classifications") or {})
        role_map = {
            "numeric": "numeric",
            "categorical": "categorical",
            "date/time": "datetime",
            "datetime": "datetime",
        }

        for tbl in tables_to_sync:
            cur_df = None
            if _dm is not None and tbl and hasattr(_dm, "get_frame"):
                try:
                    cur_df = _dm.get_frame(tbl)
                except Exception:
                    cur_df = None
            if cur_df is None and (not tbl or tbl == _act_tbl):
                cur_df = self._manager.df
            if cur_df is None:
                continue

            # Replay only steps that need applying against cur_df
            for s in self.pipeline.steps:
                if not s.enabled:
                    continue
                stbl = str(s.table or _act_tbl or "")
                if stbl != tbl:
                    continue
                if s.step_type == "column_classification":
                    p = s.params or {}
                    col = p.get("column")
                    to_role = role_map.get(str(p.get("to_role") or "").strip().lower())
                    if col and to_role:
                        t_cls = dict(all_cls.get(tbl) or {})
                        if not t_cls and cur_df is not None:
                            t_cls = {
                                "numeric": list(self.get("num_cols") or []),
                                "categorical": list(self.get("cat_cols") or []),
                                "datetime": list(self.get("dt_cols") or []),
                            }
                        buckets = {
                            "numeric": list(t_cls.get("numeric") or []),
                            "categorical": list(t_cls.get("categorical") or []),
                            "datetime": list(t_cls.get("datetime") or []),
                        }
                        if col not in buckets[to_role]:
                            for rk in ("numeric", "categorical", "datetime"):
                                if col in buckets[rk]:
                                    buckets[rk].remove(col)
                            buckets[to_role].append(col)
                            all_cls[tbl] = buckets
                            if tbl not in self.pipeline.base_classifications:
                                self.pipeline.base_classifications[tbl] = dict(t_cls)
                            applied_count += 1
                    continue

                if s.id not in discrepancies:
                    continue
                try:
                    cur_df = execute_pipeline_step(
                        cur_df, s, data_model=_dm, active_table=tbl
                    )
                    s.last_error = None
                    applied_count += 1
                except Exception as exc:
                    s.last_error = str(exc)
                    errors.append(f"[{tbl or 'data'}] {s.label}: {exc}")

            if _dm is not None and tbl and tbl in getattr(_dm, "tables", {}):
                try:
                    _dm.set_frame(tbl, cur_df)
                except Exception:
                    pass
            if not tbl or tbl == _act_tbl:
                self._manager.set_df(cur_df)

        self.set("table_classifications", all_cls)
        if _act_tbl in all_cls:
            self.set("num_cols", list(all_cls[_act_tbl].get("numeric") or []))
            self.set("cat_cols", list(all_cls[_act_tbl].get("categorical") or []))
            self.set("dt_cols", list(all_cls[_act_tbl].get("datetime") or []))
        if _dm is not None:
            self.data_model_changed.emit(_dm)
        self.pipeline_changed.emit()
        if errors:
            return False, "; ".join(errors[:3]), applied_count
        return True, f"Applied {applied_count} out-of-sync step(s) to current data.", applied_count

    def replay_pipeline(self) -> tuple[bool, str]:
        """Replay all enabled steps (per-table scoped for multi-table models) + classifications."""
        _dm = getattr(self, "data_model", None)
        _act_tbl = str(
            self.get("active_model_table", "")
            or (getattr(_dm, "default_table", "") if _dm else "")
            or ""
        )
        _is_multi = bool(_dm is not None and getattr(_dm, "tables", None) and len(_dm.tables) > 1)
        all_errors: list[str] = []

        if _is_multi:
            for tname in list(_dm.tables.keys()):
                base_frame = self.pipeline.base_dfs.get(str(tname))
                if base_frame is None and hasattr(_dm, "get_frame"):
                    try:
                        base_frame = _dm.get_frame(str(tname))
                    except Exception:
                        base_frame = None
                if base_frame is None:
                    continue
                if str(tname) not in self.pipeline.base_dfs:
                    self.pipeline.base_dfs[str(tname)] = base_frame
                has_steps = any(
                    s.enabled and (not s.table or s.table == str(tname))
                    for s in self.pipeline.steps
                )
                if not has_steps:
                    continue
                out_df, errs = self.pipeline.replay(
                    base_frame,
                    data_model=_dm,
                    active_table=str(tname),
                    target_table=str(tname),
                )
                if out_df is not None:
                    try:
                        _dm.set_frame(str(tname), out_df)
                    except Exception:
                        pass
                    if str(tname) == _act_tbl:
                        self._manager.set_df(out_df)
                for e in errs:
                    all_errors.append(f"[{tname}] {e.get('error', '')}")
        else:
            start = self.pipeline.base_df
            if start is None:
                start = self._manager.df
            if start is None:
                return False, "No dataset loaded."
            if self.pipeline.base_df is None:
                self.pipeline.base_df = start
            out_df, errs = self.pipeline.replay(
                start, data_model=_dm, active_table=_act_tbl, target_table=_act_tbl
            )
            if out_df is not None:
                if _dm is not None and _act_tbl and _act_tbl in getattr(_dm, "tables", {}):
                    try:
                        _dm.set_frame(_act_tbl, out_df)
                    except Exception:
                        pass
                self._manager.set_df(out_df)
            for e in errs:
                all_errors.append(str(e.get("error", "")))

        # Also apply any imported column_classification steps across tables
        role_map = {
            "numeric": "numeric",
            "categorical": "categorical",
            "date/time": "datetime",
            "datetime": "datetime",
        }
        all_cls = dict(self.get("table_classifications") or {})
        cls_changed = False
        for s in self.pipeline.steps:
            if not s.enabled or s.step_type != "column_classification":
                continue
            p = s.params or {}
            col = p.get("column")
            to_role = role_map.get(str(p.get("to_role") or "").strip().lower())
            tbl = str(s.table or _act_tbl or "")
            if not col or not to_role:
                continue
            t_cls = dict(all_cls.get(tbl) or {})
            if not t_cls:
                t_cls = {
                    "numeric": list(self.get("num_cols") or []),
                    "categorical": list(self.get("cat_cols") or []),
                    "datetime": list(self.get("dt_cols") or []),
                }
            if tbl not in self.pipeline.base_classifications:
                self.pipeline.base_classifications[tbl] = {
                    "numeric": list(t_cls.get("numeric") or []),
                    "categorical": list(t_cls.get("categorical") or []),
                    "datetime": list(t_cls.get("datetime") or []),
                }
            buckets = {
                "numeric": list(t_cls.get("numeric") or []),
                "categorical": list(t_cls.get("categorical") or []),
                "datetime": list(t_cls.get("datetime") or []),
            }
            if col not in buckets[to_role]:
                for rk in ("numeric", "categorical", "datetime"):
                    if col in buckets[rk]:
                        buckets[rk].remove(col)
                buckets[to_role].append(col)
                all_cls[tbl] = buckets
                cls_changed = True

        if cls_changed:
            self.set("table_classifications", all_cls)
            if _act_tbl in all_cls:
                self.set("num_cols", list(all_cls[_act_tbl].get("numeric") or []))
                self.set("cat_cols", list(all_cls[_act_tbl].get("categorical") or []))
                self.set("dt_cols", list(all_cls[_act_tbl].get("datetime") or []))

        if _dm is not None:
            self.data_model_changed.emit(_dm)
        self.pipeline_changed.emit()
        if all_errors:
            return False, "; ".join(all_errors[:3])
        return True, ""

    @staticmethod
    def _coerce_polars(df):
        """Return *df* as a Polars DataFrame, converting pandas if needed."""
        if df is None or isinstance(df, pl.DataFrame):
            return df
        try:
            import polars as _pl
            if isinstance(df, _pl.LazyFrame):
                return df.collect()
            # A PolarsDataset wrapper is not a frame; unwrap it first. Its
            # `.frame` is normally a LazyFrame (collect() it), but it may
            # already be eager -- requiring collect() sent that case on to
            # from_pandas(), which then failed and returned the wrapper itself,
            # so every later .height raised exactly the error being fixed here.
            inner = getattr(df, "frame", None)
            if isinstance(inner, _pl.DataFrame):
                return inner
            if inner is not None and hasattr(inner, "collect"):
                return inner.collect()
            if hasattr(df, "collect"):
                return df.collect()
            return _pl.from_pandas(df, include_index=False)
        except Exception as exc:
            log.warning("set_df: could not coerce %s to Polars: %s",
                        type(df).__name__, exc)
        return df

    def set_polars_dataset(self, dataset) -> None:
        """Store the optional native query snapshot associated with this data."""
        self._polars_dataset = dataset

    @property
    def data_model(self):
        """Return the active multi-table ``RelationshipModel``, or None."""
        return self._data_model

    def set_data_model(self, model) -> None:
        """Attach or clear the session's logical ``RelationshipModel``."""
        self._data_model = model
        self.data_model_changed.emit(model)
        self.semantic_catalog_changed.emit(self.semantic_catalog)

    @property
    def semantic_catalog(self):
        """Return the active ``SemanticCatalog`` (model-owned or single-table)."""
        if self._data_model is not None and hasattr(self._data_model, "semantic_catalog"):
            return self._data_model.semantic_catalog
        return self._semantic_catalog

    def notify_semantic_catalog_changed(self) -> None:
        """Notify subscribers that metrics or semantic definitions changed."""
        self.semantic_catalog_changed.emit(self.semantic_catalog)

    def model_json(self) -> str:
        """Serialize the active ``RelationshipModel`` to JSON (or '{}' when single-table)."""
        if self._data_model is None:
            return "{}"
        try:
            if hasattr(self._data_model, "persist_all_tables"):
                self._data_model.persist_all_tables()
            return self._data_model.to_json()
        except Exception:
            return "{}"

    def polars_dataset(self, *, create_if_missing: bool = True):
        """Return the current Polars snapshot, creating a compatibility copy.

        CSV import supplies a direct ``scan_csv`` snapshot. After data edits,
        this creates a fresh Polars snapshot from the current frame at the
        boundary instead of reusing stale rows.
        """
        if self._polars_dataset is None and create_if_missing and self.df is not None:
            try:
                self._polars_dataset = ensure_dataset(self.df)
            except Exception as exc:
                log.debug("Polars compatibility snapshot unavailable: %s", exc)
        return self._polars_dataset

    # -- Chart management --
    def add_chart(self, uid: str, title: str, chart_model: dict,
                  chart_type: str = "", meta: Optional[dict] = None,
                  note: str = "") -> None:
        """Add a chart to the session and emit charts_changed."""
        charts = list(self._manager.get("charts", []))
        charts.append((uid, title, chart_model))
        self._manager.set("charts", charts)
        if chart_type:
            self._manager.set(f"chart_type_{uid}", chart_type)
        if meta:
            self._manager.set(f"chart_meta_{uid}", meta)
        if note:
            self._manager.set_note(uid, note)
        self.charts_changed.emit(charts)

    def replace_chart(self, uid: str, new_fig: Any, new_title: Optional[str] = None,
                      emit_signal: bool = True, clear_theme: bool = True) -> None:
        """Replace a chart's figure (and optionally title) in place.

        When ``clear_theme`` is True (user explicitly edited/regenerated a chart
        in Visual Lab), drop any canvas Quick Theme override stored for *uid* so
        the user's manual colours take effect immediately on Board Canvas while
        other charts stay on the active theme.
        """
        charts = list(self._manager.get("charts", []))
        for i, (c_uid, c_title, c_fig) in enumerate(charts):
            if c_uid == uid:
                charts[i] = (uid, new_title or c_title, new_fig)
                self._manager.set("charts", charts)
                if clear_theme:
                    themes = self._manager.get("ex_chart_themes", None)
                    if isinstance(themes, dict) and str(uid) in themes:
                        updated = dict(themes)
                        updated.pop(str(uid), None)
                        self._manager.set("ex_chart_themes", updated)
                if emit_signal:
                    self.charts_changed.emit(charts)
                return

    def remove_chart(self, uid: str) -> None:
        """Remove a chart and its associated metadata/note keys from the session."""
        charts = list(self._manager.get("charts", []))
        charts = [c for c in charts if c[0] != uid]
        for prefix in ("chart_type_", "chart_meta_", "chart_note_"):
            try:
                self._manager.delete(f"{prefix}{uid}")
            except Exception:
                pass
        self._manager.set("charts", charts)
        self.charts_changed.emit(charts)

    def clear_charts(self) -> None:
        """Remove all charts and their associated metadata/note keys."""
        for k in list(k for k, _ in self._manager.items()):
            if k.startswith(("chart_type_", "chart_meta_", "chart_note_")):
                try:
                    self._manager.delete(k)
                except Exception:
                    pass
        self._manager.set("charts", [])
        self.charts_changed.emit([])

    def set_note(self, uid: str, text: str) -> None:
        """Set note."""
        if hasattr(self._manager, "set_note"):
            self._manager.set_note(uid, text)
        else:
            self._manager.set(f"chart_note_{uid}", str(text or ""))

    def get_note(self, uid: str) -> str:
        """Return note."""
        if hasattr(self._manager, "get_note"):
            return self._manager.get_note(uid)
        return str(self._manager.get(f"chart_note_{uid}", "") or "")

    def get_chart_meta(self, uid: str) -> dict:
        """Return chart meta."""
        if hasattr(self._manager, "get_chart_meta"):
            return self._manager.get_chart_meta(uid)
        return dict(self._manager.get(f"chart_meta_{uid}", {}) or {})

    def set_chart_meta(self, uid: str, **kwargs) -> None:
        """Set chart meta."""
        if hasattr(self._manager, "set_chart_meta"):
            self._manager.set_chart_meta(uid, **kwargs)
        else:
            meta = dict(self.get_chart_meta(uid))
            meta.update(kwargs)
            self._manager.set(f"chart_meta_{uid}", meta)

    def record_dataset_analysed(self) -> bool:
        """Perform record dataset analysed."""
        user_id = self._manager.get("user_id")
        if not user_id:
            return False
        from services.database_service import record_dataset_analysed
        file_name = self._manager.get("file_name")
        file_signature = self._manager.get("file_signature")
        if not file_signature:
            # Only the file-picker path ever stored one; Excel/DB/clipboard
            # imports, and any other frame that arrived without it, would
            # silently never count. Derive a stable, cheap one from the
            # frame itself so EVERY import route counts.
            file_signature = self._derive_dataset_signature(file_name or "dataset")
        if not file_signature:
            return False
        try:
            self._manager.set("file_signature", file_signature)
        except Exception:
            pass
        return record_dataset_analysed(user_id, file_name or "", file_signature)

    def _derive_dataset_signature(self, file_name: str) -> str:
        """Cheap deterministic fingerprint of the loaded frame.

        |shape + column names + a sample of the first rows| -- same file
        re-imported yields the same signature (counted once); a changed
        CSV/xlsx of the same name flips it (counted again). No data is
        fingerprinted byte-wise, so this stays instant on large frames.
        """
        try:
            df = self.df
        except Exception:
            df = None
        if df is None:
            return ""
        try:
            shape = getattr(df, "shape", None)
            if shape is None:
                cols = list(getattr(df, "columns", []))
                rows = int(df.height) if hasattr(df, "height") else "?"
            else:
                rows, ncols = int(shape[0]), int(shape[1])
                cols = list(df.columns)
            try:
                sample = df.head(3).to_dicts() if hasattr(df, "head") else None
            except Exception:
                sample = None
            try:
                key = (str(file_name), tuple(cols), rows, str(sample))
                import hashlib
                digest = hashlib.sha1(repr(key).encode("utf-8", "backslashreplace")).hexdigest()[:12]
            except Exception:
                digest = f"{rows}x{len(cols)}"
            return f"{file_name}:{digest}"
        except Exception:
            return ""

    def record_report_built(self, title: str = "", export_kind: str = "html") -> bool:
        """Count that a dashboard report was built (exported to a file)."""
        user_id = self._manager.get("user_id")
        if not user_id:
            return False
        try:
            from services.database_service import record_report_built
        except Exception:
            return False
        rows = 0
        try:
            df = self.df
            shape = getattr(df, "shape", None) if df is not None else None
            if shape:
                rows = int(shape[0])
        except Exception:
            rows = 0
        return bool(record_report_built(user_id, title, export_kind, rows))

    # -- Generic state access --
    def get(self, key: str, default: Any = None) -> Any:
        """Return the widget."""
        return self._manager.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """Set the widget."""
        self._manager.set(key, value)

    def pop(self, key: str, default: Any = None) -> Any:
        """Perform pop."""
        return self._manager.pop(key, default)

    def clear_session(self) -> None:
        """Reset all session state to start a fresh analysis session while preserving user identity."""
        preserved = {
            k: self._manager._state[k]
            for k in ("user_id", "username", "is_guest")
            if k in self._manager._state
        }
        self._manager._state.clear()
        self._manager._state.update(preserved)
        self._last_df = None
        self._polars_dataset = None
        self._data_model = None
        from services.semantic_model import SemanticCatalog
        self._semantic_catalog = SemanticCatalog()
        self._table_pipelines.clear()
        self._last_saved_fingerprint = None
        self._df_rev = getattr(self, "_df_rev", 0) + 1
        self.pipeline.reset(None)
        self.pipeline_changed.emit()
        self.data_model_changed.emit(None)
        self.semantic_catalog_changed.emit(self._semantic_catalog)
        # 1e: two bugs here.
        #  (a) SessionManager stores the frame in self._state["df"] behind a
        #      property -- there is no _manager._df attribute. Assigning one
        #      created a stray attribute and left the REAL frame in
        #      _state["df"], so a "cleared" session still held the old data.
        #  (b) emitting df_changed(None) by hand skipped _on_df_changed, which
        #      is what drops the Polars snapshot and invalidates the
        #      role/distinct/mask caches. All three hold strong references to
        #      the frame being discarded -- that is what kept the previous
        #      pl.DataFrame pinned in RAM after a New Session.
        # set_df(None) routes through the property AND fires the registered
        # _on_df_changed callback, which does the invalidation and emits
        # df_changed exactly once (no double reset on the pages).
        try:
            from modules.report_data import clear_payload_caches
            clear_payload_caches()
        except Exception:
            pass
        try:
            from modules.echarts_export import clear_export_caches
            clear_export_caches()
        except Exception:
            pass
        self._manager.set_df(None)
        self.charts_changed.emit([])

    # -- Persistence --
    def save_df_snapshot_async(self, user_id: int) -> None:
        """Save df snapshot async."""
        df = self._manager.df
        if df is not None:
            self._manager.save_df_snapshot_async(user_id, df)

    def _has_active_work(self) -> bool:
        """Return True when the workspace holds data, charts, KPIs, slicers, or model state."""
        if self._manager.df is not None:
            return True
        if self._manager.get("charts") or self._manager.get("kpis") or self._manager.get("slicers"):
            return True
        if getattr(self.pipeline, "steps", None):
            return True
        if self._data_model is not None:
            return True
        return False

    def compute_work_fingerprint(self) -> str:
        """Compute a deterministic SHA-256 fingerprint of all persistent workspace state."""
        import hashlib

        df = self._manager.df
        if df is not None:
            try:
                df_sig = {
                    "shape": list(getattr(df, "shape", ())),
                    "cols": list(getattr(df, "columns", ())),
                    "rev": int(getattr(self, "_df_rev", 0)),
                }
            except Exception:
                df_sig = {"rev": int(getattr(self, "_df_rev", 0))}
        else:
            df_sig = None

        charts_sig = []
        notes = dict(self._manager.get("chart_notes", {}) or {})
        for entry in (self._manager.get("charts", []) or []):
            if not isinstance(entry, (list, tuple)) or len(entry) < 3:
                continue
            uid, title, model = entry[0], entry[1], entry[2]
            meta = self._manager.get(f"chart_meta_{uid}", {})
            ct = self._manager.get(f"chart_type_{uid}", "")
            model_sig = (
                {
                    "chart_type": model.get("chart_type"),
                    "title": model.get("title"),
                    "recipe": model.get("recipe"),
                }
                if isinstance(model, dict)
                else type(model).__name__
            )
            charts_sig.append({
                "uid": uid,
                "title": title,
                "ct": ct,
                "meta": meta if isinstance(meta, dict) else {},
                "note": notes.get(uid, ""),
                "model": model_sig,
            })

        export_style = {
            k: v
            for k, v in sorted(self._manager.items())
            if k.startswith("ex_") and k not in (
                "ex_bg_image", "ex_chart_image", "ex_kpi_image",
                "ex_title_image", "ex_card_image", "ex_tab_image",
                "ex_chart_image_overrides",
            )
        }
        try:
            from services import page_state
            pages_sig = page_state.page_state_json(
                page_state.assemble_from_bridge(self._manager.get)
            )
        except Exception:
            pages_sig = "{}"
        try:
            pipeline_sig = self.pipeline.to_json()
        except Exception:
            pipeline_sig = "[]"
        try:
            model_sig_str = self.model_json()
        except Exception:
            model_sig_str = "{}"
        try:
            sem_sig = (
                self._semantic_catalog.to_dict()
                if self._semantic_catalog and not self._semantic_catalog.is_empty()
                else {}
            )
        except Exception:
            sem_sig = {}

        norm_geom = dict(self._manager.get("tile_geometry", {}) or {})
        if norm_geom and "__mode__" not in norm_geom:
            norm_geom["__mode__"] = "free"

        payload = {
            "file_name": self._manager.get("file_name") or "",
            "dataset_hash": self._manager.get("dataset_hash") or "",
            "dashboard_title": self._manager.get("dashboard_title") or "",
            "layout_mode": self._manager.get("layout_mode") or "portrait",
            "grid_cols_n": self._manager.get("grid_cols_n", 2),
            "df": df_sig,
            "charts": charts_sig,
            "kpis": self._manager.get("kpis", []) or [],
            "slicers": self._manager.get("slicers", []) or [],
            "tile_geometry": norm_geom,
            "pages": pages_sig,
            "pipeline": pipeline_sig,
            "model": model_sig_str,
            "semantic": sem_sig,
            "style": export_style,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def is_dirty(self) -> bool:
        """True only when unsaved work exists or state diverged since last save/load."""
        if not self._has_active_work():
            return False
        if self._last_saved_fingerprint is None:
            return True
        return self.compute_work_fingerprint() != self._last_saved_fingerprint

    def mark_saved(self, session_id: Any = None, *, clear_draft_row: bool = True) -> None:
        """Record current workspace fingerprint as clean/saved and optionally clear draft row."""
        self._last_saved_fingerprint = self.compute_work_fingerprint()
        if clear_draft_row:
            user_id = self._manager.get("user_id")
            if user_id:
                try:
                    from services.database_service import clear_draft
                    clear_draft(user_id)
                except Exception:
                    log.debug("mark_saved: clear_draft failed", exc_info=True)

    def mark_clean(self) -> None:
        """Mark current state clean without modifying the DB draft row."""
        self._last_saved_fingerprint = self.compute_work_fingerprint()

    def save_draft(self, *, flush_df: bool = False, force: bool = False) -> bool:
        """Persist the current draft state via the database service."""
        from services.database_service import save_draft as db_save_draft
        import json

        user_id = self._manager.get("user_id")
        if not user_id:
            return False
        if not force and not self.is_dirty:
            return False

        if flush_df and self._manager.df is not None:
            try:
                self._manager.save_df_snapshot(user_id, self._manager.df)
            except Exception as exc:
                log.warning("save_draft: flush_df failed: %s", exc)

        charts = self._manager.get("charts", [])
        chart_meta = {
            k[len("chart_meta_"):]: v
            for k, v in self._manager.items()
            if k.startswith("chart_meta_") and isinstance(v, dict)
        }
        notes = dict(self._manager.get("chart_notes", {}) or {})
        tile_geometry = dict(self._manager.get("tile_geometry", {}) or {})
        if tile_geometry and "__mode__" not in tile_geometry:
            tile_geometry["__mode__"] = "free"

        # Persist board/card style state (defaults overrides, chart heights, gap,
        # preset, per-note styles) alongside the draft so closing and resuming
        # does not revert board density/heights or styling.
        export_style: dict = {}
        for k, v in self._manager.items():
            if k.startswith("ex_") and k not in (
                "ex_bg_image", "ex_chart_image", "ex_kpi_image",
                "ex_title_image", "ex_card_image", "ex_tab_image", "ex_chart_image_overrides",
            ):
                export_style[k] = v
        export_colours_json = json.dumps(export_style, default=str)

        # Multi-page state, assembled fresh from the live bridge keys. A
        # corrupt pages_json is never fatal: saving still persists the rest.
        try:
            from services import page_state
            state = page_state.assemble_from_bridge(self._manager.get)
            active_pid = state.get("active")
            if active_pid and tile_geometry:
                state.setdefault("page_geometry", {})[active_pid] = dict(tile_geometry)
            pages_json = page_state.page_state_json(state)
        except Exception as exc:
            log.warning("save_draft: page_state assembly failed: %s", exc)
            pages_json = "{}"

        # charts_to_json only emits chart_type from tuple slot 5, but charts
        # are stored as bare 3-tuples -- the type lives in a separate
        # "chart_type_<uid>" key. Rebuild 6-tuples so the type survives
        # autosave; without it a restored chart has no analysis binding and
        # is orphaned. (Slot 4 is desc -- notes go in via meta_map/notes.)
        full_charts = []
        for uid, title, model in charts:
            ct = self._manager.get(f"chart_type_{uid}", "")
            full_charts.append((uid, title, model, "", ct,
                                chart_meta.get(uid, {})))

        # Positional misalignment here silently stored the file name in the
        # charts_json column, the charts JSON in editing_session_id and the
        # KPI list in dashboard_title (the DB layer swallows the type
        # errors), so a relaunch found a draft row with no parseable charts
        # and restored an empty session.  Pass arguments by name and use the
        # real serializer so the row round-trips.
        try:
            from services.chart_service import charts_to_json
            charts_json = charts_to_json(full_charts, notes=notes,
                                         meta_map=chart_meta)
            source_spec = dict(self._manager.get("source_spec", {}) or {}) if isinstance(
                self._manager.get("source_spec", {}), dict
            ) else {}
            if self._data_model is None and self._semantic_catalog and not self._semantic_catalog.is_empty():
                source_spec["_semantic_catalog"] = self._semantic_catalog.to_dict()
            else:
                source_spec.pop("_semantic_catalog", None)
            try:
                source_spec_json = json.dumps(source_spec, default=str)
            except Exception:
                source_spec_json = "{}"
            db_save_draft(
                user_id,
                self._manager.get("page") or "analysis",
                charts_json,
                file_name=self._manager.get("file_name") or "",
                editing_session_id=self._manager.get("editing_session_id"),
                editing_session_name=self._manager.get("editing_session_name"),
                editing_file_name=self._manager.get("editing_file_name") or "",
                dashboard_title=self._manager.get("dashboard_title") or "",
                kpis_json=json.dumps(self._manager.get("kpis", [])),
                chart_meta_json=json.dumps(chart_meta),
                layout_mode=self._manager.get("layout_mode") or "portrait",
                tile_geometry_json=json.dumps(tile_geometry),
                pages_json=pages_json,
                export_colours_json=export_colours_json,
                pipeline_json=self.pipeline.to_json(),
                source_spec_json=source_spec_json,
                model_json=self.model_json(),
            )
            return True
        except Exception as exc:
            log.error("save_draft: %s", exc)
            return False

    def restore_draft(self) -> bool:
        """Restore the most recent draft for the current user."""
        from services.database_service import get_draft as db_get_draft
        from services.chart_service import charts_from_json

        user_id = self._manager.get("user_id")
        if not user_id:
            return False

        try:
            draft = db_get_draft(user_id)
        except Exception as exc:
            log.warning("restore_draft: get_draft failed: %s", exc)
            return False
        if not draft:
            return False

        # -- Load parquet snapshot first (applied after scalar/source metadata below) --
        df = self._manager.df
        loaded_snapshot_df = None
        if df is None:
            try:
                loaded_snapshot_df = self._manager.load_df_snapshot(user_id)
                df = loaded_snapshot_df
            except Exception as exc:
                log.warning("restore_draft: load_df_snapshot failed: %s", exc)
                loaded_snapshot_df = None
                df = None

        # -- Charts: one bulk write so charts_changed fires once --
        try:
            restored = charts_from_json(draft.get("charts_json") or "")
        except Exception as exc:
            log.warning("restore_draft: charts_from_json failed: %s", exc)
            return False
        try:
            kpis = json.loads(draft.get("kpis_json") or "[]")
        except (ValueError, TypeError):
            kpis = []
        raw_pages = draft.get("pages_json")
        if not restored and not kpis:
            has_page_content = False
            if raw_pages:
                try:
                    from services import page_state
                    st_chk = page_state.normalize_page_state(raw_pages)
                    has_page_content = not page_state._informationless(st_chk)
                except Exception:
                    has_page_content = False
            has_data_work = bool(
                df is not None
                or (draft.get("pipeline_json") and draft.get("pipeline_json") not in ("[]", "{}"))
                or (draft.get("model_json") and draft.get("model_json") not in ("{}", "[]"))
            )
            if not has_page_content and not has_data_work:
                return False

        # -- Scalar & style state FIRST, before bulk charts_changed signal --
        for key, col in (
            ("file_name", "file_name"),
            ("editing_session_id", "editing_session_id"),
            ("editing_session_name", "editing_session_name"),
            ("editing_file_name", "editing_file_name"),
            ("dashboard_title", "dashboard_title"),
            ("layout_mode", "layout_mode"),
        ):
            value = draft.get(col)
            if value not in (None, ""):
                self._manager.set(key, value)

        if draft.get("page"):
            self._manager.set("draft_page", draft["page"])

        try:
            saved_style = json.loads(draft.get("export_colours_json") or "{}")
        except (ValueError, TypeError):
            saved_style = {}
        if isinstance(saved_style, dict):
            for skey, sval in saved_style.items():
                if str(skey).startswith("ex_"):
                    self._manager.set(str(skey), sval)

        if kpis:
            self._manager.set("kpis", kpis)

        try:
            self.pipeline.load_json(draft.get("pipeline_json") or "[]", replace=True)
            # Draft snapshot is the current (possibly transformed) df. The
            # original pre-transform base is not persisted, so we cannot safely
            # replay toggled/deleted steps after restart. Keep steps for
            # audit/export and block replay-dependent mutations when base_df
            # is unavailable.
            if self.pipeline.steps:
                self.pipeline.base_df = None
            else:
                self.pipeline.base_df = self._manager.df
            self.pipeline_changed.emit()
        except Exception as exc:
            log.warning("restore_draft: pipeline_json failed: %s", exc)

        # Restore source spec (DB/import metadata) and multi-table model.
        try:
            source_spec = json.loads(draft.get("source_spec_json") or "{}")
            if isinstance(source_spec, dict):
                raw_sem = source_spec.get("_semantic_catalog")
                if isinstance(raw_sem, dict):
                    from services.semantic_model import SemanticCatalog
                    self._semantic_catalog = SemanticCatalog.from_dict(raw_sem)
                self._manager.set("source_spec", source_spec)
        except Exception as exc:
            log.warning("restore_draft: source_spec_json failed: %s", exc)

        model = None
        try:
            model_json = draft.get("model_json") or "{}"
            from services.relationship_model import RelationshipModel
            model = RelationshipModel.from_json(model_json)
            self.set_data_model(model)
        except Exception as exc:
            log.warning("restore_draft: model_json failed: %s", exc)
            model = None
            self.set_data_model(None)

        if loaded_snapshot_df is None and model is not None and hasattr(model, "default_frame"):
            try:
                fallback_df = model.default_frame()
                if fallback_df is not None:
                    loaded_snapshot_df = fallback_df
            except Exception as exc:
                log.debug("restore_draft: model.default_frame() fallback failed: %s", exc)

        # Apply the restored DataFrame AFTER file_name, pipeline, and source_spec
        # are populated so every df_changed listener (Data Studio, Visual Lab, Board)
        # sees complete dataset metadata on the first signal.
        if loaded_snapshot_df is not None:
            self.set_df(loaded_snapshot_df, reset_pipeline=False)
            if not self.pipeline.steps:
                self.pipeline.base_df = self._manager.df

        # -- Free-canvas placement BEFORE charts_changed fires --
        try:
            tile_geometry = json.loads(draft.get("tile_geometry_json") or "{}")
        except (ValueError, TypeError):
            tile_geometry = {}
        if isinstance(tile_geometry, dict) and tile_geometry:
            if "__mode__" not in tile_geometry:
                tile_geometry["__mode__"] = "free"
            self._manager.set("tile_geometry", tile_geometry)

        try:
            fallback_meta_map = json.loads(draft.get("chart_meta_json") or "{}")
            if not isinstance(fallback_meta_map, dict):
                fallback_meta_map = {}
        except (ValueError, TypeError):
            fallback_meta_map = {}

        _CT_ALIASES = {
            "bar": "categorical",
            "pie": "pie_chart",
            "pie_donut": "pie_chart",
            "line": "line_area",
            "area": "line_area",
            "scatter": "scatter_plot",
            "heatmap": "matrix_heatmap",
            "rose": "nightingale_rose",
            "gauge": "radial_gauge",
            "map": "map_plot",
            "pivot": "matrix_table",
            "table": "data_table",
        }

        charts: list = []
        for entry in (restored or []):
            uid, title, model = entry[0], entry[1], entry[2]
            desc = entry[3] if len(entry) > 3 else ""
            chart_type = entry[4] if len(entry) > 4 else ""
            raw_meta = entry[5] if len(entry) > 5 and isinstance(entry[5], dict) else {}
            fb_meta = fallback_meta_map.get(uid) if isinstance(fallback_meta_map.get(uid), dict) else {}
            meta = dict(fb_meta)
            meta.update(raw_meta)
            # Backfill recipe config into meta if missing so Visual Lab edit settings prefill
            if isinstance(model, dict):
                recipe_cfg = (model.get("recipe") or {}).get("config")
                if isinstance(recipe_cfg, dict) and recipe_cfg and not meta.get("config"):
                    meta.setdefault("config", dict(recipe_cfg))
            raw_ct = str(
                chart_type
                or meta.get("chart_type")
                or (model.get("chart_type") if isinstance(model, dict) else "")
                or ""
            ).strip()
            resolved_ct = _CT_ALIASES.get(raw_ct.lower(), raw_ct)
            charts.append((uid, title, model))
            if desc:
                self._manager.set_note(uid, desc)
            if resolved_ct:
                self._manager.set(f"chart_type_{uid}", resolved_ct)
            if meta:
                self._manager.set(f"chart_meta_{uid}", dict(meta))

        self._manager.set("charts", charts)

        # -- Multi-page state -- (drafts saved before pages existed fall
        # back to a single Overview page carrying the restored geometry.)
        try:
            from services import page_state
            if raw_pages:
                st = page_state.apply_to_bridge(self._manager.set, raw_pages)
                pid = st.get("active")
                cur_geom = dict(self._manager.get("tile_geometry", {}) or {})
                if not cur_geom and isinstance(tile_geometry, dict) and tile_geometry:
                    self._manager.set("tile_geometry", dict(tile_geometry))
                elif pid and isinstance(tile_geometry, dict) and tile_geometry and not cur_geom.get("__mode__"):
                    cur_geom["__mode__"] = "free"
                    self._manager.set("tile_geometry", cur_geom)
            elif isinstance(tile_geometry, dict) and tile_geometry:
                # Legacy draft: wrap everything onto one default page so the
                # multi-page machinery finds a coherent state.
                pid = page_state.DEFAULT_PAGE_ID
                page_state.apply_to_bridge(self._manager.set, {
                    "version": 1, "active": pid,
                    "pages": [{"id": pid, "name": page_state.DEFAULT_PAGE_NAME}],
                    "chart_pages": {},
                    "page_geometry": {pid: dict(tile_geometry)},
                    "page_kpis": {pid: list(self._manager.get("kpis", []) or [])},
                    "page_slicers": {pid: [], "__global__": list(self._manager.get("slicers", []) or [])},
                })
            else:
                page_state.apply_to_bridge(self._manager.set, None)
        except Exception as exc:
            log.warning("restore_draft: page state failed: %s", exc)

        # Notify Visual Lab & Board Canvas after page_state + metadata are all in place.
        if charts:
            self.charts_changed.emit(charts)

        # A restored draft is unsaved work until explicitly saved or dismissed.
        self._last_saved_fingerprint = None
        log.info("restore_draft: restored %d chart(s) for user %s",
                 len(charts), user_id)
        return True
