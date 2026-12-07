"""Batch 21 -- KPI padding, the Power BI slider, and finding a new card.

Three reports, in the user's words:

    "still there is padding in KPIs. I want very low or no padding at all"

    "this slider design is incorrect check another image where i shared power
     bi slider design"

    "it's difficult to select & find newly added slicer & KPI because it stays
     at background with no highlighted borders to detect"

WHAT WAS ACTUALLY WRONG

1. KPI PADDING. Measured in Chromium before changing anything: a 76px card
   with 56px of content, 8px of padding a side, and `justify-content: center`.
   So 21px of the card was empty, split 11px above the label and 11px under the
   value -- exactly what the two arrows pointed at. The 8px was not even coming
   from the .kpi CSS rule; it came from `ex_kpi_pad`, a per-card override that
   won. Padding is now 5px, the card packs to the top, and the 66px floor is
   recomputed from the new padding so the card gets the space back instead of
   holding it open as slack. Any slack left over grows the VALUE, because on a
   card whose content is one number a bigger number beats a bigger gap.

2. THE SLIDER. Power BI draws a range slicer as: a heading, two date boxes side
   by side, then one track with a handle at each end. Ours had the dates as a
   single read-only echo UNDER the track. Now: two editable date boxes ABOVE
   the track, one per end, over the handle they belong to; typing a date moves
   that handle and dragging updates the box. Handles are 18px on a thinner
   track so the handle reads as the control.

3. FINDING A NEW CARD. A newly added KPI or slicer is auto-placed wherever it
   will not overlap -- often under something, or at the edge -- and it looks
   exactly like every other card. There was no border, no marker, nothing to
   find it by. A new card is now outlined in the accent, tagged "just added"
   for a few seconds, raised above its neighbours and selected.

Run:  python scripts/test_batch21_padding_slider_reveal.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile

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


# ONE QWebEngineView PER PROCESS.
#
# An earlier version of this suite built a fresh view and called app.exec()
# again for the second browser check. It printed the section header, ran
# nothing, and exited 0 -- a silent pass over tests that never executed, which
# is the failure mode batch 19 was spent removing. The view and the application
# are pinned here and every browser check reuses them.
_APP = None
_VIEW = None


def _browser():
    global _APP, _VIEW
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv[:1])
    if _VIEW is None:
        _VIEW = QWebEngineView()
        # The viewport must be REAL. With no window and no explicit size,
        # window.innerWidth is 0, the percent-based tile geometry resolves to
        # nothing, and every getBoundingClientRect comes back as 0 or 2px --
        # which silently turned a spacing assertion into a comparison of
        # garbage (a card 2px wide reported a bottom gap of -362px and the
        # check "passed"). show() plus setFixedSize is what makes the
        # measurements mean anything.
        _VIEW.setMinimumSize(1000, 600)
        _VIEW.resize(1000, 600)
        _VIEW.show()
    return _APP, _VIEW


_GRABS: dict = {}


def _probe_many(jobs, wait_ms=1600) -> dict:
    """Load each (key, path_html, script) in ONE view and one event loop.

    A second ``app.exec()`` in the same process does NOT run -- it returns
    immediately, so every check after the first browser section silently never
    executed and the suite still exited 0. That is the same "a skip is not a
    pass" failure this project has already been bitten by, so the browser
    checks share a single session and assert that every job actually returned.
    """
    from PySide6.QtCore import QTimer, QUrl

    import tempfile

    app, view = _browser()
    results: dict = {}
    todo = list(jobs)
    state = {"job": None}
    _GRABS.clear()

    def on_load(ok):
        job = state["job"]
        if job is None:
            return

        def ask():
            view.page().runJavaScript(job[2], 0, done)

        QTimer.singleShot(wait_ms, ask)

    def done(res):
        job = state["job"]
        parsed = json.loads(res) if isinstance(res, str) else (res or {})
        results[job[0]] = parsed
        # A job may ask for the PIXELS as well as the DOM. Geometry derived
        # from CSS lied about the slider axis for two rounds, so at least one
        # check has to look at what was actually painted. The grab happens
        # here, inside the one session this process gets.
        if len(job) > 3 and job[3] and job[3].get("grab"):
            _GRABS[job[0]] = (view.grab(), parsed.get("_rect"))
        state["job"] = None
        if todo:
            start_next()
        else:
            app.quit()

    def start_next():
        job = todo.pop(0)
        key, html, script = job[0], job[1], job[2]
        opts = job[3] if len(job) > 3 else {}
        path = os.path.join(tempfile.mkdtemp(), f"{key}.html")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(html)
        state["job"] = (key, path, script, opts)
        view.load(QUrl.fromLocalFile(path))

    # Connect ONCE. Connecting inside the loop left the previous handler
    # attached, so the second load served the previous job's script against the
    # new document -- which returned nulls for everything.
    view.loadFinished.connect(on_load)
    QTimer.singleShot(0, start_next)
    QTimer.singleShot(120_000, app.quit)
    app.exec()
    return results


# --- 1. KPI padding ------------------------------------------------------

def test_kpi_padding_contract():
    print("\n[21] the KPI padding is one number, applied everywhere")
    from services.export_service import EXPORT_DEFAULTS

    check("the setting that actually reaches the card is 5px",
          EXPORT_DEFAULTS.get("ex_kpi_pad") == 5,
          str(EXPORT_DEFAULTS.get("ex_kpi_pad")))
    exp = read("backend/modules/echarts_export.py")
    check("the fallback for a missing setting is 5px", "ex_kpi_pad==null?5" in exp)
    check("the .kpi rule agrees", "padding:5px" in exp)
    check("the card packs to the TOP instead of centring in slack",
          ".kpi{{height:100%;width:100%;padding:5px;row-gap:0;display:flex;"
          "flex-direction:column;justify-content:flex-start" in exp)

    from modules.canvas_geometry import KPI_MIN_H
    check("the floor dropped with the padding (76 -> 66)", KPI_MIN_H == 66.0,
          str(KPI_MIN_H))
    ed = read("backend/modules/report_editor.py")
    check("the canvas uses the same floor", "var KPI_MIN_H = 66;" in ed)
    check("there is one definition of the KPI floor per renderer",
          ed.count("var KPI_MIN_H =") == 1)

    from modules.echarts_export import kpi_content_height
    need = kpi_content_height(32, 13)
    check("a default card's content fits the floor", need <= 66.0, f"{need:.1f}")
    check("and only just -- the floor is not padded for nobody",
          need > 60.0, f"{need:.1f}")


# --- 2. the Power BI slider ---------------------------------------------

def test_slider_static():
    print("\n[21] the slider is arranged the way Power BI arranges it")
    ed = read("backend/modules/report_editor.py")
    exp = read("backend/modules/echarts_export.py")

    check("the canvas has a date box per end",
          "data-ly-role', 'low-date'" in ed and "data-ly-role', 'high-date'" in ed)
    check("the canvas stacks boxes above the track",
          "body.appendChild(ends);\n        body.appendChild(rangeBox);" in ed)
    check("typing in a box moves its handle",
          "loIn.addEventListener('change'" in ed and "hiIn.addEventListener('change'" in ed)
    check("the old single echo line is retired in the export",
          ".ly-range-dates{{display:none}}" in exp)
    check("the export has the same two boxes",
          exp.count("data-ly-role=\"low-date\" value=") == 1
          and exp.count("data-ly-role=\"high-date\" value=") == 1,
          f"{exp.count('low-date')} low / {exp.count('high-date')} high tokens")
    check("the export prefills each box from its own end",
          "value=\"' + escape(_iso_day(low_ms)) + '\"" in exp
          and "value=\"' + escape(_iso_day(high_ms)) + '\"" in exp)
    check("the export's range body stacks",
          "_range_body_open" in exp and ".ly-range-body{{flex-direction:column" in exp)
    check("typing moves the export's handle too",
          "data-ly-range-date]" in exp and "Date.parse(String(box.value)" in exp)
    # The SIZE is not the point (18px was a guess); the point is that the
    # handle is a circle defined by ONE variable in both renderers, so the
    # fill's inset and the ball can never disagree about how big it is.
    check("the handle size is one shared variable in both renderers",
          "--ly-range-thumb" in ed and "--ly-range-thumb" in exp)
    check("neither renderer hard-codes a second handle size",
          "width: 18px" not in ed and "width:18px" not in exp)

    from modules.echarts_export import _iso_day
    check("an epoch becomes the YYYY-MM-DD a date box needs",
          _iso_day(1546300800000) == "2019-01-01", _iso_day(1546300800000))
    check("no epoch is an empty box, not 1970", _iso_day(0) == "", repr(_iso_day(0)))


def test_browser():
    print("\n[21] measured in real Chromium")
    import datetime as dt

    import polars as pl

    import modules.echarts_export as EX
    from modules.report_data import build_report_payload_for_columns
    from services.export_service import build_export_report

    kpi_html, _ = build_export_report(
        [], "D", {}, editor=False, report_payload=None,
        kpis=[{"label": "TOTAL AMT", "value": "91,222,429", "index": 0}],
        report_specs={},
        # BARE index: build_export_report namespaces it to "kpi-0" itself.
        # Passing "kpi:0" here silently missed and the card fell back to a
        # 2px-wide default -- with the text spilling out of it.
        kpi_geometry={"0": {"x": 40.0, "y": 40.0, "w": 700.0, "h": 66.0}})

    df = pl.DataFrame({"d": [dt.datetime(2019, 1, 1) + dt.timedelta(days=i)
                             for i in range(366)],
                       "v": [float(i) for i in range(366)]})
    payload = build_report_payload_for_columns(df, ["d", "v"])
    sl = [{"id": "s1", "column": "d", "widget": "slider", "kind": "range",
           "bounds_kind": "datetime", "scope": "report", "target": "", "title": "date"}]
    board = {"version": EX.BOARD_VERSION, "objects": [
        {"id": "s1", "kind": "slicer", "title": "date",
         "geometry": {"x": 80.0, "y": 40.0, "w": 880.0, "h": 170.0},
         "properties": {"column": "d", "widget": "slider", "kind": "range",
                        "scope": "report", "target": "",
                        "spec": {"min": "2019-01-01 00:00:00",
                                 "max": "2020-06-20 00:00:00",
                                 "bounds_kind": "datetime"}}}]}
    slider_html = EX.board_to_html(board, report_payload=payload, report_slicers=sl,
                                   report_kpis=[], report_specs={}, report_style={})

    kpi_js = """JSON.stringify((function(){
      var c=document.querySelector('.kpi-card'), k=document.querySelector('.kpi');
      var lbl=document.querySelector('.kpi-label'), val=document.querySelector('.kpi-value');
      var cr=c.getBoundingClientRect(), lr=lbl.getBoundingClientRect(), vr=val.getBoundingClientRect();
      var cs=getComputedStyle(k);
      return {card_w:Math.round(cr.width), card_h:Math.round(cr.height),
              pad:cs.padding, justify:cs.justifyContent,
              top_gap:Math.round(lr.top-cr.top), bottom_gap:Math.round(cr.bottom-vr.bottom),
              val_w:Math.round(vr.width), val_h:Math.round(vr.height),
              used_pct:Math.round((vr.bottom-lr.top)/cr.height*1000)/10};
    })())"""

    slider_js = """JSON.stringify((function(){
      var lo=document.querySelector('[data-ly-role=low-date]');
      var hi=document.querySelector('[data-ly-role=high-date]');
      var ends=document.querySelector('.ly-range-ends');
      var tr=document.querySelector('.ly-range');
      var r=x=>x?x.getBoundingClientRect():null;
      var er=r(ends), trr=r(tr), lr=r(lo), hr=r(hi);
      return {boxes:document.querySelectorAll('.ly-range-date').length,
              loVal:lo&&lo.value, hiVal:hi&&hi.value,
              above: er&&trr ? er.bottom <= trr.top + 1 : null,
              sideBySide: lr&&hr ? Math.abs(lr.top-hr.top)<2 : null,
              boxW: lr?Math.round(lr.width):null,
              echoHidden: (function(){var e=document.querySelector('[data-ly-range-dates]');
                 return !e || getComputedStyle(e).display==='none';})(),
              _rect: (function(){var r=document.querySelector('.ly-range').getBoundingClientRect();
                 return {x:r.left,y:r.top,w:r.width,h:r.height};})(),
              /* Two separate complaints, two separate measurements:
                 (a) the accent line must stay BETWEEN the two balls, and
                 (b) the ball centres and the line must share one axis.
                 Both are geometry, so both are read off the rendered box --
                 checking the CSS merely says what was asked for. */
              axis: (function(){
                 var box=document.querySelector('.ly-range');
                 var fill=box.querySelector('.ly-range-fill');
                 var inp=box.querySelector('input[data-ly-role=low]');
                 var bR=box.getBoundingClientRect(), fR=fill.getBoundingClientRect();
                 var th=parseFloat(getComputedStyle(box).getPropertyValue('--ly-range-thumb'))||16;
                 function pct(i){var mn=Number(i.min),mx=Number(i.max);return (Number(i.value)-mn)/(mx-mn);}
                 function cx(i){var r=i.getBoundingClientRect(),ins=th/2;
                    return r.left+ins+pct(i)*(r.width-2*ins);}
                 var lo2=box.querySelector('input[data-ly-role=low]');
                 var hi2=box.querySelector('input[data-ly-role=high]');
                 /* The native thumb is centred inside the input box, so its
                    centre is simply the box's own vertical midpoint. */
                 var iR=inp.getBoundingClientRect();
                 return {track_mid: Math.round((bR.top+bR.height/2)*10)/10,
                         ball_centre_y: Math.round((iR.top+iR.height/2)*10)/10,
                         fill_mid: Math.round((fR.top+fR.height/2)*10)/10,
                         fill_l: Math.round(fR.left*10)/10,
                         fill_r: Math.round(fR.right*10)/10,
                         ball_lo_x: Math.round(cx(lo2)*10)/10,
                         ball_hi_x: Math.round(cx(hi2)*10)/10,
                         thumb: th};
              })()};
    })())"""

    # The CANVAS is a different renderer: it builds the control in JavaScript
    # through __lytrizeSyncSlicers. Every defect in this batch that survived
    # the export fix lived here, so the same questions are asked of it.
    canvas_html, _ = build_export_report(
        [], "D", {}, editor=True, report_payload=payload, kpis=[],
        report_specs={}, slicers=sl,
        slicer_geometry={"0": {"x": 20.0, "y": 40.0, "w": 300.0, "h": 120.0}})

    canvas_js = """JSON.stringify((function(){
      window.__lytrizeSyncSlicers([{uid:'slicer-0',column:'d',widget:'slider',
        kind:'range',scope:'report',target:'',title:'dt',
        spec:{bounds_kind:'datetime',min_ms:1546300800000,max_ms:1592611200000,
              step_ms:86400000,low_ms:1546300800000,high_ms:1592611200000}}]);
      var box=document.querySelector('.ly-range');
      if(!box) return {error:'no range built'};
      var fill=box.querySelector('.ly-range-fill');
      var lo=box.querySelector('[data-ly-role=low]'), hi=box.querySelector('[data-ly-role=high]');
      var th=parseFloat(getComputedStyle(box).getPropertyValue('--ly-range-thumb'));
      var bR=box.getBoundingClientRect(), fR=fill.getBoundingClientRect();
      var tR=box.closest('.tile').getBoundingClientRect();
      function cx(i){var r=i.getBoundingClientRect(),ins=th/2,mn=Number(i.min),mx=Number(i.max);
        return r.left+ins+((Number(i.value)-mn)/(mx-mn))*(r.width-2*ins);}
      var _r=box.getBoundingClientRect();
      var dates=[].slice.call(document.querySelectorAll('.ly-range-date'));
      return {thumb:th,
              track_mid:Math.round((bR.top+bR.height/2)*10)/10,
              ball_centre_y:Math.round((lo.getBoundingClientRect().top+lo.getBoundingClientRect().height/2)*10)/10,
              fill_mid:Math.round((fR.top+fR.height/2)*10)/10,
              fill_l:Math.round(fR.left*10)/10, fill_r:Math.round(fR.right*10)/10,
              ball_lo_x:Math.round(cx(lo)*10)/10, ball_hi_x:Math.round(cx(hi)*10)/10,
              inside_tile: fR.left>=tR.left-1 && fR.right<=tR.right+1,
              tile_w:Math.round(tR.width), track_w:Math.round(bR.width),
              dates:dates.length,
              dates_fit: dates.every(function(e){return e.scrollWidth<=e.clientWidth+1;}),
              date_vals: dates.map(function(e){return e.value;}),
              _rect:{x:_r.left,y:_r.top,w:_r.width,h:_r.height}};
    })())"""

    out = _probe_many([("kpi", kpi_html, kpi_js),
                       ("slider", slider_html, slider_js, {"grab": True}),
                       ("canvas", canvas_html, canvas_js, {"grab": True})],
                      wait_ms=1800)

    kpi = out.get("kpi", {})
    slider = out.get("slider", {})
    canvas = out.get("canvas", {})
    check("every browser document actually ran",
          bool(kpi) and bool(slider) and bool(canvas), f"{sorted(out)}")

    print("  -- KPI card")
    check("the padding is 5px, not 8", kpi.get("pad") == "5px", str(kpi.get("pad")))
    check("the card packs from the top", kpi.get("justify") == "flex-start",
          str(kpi.get("justify")))
    # A card that collapsed to a couple of pixels also has no "gap" -- the text
    # simply spills outside it and the difference goes negative. Assert the
    # geometry is REAL before believing any spacing number derived from it.
    check("the card has a real width and height",
          (kpi.get("card_w") or 0) >= 200 and kpi.get("card_h") == 66,
          f"{kpi.get('card_w')}x{kpi.get('card_h')}")
    check("the value sits INSIDE the card",
          (kpi.get("val_h") or 0) <= 66 and (kpi.get("val_w") or 0) >= 40,
          f"{kpi.get('val_w')}x{kpi.get('val_h')}")
    check("no dead band under the value",
          0 <= kpi.get("bottom_gap", 99) <= 8, str(kpi.get("bottom_gap")))
    check("no dead band above the label",
          0 <= kpi.get("top_gap", 99) <= 8, str(kpi.get("top_gap")))
    check("the card is the 66px floor, not 76",
          kpi.get("card_h") == 66, str(kpi.get("card_h")))
    check("most of the card is content", kpi.get("used_pct", 0) >= 80,
          str(kpi.get("used_pct")))

    print("  -- date slider")
    check("two date boxes", slider.get("boxes") == 2, str(slider.get("boxes")))
    check("the boxes sit ABOVE the track", slider.get("above") is True,
          str(slider.get("above")))
    check("they are side by side", slider.get("sideBySide") is True)
    check("each is wide enough to read a date", (slider.get("boxW") or 0) >= 90,
          str(slider.get("boxW")))
    check("the low box shows the start date", slider.get("loVal") == "2019-01-01",
          str(slider.get("loVal")))
    check("the high box shows the end date", slider.get("hiVal") == "2020-06-20",
          str(slider.get("hiVal")))
    check("the duplicate echo line is gone", slider.get("echoHidden") is True)

    print("  -- the accent line and the two balls")
    ax = slider.get("axis") or {}
    check("the geometry was actually measured", bool(ax) and ax.get("thumb") == 16,
          f"{ax.get('thumb')}px thumb")
    check("the accent line runs from ball centre to ball centre",
          abs((ax.get("fill_l") or -99) - (ax.get("ball_lo_x") or 0)) <= 1.0
          and abs((ax.get("fill_r") or -99) - (ax.get("ball_hi_x") or 0)) <= 1.0,
          f"line {ax.get('fill_l')}..{ax.get('fill_r')} "
          f"balls {ax.get('ball_lo_x')}..{ax.get('ball_hi_x')}")
    check("the line is BETWEEN the balls, never past them",
          (ax.get("fill_l") or 0) >= (ax.get("ball_lo_x") or 0) - 1.0
          and (ax.get("fill_r") or 0) <= (ax.get("ball_hi_x") or 0) + 1.0)
    check("the ball centres sit ON the line's axis",
          abs((ax.get("ball_centre_y") or -99) - (ax.get("track_mid") or 0)) <= 1.0,
          f"balls at y={ax.get('ball_centre_y')}, line at y={ax.get('track_mid')}")
    check("and so does the line itself",
          abs((ax.get("fill_mid") or -99) - (ax.get("track_mid") or 0)) <= 1.0,
          f"line at y={ax.get('fill_mid')}, track at y={ax.get('track_mid')}")

    print("  -- the same, on the LIVE CANVAS")
    cv = canvas or {}
    check("the canvas really built a range control", cv.get("thumb") == 16,
          str(cv.get("error") or cv.get("thumb")))
    check("canvas: ball centres sit ON the line's axis",
          abs((cv.get("ball_centre_y") or -99) - (cv.get("track_mid") or 0)) <= 1.0,
          f"balls at y={cv.get('ball_centre_y')}, line at y={cv.get('track_mid')}")
    check("canvas: the fill is on that axis too",
          abs((cv.get("fill_mid") or -99) - (cv.get("track_mid") or 0)) <= 1.0,
          f"line at y={cv.get('fill_mid')}")
    check("canvas: the line joins ball centre to ball centre",
          abs((cv.get("fill_l") or -99) - (cv.get("ball_lo_x") or 0)) <= 1.0
          and abs((cv.get("fill_r") or -99) - (cv.get("ball_hi_x") or 0)) <= 1.0,
          f"line {cv.get('fill_l')}..{cv.get('fill_r')} "
          f"balls {cv.get('ball_lo_x')}..{cv.get('ball_hi_x')}")
    # The control used to spill OUT of the tile: the wrapper the canvas uses is
    # .slicer-controls, not the exporter's .slicer-body, so the stacking (and
    # the min-width:0 that lets it shrink) was never applied.
    check("canvas: the whole control stays INSIDE its card",
          cv.get("inside_tile") is True,
          f"track {cv.get('track_w')}px in a {cv.get('tile_w')}px card")
    check("canvas: two date boxes", cv.get("dates") == 2, str(cv.get("dates")))
    check("canvas: the dates are not clipped mid-string", cv.get("dates_fit") is True,
          str(cv.get("date_vals")))


# --- 2b. the axis, measured on PAINTED PIXELS ----------------------------
#
# The geometric probe above reads the input box's midpoint and assumes the
# native thumb is centred inside it. It is NOT -- Chrome measures the thumb's
# margin from the top of the track, and with margin-top:0 the ball sat 4px
# above the line. Every derived measurement said "one axis" while the picture
# plainly showed two. So this check looks at the actual pixels.

def _accent_rows(image, blue_min=150, red_max=130):
    """Count accent-coloured pixels in each row of a grabbed control."""
    rows = []
    for y in range(image.height()):
        n = 0
        for x in range(image.width()):
            c = image.pixelColor(x, y)
            if c.blue() > blue_min and c.red() < red_max:
                n += 1
        rows.append(n)
    return rows


def _band(rows, min_frac):
    """(first, last) row indices at or above ``min_frac`` of the peak."""
    peak = max(rows) if rows else 0
    if not peak:
        return None
    cut = peak * min_frac
    hits = [i for i, n in enumerate(rows) if n >= cut]
    return (hits[0], hits[-1]) if hits else None


def test_axis_pixels():
    """Read the slider's axis off the pixels grabbed in the browser session.

    Everything geometric above trusts the DOM's reported boxes. That is how a
    handle sitting 4px above its own line passed two rounds of checks: the box
    midpoint was correct and the thumb inside it was not centred. This is the
    check that cannot be fooled by a plausible box model.
    """
    print("\n[21] the axis, on painted pixels")
    check("both slider documents were captured", set(_GRABS) == {"slider", "canvas"},
          str(sorted(_GRABS)))

    for label, key in (("export", "slider"), ("canvas", "canvas")):
        shot, rect = _GRABS.get(key, (None, None))
        if shot is None or not rect:
            check(f"{label}: a shot of the control exists", False, str(rect))
            continue
        x, y = max(0, int(rect["x"]) - 6), max(0, int(rect["y"]) - 6)
        crop = shot.copy(x, y, int(rect["w"]) + 12, int(rect["h"]) + 12)
        rows = _accent_rows(crop.toImage())
        band, line = _band(rows, 0.01), _band(rows, 0.55)
        check(f"{label}: the control was actually painted",
              bool(rows) and max(rows) > 50, f"peak {max(rows) if rows else 0}px")
        if not (band and line):
            check(f"{label}: handles and line are both visible", False, str(rows))
            continue
        ball_mid = (band[0] + band[1]) / 2.0
        line_mid = (line[0] + line[1]) / 2.0
        check(f"{label}: the handles are centred on the line (pixels)",
              abs(ball_mid - line_mid) <= 1.0,
              f"handles {band} mid {ball_mid}, line {line} mid {line_mid}")
        check(f"{label}: the handles straddle the line evenly",
              abs((ball_mid - band[0]) - (band[1] - ball_mid)) <= 1.0,
              f"above {ball_mid - band[0]:.1f}, below {band[1] - ball_mid:.1f}")


# --- 3. finding a card you just added -----------------------------------

def test_reveal():
    print("\n[21] a newly added card announces itself")
    ed = read("backend/modules/report_editor.py")
    page = read("desktop/pages/dashboard_page.py")

    check("the canvas exposes a reveal function",
          "window.__lytrizeRevealNew = revealNew" in ed)
    check("the reveal marks the card", "classList.add('ly-new')" in ed)
    check("it selects the card too (so it can be dragged straight away)",
          "select(el);" in ed)
    check("it scrolls the card into view", "scrollIntoView" in ed)
    check("the mark clears itself", "clearTimeout(el.__lyNewTimer)" in ed)
    # The NUMBER is not the point; being above the editor's own chrome is:
    # 30 = selection outline, 35 = grip/handles, 40 = ghost + drag shadow.
    import re as _re
    _m = _re.search(r"\.ly-new \{ z-index: (\d+) !important", ed)
    check("the new card is raised above the editor chrome",
          bool(_m) and int(_m.group(1)) > 40,
          _m.group(1) if _m else "missing")
    check("there is a visible outline", ".ly-new > .ly-sel {" in ed)
    check("and a readable tag", "content: 'just added'" in ed)
    # The tag was clipped by the tile's own overflow:hidden on the first pass.
    check("the tag is kept inside the card, not hung outside it",
          "top: 3px; left: 8px;" in ed)

    check("adding a KPI reveals it",
          'f\'.kpi-card[data-kpi="{new_index}"]\'' in page)
    check("adding a slicer reveals it",
          page.count('f\'.slicer-card[data-slicer="{new_index}"]\'') == 2,
          str(page.count('f\'.slicer-card[data-slicer="{new_index}"]\'')))
    check("every add path uses the real new index",
          page.count("new_index = len(") == 3, str(page.count("new_index = len(")))


# --- 4. K/M/B/T and font family ------------------------------------------
#
# Two features the Card Appearance panel did not offer at all. Both are
# format-at-render-time decisions: the SAVED MODEL keeps the raw value and the
# card's chosen unit, so the canvas and the exported file cannot disagree.

def _single_quoted_family(source: str) -> bool:
    """True when the emitted declaration wraps the family in SINGLE quotes.

    The whole declaration goes inside style="...", so a double quote closes the
    attribute early and the rule vanishes -- while the source still reads
    correctly. Assert the character actually used, not that "font-family" is
    mentioned somewhere.
    """
    idx = source.find('kv_css.append(f"font-family:{fam}")')
    if idx < 0:
        return False
    window = source[max(0, idx - 400):idx]
    return "fam = \"'\"" in window


def test_unit_and_font_contract():
    print("\n[21] K/M/B/T and font family")
    from modules.kpi_units import UNITS, format_value

    check("the unit choices are the ones asked for",
          [v for _t, v in UNITS] == ["auto", "K", "M", "B", "T"],
          str([v for _t, v in UNITS]))

    cases = (("91,222,429", "M", "91.22M"), ("73,937,969.98", "M", "73.94M"),
             ("91,222,429", "K", "91,222K"), ("1,500", "K", "1.50K"),
             ("91222429", "auto", "91222429"), ("999", "M", "999"))
    for raw, unit, want in cases:
        got = format_value(raw, unit)[0]
        check(f"{raw} in {unit!r} shows {want}", got == want, got)

    # A unit that would LIE is corrected: 73.9M is not 0.07B, and a loss must
    # never render as "-0.00B".
    check("a too-large unit is demoted, not printed as 0.0x",
          format_value("73937969", "B")[0] in ("73.94M", "73,938K"),
          format_value("73937969", "B")[0])
    check("a loss does not round away to -0.00",
          not format_value("-4200000", "B")[0].startswith("-0.00"),
          format_value("-4200000", "B")[0])
    check("a value below 1000 keeps its digits under any unit",
          format_value("999", "K")[0] == "999", format_value("999", "K")[0])
    check("an unformattable value is shown exactly as it is",
          format_value("--", "M")[0] == "--", format_value("--", "M")[0])
    check("the exact value is always available for the tooltip",
          format_value("91,222,429", "M")[1] == "91,222,429")

    exp = read("backend/modules/echarts_export.py")
    ed = read("backend/modules/report_editor.py")
    dlg = read("desktop/widgets/kpi_dialog.py")
    svc = read("backend/services/export_service.py")

    check("the export formats the value at render time",
          "_kpi_format_value(_raw_value" in exp)
    check("the canvas has the same formatter", "lyKpiShorten" in ed)
    check("the exact value rides on the element for hover",
          'title="{escape(_exact)}"' in exp and "valueNode.title = fullVal" in ed)
    check("the dialog offers a unit", "cb_unit" in dlg)
    check("the dialog offers a font family", "cb_font" in dlg)
    check("a unit is remembered on the card", '_put("unit"' in dlg)
    check("a family is remembered on the card", '_put("font_family"' in dlg)

    # The family string is inside style="...", so a DOUBLE quote ends the
    # attribute early and the rule silently disappears -- it still looks
    # correct in the source and the card just falls back to the board font.
    check("the export quotes the family with SINGLE quotes",
          _single_quoted_family(exp), "single-quoted family")
    check("the global style pass does not overwrite a per-card family",
          "data-ly-nostyle-font" in exp and "data-ly-nostyle-font" in ed)
    check("the saved file embeds the chosen fonts (not the editor canvas)",
          "font_face_css(embed=True" in svc and "if not editor:" in svc)


# --- 5. the two regressions ------------------------------------------------

def test_no_undefined_handlers():
    """Every function a handler CALLS must exist in the document.

    The typed-date path called lyNotify(), which was never defined. JavaScript
    only notices at the moment of the call, so typing a date moved the handle,
    threw a ReferenceError and reported nothing -- the charts silently stopped
    filtering, with no error anywhere a user would look. This walks the
    integers of the emitted script and checks each lyXxx()/local function that
    is called is also declared.
    """
    import re

    print("\n[21] no handler calls a function that does not exist")
    for label, rel in (("canvas", "backend/modules/report_editor.py"),
                       ("export", "backend/modules/echarts_export.py")):
        src = read(rel)
        defined = set(re.findall(r"function\s+(ly[A-Za-z0-9_]+)\s*\(", src))
        defined |= set(re.findall(r"(?:var|let|const)\s+(ly[A-Za-z0-9_]+)\s*=\s*function", src))
        defined |= set(re.findall(r"(?:var|let|const)\s+(ly[A-Za-z0-9_]+)\s*=\s*[\(a-z]", src))
        # members are not in scope for this check (el.__lyNewTimer etc.)
        called = set(re.findall(r"(?<![.\w])(ly[A-Za-z0-9_]+)\s*\(", src))
        builtins = {"lytrize", "lyEditable"}
        missing = sorted(c for c in called - defined
                         if c not in builtins and not c.lower().startswith("lytrize"))
        check(f"{label}: every ly*() call has a definition", not missing,
              ", ".join(missing) or "none")

    ed = read("backend/modules/report_editor.py")
    check("typing a date notifies the app", "function lyNotify()" in ed)
    check("the typed path and the drag path share ONE notification route",
          "dispatchEvent(new Event('input'" in ed)


def test_reveal_survives_a_rebuild():
    """The reveal has to be re-applied after the document is replaced.

    Adding a card starts an off-thread column fetch and then a FULL rebuild. A
    highlight applied to the document that existed at that moment is wiped
    when the new one loads -- reproduced: the new card came back with z-index 2
    and no tag, i.e. looking exactly like every other card again.
    """
    print("\n[21] a just-added card is still highlighted after the rebuild")
    cv = read("desktop/widgets/report_canvas.py")
    page = read("desktop/pages/dashboard_page.py")
    ed = read("backend/modules/report_editor.py")

    check("the canvas can remember a reveal", "def remember_reveal" in cv)
    check("it is re-applied on the next load", "_pending_reveal" in cv)
    check("it is cleared once used", 'self._pending_reveal = ""' in cv)
    check("the page asks for it to be remembered",
          "canvas.remember_reveal(selector)" in page)
    check("the reveal is raised above the editor chrome",
          ".ly-new { z-index: 75 !important" in ed)
    # A chart's PLOT can reach past its tile; lifting only the tile left the
    # plot under the neighbouring card.
    check("a revealed chart lifts its card as well as its tile",
          ".chart-card.ly-new-inner { z-index: 85 !important; }" in ed
          and "ly-new-inner" in ed)


def main() -> int:
    print("=" * 72)
    print("Batch 21 -- KPI padding, Power BI slider, finding a new card")
    print("=" * 72)
    for fn in (test_kpi_padding_contract, test_slider_static, test_reveal,
               test_unit_and_font_contract, test_no_undefined_handlers,
               test_reveal_survives_a_rebuild, test_browser, test_axis_pixels):
        try:
            fn()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            check(f"{fn.__name__} ran without crashing", False, repr(exc))

    print("\n" + "=" * 72)
    print(f"Results: {_PASS} passed, {_FAIL} failed out of {_PASS + _FAIL}")
    for name in _FAILURES:
        print(f"  - {name}")
    print("=" * 72)
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
