#!/usr/bin/env python3
"""Verification suite for Round 2 UI/UX & Retention Screenshot Fixes:
1. Draft restore retains exact resized card sizes, story cards, styles & df; MainWindow.closeEvent flushes draft.
2. Tidy Layout scopes strictly to active page and places KPIs + Slicers in top band above charts & story cards.
3. Story cards have resize corner handle + grab/edge-resize cursors in QtWebEngine Chromium.
4. SlicerDialog toggle `affect_kpis=False` excludes KPIs in slicer_service, Pushdown & JS live filter.
5. Exported HTML slicer cards render `↺` clear-selection button that resets slicers & restores charts/KPIs in Chromium.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
for p in (str(ROOT), str(BACKEND)):
    if p not in sys.path:
        sys.path.insert(0, p)

import polars as pl
from PySide6.QtCore import QCoreApplication, QEvent, QTimer, QUrl
from PySide6.QtGui import QCloseEvent
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QMainWindow

APP = QApplication.instance() or QApplication([])


def _cleanup_view(view: QWebEngineView) -> None:
    if view is None:
        return
    page = view.page()
    try:
        view.setHtml("<html></html>")
        view.close()
        view.deleteLater()
    except Exception:
        pass
    if page is not None:
        try:
            page.deleteLater()
        except Exception:
            pass
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    APP.processEvents()


def _run_until(pred, timeout_ms: int = 12000) -> bool:
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        APP.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    APP.processEvents()
    return bool(pred())


def _eval_js(view: QWebEngineView, script: str, timeout_ms: int = 4000):
    box: dict = {"done": False, "val": None}
    view.page().runJavaScript(script, lambda res: box.update({"done": True, "val": res}))
    _run_until(lambda: box["done"], timeout_ms=timeout_ms)
    return box["val"]


def _load_file_html(view: QWebEngineView, tmp_dir: Path, name: str, html: str) -> None:
    loaded = {"ok": False}
    view.loadFinished.connect(lambda ok: loaded.update({"ok": bool(ok)}))
    hp = tmp_dir / name
    hp.write_text(html, encoding="utf-8")
    view.load(QUrl.fromLocalFile(str(hp)))
    if not _run_until(lambda: loaded["ok"], timeout_ms=15000):
        raise AssertionError(f"Timed out loading {name}")


class Round2FixesTests(unittest.TestCase):
    def test_1_draft_retention_card_sizes_story_cards_and_close_event(self) -> None:
        from modules import database as db_mod
        from modules.chart_model import make_chart_model
        from services import session_service
        from desktop.session_bridge import SessionBridge
        from desktop.pages.dashboard_page import DashboardPage
        from desktop.main_window import MainWindow

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            orig_db_path = db_mod.DB_PATH
            db_file = tmp_path / "test_lytrize.db"
            db_mod.DB_PATH = str(db_file)
            try:
                db_mod.init_db()
                user = db_mod.get_or_create_guest_user()
                uid = user["id"] if isinstance(user, dict) else user
                mgr = session_service.SessionManager()
                mgr.df_cache_path = lambda u: tmp_path / f"df_{u}.parquet"
                bridge = SessionBridge(mgr)
                bridge.set("user_id", uid)
                bridge.set("page", "dashboard")
                bridge.set("file_name", "sales.csv")
                bridge.set("dashboard_title", "Exec Board")
                bridge.set("ex_chart_h", 410)
                bridge.set("ex_preset", "midnight")
                bridge.df = pl.DataFrame({"cat": ["A", "B", "A"], "amt": [10.0, 20.0, 30.0]})
                model = make_chart_model(
                    uid="c_1", chart_type="categorical", title="Sum Amt",
                    data={"dimensions": ["cat"], "series": [{"id": "s0", "name": "amt", "type": "bar", "values": [["A", 40], ["B", 20]]}]},
                    recipe={"chart_type": "categorical", "config": {"x": ["cat"], "y": ["amt"], "agg": "sum"}},
                )
                bridge.set("charts", [("c_1", "Sum Amt", model)])
                bridge.set("kpis", [{"label": "Total", "col": "amt", "kpi_key": "sum", "value": "60"}])
                bridge.set("story_cards", [{"uid": "card_story1", "title": "Highlight", "body": "Q4 up 20%"}])
                slicer = {
                    "uid": "s_1", "column": "cat", "kind": "in", "widget": "list",
                    "scope": "report", "affect_kpis": False,
                    "spec": {"kind": "in", "column": "cat", "values": []},
                }
                bridge.set("slicers", [slicer])
                resized_geom = {
                    "__mode__": "free",
                    "__title__": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 44.0},
                    "__timestamp__": {"x": 0.7, "y": 10.0, "w": 0.28, "h": 34.0},
                    "0": {"x": 0.0, "y": 60.0, "w": 0.25, "h": 92.0},
                    "slicer:0": {"x": 0.27, "y": 60.0, "w": 0.28, "h": 188.0},
                    "c_1": {"x": 0.0, "y": 270.0, "w": 0.63, "h": 410.0},
                    "card_story1": {"x": 0.65, "y": 270.0, "w": 0.35, "h": 255.0},
                }
                bridge.set("tile_geometry", resized_geom)

                # Verify _prune_geometry keeps story cards & timestamp
                dp = DashboardPage.__new__(DashboardPage)
                dp.bridge = bridge
                dp._prune_geometry(["c_1"])
                pruned = bridge.get("tile_geometry", {})
                self.assertIn("card_story1", pruned)
                self.assertIn("__timestamp__", pruned)
                self.assertEqual(pruned["card_story1"]["h"], 255.0)
                self.assertEqual(pruned["c_1"]["w"], 0.63)

                # Simulate MainWindow.closeEvent flushing resized geometry synchronously
                mw = QMainWindow.__new__(MainWindow)
                QMainWindow.__init__(mw)
                mw.bridge = bridge
                mw._auto_save_timer = QTimer(mw)
                mw._auto_save_timer.start(120000)
                mw.dashboard_page = dp
                dp._draft_save_timer = QTimer(mw)
                mw.closeEvent(QCloseEvent())

                # Fresh manager + bridge simulating relaunch
                mgr2 = session_service.SessionManager()
                mgr2.df_cache_path = lambda u: tmp_path / f"df_{u}.parquet"
                bridge2 = SessionBridge(mgr2)
                bridge2.set("user_id", uid)
                ok = bridge2.restore_draft()
                self.assertTrue(ok)
                self.assertIsNotNone(bridge2.df)
                self.assertEqual(bridge2.df.shape, (3, 2))
                restored_g = bridge2.get("tile_geometry", {})
                self.assertEqual(restored_g.get("__mode__"), "free")
                self.assertAlmostEqual(restored_g["c_1"]["w"], 0.63)
                self.assertAlmostEqual(restored_g["c_1"]["h"], 410.0)
                self.assertAlmostEqual(restored_g["card_story1"]["h"], 255.0)
                self.assertAlmostEqual(restored_g["0"]["h"], 92.0)
                self.assertAlmostEqual(restored_g["slicer:0"]["h"], 188.0)
                self.assertEqual(len(bridge2.get("story_cards", [])), 1)
                self.assertEqual(bridge2.get("ex_chart_h"), 410)
                self.assertEqual(bridge2.get("ex_preset"), "midnight")
                self.assertFalse(bridge2.get("slicers", [{}])[0].get("affect_kpis", True))
                mw.deleteLater()
            finally:
                db_mod.DB_PATH = orig_db_path

    def test_2_tidy_layout_scoped_to_active_page_kpis_and_slicers_on_top(self) -> None:
        from desktop.pages.dashboard_page import DashboardPage
        from desktop.widgets import tile_geometry

        class _DummyBridge:
            def __init__(self, data: dict):
                self._d = data

            def get(self, k, default=None):
                return self._d.get(k, default)

            def set(self, k, v):
                self._d[k] = v

        other_page_geom = {
            "__mode__": "free",
            "c_p2": {"x": 0.15, "y": 210.0, "w": 0.72, "h": 340.0},
        }
        data = {
            "pages": [{"id": "overview", "name": "Overview"}, {"id": "p2", "name": "Page 2"}],
            "active_page": "overview",
            "chart_pages": {"c_p1": "overview", "c_p2": "p2"},
            "page_geometry": {"overview": {}, "p2": dict(other_page_geom)},
            "charts": [("c_p1", "Chart 1", {}), ("c_p2", "Chart 2", {})],
            "kpis": [{"label": "K1"}],
            "slicers": [{"uid": "s_0", "column": "cat", "widget": "dropdown"}],
            "story_cards": [{"uid": "card_s1", "title": "Note"}],
            "grid_cols_n": 2,
            "ex_gap": "medium",
            "ex_title_size": 22,
            "ex_timestamp": False,
            # Intentionally tangled: chart ABOVE KPI and Slicer!
            "tile_geometry": {
                "__mode__": "free",
                "__title__": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 42.0},
                "c_p1": {"x": 0.0, "y": 60.0, "w": 0.48, "h": 333.0},
                "0": {"x": 0.0, "y": 460.0, "w": 0.25, "h": 88.0},
                "slicer:0": {"x": 0.3, "y": 560.0, "w": 0.26, "h": 112.0},
                "card_s1": {"x": 0.5, "y": 20.0, "w": 0.44, "h": 215.0},
            },
        }
        dp = DashboardPage.__new__(DashboardPage)
        dp.bridge = _DummyBridge(data)
        dp._slicer_geom = {"0": {"x": 0.3, "y": 560.0, "w": 0.26, "h": 112.0}, "5": {"x": 0.0, "y": 10.0, "w": 0.3, "h": 90.0}}
        dp._schedule_regen = lambda **kw: None
        dp._schedule_draft_save = lambda: None

        dp._on_tidy_layout()

        geom = data["tile_geometry"]
        self.assertGreater(geom["0"]["y"], geom["__title__"]["y"])
        self.assertLess(geom["0"]["y"], geom["c_p1"]["y"])
        self.assertLess(geom["slicer:0"]["y"], geom["c_p1"]["y"])
        self.assertLess(geom["slicer:0"]["y"], geom["card_s1"]["y"])
        self.assertAlmostEqual(geom["c_p1"]["w"], 0.48)
        self.assertAlmostEqual(geom["c_p1"]["h"], 333.0)
        self.assertAlmostEqual(geom["card_s1"]["h"], 215.0)
        rects = {k: v for k, v in geom.items() if isinstance(v, dict)}
        self.assertEqual(tile_geometry.overlaps(rects), [])
        self.assertNotIn("slicer:5", geom)
        self.assertEqual(data["page_geometry"]["p2"], other_page_geom)

    def test_3_story_card_resize_handler_and_cursors_in_chromium(self) -> None:
        from services.export_service import build_export_report
        from modules.report_editor import EDITOR_CSS

        self.assertIn(".ly-editing.ly-free .story-card", EDITOR_CSS)
        self.assertIn(".ly-resize-se", EDITOR_CSS)

        html, _ = build_export_report(
            charts=[],
            session_name="Story Cursor Test",
            state={},
            editor=True,
            story_cards=[{
                "uid": "card_story_cur",
                "title": "Story Heading",
                "body": "Body copy",
            }],
            tile_geometry={
                "__mode__": "free",
                "card_story_cur": {"x": 0.1, "y": 60.0, "w": 0.4, "h": 200.0},
            },
        )
        view = QWebEngineView()
        try:
            view.resize(1200, 800)
            view.show()
            with tempfile.TemporaryDirectory(prefix="ly_cur_") as td:
                _load_file_html(view, Path(td), "story.html", html)
                ok = _run_until(
                    lambda: bool(_eval_js(view, "Boolean(document.querySelector('.story-card[data-uid=\"card_story_cur\"] .ly-resize-se'))")),
                    timeout_ms=6000,
                )
                self.assertTrue(ok)
                raw = _eval_js(view, r"""
                  (function () {
                    var card = document.querySelector('.story-card[data-uid="card_story_cur"]');
                    var se = card.querySelector('.ly-resize-se');
                    var r = card.getBoundingClientRect();
                    var bodyCur = getComputedStyle(card).cursor;
                    card.dispatchEvent(new PointerEvent('pointermove', {
                      bubbles: true, clientX: r.right - 2, clientY: r.bottom - 2
                    }));
                    var cornerCur = card.style.cursor;
                    card.dispatchEvent(new PointerEvent('pointermove', {
                      bubbles: true, clientX: r.right - 2, clientY: r.top + r.height / 2
                    }));
                    var rightCur = card.style.cursor;
                    card.dispatchEvent(new PointerEvent('pointermove', {
                      bubbles: true, clientX: r.left + r.width / 2, clientY: r.bottom - 2
                    }));
                    var bottomCur = card.style.cursor;
                    return JSON.stringify({
                      hasHandle: !!se, bodyCur: bodyCur, cornerCur: cornerCur,
                      rightCur: rightCur, bottomCur: bottomCur
                    });
                  })();
                """)
                res = json.loads(raw)
                self.assertTrue(res["hasHandle"])
                self.assertEqual(res["bodyCur"], "grab")
                self.assertEqual(res["cornerCur"], "nwse-resize")
                self.assertEqual(res["rightCur"], "ew-resize")
                self.assertEqual(res["bottomCur"], "ns-resize")
        finally:
            _cleanup_view(view)

    def test_4_and_5_kpi_exclusion_toggle_and_export_clear_button(self) -> None:
        import pandas as pd
        from desktop.widgets.slicer_dialog import SlicerDialog
        from desktop.workers import SlicerPushdownWorker
        from services import slicer_service, polars_chart_service as pcs
        from services.polars_engine import PolarsDataset
        from services.export_service import build_export_report

        pdf = pd.DataFrame({
            "city": ["Austin", "Boston", "Austin", "Boston"],
            "category": ["Tech", "Food", "Tech", "Food"],
            "amt": [100.0, 50.0, 200.0, 150.0],
        })
        dlg = SlicerDialog(pdf)
        self.assertFalse(dlg.chk_exclude_kpis.isChecked())
        self.assertTrue(dlg.result_slicer()["affect_kpis"])
        dlg.chk_exclude_kpis.setChecked(True)
        built = dlg.result_slicer()
        self.assertFalse(built["affect_kpis"])

        s_excl = {
            "uid": "s_excl", "column": "city", "kind": "in", "widget": "list",
            "scope": "report", "affect_kpis": False, "label": "City",
            "spec": {"kind": "in", "column": "city", "values": ["Austin"]},
        }
        s_incl = {
            "uid": "s_incl", "column": "category", "kind": "in", "widget": "dropdown",
            "scope": "report", "affect_kpis": True, "label": "Category",
            "spec": {"kind": "in", "column": "category", "values": ["Food"]},
        }
        kpi_list = slicer_service.slicers_for_kpi([s_excl, s_incl])
        self.assertEqual([s["uid"] for s in kpi_list], ["s_incl"])

        df = pl.from_pandas(pdf)
        ds = PolarsDataset.from_polars(df, source="test", revision="r2")
        c_bar = pcs.build_categorical_charts(ds, {"x_cols": ["city"], "y_cols": ["amt"], "agg": "Sum"})[0]
        uid = c_bar["uid"]
        charts = [(uid, c_bar["title"], c_bar)]
        recipes = {uid: {"uid": uid, "chart_type": "categorical", "config": {"x": ["city"], "y": ["amt"], "agg": "Sum"}}}
        kpis = [{
            "index": "0", "label": "TOTAL AMT", "col": "amt",
            "kpi_key": "sum", "kpi_type": "sum", "value": "500",
            "_recipe": {"col": "amt", "agg": "sum", "kpi_key": "sum", "kpi_type": "sum"},
        }]

        # Verify SlicerPushdownWorker respects affect_kpis=False
        spw = SlicerPushdownWorker(
            1, charts=charts, recipes=recipes, meta_map={uid: recipes[uid]},
            notes={}, kpis=kpis, slicers=[s_excl], polars_dataset=ds, df=df, total_rows=4,
        )
        push_out = {}
        spw.ready.connect(lambda _t, d: push_out.update(d))
        spw.run()
        self.assertEqual(push_out["selected"], 2)
        self.assertEqual(str(push_out["kpis"][0]["value"]).replace(",", ""), "500")

        s_excl_init = dict(s_excl, spec={"kind": "in", "column": "city", "values": [], "options": ["Austin", "Boston"]})
        s_incl_init = dict(s_incl, spec={"kind": "in", "column": "category", "values": [], "options": ["Tech", "Food"]})
        payload = {
            "columns": ["city", "category", "amt"],
            "rows": [["Austin", "Boston", "Austin", "Boston"], ["Tech", "Food", "Tech", "Food"], [100.0, 50.0, 200.0, 150.0]],
            "total_rows": 4,
            "dtypes": {"city": "string", "category": "string", "amt": "float64"},
        }
        html, _ = build_export_report(
            charts=charts,
            session_name="Export Slicer Test",
            state={},
            kpis=kpis,
            slicers=[s_excl_init, s_incl_init],
            slicer_values={"s_excl": ["Austin", "Boston"], "s_incl": ["Tech", "Food"]},
            report_payload=payload,
            report_specs=recipes,
            editor=False,
        )
        self.assertIn('class="slicer-clear"', html)
        self.assertIn('data-ly-role="clear"', html)

        view = QWebEngineView()
        try:
            view.resize(1280, 800)
            view.show()
            with tempfile.TemporaryDirectory(prefix="ly_clr_") as td:
                _load_file_html(view, Path(td), "report.html", html)
                ready = _run_until(
                    lambda: "4 / 4" in str(_eval_js(view, "(document.getElementById('ly-live-banner')||{}).textContent||''")),
                    timeout_ms=8000,
                )
                self.assertTrue(ready)

                # 1) Filter City='Austin' (affect_kpis=False) -> 2 / 4 rows, KPI remains 500!
                _eval_js(view, r"""
                  var cb = document.querySelector('input[type="checkbox"][data-ly-uid="s_excl"][value="Austin"]');
                  cb.checked = true;
                  cb.dispatchEvent(new Event('change', {bubbles: true}));
                """)
                ok_excl = _run_until(
                    lambda: "2 / 4" in str(_eval_js(view, "(document.getElementById('ly-live-banner')||{}).textContent||''")),
                    timeout_ms=6000,
                )
                self.assertTrue(ok_excl)
                kpi_after_excl = str(_eval_js(view, "document.querySelector('[data-ly-kpi=\"0\"] .kpi-value').textContent") or "").strip()
                self.assertEqual(kpi_after_excl, "500")

                # 2) Click Clear Selection (`↺`) on City -> back to 4 / 4 rows & unchecked!
                _eval_js(view, "document.querySelector('button.slicer-clear[data-ly-clear-uid=\"s_excl\"]').click();")
                ok_clr1 = _run_until(
                    lambda: "4 / 4" in str(_eval_js(view, "(document.getElementById('ly-live-banner')||{}).textContent||''")),
                    timeout_ms=6000,
                )
                self.assertTrue(ok_clr1)
                self.assertFalse(bool(_eval_js(view, "document.querySelector('input[type=\"checkbox\"][data-ly-uid=\"s_excl\"][value=\"Austin\"]').checked")))

                # 3) Filter Category='Food' (affect_kpis=True) -> 2 / 4 rows AND KPI updates to 200!
                _eval_js(view, r"""
                  var sel = document.querySelector('select[data-ly-uid="s_incl"]');
                  sel.value = 'Food';
                  sel.dispatchEvent(new Event('change', {bubbles: true}));
                """)
                ok_incl = _run_until(
                    lambda: "2 / 4" in str(_eval_js(view, "(document.getElementById('ly-live-banner')||{}).textContent||''"))
                    and "200" in str(_eval_js(view, "document.querySelector('[data-ly-kpi=\"0\"] .kpi-value').textContent||''")),
                    timeout_ms=6000,
                )
                self.assertTrue(ok_incl)

                # 4) Click Clear Selection (`↺`) on Category -> restores KPI back to 500!
                _eval_js(view, "document.querySelector('button.slicer-clear[data-ly-clear-uid=\"s_incl\"]').click();")
                ok_restored = _run_until(
                    lambda: "4 / 4" in str(_eval_js(view, "(document.getElementById('ly-live-banner')||{}).textContent||''"))
                    and "500" in str(_eval_js(view, "document.querySelector('[data-ly-kpi=\"0\"] .kpi-value').textContent||''")),
                    timeout_ms=6000,
                )
                self.assertTrue(ok_restored)
        finally:
            _cleanup_view(view)


if __name__ == "__main__":
    unittest.main(verbosity=2)
