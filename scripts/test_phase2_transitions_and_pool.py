#!/usr/bin/env python3
"""Phase 2 verification: ECharts transition config, O(N) category dedup,
partial updates without notMerge, targeted payload scans, and AnalysisPage WebEngine pooling."""

from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "backend"))

from PySide6.QtCore import QEvent, QEventLoop, QTimer, QUrl
from PySide6.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])

from desktop.pages.analysis_page import AnalysisPage
from desktop.widgets.chart_card import ChartCard
from desktop.widgets.echarts_web_view import _HOST_HTML
from modules import echarts_export, report_editor
from modules.chart_model import make_chart_model


def _eval_js_in_webengine(html: str, js: str, timeout_ms: int = 8000):
    from PySide6.QtWebEngineWidgets import QWebEngineView

    view = QWebEngineView()
    asset_dir = (REPO / "backend" / "assets" / "echarts").resolve()
    result_box = {"done": False, "val": None}
    loop = QEventLoop()

    def on_js(val):
        result_box["val"] = val
        result_box["done"] = True
        loop.quit()

    def on_load(ok):
        view.page().runJavaScript(js, on_js)

    view.loadFinished.connect(on_load)
    base = QUrl.fromLocalFile(str(asset_dir) + "/")
    view.setHtml(html, base)
    QTimer.singleShot(timeout_ms, loop.quit)
    loop.exec()
    page = view.page()
    view.close()
    view.deleteLater()
    if page is not None:
        page.deleteLater()
    APP.processEvents()
    APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    APP.processEvents()
    return result_box["done"], result_box["val"]


class Phase2Tests(unittest.TestCase):
    def test_adapter_transitions_and_o1_category_bench_in_chromium(self):
        html = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<script src='echarts.min.js'></script>"
            "<script src='lytrize_adapter.js'></script>"
            "</head><body><div id='c' style='width:900px;height:500px'></div></body></html>"
        )
        # Verify animation properties across chart types + benchmark 30,000 categories
        bar_model = make_chart_model(
            uid="m_bar",
            chart_type="categorical",
            title="Sales",
            data={"dimensions": ["cat"], "series": [{"id": "s1", "name": "Revenue", "values": [["A", 10], ["B", 20]]}]},
            recipe={"kind": "sum", "column": "sales"},
            display={"animation_duration_update": 380},
        )
        pie_model = make_chart_model(
            uid="m_pie",
            chart_type="pie_chart",
            title="Share",
            data={"dimensions": ["cat"], "series": [{"id": "s1", "name": "Share", "values": [["A", 10], ["B", 20]]}]},
            recipe={"kind": "sum", "column": "sales"},
            display={},
        )
        scatter_model = make_chart_model(
            uid="m_scat",
            chart_type="scatter_plot",
            title="XY",
            data={"dimensions": ["x", "y"], "series": [{"id": "s1", "name": "Pts", "values": [[1, 2], [3, 4]]}]},
            recipe={"kind": "scatter"},
            display={},
        )
        off_model = make_chart_model(
            uid="m_off",
            chart_type="categorical",
            title="Static",
            data={"dimensions": ["cat"], "series": [{"id": "s1", "name": "R", "values": [["A", 1]]}]},
            recipe={},
            display={"animation": False},
        )
        big_ts = make_chart_model(
            uid="m_big_ts",
            chart_type="time_series",
            title="Big TS",
            data={"dimensions": ["dt"], "series": [{"id": "s1", "name": "V", "values": [[f"2026-01-{i:05d}", i % 100] for i in range(30000)]}]},
            recipe={},
            display={},
        )

        payload_js = json.dumps({
            "bar": bar_model,
            "pie": pie_model,
            "scatter": scatter_model,
            "off": off_model,
            "big_ts": big_ts,
        })
        js = f"""
        (function() {{
          try {{
            var models = {payload_js};
            var host = document.getElementById('c');
            var oBar = window.LytrizeEChartsAdapter.buildOption(models.bar, 900, 500, host);
            var oPie = window.LytrizeEChartsAdapter.buildOption(models.pie, 900, 500, host);
            var oScat = window.LytrizeEChartsAdapter.buildOption(models.scatter, 900, 500, host);
            var oOff = window.LytrizeEChartsAdapter.buildOption(models.off, 900, 500, host);
            var t0 = performance.now();
            var oBig = window.LytrizeEChartsAdapter.buildOption(models.big_ts, 900, 500, host);
            var elapsed = performance.now() - t0;
            return JSON.stringify({{
              ok: true,
              barAnim: oBar.animation,
              barDurUp: oBar.animationDurationUpdate,
              barEaseUp: oBar.animationEasingUpdate,
              barThresh: oBar.animationThreshold,
              barUni: oBar.series[0].universalTransition,
              pieUni: oPie.series[0].universalTransition,
              scatUni: oScat.series[0].universalTransition,
              offAnim: oOff.animation,
              offDurUp: oOff.animationDurationUpdate,
              bigCats: oBig.xAxis.data.length,
              bigMs: elapsed
            }});
          }} catch (e) {{
            return JSON.stringify({{ ok: false, error: String(e && e.stack || e) }});
          }}
        }})()
        """
        ok, raw = _eval_js_in_webengine(html, js)
        self.assertTrue(ok, "WebEngine adapter eval timed out")
        res = json.loads(raw) if isinstance(raw, str) else raw
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res["barAnim"])
        self.assertEqual(res["barDurUp"], 380)
        self.assertEqual(res["barEaseUp"], "cubicInOut")
        self.assertEqual(res["barThresh"], 2500)
        self.assertTrue(res["barUni"])
        self.assertTrue(res["pieUni"])
        self.assertTrue(res["scatUni"])
        self.assertFalse(res["offAnim"])
        self.assertEqual(res["offDurUp"], 0)
        self.assertEqual(res["bigCats"], 30000)
        self.assertLess(res["bigMs"], 800, f"30k category dedup too slow: {res['bigMs']}ms")

    def test_runtime_update_contracts_and_targeted_payload_scan(self):
        self.assertIn("window.__lytrizeApplyModel(key,model)", echarts_export._LIVE_UPDATE_JS)
        self.assertNotIn("setOption(window.LytrizeEChartsAdapter.buildOption(model,root.clientWidth||600,root.clientHeight||320,root),{notMerge:true", echarts_export._LIVE_UPDATE_JS)
        self.assertIn("replaceMerge:['series'],lazyUpdate:true", echarts_export._CHART_RUNTIME_JS)
        self.assertIn("replaceMerge:['series'],lazyUpdate:true", _HOST_HTML)
        self.assertIn("__lytrizeSyncSelectionIfActive", report_editor.injection_js([]))
        self.assertIn("__lytrizeSyncSelectionIfActive", report_editor.update_charts_js([]))

        # When columns=set() (board has no slicers), _payload_temporal_bounds & _payload_distinct_values skip full row loops
        big_payload = {"columns": ["dt", "cat"], "rows": [[f"2026-01-01" for _ in range(50000)], [str(i) for i in range(50000)]]}
        t0 = time.perf_counter()
        self.assertEqual(echarts_export._payload_temporal_bounds(big_payload, columns=set()), {})
        self.assertEqual(echarts_export._payload_distinct_values(big_payload, columns=set()), {})
        self.assertLess(time.perf_counter() - t0, 0.01)

    def test_chart_card_dispose_and_analysis_page_mru_eviction(self):
        class _FakeView:
            def __init__(self, card_id):
                self.card_id = card_id
                self.cleared = False
                self.deleted = False

            def clear(self):
                self.cleared = True

            def deleteLater(self):
                self.deleted = True

            def close(self):
                pass

        class _FakeCard:
            def __init__(self, uid):
                self.uid = uid
                self.plot_view = _FakeView(uid)
                self.disposed_count = 0

            def dispose_webview(self):
                self.disposed_count += 1
                if self.plot_view is not None:
                    self.plot_view.clear()
                    self.plot_view.deleteLater()
                    self.plot_view = None

        holder = AnalysisPage.__new__(AnalysisPage)
        holder._chart_cards = {f"c{i}": _FakeCard(f"c{i}") for i in range(6)}
        holder._tab_order = ["c5"]
        holder._mru_web_uids = ["c0", "c1", "c2", "c3", "c4", "c5"]
        holder._prune_hidden_webviews(keep_uid="c5", max_alive=4)

        alive = [u for u, c in holder._chart_cards.items() if c.plot_view is not None]
        self.assertEqual(len(alive), 4)
        self.assertIn("c5", alive)
        self.assertIsNone(holder._chart_cards["c0"].plot_view)
        self.assertIsNone(holder._chart_cards["c1"].plot_view)

        # Also test real ChartCard.dispose_webview() + refresh_view() round-trip
        m = make_chart_model(
            uid="cc1",
            chart_type="categorical",
            title="Test",
            data={"dimensions": ["a"], "series": [{"id": "s1", "name": "v", "values": [["x", 1]]}]},
            recipe={},
            display={},
        )
        card = ChartCard("cc1", "Test", m, "categorical", {}, chart_model=m)
        self.assertIsNotNone(card.plot_view)
        card.dispose_webview()
        self.assertIsNone(card.plot_view)
        self.assertFalse(card._rendered_once)
        card.refresh_view()
        self.assertIsNotNone(card.plot_view)
        self.assertTrue(card._rendered_once)
        card.dispose_webview()
        card.deleteLater()
        APP.processEvents()
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        APP.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
