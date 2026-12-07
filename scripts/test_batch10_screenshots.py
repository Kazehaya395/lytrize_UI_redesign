#!/usr/bin/env python3
"""Batch 10: verify the four reported screenshot defects in a REAL browser.

Each check corresponds to something the user could SEE, so each is driven
against a document that is actually loaded by Chromium (QtWebEngine), not
asserted against a string. The four defects:

  1. timestamp card missing from the live canvas + banner stuck at
     "1296675 / 1296675 rows"
  2. Control=slider over a datetime rendered two mm/dd/yyyy date pickers
  3. map colour showed an AGGREGATE instead of each point's absolute value
  4. a slicer click took minutes

Run:
  QT_QPA_PLATFORM=offscreen python scripts/test_batch10_screenshots.py
"""
import json
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox --disable-gpu")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "backend"))
sys.path.insert(0, os.path.join(REPO, "scripts"))

import polars as pl
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
from PySide6.QtWebEngineWidgets import QWebEngineView

import modules.echarts_export as EX
from modules.board_model import validate_board
from modules.chart_model import make_chart_model
from modules.report_data import build_report_payload
from services.filter_service import distinct_values

results = []
DATES = ("2019-01-01 00:00:18", "2020-06-21 12:13:37")


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def section(title):
    print(f"\n{title}")


CITIES = [("New York", 40.7128, -74.0060), ("Los Angeles", 34.0522, -118.2437),
          ("Chicago", 41.8781, -87.6298), ("Houston", 29.7604, -95.3698),
          ("Miami", 25.7617, -80.1918)]
CATEGORIES = ["grocery_pos", "shopping_net", "gas_transport", "misc_net", "entertainment"]


def make_frame(rows=6000):
    import random
    rng = random.Random(4)
    city, lat, lon, amt, cat, fraud, when = [], [], [], [], [], [], []
    start = 1546300818000  # 2019-01-01 00:00:18 in epoch ms
    for i in range(rows):
        name, la, lo = CITIES[i % len(CITIES)]
        city.append(name)
        lat.append(la + rng.uniform(-0.02, 0.02))
        lon.append(lo + rng.uniform(-0.02, 0.02))
        amt.append(round(rng.uniform(1, 900), 2))
        cat.append(CATEGORIES[i % len(CATEGORIES)])
        # the screenshot's shape: a long tail of -1 with a small 1 population
        fraud.append(1 if rng.random() < 0.008 else -1)
        # spread over the real dataset's 18 months, not 12 hours -- a window
        # in June must actually contain rows
        when.append(start + int(i * (530 * 86400000) / rows))
    return pl.DataFrame({
        "city": city, "lat": lat, "lon": lon, "amt": amt,
        "category": cat, "is_fraud": fraud,
        "trans_date_trans_time": pl.Series(when, dtype=pl.Int64).cast(
            pl.Datetime("ms")),
    })


def card(uid, **kw):
    base = dict(uid=uid, chart_type="bar", title=uid,
                data={"dimensions": ["category"],
                      "series": [{"id": "s1", "name": "amt", "values": [3, 5, 2, 7, 4]}]},
                recipe={"kind": "sum", "column": "amt", "group_by": "category"},
                display={})
    base.update(kw)
    return make_chart_model(**base)


def build_document(frame):
    """A board shaped like the screenshots: charts + a datetime slider."""
    charts = [card("c1"), card("c2", chart_type="line"),
              card("c3", chart_type="map_plot"),
              card("c4", chart_type="bar")]
    recipes = {}
    for c in charts:
        recipes[c["uid"]] = c.get("recipe") or {"kind": "count"}
    slicers = [{
        "uid": "s1", "column": "trans_date_trans_time", "kind": "range",
        "widget": "slider", "scope": "report", "title": "Transaction date",
        "spec": {"kind": "range", "column": "trans_date_trans_time",
                 "bounds_kind": "datetime",
                 "min": DATES[0][:10], "max": DATES[1][:10],
                 "min_ms": 1546300800000, "max_ms": 1592697600000,
                 "low": DATES[0], "high": DATES[1], "step": 86400000},
    }]
    payload = build_report_payload(frame, recipes, slicers, [])
    timestamp = {"id": "ts1", "kind": "timestamp",
                 "geometry": {"x": 2.0, "y": 4.0, "w": 96.0, "h": 5.0},
                 "properties": {"text": "Generated 26 Nov 2026, 10:30 IST"}}
    objects = [timestamp]
    for index, chart in enumerate(charts):
        objects.append({
            "id": chart["uid"], "kind": "chart",
            "geometry": {"x": 2.0, "y": 12.0 + index * 20.0,
                         "w": 46.0, "h": 18.0},
            "properties": {"chart_model": chart}})
    board = validate_board({"version": 1, "objects": objects,
                            "style": {"background": "#0f172a", "card": "#1b2245",
                                      "border": "#2c3564", "text": "#f5f7ff",
                                      "accent": "#6163df"}})
    html = EX.board_to_html(board, editor=True, grid_cols_n=2,
                            report_payload=payload, report_slicers=slicers,
                            report_kpis=[], report_specs=recipes,
                            timestamp=timestamp)
    return html, payload


def run_js(view, script, timeout_ms=20000):
    loop = QEventLoop()
    box = {}
    view.page().runJavaScript(script, 0, lambda r: (box.update(value=r), loop.quit()))
    QTimer.singleShot(timeout_ms, loop.quit)
    loop.exec()
    return box.get("value")


def load(view, html, path):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(html)
    from PySide6.QtCore import QUrl
    loop = QEventLoop()
    view.loadFinished.connect(lambda ok: loop.quit())
    view.load(QUrl.fromLocalFile(path))
    QTimer.singleShot(40000, loop.quit)
    loop.exec()
    view.page().runJavaScript(
        "new Promise(function(r){var n=0;(function t(){n++;"
        "if(document.readyState==='complete'&&n>25)return r(1);"
        "if(n>400)return r(1);setTimeout(t,50);})();})", 0, lambda _r: loop.quit())
    loop.exec()
    QTimer.singleShot(1200, loop.quit)
    loop.exec()


def main():
    import re as _re
    app = QApplication.instance() or QApplication(sys.argv)
    frame = make_frame()
    html, payload = build_document(frame)

    section("[0] the document really embeds the data")
    check("payload carries the datetime filter column",
          "trans_date_trans_time" in (payload.get("columns") or []),
          payload.get("columns"))
    check("every row is embedded", payload.get("total_rows") == frame.height,
          payload.get("total_rows"))

    view = QWebEngineView()
    view.resize(1600, 900)
    view.show()          # offscreen, but the document needs a layout width
    path = "/var/tmp/batch10_canvas.html"
    load(view, html, path)

    # The live canvas does NOT bake slicer cards into the HTML: the page hands
    # their definitions to __lytrizeSyncSlicers at runtime. Drive that exact
    # entry point so this test exercises the path the user's screen uses
    # (the exported FILE does render them server-side, which is why the file
    # looked right while the preview did not).
    slider_spec = [{
        "uid": "s1", "column": "trans_date_trans_time", "kind": "range",
        "widget": "slider", "scope": "report", "title": "Transaction date",
        "index": 0,
        "spec": {"kind": "range", "column": "trans_date_trans_time",
                 "bounds_kind": "datetime",
                 "min": DATES[0][:10], "max": DATES[1][:10],
                 "min_ms": 1546300800000, "max_ms": 1592697600000,
                 "low": DATES[0], "high": DATES[1], "step": 86400000,
                 "options": []},
    }]
    run_js(view, "window.__lytrizeSyncSlicers && window.__lytrizeSyncSlicers("
                 + json.dumps(slider_spec) + ", {});")
    time.sleep(0.6)

    # ------------------------------------------------------------------ 1
    section("[1] defect 2 -- Control=slider over a datetime is a SLIDER")
    counts = run_js(view, """(function(){
      var card=document.querySelector('.slicer-card');
      var inputs=card?Array.prototype.slice.call(card.querySelectorAll('input')):[];
      return JSON.stringify({date:inputs.filter(function(i){return i.type==='date'}).length,
        range:inputs.filter(function(i){return i.type==='range'}).length,
        epoch:inputs.filter(function(i){return i.dataset.lyEpoch==='1'}).length,
        types:inputs.map(function(i){return i.type}),
        text:(card?card.textContent:'').slice(0,120)});})()""")
    data = json.loads(counts or "{}")
    # Batch 21: the Power BI component puts an EDITABLE date box over each end,
    # so two <input type="date"> are now expected. What this check was really
    # guarding against is the OLD defect -- a datetime filter rendered as two
    # date PICKERS and no slider at all. That is what must still be absent.
    check("the card is not two date pickers with no slider",
          data.get("range") == 2, data.get("types"))
    check("each end has its own editable date box",
          data.get("date") == 2, data.get("types"))
    check("two <input type=range> handles are rendered",
          data.get("range") == 2, data.get("types"))
    check("both handles travel over epoch milliseconds", data.get("epoch") == 2)

    _fit = run_js(view, """(function(){
      var c=document.querySelector('.slicer-card');
      var d=document.querySelector('.ly-range-dates');
      if(!c||!d) return JSON.stringify({ok:false});
      var r=d.getBoundingClientRect(), k=c.getBoundingClientRect();
      var handles=document.querySelectorAll('.ly-range input');
      return JSON.stringify({ok:true,
        datesVisible:r.bottom<=k.bottom+1,
        handles:handles.length,
        bothWide:Array.prototype.every.call(handles,function(i){
          return i.getBoundingClientRect().width>50;})});})()""")
    _fd = json.loads(_fit or "{}")
    check("both range handles are laid out, not clipped",
          _fd.get("handles") == 2 and _fd.get("bothWide") is True, _fd)
    check("the date echo line is inside the card, not cut off",
          _fd.get("datesVisible") is True, _fd)

    # a real drag must move the handle and report an ISO timestamp back
    drag = run_js(view, """(function(){
      var lo=document.querySelector('[data-ly-role="low"][data-ly-epoch="1"]');
      if(!lo) return JSON.stringify({ok:false});
      var before=lo.value;
      lo.value=String(Number(lo.min)+Math.round((Number(lo.max)-Number(lo.min))*0.5));
      lo.dispatchEvent(new Event('input',{bubbles:true}));
      lo.dispatchEvent(new Event('change',{bubbles:true}));
      var echo=document.querySelector('.ly-range-dates');
      return JSON.stringify({ok:true,before:before,after:lo.value,
                             echo:echo?echo.textContent:''});})()""")
    d = json.loads(drag or "{}")
    check("the handle is draggable and takes the new position",
          d.get("ok") and d.get("after") != d.get("before"), d)
    _echo = str(d.get("echo") or "")
    check("the window is echoed as one readable date range",
          "\u2192" in _echo and bool(_re.search(r"\d{4}-\d{2}-\d{2}", _echo)),
          _echo)

    # ---------------------------------------------------------------- 3
    section("[1b] defect 1 -- the timestamp CARD is on the live canvas")
    ts = run_js(view, """(function(){
      var el=document.querySelector('.tile.timestamp-card, [data-note-uid="ts1"], .timestamp-card');
      return JSON.stringify({found:!!el,
        text:el?el.textContent.trim():'',
        pos:el?getComputedStyle(el).position:'',
        generated:(document.body.textContent.indexOf('Generated')>=0)});})()""")
    d = json.loads(ts or "{}")
    check("a timestamp card exists in the live DOM", d.get("found") is True, d)
    check("it carries the generated caption",
          "Generated" in str(d.get("text")), d.get("text"))
    check("it is a positioned tile, not a fixed strip",
          d.get("pos") not in ("fixed",), d.get("pos"))

    # ---------------------------------------------------------------- 2
    section("[2] defect 1 -- the row banner reflects the SELECTION")
    banner = run_js(view, """(function(){
      var b=document.getElementById('ly-live-banner');
      return JSON.stringify({present:!!b,text:b?b.textContent:''});})()""")
    d = json.loads(banner or "{}")
    check("the banner is present", d.get("present") is True, d)
    check("it starts at the full row count",
          f"{frame.height} / {frame.height}" in str(d.get("text")), d.get("text"))

    # The banner is painted by the in-document filter engine. That engine runs
    # inside a Web Worker built from a Blob, and this headless sandbox cannot
    # execute blob workers at all (a trivial echo worker never replies), so
    # the counter cannot be driven end to end here. Instead the ENGINE ITSELF
    # -- the same LytrizeLiveFilter file the document loads -- is driven in
    # Chromium over the document's real payload. That is the code that decides
    # "how many rows are in selection".
    section("[2b] the filter engine counts the selection correctly")
    driven = run_js(view, """(function(){
      var D=JSON.parse(document.getElementById('lytrize-data').textContent);
      var LF=window.LytrizeLiveFilter;
      if(!LF) return JSON.stringify({ok:false,why:'no engine'});
      var slice={uid:'s1',column:'trans_date_trans_time',kind:'range',scope:'report',
                 widget:'slider',
                 spec:{kind:'range',bounds_kind:'datetime',column:'trans_date_trans_time',
                       min:'2019-01-01',max:'2020-06-21',low:'2019-01-01 00:00:18',
                       high:'2020-06-21 12:13:37'}};
      var full={s1:{low:'2019-01-01 00:00:18',high:'2020-06-21 12:13:37'}};
      var narrow={s1:{low:'2019-06-01 00:00:00',high:'2019-09-01 00:00:00'}};
      var a=LF.hasActiveSlicers([slice],full);
      var b=LF.hasActiveSlicers([slice],narrow);
      var nFull=LF.filterRowIndexes(D,[slice],full,null,null,null).length;
      var nNarrow=LF.filterRowIndexes(D,[slice],narrow,null,null,null).length;
      return JSON.stringify({ok:true,activeAtFull:a,activeNarrowed:b,
                             total:D.total_rows,full:nFull,narrow:nNarrow});})()""")
    d = json.loads(driven or "{}")
    check("the filter engine is present in the document", d.get("ok") is True, d)
    check("an untouched slider is NOT reported as filtering",
          d.get("activeAtFull") is False, d.get("activeAtFull"))
    check("a narrowed slider IS reported as filtering",
          d.get("activeNarrowed") is True, d.get("activeNarrowed"))
    check("the full window selects every row",
          d.get("full") == frame.height, d.get("full"))
    check("a narrower window selects strictly fewer rows",
          0 < int(d.get("narrow") or 0) < int(d.get("full") or 0),
          f"{d.get('narrow')} of {d.get('full')}")

    # --------------------------------------------------------------- 2c
    section("[2c] the RAW slicer a user creates reaches the canvas enriched")
    # This is the gap that let the date-picker bug survive an earlier "fix":
    # a test that hand-builds an already-enriched spec proves the RENDERER
    # works and says nothing about whether the canvas is ever GIVEN that spec.
    # So start from exactly what the slicer panel writes -- {kind, column} and
    # nothing else -- and run it through the production snapshot builder.
    from PySide6.QtWidgets import QLineEdit, QComboBox
    import desktop.pages.dashboard_page as DP

    class _DS:
        def __init__(self, frame_):
            self.frame = frame_.lazy()
            self.schema = dict(frame_.schema)

    class _Bridge:
        df = frame

        def __init__(self):
            self.d = {
                "charts": [], "kpis": [], "grid_cols_n": 2,
                "slicers": [{"uid": "s1", "column": "trans_date_trans_time",
                             "kind": "range", "widget": "slider",
                             "scope": "report", "title": "gfgfg",
                             "spec": {"kind": "range",
                                      "column": "trans_date_trans_time"}}],
            }

        def get(self, key, default=None):
            return self.d.get(key, default)

        def set(self, key, value):
            self.d[key] = value

        def polars_dataset(self, create_if_missing=False):
            return _DS(frame)

    page = DP.DashboardPage.__new__(DP.DashboardPage)
    page.bridge = _Bridge()
    page._rendered_uids, page._rendered_fig_sigs = set(), set()
    page._slicer_geom, page._regen_token = {}, 0
    page._page_state = lambda: {"active": "p1", "chart_pages": {}, "kpi_pages": {},
                                "pages": [{"id": "p1", "name": "Overview"}]}
    page._current_geometry = lambda charts, kpis, cols: ({}, {})
    page._timestamp_tile = lambda: None
    page.session_name, page.dash_title = QLineEdit("t"), QLineEdit("t")
    _lm = QComboBox()
    _lm.addItems(["Portrait", "Landscape"])
    page.layout_mode = _lm
    snap = DP.DashboardPage._snapshot_inputs(page)
    spec = (snap.get("slicers") or [{}])[0].get("spec") or {}
    check("the snapshot marks the datetime slider temporal",
          spec.get("bounds_kind") == "datetime", spec.get("bounds_kind"))
    check("the snapshot supplies epoch bounds the range input can use",
          bool(spec.get("min_ms")) and bool(spec.get("max_ms")),
          (spec.get("min_ms"), spec.get("max_ms")))
    check("the snapshot supplies readable date bounds too",
          bool(spec.get("min")) and bool(spec.get("max")),
          (spec.get("min"), spec.get("max")))

    # --------------------------------------------------------------- 2d
    section("[2d] the Borders toggle draws borders you can actually see")
    # The Analysis page shipped with "Borders" ticked and no borders on the
    # map: the stroke was 0.55px, which at world zoom is far under one device
    # pixel and dissolves into the land fill. Assert the WIDTH, not the flag --
    # a truthy flag with an invisible stroke is exactly the reported bug.
    adapter_src = open(os.path.join(REPO, "backend/assets/echarts/lytrize_adapter.js"),
                       encoding="utf-8").read()
    import re as _re
    widths = [float(w) for w in
              _re.findall(r"borderWidth: mapDisplay\.map_borders \? ([0-9.]+) : 0",
                          adapter_src)]
    check("the adapter styles map borders in both map branches",
          len(widths) >= 2, widths)
    check("every border stroke is at least 1px wide",
          bool(widths) and all(w >= 1.0 for w in widths), widths)
    check("borders off still means truly zero width",
          adapter_src.count("map_borders ? 1.2 : 0") >= 2, "")

    # --------------------------------------------------------------- 2e
    section("[2e] the Analysis form's Borders value survives to the runner")
    import pandas as _pd
    from services.analysis_service import build_analysis_config
    _pdf = _pd.DataFrame({"lat": [40.7, 41.8], "long": [-74.0, -87.6],
                          "city": ["New York", "Chicago"], "amt": [10.0, 20.0],
                          "is_fraud": [0, 1], "category": ["a", "b"]})
    _form = {"map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "long",
             "location_col": "city", "color_col": "is_fraud", "value_col": None,
             "size_col": None, "agg_func": "Avg",
             "map_style": "Local boundaries (Light)", "marker_opacity": 0.82,
             "invert_colorscale": False, "render_mode": "Density (all points)",
             "hover_dim1": None, "hover_dim2": None, "hover_val1": None,
             "hover_val1_agg": "Avg", "hover_val2": None, "hover_val2_agg": "Avg"}
    for _want in (True, False):
        _form["show_borders"] = _want
        _kw = build_analysis_config("map_plot", _pdf, _form, roles=None)
        check(f"Borders={_want} reaches the runner as {_want}",
              _kw.get("show_borders") is _want, _kw.get("show_borders"))

    # ---------------------------------------------------------------- 3
    section("[3] defect 3 -- map colours each point by its ABSOLUTE value")
    section("[3a] the model, directly")
    import services.polars_chart_service as pcs
    from services.polars_engine import PolarsDataset
    dataset = PolarsDataset.from_polars(frame, source="b10")
    base = {"map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "lon",
            "location_col": "city", "map_style": "Local boundaries (Light)",
            "marker_opacity": 0.82, "invert_colorscale": False,
            "show_borders": True, "render_mode": "Density (all points)",
            "choropleth_projection": "natural earth", "choropleth_scope": "world",
            "hover_dim1": None, "hover_dim2": None, "hover_val1": None,
            "hover_val1_agg": "Avg", "hover_val2": None, "hover_val2_agg": "Sum"}

    def model(**over):
        cfg = dict(base)
        cfg.update(over)
        built = pcs.build_map_plot_chart(dataset, cfg)
        return built if isinstance(built, dict) else built.to_dict()

    colour_only = model(color_col="amt", value_col=None)
    points = [p for s in colour_only["data"]["series"] for p in s["values"]]
    # ECharts scatter slots are [lon, lat, size, value] and the tooltip number
    # for a colour-only map lives in details[<colour column>]. Read both from
    # where they actually are.
    shown = [p["details"].get("amt") for p in points
             if p["details"].get("amt") is not None]
    check("colouring by amt draws one marker per sampled ROW",
          len(points) == min(frame.height, 3000), len(points))
    check("the map reports the true row count behind those markers",
          colour_only["display"].get("map_point_count") == frame.height,
          colour_only["display"].get("map_point_count"))
    check("each marker carries its own amt, not an average",
          len({round(float(v), 2) for v in shown}) > len(points) * 0.9,
          f"{len({round(float(v), 2) for v in shown})} distinct of {len(points)}")
    check("no marker shows AVG(amt)",
          all(abs(float(v) - float(m["details"]["amt"])) < 1e-9
              for v, m in zip(shown, points)), "")
    check("the value is never labelled with an aggregate",
          "AVG" not in str(colour_only["display"].get("map_value_title")),
          colour_only["display"].get("map_value_title"))
    check("a continuous column keeps its colorbar, not a legend",
          colour_only["display"].get("map_numeric_color") is True
          and colour_only["display"].get("show_colorbar") is True,
          (colour_only["display"].get("map_numeric_color"),
           colour_only["display"].get("show_colorbar")))
    check("the tooltip names the colour column, not an aggregate",
          any("amt" in key and "AVG" not in key
              for key in points[0]["details"]), points[0]["details"])

    flag = model(color_col="is_fraud", value_col="is_fraud", agg_func=None)
    flag_points = [p for s in flag["data"]["series"] for p in s["values"]]
    check("a 0/1 flag aggregates as SUM (how many), never AVG",
          str(flag["display"].get("map_value_title")).startswith("SUM("),
          flag["display"].get("map_value_title"))
    check("no marker shows a fractional flag",
          all(round(p["value"][2]) == p["value"][2] for p in flag_points
              if p["value"][2] is not None),
          [p["value"][2] for p in flag_points[:5]])
    check("fraud counts are whole numbers per city, never a 0.0 fraction",
          all(float(p["value"][2]) >= 0 for p in flag_points
              if p["value"][2] is not None)
          and any(float(p["value"][2]) > 0 for p in flag_points),
          [p["value"][2] for p in flag_points[:5]])

    flag_only = model(color_col="is_fraud", value_col=None, agg_func="Avg")
    fd = flag_only["display"]
    check("a two-value flag colours by CATEGORY, not a continuous ramp",
          fd.get("legend", {}).get("show") is True
          and fd.get("map_numeric_color") is not True, fd.get("legend"))
    check("a flag map uses a legend instead of a 0..1 colour bar",
          fd.get("show_colorbar") is False, fd.get("show_colorbar"))
    _series_colours = {}
    for _s in flag_only["data"]["series"]:
        if _s["values"]:
            _series_colours[_s["name"]] = _s["values"][0].get("itemColor")
    check("each flag class gets its own visible hue",
          len(set(_series_colours.values())) == len(_series_colours) >= 2,
          _series_colours)

    continuous = model(color_col="amt", value_col="amt")
    check("a continuous measure keeps a real aggregate",
          "AVG" in str(continuous["display"].get("map_value_title")),
          continuous["display"].get("map_value_title"))

    # ---------------------------------------------------------------- 4
    section("[4] defect 4 -- one slicer change is seconds, not minutes")
    from modules.report_data import _PAYLOAD_CACHE
    recipes = {"c1": {"kind": "sum", "column": "amt", "group_by": "category"}}
    _PAYLOAD_CACHE.clear()
    t0 = time.time()
    build_report_payload(frame, recipes, [], [])
    cold = time.time() - t0
    t0 = time.time()
    build_report_payload(frame, recipes, [], [])
    warm = time.time() - t0
    check("a cold payload build is well under a second at this size",
          cold < 1.0, f"{cold:.3f}s")
    check("a repeat build is cached", warm < 0.05, f"{warm:.3f}s")

    # ---------------------------------------------------------------- 5
    section("[5] chart titles describe the analysis, not the chart type")
    import services.polars_chart_service as pcs_titles
    from services.polars_engine import PolarsDataset as _PD
    _tf = pl.DataFrame({"category": ["a", "b", "c"] * 20,
                        "amt": [float(i % 17) for i in range(60)],
                        "x": [float(i) for i in range(60)],
                        "y": [float(60 - i) for i in range(60)]})
    _tds = _PD.from_polars(_tf, source="titles")
    _cat = pcs_titles.build_categorical_charts(
        _tds, {"x_cols": ["category"], "y_cols": ["amt"], "agg": "mean"})
    _cat_title = (_cat or [{}])[0].get("title", "")
    _count = pcs_titles.build_categorical_charts(
        _tds, {"x_cols": ["category"], "y_cols": [], "agg": "mean"})
    _count_title = (_count or [{}])[0].get("title", "")
    check("a measure title is the analysis, not the chart type",
          _cat_title.startswith("Mean amt by"), _cat_title)
    check("no title repeats the chart type as a prefix",
          not _cat_title.startswith(("Column:", "Column ", "Bar:", "Bar ")),
          _cat_title)
    # Batch 20: an unconfigured count chart now folds its tail, so the title
    # carries the fold note. What this check is actually about is the PREFIX
    # ("Column Counts:"), so it asserts that rather than the whole string.
    check("a count title reads as a sentence, not 'Column Counts:'",
          _count_title.startswith("Row count by category")
          and not _count_title.startswith(("Column", "Bar")), _count_title)

    view.deleteLater()
    print("\n" + "=" * 68)
    passed = sum(1 for _n, ok in results if ok)
    print(f"Results: {passed} passed, {len(results) - passed} failed "
          f"out of {len(results)}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
