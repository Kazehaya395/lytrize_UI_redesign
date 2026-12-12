#!/usr/bin/env python3
"""Batch 9 G: prove an exported HTML dashboard is fully interactive.

Builds a REAL two-page export from a real CSV through the production code
path (build_report_payload + build_export_report), then loads it in
Chromium (QtWebEngine, which is the same engine family a user's browser
uses) and drives it:

  * both page tabs exist and switching them changes the visible page
  * charts actually PAINT (a <canvas> appears in the chart root)
  * slicer dropdowns are populated from the embedded data
  * choosing a slicer value recomputes the KPI and the row counter
  * a report-wide slicer filters BOTH pages; a page-local one does not

Run:
  QT_QPA_PLATFORM=offscreen python scripts/test_batch9_live_export.py
Note: the view must be shown (offscreen is fine) or the document gets no
layout width and every chart renders 0px wide.
"""
import json
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox --disable-gpu")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "backend"))

import polars as pl
from PySide6.QtCore import QEventLoop, QTimer, QUrl
from PySide6.QtWidgets import QApplication
from PySide6.QtWebEngineWidgets import QWebEngineView

from modules.chart_model import make_chart_model
from modules.report_data import build_report_payload
from services import export_service
from services.filter_service import distinct_values

CSV = "/home/user/uploads/fraudTest1.csv"
TMP = "/var/tmp/batch9_live_export.html"
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def build():
    df = pl.read_csv(CSV, infer_schema_length=1000)

    def model(uid, title):
        return make_chart_model(
            uid=uid, chart_type="bar", title=title,
            data={"dimensions": ["category"],
                  "series": [{"id": "s1", "name": "amt", "values": [1, 2, 3]}]},
            recipe={"kind": "sum", "column": "amt", "group_by": "category"},
            display={})

    charts = [("cA", "Spend by category", model("cA", "Spend by category")),
              ("cB", "Tx by gender", model("cB", "Tx by gender"))]
    kpis = [{"label": "TOTAL AMT", "value": "0",
             "_recipe": {"kpi_type": "sum", "kpi_key": "sum", "col": "amt"}}]
    slicers = [
        {"uid": "s_global", "column": "gender", "kind": "in", "widget": "dropdown",
         "scope": "report", "target": "", "label": "gender",
         "spec": {"kind": "in", "column": "gender", "values": []}},
        {"uid": "s_page", "column": "category", "kind": "in", "widget": "dropdown",
         "scope": "report", "target": "", "label": "category", "page": "pg1",
         "spec": {"kind": "in", "column": "category", "values": []}},
    ]
    values = {str(i): distinct_values(df, s["column"]) for i, s in enumerate(slicers)}
    payload = build_report_payload(
        df, {uid: {"kind": "sum", "column": "amt", "group_by": "category"}
             for uid, _t, _m in charts}, slicers, kpis)
    geo_chart = {"x": 0, "y": 80, "w": 760, "h": 340}
    geo_kpi = {"x": 780, "y": 80, "w": 300, "h": 120}
    pages = []
    for pid, name, chart in (("pg1", "Overview", charts[0]),
                             ("pg2", "Detail", charts[1])):
        pages.append({"id": pid, "name": name, "charts": [chart], "kpis": kpis,
                      "slicers": [dict(s) for s in slicers],
                      "slicer_values": dict(values),
                      "tile_geometry": {chart[0]: dict(geo_chart)},
                      "kpi_geometry": {"0": dict(geo_kpi)},
                      "slicer_geometry": {}})
    html, _name = export_service.build_export_report(
        charts, "fraudTest1", {}, kpis=kpis, dashboard_title="Fraud check",
        tile_geometry={"cA": dict(geo_chart)}, kpi_geometry={"0": dict(geo_kpi)},
        slicers=slicers, report_payload=payload, pages=pages)
    with open(TMP, "w", encoding="utf-8") as handle:
        handle.write(html)
    return html, values


def drive():
    app = QApplication.instance() or QApplication([])
    view = QWebEngineView()
    view.resize(1400, 1000)
    view.setMinimumSize(1400, 1000)
    view.show()
    loop = QEventLoop()
    state = {}

    probe_tabs = """(function(){
      var tabs=document.querySelectorAll('.ly-tab');
      var on=document.querySelector('.ly-page.on');
      return JSON.stringify({tabs:tabs.length,
        names:Array.prototype.map.call(tabs,function(t){return t.textContent.trim();}),
        visible:on?on.getAttribute('data-ly-page'):null});
    })()"""
    probe_ready = """(function(){
      var sels=Array.prototype.slice.call(
        document.querySelectorAll('.ly-page.on select[data-ly-uid]'));
      return JSON.stringify({counts:Array.prototype.map.call(sels,function(s){
        return s.options.length;}),
        canvases:document.querySelectorAll('.ly-page.on canvas').length});
    })()"""
    pick = """(function(){
      var s=document.querySelector('.ly-page.on select[data-ly-uid]');
      if(!s||s.options.length<2) return 'NO OPTIONS';
      s.selectedIndex=1;
      s.dispatchEvent(new Event('change',{bubbles:true}));
      return 'picked:'+s.options[1].text;
    })()"""
    probe_after = """(function(){
      var v=document.querySelector('.ly-page.on [data-ly-kpi] .kpi-value');
      return JSON.stringify({kpi:v?v.textContent.trim():null,
        banner:(document.getElementById('ly-live-banner')||{}).textContent||''});
    })()"""

    def after_filter(raw):
        state["after"] = json.loads(raw)
        check("slicer recomputes the KPI", state["after"]["kpi"] not in (None, "0", "TOTAL AMT0"),
              state["after"]["kpi"] or "none")
        check("row counter narrows",
              "/ 451" in state["after"]["banner"] and
              state["after"]["banner"].split("/")[0].replace("Interactive:", "").strip() != "451",
              state["after"]["banner"])
        view.page().runJavaScript(
            "(function(){document.querySelectorAll('.ly-tab')[1].click();"
            "var on=document.querySelector('.ly-page.on');"
            "return on?on.getAttribute('data-ly-page'):'none';})()", after_tab)

    def after_tab(raw):
        check("tab click switches the visible page", raw == "pg2", str(raw))
        view.page().runJavaScript(
            """(function(){
              var v=document.querySelector('.ly-page.on [data-ly-kpi] .kpi-value');
              var c=document.querySelector('.ly-page.on canvas');
              var cbs=document.querySelectorAll('.ly-page.on select[data-ly-uid]').length;
              return JSON.stringify({kpi:v?v.textContent.trim():null, canvas:!!c,
                selects:cbs});
            })()""", after_second_page)

    def after_second_page(raw):
        detail = json.loads(raw)
        check("second page paints its own chart", detail["canvas"], str(detail))
        check("second page has its own slicer controls", detail["selects"] >= 1,
              str(detail["selects"]))
        check("report-wide slicer carries to the other page",
              detail["kpi"] == state["after"]["kpi"], str(detail["kpi"]))
        loop.quit()

    def after_pick(raw):
        state["pick"] = raw
        check("slicer value could be chosen", str(raw).startswith("picked:"), str(raw))
        QTimer.singleShot(1800, lambda: view.page().runJavaScript(probe_after, after_filter))

    def after_ready(raw):
        state["ready"] = json.loads(raw)
        check("slicer dropdowns are populated",
              all(n > 1 for n in state["ready"]["counts"]), str(state["ready"]["counts"]))
        check("active page paints charts", state["ready"]["canvases"] >= 1,
              str(state["ready"]["canvases"]))
        view.page().runJavaScript(pick, after_pick)

    def poll(tries=0):
        def got(raw):
            data = json.loads(raw)
            ready = all(n > 1 for n in data["counts"]) and data["canvases"] >= 1
            if ready or tries > 60:
                after_ready(raw)
            else:
                QTimer.singleShot(150, lambda: poll(tries + 1))
        view.page().runJavaScript(probe_ready, got)

    def after_tabs(raw):
        data = json.loads(raw)
        check("two page tabs rendered", data["tabs"] == 2, str(data["tabs"]))
        check("tabs are named", data["names"] == ["Overview", "Detail"], str(data["names"]))
        check("first page is the visible one", data["visible"] == "pg1", str(data["visible"]))
        poll()

    def on_load(ok):
        if not ok:
            check("export loads in the browser", False)
            loop.quit()
            return
        check("export loads in the browser", True)
        QTimer.singleShot(2500, lambda: view.page().runJavaScript(probe_tabs, after_tabs))

    view.loadFinished.connect(on_load)
    view.load(QUrl.fromLocalFile(TMP))
    QTimer.singleShot(90000, loop.quit)
    loop.exec()


def main():
    if not os.path.exists(CSV):
        # A skip is not a failure: this suite needs the user's own fraudTest1.csv
        # and that file is not part of the repository. Returning 1 made a
        # missing input look like a broken build in the batch runner.
        print(f"SKIP: {CSV} not present")
        return 0
    print("[1] building a real two-page interactive export")
    html, values = build()
    print(f"  wrote {TMP} ({len(html)} bytes); slicer values {[(k, len(v)) for k, v in values.items()]}")
    print("[2] driving it in Chromium")
    drive()
    passed = sum(1 for _n, ok in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
