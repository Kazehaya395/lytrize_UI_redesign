#!/usr/bin/env python3
"""Verify screenshot bug fixes (pushdown slicer 0-slicer start + empty filter state +
non-overlapping slicer placement & no background flash) and Standalone Story / Visual Cards.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "backend")):
    if p not in sys.path:
        sys.path.insert(0, p)

import polars as pl
from PySide6.QtCore import QCoreApplication, QEvent, QUrl
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QMessageBox

APP = QApplication.instance() or QApplication([])


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _run_until(pred, timeout_ms: int = 12000) -> bool:
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        APP.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    APP.processEvents()
    return bool(pred())


def _cleanup_view(view) -> None:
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


def test_pushdown_slicer_fixes_and_dom() -> None:
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from desktop.workers import ReportInputsWorker, SlicerPushdownWorker
    from services import polars_chart_service as pcs
    from services.export_service import build_export_report
    from services.polars_engine import PolarsDataset
    from services.slicer_service import apply_selection, make_slicer

    n = 60_000
    cities = ["Phoenix", "Austin", "Denver", "Seattle"]
    cats = ["grocery_pos", "shopping_pos", "kids_pets", "shopping_net", "travel", "home"]
    df = pl.DataFrame({
        "category": [cats[i % len(cats)] for i in range(n)],
        "city": [cities[i % len(cities)] for i in range(n)],
        "trans_date_trans_time": [
            (datetime(2019, 1, 1) + timedelta(days=i % 400)).strftime("%Y-%m-%d %H:%M:%S")
            for i in range(n)
        ],
        "amt": [10.0 + float(i % 100) for i in range(n)],
        "is_fraud": [1 if i % 8 == 0 else 0 for i in range(n)],
    })
    ds = PolarsDataset.from_polars(df, source="fraud", revision="fraud-fix")
    c_bar = pcs.build_categorical_charts(ds, {"x_cols": ["category"], "y_cols": ["amt"], "agg": "Mean"})[0]
    c_pie = pcs.build_pie_chart(ds, {"x": "category", "y": "amt", "agg": "Sum"})
    charts = [(c_bar["uid"], c_bar["title"], c_bar), (c_pie["uid"], c_pie["title"], c_pie)]
    recipes = {
        c_bar["uid"]: {
            "uid": c_bar["uid"],
            "chart_type": "categorical",
            "config": {"x": ["category"], "y": ["amt"], "agg": "Mean"},
        },
        c_pie["uid"]: {
            "uid": c_pie["uid"],
            "chart_type": "pie_chart",
            "config": {"x": ["category"], "y": ["amt"], "agg": "Sum"},
        },
    }
    kpis = [{
        "label": "TOTAL IS_FRAUD",
        "value": "7,500",
        "prefix": "",
        "suffix": "",
        "_recipe": {"col": "is_fraud", "agg": "sum", "label": "TOTAL IS_FRAUD"},
    }]

    # 1. Start with ZERO slicers under pushdown_mode=True -> HTML must STILL carry pushdown runtime
    riw0 = ReportInputsWorker(
        1,
        {
            "charts": charts,
            "kpis": kpis,
            "slicers": [],
            "recipes": recipes,
            "polars_dataset": ds,
            "df": df,
            "pushdown_mode": True,
            "row_count": n,
        },
    )
    p0 = {}
    riw0.ready.connect(lambda _t, d: p0.update(d))
    riw0.run()
    assert_true(p0["report_payload"].get("pushdown") is True, "Expected pushdown payload")
    html0, _ = build_export_report(
        p0["export_charts"], "fraud", {},
        kpis=p0["kpis"], slicers=[], report_payload=p0["report_payload"], editor=True,
    )
    assert_true("window.__lytrizeApplyPushdown" in html0,
                "0-slicer HTML in pushdown_mode MUST still embed _LIVE_UPDATE_JS & __lytrizeApplyPushdown!")

    # 2. Apply all 3 slicers (dropdown city, list category, date range) & verify charts + KPI recompute
    s1 = apply_selection(make_slicer("city", widget_kind="dropdown", scope="report", label="ff"), "values", ["Phoenix"])
    s2 = apply_selection(make_slicer("category", widget_kind="list", scope="report", label="wee"), "value", ["shopping_pos", "kids_pets"])
    s3 = make_slicer("trans_date_trans_time", widget_kind="slider", scope="report", label="dr")
    s3["spec"]["bounds_kind"] = "datetime"
    s3 = apply_selection(apply_selection(s3, "low", "2019-06-01 00:00:00"), "high", "2019-12-31 00:00:00")

    spw = SlicerPushdownWorker(
        2,
        charts=charts, recipes=recipes,
        meta_map={u: c["recipe"] for u, _, c in charts},
        notes={}, kpis=kpis, slicers=[s1, s2, s3],
        polars_dataset=ds, df=df, total_rows=n,
    )
    out = {}
    spw.ready.connect(lambda _t, d: out.update(d))
    spw.run()
    assert_true(0 < out["selected"] < n, f"Expected filtered subset, got {out['selected']} / {n}")
    assert_true(out["kpis"][0]["value"] != "7,500", f"KPI did not recompute: {out['kpis']}")
    bar_cats = [pt[0] for pt in out["chartsByUid"][c_bar["uid"]]["data"]["series"][0]["values"]]
    assert_true(set(bar_cats) <= {"shopping_pos", "kids_pets"}, f"Bar chart ignored slicer: {bar_cats}")

    # 3. Verify empty filter produces honest empty-state chart instead of stale unfiltered data
    s_empty = apply_selection(make_slicer("city", widget_kind="dropdown", scope="report"), "values", ["__NON_EXISTENT__"])
    spw_empty = SlicerPushdownWorker(
        3,
        charts=charts, recipes=recipes,
        meta_map={u: c["recipe"] for u, _, c in charts},
        notes={}, kpis=kpis, slicers=[s_empty],
        polars_dataset=ds, df=df, total_rows=n,
    )
    out_empty = {}
    spw_empty.ready.connect(lambda _t, d: out_empty.update(d))
    spw_empty.run()
    assert_true(out_empty["selected"] == 0, f"Expected 0 selected rows, got {out_empty['selected']}")
    bar_empty = out_empty["chartsByUid"][c_bar["uid"]]
    assert_true(bar_empty["data"]["series"] == [] and bar_empty["display"].get("empty_message"),
                f"Expected empty-state figure instead of stale chart: {bar_empty}")

    # 4. Verify live DOM update in QtWebEngineView from 0-slicer HTML after adding slicers + applying pushdown
    view = QWebEngineView()
    view.resize(1200, 820)
    view.show()
    loaded = {"ok": False}
    view.loadFinished.connect(lambda ok: loaded.update({"ok": bool(ok)}))
    with tempfile.TemporaryDirectory(prefix="ly_p_fix_") as td:
        hp = Path(td) / "board.html"
        hp.write_text(html0, encoding="utf-8")
        view.load(QUrl.fromLocalFile(str(hp)))
        assert_true(_run_until(lambda: loaded["ok"], timeout_ms=15000), "Board load timeout")

        res_box = {}
        view.page().runJavaScript(
            f"""
            (function(){{
              var ok = window.__lytrizeApplyPushdown({json.dumps(out, default=str)});
              return JSON.stringify({{ok: ok}});
            }})()
            """,
            lambda v: res_box.update({"v": v}),
        )
        assert_true(_run_until(lambda: "v" in res_box), "applyPushdown timeout")
        _run_until(lambda: False, timeout_ms=250)
        dom_box = {}
        view.page().runJavaScript(
            """
            (function(){
              var kpi = document.querySelector('.kpi-value');
              return JSON.stringify({kpi: kpi ? kpi.textContent : ''});
            })()
            """,
            lambda v: dom_box.update({"v": v}),
        )
        assert_true(_run_until(lambda: "v" in dom_box), "DOM check timeout")
        _cleanup_view(view)
    dval = json.loads(dom_box["v"])
    assert_true(dval["kpi"] == out["kpis"][0]["value"], f"DOM KPI mismatch: {dval} vs {out['kpis'][0]}")
    print(f"[PASS] Pushdown slicer fix: 0-slicer init + 3-slicer filter (rows={out['selected']}, kpi={dval['kpi']}) + empty state OK")


def test_new_slicer_no_overlap_and_pre_append_coords() -> None:
    from desktop.pages.dashboard_page import DashboardPage
    from desktop.session_bridge import SessionBridge
    from modules import report_editor
    from modules.canvas_geometry import overlaps

    # Verify syncSlicers applies left/top/zIndex BEFORE host.appendChild(card)
    editor_src = report_editor.editor_js(mode="free")
    sync_slice = editor_src.split("function syncSlicers", 1)[1].split("function wireSlicers", 1)[0]
    assert_true(
        sync_slice.index("card.style.left") < sync_slice.index("host.appendChild(card)"),
        "syncSlicers must set left/top/zIndex BEFORE host.appendChild(card) to avoid background flash",
    )

    bridge = SessionBridge()
    page = DashboardPage.__new__(DashboardPage)
    page.bridge = bridge
    page._slicer_geom = {}
    charts = [("c1", "Chart 1", {}), ("c2", "Chart 2", {})]
    kpis = [{"label": "K1", "value": "10"}]
    slicers = [
        {"uid": "s0", "column": "city", "widget": "dropdown", "label": "ff"},
        {"uid": "s1", "column": "dt", "widget": "slider", "label": "dr"},
        {"uid": "s2", "column": "category", "widget": "list", "label": "wee"},
    ]
    bridge.set("tile_geometry", {
        "__mode__": "free",
        "__title__": {"x": 0.0, "y": 8.0, "w": 0.98, "h": 36.0},
        "c1": {"x": 0.0, "y": 54.0, "w": 0.56, "h": 360.0},
        "c2": {"x": 0.0, "y": 430.0, "w": 0.56, "h": 360.0},
        "0": {"x": 0.58, "y": 54.0, "w": 0.22, "h": 84.0},
        "slicer:0": {"x": 0.58, "y": 152.0, "w": 0.22, "h": 96.0},
        "slicer:1": {"x": 0.58, "y": 262.0, "w": 0.22, "h": 172.0},
    })
    bridge.set("slicers", slicers)
    chart_map, kpi_map = page._current_geometry(charts, kpis, 2)
    slicer_geom = dict(page._slicer_geom)
    combined = {
        **chart_map,
        **{f"kpi:{k}": v for k, v in kpi_map.items()},
        **{f"slicer:{k}": v for k, v in slicer_geom.items()},
    }
    clashes = overlaps(combined)
    s2_clashes = [pair for pair in clashes if "slicer:2" in pair]
    assert_true(not s2_clashes, f"New slicer:2 overlapped existing cards! clashes={s2_clashes} geom={combined}")
    bridge.deleteLater()
    print(f"[PASS] New slicer auto-placement non-overlapping ({slicer_geom['2']}) + pre-append style OK")


def test_story_cards_end_to_end() -> None:
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from desktop.pages.dashboard_page import DashboardPage
    from desktop.session_bridge import SessionBridge
    from desktop.widgets.story_card_dialog import StoryCardDialog, _encode_image_file
    from services import page_state
    from services.export_service import build_export_report

    with tempfile.TemporaryDirectory(prefix="ly_story_") as td:
        img_path = Path(td) / "banner.png"
        qimg = QImage(32, 32, QImage.Format_RGB32)
        qimg.fill(0x3366CC)
        assert_true(qimg.save(str(img_path), "PNG"), "Failed to save test PNG")

        # 1. StoryCardDialog Modes: text-only, image-only, combined text + background image
        dlg = StoryCardDialog()
        dlg.txt_title.setText("Fraud Spike Insight")
        dlg.txt_body.setPlainText("Line 1 narrative.\nLine 2 callout.")
        dlg._image_uri = _encode_image_file(img_path)
        dlg.cmb_scrim.setCurrentText("dark")
        dlg.chk_border.setChecked(False)
        dlg.spn_radius.setValue(18)
        card_combo = dlg.result_card()
        dlg.deleteLater()

        assert_true(card_combo["uid"].startswith("card_"), "Bad story card uid")
        assert_true(card_combo["image_uri"].startswith("data:image/png;base64,"), "Missing image data URI")
        assert_true(card_combo["show_border"] is False and card_combo["overlay_scrim"] == "dark", "Style mismatch")

        # 2. Export HTML + DOM check in Chromium
        html, _ = build_export_report(
            [], "story-test", {"ex_bg": "#0f172a", "ex_card": "#1e293b", "ex_text": "#f8fafc"},
            story_cards=[card_combo], editor=True,
        )
        view = QWebEngineView()
        view.resize(1000, 700)
        view.show()
        loaded = {"ok": False}
        view.loadFinished.connect(lambda ok: loaded.update({"ok": bool(ok)}))
        hp = Path(td) / "story.html"
        hp.write_text(html, encoding="utf-8")
        view.load(QUrl.fromLocalFile(str(hp)))
        assert_true(_run_until(lambda: loaded["ok"], timeout_ms=15000), "Story HTML load timeout")

        dom = {}
        view.page().runJavaScript(
            f"""
            (function(){{
              var c = document.querySelector('.story-card[data-uid="{card_combo["uid"]}"]');
              if (!c) return JSON.stringify({{found: false}});
              var bg = c.querySelector('img.story-bg');
              var scrim = c.querySelector('.story-scrim');
              var hd = c.querySelector('.story-heading');
              var bd = c.querySelector('.story-body');
              return JSON.stringify({{
                found: true,
                hasBg: !!(bg && bg.src.indexOf('data:image/') === 0),
                hasScrim: !!scrim,
                heading: hd ? hd.textContent : '',
                body: bd ? bd.textContent : '',
                hasToolbar: !!c.querySelector('.ly-bar')
              }});
            }})()
            """,
            lambda v: dom.update({"v": v}),
        )
        assert_true(_run_until(lambda: "v" in dom), "Story DOM eval timeout")
        _cleanup_view(view)
        info = json.loads(dom["v"])
        assert_true(info.get("found") and info.get("hasBg") and info.get("hasScrim"), f"Missing DOM nodes: {info}")
        assert_true(info.get("heading") == "Fraud Spike Insight" and "Line 2 callout." in info.get("body", ""), f"Text mismatch: {info}")
        assert_true(info.get("hasToolbar") is True, "Story card missing editor hover toolbar!")

        # 3. DashboardPage sidebar + page_state persistence + page duplicate cloning
        bridge = SessionBridge()
        dp = DashboardPage(bridge)
        try:
            orig_info = QMessageBox.information
            QMessageBox.information = lambda *a, **k: None
            dp._set_story_cards([card_combo], new_uid=card_combo["uid"])
            assert_true(dp.story_selector.count() == 1 and "1 card" in dp.story_count.text(),
                        f"Sidebar UI mismatch: count={dp.story_count.text()!r}")
            st = page_state.assemble_from_bridge(bridge.get)
            assert_true(len(st["page_cards"][st["active"]]) == 1, "page_cards not persisted in page_state")
            dp._page_action_duplicate(st["active"])
            st2 = page_state.assemble_from_bridge(bridge.get)
            active_cards = st2["page_cards"][st2["active"]]
            assert_true(len(active_cards) == 1 and active_cards[0]["uid"] != card_combo["uid"],
                        f"Duplicate page did not clone story card with fresh uid: {active_cards}")
        finally:
            QMessageBox.information = orig_info
            _cleanup_view(getattr(dp.report_canvas, "_view", None))
            dp.deleteLater()
            bridge.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            APP.processEvents()
    print("[PASS] Story Cards (Dialog + Background Image + Scrim + Chromium DOM + Sidebar + Multi-page Clone) OK")


if __name__ == "__main__":
    test_pushdown_slicer_fixes_and_dom()
    test_new_slicer_no_overlap_and_pre_append_coords()
    test_story_cards_end_to_end()
    print("ALL STORY CARD & SLICER BUG TESTS PASSED")
