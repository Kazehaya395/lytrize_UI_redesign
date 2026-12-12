"""Batch 19 -- the date slider, the timestamp control, and the row counter.

Three reports from one screenshot, in the user's words:

    "slider mean single slider with both end start with min date & max date not
     double slider ? You are annoying me"

    "didn't told you purge timestamp & this dimension of data rows???"

Both arrows point at things that should not have needed a second report.

WHAT WAS ACTUALLY WRONG
-----------------------
1. THE SLIDER. Two <input type="range"> were stacked as two full-width tracks,
   one above the other, each with its own thumb -- because the range CSS said
   `flex-direction: column` and the exporter had no `.ly-range` rule at all.
   Two tracks does not say "a window with two ends"; it says "two sliders",
   which is what the user saw. It is now ONE track with a handle at each end
   and the selected span filled between them.

2. THE SLIDER HAD NO NUMERIC RANGE in the export. `min_ms`/`max_ms` are only
   filled by the live editor's sync, so a board that was never opened there
   emitted min="None" max="None" -- an <input type="range"> with no min/max,
   i.e. an inert track whose thumb cannot be dragged. Python's None was
   reaching the HTML.

3. THE TIMESTAMP CONTROL was still on screen as a ticked box under "Dashboard
   Info". The CARD was already default-off and no longer rebuilt the canvas;
   the control itself was still there asking to be noticed.

4. THE ROW COUNTER: export_service wrote `show_meta` and echarts_export never
   read it, so the chip was unconditional -- and it said "Interactive: 103337 /
   129667 rows" in the top-right corner.

Run:  python scripts/test_batch19_slider_timestamp_rows.py
"""
from __future__ import annotations

import json
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (REPO, os.path.join(REPO, "backend"), os.path.join(REPO, "desktop")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_PASS = 0
_FAIL = 0
_FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    global _PASS, _FAIL
    if ok:
        _PASS += 1
        print(f"  PASS  {name}" + (f"  [{detail}]" if detail else ""))
    else:
        _FAIL += 1
        _FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  [{detail}]" if detail else ""))
    return bool(ok)


def read(rel: str) -> str:
    with open(os.path.join(REPO, rel), "r", encoding="utf-8") as fh:
        return fh.read()


# --- 1. one track, two handles, in the CSS --------------------------------

def test_range_css():
    print("\n[19] the range is ONE track with TWO handles")
    from modules.report_editor import editor_css

    css = editor_css("#6163df")
    # The old rule stacked the inputs. If it is back, we are back to two tracks.
    check("the range box no longer stacks its inputs",
          "flex-direction: column" not in css.split(".ly-range {")[1][:200]
          if ".ly-range {" in css else False, "no column stacking")
    check("the inputs share ONE box (absolute, full width)",
          "position: absolute; left: 0; top: 0; width: 100%" in css)
    check("the native track is made transparent", "background: transparent" in css)
    check("a single visible track is drawn", ".ly-range::before" in css)
    check("the selected span is a separate filled element", ".ly-range-fill" in css)
    check("only the thumbs take pointer events",
          "pointer-events: none" in css and "pointer-events: auto" in css)
    check("there are thumb styles for both engines",
          "::-webkit-slider-thumb" in css and "::-moz-range-thumb" in css)

    # The accent token is inside the range CSS, which is appended AFTER the
    # EDITOR_CSS substitution -- so it used to reach the browser verbatim.
    check("the accent token is substituted in the range CSS",
          "__ACCENT__" not in css, f"{css.count('__ACCENT__')} left")

    exp = read("backend/modules/echarts_export.py")
    check("the export has the same one-track rule", ".ly-range::before" in exp)
    check("the export has the fill rule", ".ly-range-fill{" in exp,
          "present")
    check("the export's inputs share one box too",
          ".ly-range input[type=range]{{position:absolute;left:0;top:0;"
          "width:100%" in exp or "position:absolute;left:0;top:0;width:100%" in exp)


# --- 2. the export must never emit a None bound ---------------------------

def _export_with(spec: dict, enrich: bool = False) -> str:
    import datetime as dt

    import polars as pl

    import modules.echarts_export as EX
    from modules.report_data import build_report_payload_for_columns

    n = 200
    df = pl.DataFrame({
        "trans_date_trans_time": [dt.datetime(2019, 12, 25) + dt.timedelta(hours=12 * i)
                                  for i in range(n)],
        "amt": [float(i) for i in range(n)]})
    payload = build_report_payload_for_columns(df, ["trans_date_trans_time", "amt"])
    sl = [{"id": "s1", "column": "trans_date_trans_time", "widget": "slider",
           "kind": "range", "bounds_kind": "datetime", "scope": "report",
           "target": "", "title": "date"}]
    board = {"version": EX.BOARD_VERSION, "objects": [
        {"id": "s1", "kind": "slicer", "title": "date",
         "geometry": {"x": 10, "y": 120, "w": 300, "h": 90},
         "properties": {"column": "trans_date_trans_time", "widget": "slider",
                        "kind": "range", "scope": "report", "target": "",
                        "spec": dict(spec)}}]}
    return EX.board_to_html(board, report_payload=payload, report_slicers=sl,
                            report_kpis=[], report_specs={}, report_style={})


def test_slider_bounds():
    print("\n[19] a temporal slider always has a real numeric range")
    # UN-ENRICHED: ISO bounds only. This is the case that emitted min="None".
    html = _export_with({"min": "2019-12-25 00:00:00",
                         "max": "2020-01-25 00:00:00",
                         "bounds_kind": "datetime"})
    check("no Python None leaks into the markup",
          'min="None"' not in html and 'max="None"' not in html)
    inputs = re.findall(r'<input[^>]*type="range"[^>]*>', html)
    check("both handles rendered", len(inputs) == 2, f"{len(inputs)}")
    rows = []
    for inp in inputs:
        mn = re.search(r'min="([^"]*)"', inp)
        mx = re.search(r'max="([^"]*)"', inp)
        vl = re.search(r'value="([^"]*)"', inp)
        role = re.search(r'data-ly-role="(\w+)"', inp)
        rows.append((role.group(1) if role else "?",
                     mn.group(1) if mn else "", mx.group(1) if mx else "",
                     vl.group(1) if vl else ""))
        check("a handle carries a numeric min", bool(mn and mn.group(1).isdigit()),
              rows[-1][1])
        check("a handle carries a numeric max", bool(mx and mx.group(1).isdigit()),
              rows[-1][2])
        check("a handle carries a numeric value",
              bool(vl and vl.group(1).isdigit()), rows[-1][3])
    if len(rows) == 2:
        check("the low handle starts at min (the min date)",
              rows[0][3] == rows[0][1], rows[0])
        check("the high handle starts at max (the max date)",
              rows[1][3] == rows[1][2], rows[1])
        check("the two handles share ONE span", rows[0][1] == rows[1][1]
              and rows[0][2] == rows[1][2], str(rows))
        check("max is greater than min", int(rows[0][2]) > int(rows[0][1]),
              rows[0][2])

    # A spec with NO bounds at all must still produce a usable control, from
    # the payload's own temporal range.
    bare = _export_with({"bounds_kind": "datetime"})
    check("a spec with no bounds still gets a real range",
          'min="None"' not in bare and 'max="None"' not in bare)
    bi = re.findall(r'<input[^>]*type="range"[^>]*>', bare)
    check("it still has numeric bounds",
          bi and re.search(r'min="(\d+)"', bi[0]) is not None,
          bi[0][:80] if bi else "none")


def test_slider_fill_present():
    print("\n[19] the export ships the fill element and paints it")
    html = _export_with({"min": "2019-12-25 00:00:00",
                         "max": "2020-01-25 00:00:00",
                         "bounds_kind": "datetime"})
    check("the fill element is in the markup", 'class="ly-range-fill"' in html)
    check("it is inside the range box",
          re.search(r'<div class="ly-range"[^>]*><div class="ly-range-fill">', html)
          is not None)
    check("the fill is painted at load, not only on input",
          "function lyPaintAllRangeFills" in html)
    check("it is called on DOMContentLoaded",
          "DOMContentLoaded" in html and "lyPaintAllRangeFills" in html)
    check("it repaints when the window resizes",
          "addEventListener('resize',lyPaintAllRangeFills)" in html)


# --- 3. the timestamp control is gone ------------------------------------

def test_timestamp_control_removed():
    print("\n[19] the timestamp control is not on the panel")
    page = read("desktop/pages/dashboard_page.py")
    # The widget must not be constructed or added to the panel any more.
    check("no checkbox is constructed",
          'QCheckBox("Show report timestamp")' not in page)
    check("nothing is added to the info section",
          "info.add(self.chk_timestamp)" not in page)
    check("the attribute is explicitly None so readers stay safe",
          "self.chk_timestamp = None" in page)
    # But the SETTING survives: a saved session keeps its card.
    from services.export_service import EXPORT_DEFAULTS
    check("ex_timestamp is still a real setting",
          "ex_timestamp" in EXPORT_DEFAULTS)
    check("and it still defaults to OFF",
          EXPORT_DEFAULTS.get("ex_timestamp") is False,
          str(EXPORT_DEFAULTS.get("ex_timestamp")))


# --- 4. the row counter is honoured and off ------------------------------

def test_row_counter():
    print("\n[19] the row counter is off by default and actually honoured")
    import polars as pl
    from modules.report_data import build_report_payload_for_columns
    from services.export_service import EXPORT_DEFAULTS, build_export_report

    check("ex_meta defaults to OFF", EXPORT_DEFAULTS.get("ex_meta") is False,
          str(EXPORT_DEFAULTS.get("ex_meta")))

    df = pl.DataFrame({"category": ["a", "b"] * 50,
                       "amt": [float(i) for i in range(100)]})
    payload = build_report_payload_for_columns(df, ["amt", "category"])
    sl = [{"uid": "s1", "column": "category", "kind": "in", "widget": "list"}]

    off, _ = build_export_report([], "D", {}, editor=False, slicers=sl,
                                 report_payload=payload, kpis=[], report_specs={})
    # "Interactive:" also appears inside the live engine's own JavaScript (the
    # string it writes into the element), so the check must look at the
    # RENDERED element, not at the whole file.
    _banner = re.search(r'<div id="ly-live-banner"[^>]*>(.*?)</div>', off, re.S)
    check("the default export shows no row count",
          _banner is not None and "Interactive:" not in _banner.group(1),
          (_banner.group(1)[:60] if _banner else "no element"))
    check("the element still exists for the paint code to write into",
          'id="ly-live-banner"' in off)
    check("but it is hidden", 'id="ly-live-banner"' in off
          and "display:none" in off.split('id="ly-live-banner"')[1][:120],
          "hidden")

    on, _ = build_export_report([], "D", {"ex_meta": True}, editor=False,
                                slicers=sl, report_payload=payload,
                                kpis=[], report_specs={})
    check("opting in DOES show it", "Interactive:" in on)
    check("and it is visible when opted in",
          "display:none" not in on.split('id="ly-live-banner"')[1][:120])


# --- and the slider in a real browser ------------------------------------

def test_browser():
    print("\n[19] one track, two handles -- measured in real Chromium")
    import tempfile

    from PySide6.QtCore import QTimer, QUrl
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication

    html = _export_with({"min": "2019-12-25 00:00:00",
                         "max": "2020-01-25 00:00:00",
                         "bounds_kind": "datetime"})
    path = os.path.join(tempfile.mkdtemp(), "slider.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)

    app = QApplication.instance() or QApplication(sys.argv[:1])
    view = QWebEngineView()
    view.resize(1200, 600)
    view.show()
    out: dict = {}

    def done(res):
        out.update(json.loads(res) if isinstance(res, str) else (res or {}))
        app.quit()

    def probe():
        view.page().runJavaScript("""JSON.stringify((function(){
          var card=document.querySelector('.slicer');
          if(!card) return {none:true};
          var r=card.querySelectorAll('input[type=range]');
          if(r.length<2) return {ranges:r.length};
          var a=r[0].getBoundingClientRect(), b=r[1].getBoundingClientRect();
          var box=card.querySelector('.ly-range');
          var fill=card.querySelector('.ly-range-fill');
          return {
            ranges:r.length,
            one_line: Math.abs(a.top-b.top)<1.5
                      && Math.abs(a.left-b.left)<1.5
                      && Math.abs(a.width-b.width)<1.5,
            box_h: box?Math.round(box.getBoundingClientRect().height):null,
            track_transparent: getComputedStyle(r[0]).backgroundColor,
            fill_left: fill?fill.style.left:null,
            fill_width: fill?fill.style.width:null,
            lo_min: r[0].min, hi_max: r[1].max,
            lo_val: r[0].value, hi_val: r[1].value
          };
        })())""", 0, done)

    view.loadFinished.connect(lambda ok: QTimer.singleShot(6000, probe))
    view.load(QUrl.fromLocalFile(path))
    QTimer.singleShot(60_000, app.quit)
    app.exec()

    check("the range rendered", out.get("ranges") == 2, str(out.get("ranges")))
    check("both handles sit on ONE line", out.get("one_line") is True,
          f"{out.get('one_line')}")
    # Batch 21 grew the single track box from 22px to 24px and the handles from
    # 15px to 18px so a handle is a real target. What this check is about is
    # that there is ONE track and not two stacked ones, so it asserts a single
    # track's height range rather than a frozen pixel value -- two stacked
    # tracks were 44px+.
    check("the box is one track tall, not two stacked",
          20 <= (out.get("box_h") or 0) <= 26, str(out.get("box_h")))
    check("the native track is transparent",
          out.get("track_transparent") == "rgba(0, 0, 0, 0)",
          str(out.get("track_transparent")))
    check("the selected span is painted", out.get("fill_width") not in (None, ""),
          f"{out.get('fill_left')}..{out.get('fill_width')}")
    check("the low handle starts at the min date",
          out.get("lo_val") == out.get("lo_min"),
          f"{out.get('lo_val')} vs {out.get('lo_min')}")
    check("the high handle starts at the max date",
          out.get("hi_val") == out.get("hi_max"),
          f"{out.get('hi_val')} vs {out.get('hi_max')}")


def main() -> int:
    print("=" * 72)
    print("Batch 19 -- date slider, timestamp control, row counter")
    print("=" * 72)
    for fn in (test_range_css, test_slider_bounds, test_slider_fill_present,
               test_timestamp_control_removed, test_row_counter, test_browser):
        try:
            fn()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            check("section ran without crashing", False, repr(exc))

    print("\n" + "=" * 72)
    print(f"Results: {_PASS} passed, {_FAIL} failed out of {_PASS + _FAIL}")
    for name in _FAILURES:
        print(f"  - {name}")
    print("=" * 72)
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
