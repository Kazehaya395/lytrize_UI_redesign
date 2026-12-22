"""services/board_history.py -- Headless undo/redo history stack for Board Canvas edits.

Stores bounded deep-copied JSON snapshots of dashboard state (tile geometry,
multi-page layout, KPIs, slicers, chart notes, and chart roster) with 300ms
coalescing for rapid keyboard nudges or drag adjustments. Zero Qt imports so
the full undo/redo engine is unit-testable headlessly.
"""
from __future__ import annotations

import copy
import json
import time
from typing import Any, Callable, Optional


class BoardHistory:
    """Bounded undo/redo snapshot stack for dashboard layout and card edits."""

    def __init__(
        self,
        max_steps: int = 50,
        coalesce_ms: float = 300.0,
        max_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        self._max_steps = max(5, int(max_steps))
        self._coalesce_s = max(0.0, float(coalesce_ms) / 1000.0)
        self._max_bytes = max(4096, int(max_bytes))
        self._undo: list[dict[str, Any]] = []
        self._redo: list[dict[str, Any]] = []
        self._undo_sizes: list[int] = []
        self._redo_sizes: list[int] = []
        self._last_ts: float = 0.0
        self._last_coalesce_key: Optional[str] = None
        self._applying: bool = False

    @property
    def is_applying(self) -> bool:
        return self._applying

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    @property
    def total_bytes(self) -> int:
        return sum(self._undo_sizes) + sum(self._redo_sizes)

    @staticmethod
    def _estimate_bytes(snapshot: dict[str, Any]) -> int:
        try:
            return len(json.dumps(snapshot, separators=(",", ":"), default=str).encode("utf-8"))
        except Exception:
            return len(repr(snapshot).encode("utf-8", errors="ignore"))

    def _trim_stacks(self, *, protect: str = "undo") -> None:
        if len(self._undo) > self._max_steps:
            drop = len(self._undo) - self._max_steps
            del self._undo[:drop]
            del self._undo_sizes[:drop]
        if len(self._redo) > self._max_steps:
            drop = len(self._redo) - self._max_steps
            del self._redo[:drop]
            del self._redo_sizes[:drop]
        while self.total_bytes > self._max_bytes:
            if protect == "undo":
                if self._redo:
                    self._redo.pop(0)
                    self._redo_sizes.pop(0)
                elif len(self._undo) > 1:
                    self._undo.pop(0)
                    self._undo_sizes.pop(0)
                else:
                    break
            else:
                if self._undo:
                    self._undo.pop(0)
                    self._undo_sizes.pop(0)
                elif len(self._redo) > 1:
                    self._redo.pop(0)
                    self._redo_sizes.pop(0)
                else:
                    break

    def clear(self) -> None:
        self._undo.clear()
        self._redo.clear()
        self._undo_sizes.clear()
        self._redo_sizes.clear()
        self._last_ts = 0.0
        self._last_coalesce_key = None

    @staticmethod
    def _clone(snapshot: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy(snapshot)

    @staticmethod
    def _fingerprint(snapshot: dict[str, Any]) -> str:
        # Compare structural keys only (ignore label metadata).
        body = {k: v for k, v in (snapshot or {}).items() if k != "_label"}
        return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)

    def record(
        self,
        before_snapshot: dict[str, Any],
        label: str = "Board edit",
        *,
        coalesce_key: Optional[str] = None,
        now: Optional[float] = None,
    ) -> bool:
        """Record the state *before* a mutation so Undo restores it.

        When *coalesce_key* matches the previous entry within ``coalesce_ms``
        (e.g. rapid arrow-key nudges on the same card), keep the original
        pre-gesture snapshot so a single Undo reverts the whole gesture.
        """
        if self._applying or not isinstance(before_snapshot, dict):
            return False
        ts = time.monotonic() if now is None else float(now)
        if (
            coalesce_key
            and self._undo
            and self._last_coalesce_key == coalesce_key
            and (ts - self._last_ts) <= self._coalesce_s
        ):
            self._last_ts = ts
            self._redo.clear()
            self._redo_sizes.clear()
            return False

        entry = self._clone(before_snapshot)
        entry["_label"] = str(label or "Board edit")
        self._undo.append(entry)
        self._undo_sizes.append(self._estimate_bytes(entry))
        self._redo.clear()
        self._redo_sizes.clear()
        self._trim_stacks(protect="undo")
        self._last_ts = ts
        self._last_coalesce_key = coalesce_key
        return True

    def undo(self, current_snapshot: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Pop the previous snapshot and push *current_snapshot* onto the redo stack."""
        if not self._undo:
            return None
        target = self._undo.pop()
        if self._undo_sizes:
            self._undo_sizes.pop()
        redo_entry = self._clone(current_snapshot)
        redo_entry["_label"] = target.get("_label", "Board edit")
        self._redo.append(redo_entry)
        self._redo_sizes.append(self._estimate_bytes(redo_entry))
        self._trim_stacks(protect="redo")
        self._last_coalesce_key = None
        return target

    def redo(self, current_snapshot: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Pop the next snapshot from redo and push *current_snapshot* onto undo."""
        if not self._redo:
            return None
        target = self._redo.pop()
        if self._redo_sizes:
            self._redo_sizes.pop()
        undo_entry = self._clone(current_snapshot)
        undo_entry["_label"] = target.get("_label", "Board edit")
        self._undo.append(undo_entry)
        self._undo_sizes.append(self._estimate_bytes(undo_entry))
        self._trim_stacks(protect="undo")
        self._last_coalesce_key = None
        return target

    def run_applying(self, fn: Callable[[], Any]) -> Any:
        """Execute *fn* while suppressing recursive history recording."""
        prev = self._applying
        self._applying = True
        try:
            return fn()
        finally:
            self._applying = prev


def capture_board_snapshot(bridge: Any) -> dict[str, Any]:
    """Capture a deep-copied JSON-safe snapshot of the current Board Canvas state."""
    from services import page_state

    charts_raw = list(bridge.get("charts", []) or [])
    charts_snap = []
    for entry in charts_raw:
        if not isinstance(entry, (list, tuple)) or len(entry) < 3:
            continue
        uid, title, model = entry[0], entry[1], entry[2]
        charts_snap.append({
            "uid": uid,
            "title": title,
            "model": copy.deepcopy(model) if isinstance(model, dict) else model,
            "chart_type": bridge.get(f"chart_type_{uid}", ""),
            "chart_meta": copy.deepcopy(bridge.get(f"chart_meta_{uid}", {}) or {}),
        })

    pages_obj = page_state.assemble_from_bridge(bridge.get)
    tile_geom = copy.deepcopy(bridge.get("tile_geometry", {}) or {})
    return {
        "tile_geometry": tile_geom,
        "pages": copy.deepcopy(pages_obj),
        "kpis": copy.deepcopy(bridge.get("kpis", []) or []),
        "slicers": copy.deepcopy(bridge.get("slicers", []) or []),
        "chart_notes": copy.deepcopy(bridge.get("chart_notes", {}) or {}),
        "charts": charts_snap,
    }


def is_geometry_only_delta(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Return True if *a* and *b* differ only in tile_geometry / page_geometry."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    for key in ("kpis", "slicers", "chart_notes"):
        if a.get(key) != b.get(key):
            return False
    a_uids = [c.get("uid") for c in (a.get("charts") or [])]
    b_uids = [c.get("uid") for c in (b.get("charts") or [])]
    if a_uids != b_uids:
        return False
    ap = dict(a.get("pages") or {})
    bp = dict(b.get("pages") or {})
    if ap.get("active") != bp.get("active") or ap.get("pages") != bp.get("pages"):
        return False
    if ap.get("chart_pages") != bp.get("chart_pages"):
        return False
    return True
