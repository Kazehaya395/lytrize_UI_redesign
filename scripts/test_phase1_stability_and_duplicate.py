#!/usr/bin/env python3
"""Phase 1 regression tests: canvas duplicate integrity, multi-page isolation,
cache thread safety, and report_editor / dashboard UI fixes."""

from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "backend"))

import polars as pl
from PySide6.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])

from desktop.pages.dashboard_page import (
    DashboardPage,
    _LIVE_STYLE_IMAGE_KEYS,
    _LIVE_STYLE_KEYS,
)
from modules import echarts_export, report_data, report_editor
from modules.chart_model import make_chart_model
from services import page_state


class _FakeButton:
    def __init__(self, text: str = "Export") -> None:
        self.enabled = False
        self.text = text

    def setEnabled(self, on: bool) -> None:
        self.enabled = bool(on)

    def setText(self, text: str) -> None:
        self.text = text


class _FakeBridge:
    def __init__(self, initial=None) -> None:
        self.d = dict(initial or {})
        self.set_log: list[tuple[str, object]] = []
        self._df = pl.DataFrame({"region": ["N", "S"], "sales": [10, 20]})

    def get(self, key, default=None):
        return self.d.get(key, default)

    def set(self, key, value):
        self.d[key] = value
        self.set_log.append((str(key), value))

    def pop(self, key, default=None):
        return self.d.pop(key, default)

    @property
    def df(self):
        return self._df

    def polars_dataset(self, *, create_if_missing=True):
        return None

    def get_chart_meta(self, uid):
        return dict(self.d.get(f"chart_meta_{uid}", {}) or {})

    def set_chart_meta(self, uid, **kwargs):
        self.d[f"chart_meta_{uid}"] = dict(kwargs)

    def get_note(self, uid):
        return self.d.get(f"chart_note_{uid}", "")

    def set_note(self, uid, note):
        self.d[f"chart_note_{uid}"] = note


class Phase1RegressionTests(unittest.TestCase):
    def test_duplicate_preserves_source_and_clones_deeply(self):
        m1 = make_chart_model(
            uid="c1",
            chart_type="bar",
            title="Sales",
            data={"dimensions": ["region"], "series": [{"id": "s1", "name": "sales", "values": [10, 20]}]},
            recipe={"kind": "sum", "column": "sales", "group_by": "region"},
            display={},
        )
        bridge = _FakeBridge({
            "pages": [{"id": "p1", "name": "Overview"}, {"id": "p2", "name": "Other"}],
            "active_page": "p1",
            "charts": [("c1", "Sales", m1)],
            "chart_pages": {"c1": "p1"},
            "chart_type_c1": "categorical",
            "chart_meta_c1": {"layout": {"title": "Sales"}},
            "chart_note_c1": "note-1",
            "ex_chart_note_styles": {"c1": {"bg": "#111111"}},
            "ex_chart_image_overrides": {"c1": {"image": "data:image/png;base64,AA==", "opacity": 40}},
            "kpis": [{"label": "Total", "value": "30", "sparkline": {"enabled": True}}],
            "slicers": [{"uid": "sl_orig", "column": "region", "widget": "list", "page": "p1", "spec": {"values": ["N"]}}],
            "tile_geometry": {"c1": {"x": 0.0, "y": 80.0, "w": 0.5, "h": 300.0}, "0": {"x": 0.0, "y": 10.0, "w": 0.2, "h": 70.0}},
            "page_geometry": {},
            "page_kpis": {},
            "page_slicers": {},
            "grid_cols_n": 2,
        })

        class _NoCanvas:
            def is_ready(self):
                return False

            def is_available(self):
                return False

        holder = DashboardPage.__new__(DashboardPage)
        holder.bridge = bridge
        holder.report_canvas = _NoCanvas()
        holder._rendered_uids = None
        holder._rendered_fig_sigs = {}
        holder._slicer_geom = {}
        holder._slicer_state_signature = None
        holder._switching_page = False
        holder._regen_calls = 0
        holder._page_state = lambda: page_state.assemble_from_bridge(bridge.get)
        holder._refresh_page_tabs = lambda: None
        holder._refresh_kpis = lambda: None
        holder._refresh_slicer_count = lambda: None
        holder._current_geometry = lambda charts, kpis, cols: ({str(c[0]): {"x": 0.0, "y": 80.0, "w": 0.5, "h": 300.0} for c in charts}, {})
        holder._schedule_regen = lambda continuous=False: setattr(holder, "_regen_calls", holder._regen_calls + 1)

        holder._page_action_duplicate("p1")

        charts = bridge.d["charts"]
        uids = [c[0] for c in charts]
        self.assertIn("c1", uids, "source chart c1 must remain in bridge['charts']")
        self.assertEqual(len(charts), 2)
        clone_uid = next(u for u in uids if u != "c1")
        clone_chart = next(c for c in charts if c[0] == clone_uid)

        # Deep copy checks
        self.assertIsNot(clone_chart[2], m1)
        self.assertEqual(clone_chart[2]["uid"], clone_uid)
        self.assertEqual(m1["uid"], "c1")
        self.assertEqual(bridge.d.get(f"chart_type_{clone_uid}"), "categorical")
        self.assertIn(clone_uid, bridge.d.get("ex_chart_image_overrides", {}))
        self.assertEqual(bridge.d.get(f"chart_note_{clone_uid}"), "note-1")

        # Active switched to copied page and regen scheduled (not no-op)
        new_pid = next(p["id"] for p in bridge.d["pages"] if p["name"] == "Overview copy")
        self.assertEqual(bridge.d["active_page"], new_pid)
        self.assertGreaterEqual(holder._regen_calls, 1)

        # Slicers deep-copied with distinct uid
        orig_slicers = bridge.d["page_slicers"]["p1"]
        copied_slicers = bridge.d["slicers"]
        self.assertEqual(len(orig_slicers), 1)
        self.assertEqual(len(copied_slicers), 1)
        self.assertNotEqual(copied_slicers[0]["uid"], orig_slicers[0]["uid"])
        self.assertEqual(orig_slicers[0]["uid"], "sl_orig")

    def test_snapshot_inputs_skips_pages_payload_and_no_double_count(self):
        bridge = _FakeBridge({
            "pages": [{"id": "p1", "name": "One"}, {"id": "p2", "name": "Two"}],
            "active_page": "p1",
            "charts": [("c1", "A", {"uid": "c1", "data": {}, "recipe": {"kind": "sum", "column": "sales"}})],
            "chart_pages": {"c1": "p1"},
            "kpis": [{"label": "K1"}],
            "slicers": [{"uid": "s1", "column": "region", "widget": "list", "page": "p1"}],
            "page_kpis": {"p1": [{"label": "K1"}], "p2": [{"label": "K2"}]},
            "page_slicers": {"p1": [{"uid": "s1", "column": "region", "widget": "list", "page": "p1"}],
                             "p2": [{"uid": "s2", "column": "region", "widget": "list", "page": "p2"}]},
            "page_geometry": {},
            "tile_geometry": {"__ly_mode__": "free-v2"},
            "grid_cols_n": 2,
        })

        class _Line:
            def __init__(self, t):
                self._t = t
            def text(self):
                return self._t
            def currentText(self):
                return self._t

        holder = DashboardPage.__new__(DashboardPage)
        holder.bridge = bridge
        holder._regen_token = 0
        holder._slicer_geom = {}
        holder._page_state = lambda: page_state.assemble_from_bridge(bridge.get)
        holder._enriched_slicer_defs = lambda s: list(s)
        holder._current_geometry = lambda charts, kpis, cols: ({"c1": {"x": 0.0, "y": 80.0, "w": 0.5, "h": 300.0}}, {"0": {"x": 0.0, "y": 10.0, "w": 0.2, "h": 70.0}})
        holder._persist_geometry = lambda *a, **kw: None
        holder._chart_recipe = lambda uid: None
        holder._export_style_dict = lambda: {}
        holder._timestamp_tile = lambda: None
        holder._pages_payload = lambda *a, **kw: self.fail("_pages_payload must NOT run inside _snapshot_inputs")
        holder.session_name = _Line("Test")
        holder.dash_title = _Line("Title")
        holder.layout_mode = _Line("Portrait")

        snap = holder._snapshot_inputs()
        self.assertIsNone(snap["pages"])
        self.assertEqual(len(snap["payload_kpis"]), 2)
        self.assertEqual(len(snap["payload_slicers"]), 2)

    def test_png_reset_buttons_and_bg_live_keys(self):
        holder = DashboardPage.__new__(DashboardPage)
        holder.btn_export = _FakeButton("Working...")
        holder.btn_export_png = _FakeButton("Rendering...")
        holder._reset_export_buttons()
        self.assertTrue(holder.btn_export.enabled)
        self.assertTrue(holder.btn_export_png.enabled)
        self.assertIn("ex_bg_image", _LIVE_STYLE_KEYS)
        self.assertIn("ex_bg_image", _LIVE_STYLE_IMAGE_KEYS)

    def test_cache_thread_safety(self):
        errors = []
        payload_a = {"columns": ["a"], "rows": [[1, 2, 3]]}
        payload_b = {"columns": ["b"], "rows": [[4, 5, 6]]}

        def worker(idx: int):
            try:
                p = payload_a if idx % 2 == 0 else payload_b
                for i in range(40):
                    report_data._payload_cache_put((p, f"sig{i}"), ("col",), ["a"], p)
                    report_data._payload_cache_get((p, f"sig{i}"), ("col",), ["a"])
                    echarts_export._dumps_payload_cached(p if i % 2 == 0 else {"x": i})
                    echarts_export._get_image_warnings().append(f"w{i}")
                    echarts_export.take_image_warnings()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def test_report_editor_and_live_export_contracts(self):
        js = report_editor.editor_js(mode="free")
        self.assertIn("window.__lytrizeWireSlicers = wireSlicers", js)
        self.assertIn("window.__lyFitRangeDatesResizeBound", js)
        self.assertIn("T00:00:00Z", js)
        self.assertIn("var box = card.querySelector('.slicer')", js)
        self.assertIn("z-index: 950", report_editor.EDITOR_CSS)
        self.assertIn(".timestamp-card[data-uid]", js)
        self.assertIn("el.classList.contains('timestamp-card')", js)
        self.assertIn("if (FREE && drag.mode === 'move')", js)
        self.assertIn("if(window.__lytrizeWireSlicers)window.__lytrizeWireSlicers()", echarts_export._LIVE_UPDATE_JS)
        self.assertIn("if(changedSet.ex_bg_image)", echarts_export._LIVE_STYLE_JS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
