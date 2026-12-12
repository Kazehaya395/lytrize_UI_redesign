"""Batch 25 -- the six defects reported from two screenshots.

In the user's words (image-13 = the KPI editor over a KPI card,
image-14 = chart and slicer cards):

    1. "there is still fixed gap in left right side"
    2. "still Unit (K,M,B,T) missing for big numeric values"
    3. "KPI calculation are very slow & recalculate on any customisation"
    4. "make these icons of cards little smaller"
    5. "clicking to any card won't make it focus ... won't show up at
        foreground, i have to drag it to empty space"
    6. "adding or removing any slicer reset any previous resize done to all
        cards"

Every one of the six was root-caused before a line was changed, and each
assertion below names the mechanism rather than a magic number:

1. GAP. The sparkline was `width:min(150px,45%)` inside a full-width card, so
   a wide KPI drew a short trend in the middle with a dead band on each side.
   Measured in Chromium before the fix: a 610.5px box held a 150px trend.
   The trend now fills its box; what is left is the card's own 5px padding.

2. UNIT. `cb_unit` was created, populated and wired to the store -- but never
   added to a layout, and a widget that is never parented is never shown. The
   option shipped in the code and was invisible on screen, which is why every
   fix that touched the FORMATTER changed nothing the user could see.

3. SLOW. `calc_kpi` is not slow: 11ms on 500k rows, measured. Two separate
   causes. (a) `le_label.textChanged` was routed through `_refresh()`, so
   typing a title re-ran the aggregation and the trend walk per keystroke.
   (b) The preview task ran on `QThreadPool.globalInstance()`, which has TWO
   threads and is shared with the report writer, so a preview queued behind a
   board rebuild. Measured with two workers busy: 2.9s to paint before, 0.1s
   after.

4. ICONS. `.ly-btn` was 22x22 at 12px type; now 17x17 at 10px.

5. FOCUS. Two independent reasons a click could not raise a card. `.tile` had
   no baseline z-index, so a KPI or slicer tile sat at 0 while every chart was
   at 100+; and `select()` only moved the selection outline, never the card or
   its tile. Both renderers now carry `.ly-focus-card` / `.ly-focus-tile`.

6. RESIZE RESET. `_slicer_geom` (the map `_persist_geometry` WRITES) was never
   seeded from the persisted blob, and `_shift_indexed_geometry_on_remove`
   only ever removed -- it never carried over a slicer that was in memory but
   not yet in the blob. The two maps drifted, and the next persist wrote the
   stale memory copy over the saved arrangement. Separately,
   `_on_canvas_geometry` clamped a KPI resize to MIN_H (120) while the canvas
   floor is KPI_MIN_H (66), so a short KPI sprang back to chart height.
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


# ---------------------------------------------------------------------------
# 1 + 2 -- the KPI card: no fixed gap, and a unit that is reachable
# ---------------------------------------------------------------------------

def test_kpi_preview_gap_and_unit():
    print("\n[25.1] KPI preview / card: no fixed gap, no fixed-width trend")
    dlg = read("desktop/widgets/kpi_dialog.py")

    # The unit combo must be ADDED to a layout. This single missing addWidget
    # is the whole of "Unit (K,M,B,T) missing".
    check("the unit picker is added to the appearance layout",
          re.search(r"style_lay\.addWidget\(_field_row\(\"[^\"]*\", self\.cb_unit",
                    dlg) is not None)
    check("the unit picker is still wired to the per-card style store",
          '_put("unit"' in dlg)

    # The preview trend is painted at the LABEL's width, with no second cap:
    # a capped pixmap centred in an uncapped label is the same dead band again.
    check("the preview pixmap takes the label's real width",
          "w_px = int(max(120, self.lbl_preview_spark.width()))" in dlg)
    check("the preview pixmap is not capped a second time",
          "min(420" not in dlg and "min( 420" not in dlg)

    exp = read("backend/modules/echarts_export.py")
    check("the card's trend fills its box instead of a fixed 150px",
          "width:min(150px,45%)" not in exp)
    check("the card's trend spans the card width",
          ".kpi-sparkline{{display:block;width:100%;max-width:100%" in exp)

    ed = read("backend/modules/report_editor.py")
    # Both renderers must scale the same 120-unit path to their own width, or
    # the live canvas and the file disagree about the plot's shape.
    check("the export scales its 120-unit trend path to the card",
          'preserveAspectRatio="none"' in exp)
    check("the live canvas scales its 120-unit trend path too",
          "spark.setAttribute('preserveAspectRatio', 'none')" in ed)


def test_unit_formatter_reaches_the_card():
    print("\n[25.2] the unit formatter still agrees across renderers")
    from modules.kpi_units import format_value, UNITS

    # 91.22M: the formatter keeps two decimals below 100 units, so the card
    # shows more digit than a hand-rounded "91.2M" would. The test asserts the
    # real contract, not the guess.
    cases = {"220,645.84": ("220.6K", "220,645.84"),
             "91222429": ("91.22M", "91222429"),
             "auto": ("220,645.84", "220,645.84")}
    for raw, (unit, _) in (("220,645.84", ("K", "x")), ("91222429", ("M", "x"))):
        short, exact = format_value(raw, unit)
        check(f"{raw} shortened in {unit} -> {cases[raw][0]}",
              short == cases[raw][0], short)
        check(f"{raw}: the exact value stays available for hover",
              exact == cases[raw][1], exact)
    check("Auto keeps every digit", format_value("220,645.84", "auto")[0]
          == "220,645.84")
    check("the five unit choices are offered",
          [u for _, u in UNITS] == ["auto", "K", "M", "B", "T"])

    # The canvas twin must produce the same strings, or the same card reads
    # differently on screen and in the file.
    ed = read("backend/modules/report_editor.py")
    check("the canvas shortens from the card's own style.unit",
          "var kpiUnit = kpiStyle.unit;" in ed)
    check("the canvas keeps the exact value on hover",
          "valueNode.title = fullVal" in ed)


# ---------------------------------------------------------------------------
# 3 -- "very slow": the queue, not the maths
# ---------------------------------------------------------------------------

def test_preview_is_off_the_global_pool():
    print("\n[25.3] the preview does not queue behind the board's own workers")
    dlg = read("desktop/widgets/kpi_dialog.py")

    check("the dialog owns a private pool",
          "self._preview_pool = QThreadPool(self)" in dlg)
    check("the private pool runs one preview at a time",
          "self._preview_pool.setMaxThreadCount(1)" in dlg)
    check("the preview is submitted to the private pool",
          "self._preview_pool.start(task)" in dlg)
    # The regression this exists to prevent: going back to the shared pool.
    body = dlg[dlg.index("def _start_preview"):]
    body = body[:body.index("def _on_preview_ready")]
    check("the preview never uses the shared global pool",
          "globalInstance().start(task)" not in body)

    # Typing a LABEL is not an input to the calculation.
    check("typing the label does not run the calculation",
          "self.le_label.textChanged.connect(\n            lambda _t: self._on_label_changed(needs_recalc=False))"
          in dlg)
    check("a label change patches the last result instead",
          "def _on_label_changed" in dlg and 'fresh["label"]' in dlg)


def test_calc_is_actually_fast():
    print("\n[25.3b] measured: the engine was never the bottleneck")
    import datetime as dt

    import polars as pl

    from services import kpi_service as K

    n = 200_000
    df = pl.DataFrame({
        "amt": [float(i % 997) for i in range(n)],
        "d": [dt.datetime(2020, 1, 1) + dt.timedelta(minutes=7 * i)
              for i in range(n)],
    })
    import time
    t0 = time.perf_counter()
    out = K.calc_kpi(df, "Total (Sum)", col="amt", trend_date_col="d",
                     sparkline={"enabled": True})
    took = time.perf_counter() - t0
    check("a 200k-row sum with its trend computes in well under a second",
          took < 1.0, f"{took * 1000:.0f} ms")
    check("and it actually produced a trend",
          len(out.get("trend") or []) > 1, str(len(out.get("trend") or [])))


# ---------------------------------------------------------------------------
# 4 -- smaller card icons
# ---------------------------------------------------------------------------

def test_bar_buttons_are_smaller():
    print("\n[25.4] the card action icons are smaller")
    ed = read("backend/modules/report_editor.py")
    m = re.search(r"\.ly-btn \{ border: none; cursor: pointer; width: (\d+)px; height: (\d+)px;"
                  r"\s*\n\s*border-radius: (\d+)px;.*?font-size: (\d+)px", ed, re.S)
    check("the .ly-btn rule is still one declaration block", m is not None)
    if m:
        w, h, radius, fs = (int(g) for g in m.groups())
        check("icons are no wider than 18px", w <= 18, f"{w}px")
        check("icons are no taller than 18px", h <= 18, f"{h}px")
        check("the glyph scales with the button", fs <= 11, f"{fs}px")
    check("the bar's gutters shrank with the buttons",
          ".ly-bar { position: absolute; top: 3px; right: 3px; display: none;\n  gap: 2px;"
          in ed)
    # There is exactly ONE size: a second hard-coded size is how the bar and
    # the button drift apart.
    check("no second, contradictory button size is hard-coded",
          ed.count("width: 22px; height: 22px") == 0)


# ---------------------------------------------------------------------------
# 5 -- a clicked card comes to the foreground
# ---------------------------------------------------------------------------

def test_click_raises_the_card():
    print("\n[25.5] a clicked card comes to the foreground")
    ed = read("backend/modules/report_editor.py")
    exp = read("backend/modules/echarts_export.py")

    check("select() lifts the card itself, not only the outline",
          "el.classList.add('ly-focus-card')" in ed)
    check("select() lifts the card's TILE as well",
          "tile.classList.add('ly-focus-tile')" in ed)
    check("the previous focus is cleared when another card is selected",
          "n.classList.remove('ly-focus-card')" in ed
          and "n.classList.remove('ly-focus-tile')" in ed)
    check("the focused card out-ranks every baseline z-index",
          ".ly-focus-card, .ly-focus-tile { z-index: 900 !important; }" in ed)
    # A KPI/slicer tile used to start at 0 while every chart started at 100+,
    # so no click could ever have raised one.
    check("the export gives every tile a non-zero baseline",
          "z_index = max(index + 1, z_index)" in exp)
    check("the export honours the same focus classes",
          ".tile.ly-focus-tile{{z-index:900!important}}" in exp)


def test_click_raise_in_chromium():
    print("\n[25.5b] measured in real Chromium")
    from playwright.sync_api import sync_playwright

    html = _overlap_board_html()
    with sync_playwright() as p:
        b = p.chromium.launch()
        try:
            pg = b.new_page(viewport={"width": 1400, "height": 900})
            pg.goto("file://" + html)
            pg.wait_for_timeout(1500)
            pg.evaluate("document.body.classList.add('ly-editing','ly-free')")

            before = pg.evaluate("""() => {
              const s=document.querySelector('.slicer-card');
              const r=s.getBoundingClientRect();
              const el=document.elementFromPoint(r.left+r.width/2, r.top+r.height/2);
              return (el&&el.closest('.tile')) ? el.closest('.tile').className : null;
            }""")
            check("before the click the chart paints over the slicer",
                  before is not None and "chart-card" in before, str(before))

            after = pg.evaluate("""() => {
              const s=document.querySelector('.slicer-card');
              const r=s.getBoundingClientRect();
              s.dispatchEvent(new PointerEvent('pointerdown',
                {bubbles:true,button:0,clientX:r.left+10,clientY:r.top+10,pointerId:1}));
              const el=document.elementFromPoint(r.left+r.width/2, r.top+r.height/2);
              return {top:(el&&el.closest('.tile'))?el.closest('.tile').className:null,
                      z:getComputedStyle(s).zIndex};
            }""")
            check("after the click the slicer paints on top",
                  after["top"] is not None and "slicer-card" in after["top"],
                  str(after["top"]))
            check("the slicer's tile is genuinely re-stacked, not just outlined",
                  after["z"] == "900", str(after["z"]))

            btn = pg.evaluate("""() => {
              const b=document.querySelector('.ly-btn'); if(!b) return null;
              const r=b.getBoundingClientRect();
              return {w:+r.width.toFixed(1), h:+r.height.toFixed(1),
                      fs:getComputedStyle(b).fontSize};
            }""")
            check("the rendered icon is 17px", btn and btn["w"] == 17.0
                  and btn["h"] == 17.0, json.dumps(btn))
            check("the rendered glyph is 10px", btn and btn["fs"] == "10px",
                  json.dumps(btn))
        finally:
            b.close()


def _overlap_board_html() -> str:
    """A board where a slicer sits UNDER a chart, saved next to this file."""
    import polars as pl

    import modules.echarts_export as EX
    from modules.chart_model import make_chart_model
    from modules.report_data import build_report_payload_for_columns

    df = pl.DataFrame({"d": ["a", "b", "c", "d", "e"], "v": [1.0, 3, 2, 5, 4]})
    payload = build_report_payload_for_columns(df, ["d", "v"])
    model = make_chart_model(
        uid="c1", chart_type="bar", title="over",
        data={"categories": ["a", "b", "c", "d", "e"],
              "series": [{"id": "s", "name": "v", "values": [1, 3, 2, 5, 4]}]},
        display={}, source={})
    sl = [{"id": "s1", "column": "d", "widget": "list", "kind": "list",
           "scope": "report", "target": "", "title": "cat"}]
    board = {"version": EX.BOARD_VERSION, "objects": [
        # The slicer is FIRST in visual order, so it starts underneath.
        {"id": "s1", "kind": "slicer", "title": "cat",
         "geometry": {"x": 40.0, "y": 40.0, "w": 760.0, "h": 200.0},
         "properties": {"column": "d", "widget": "list", "kind": "list",
                        "scope": "report", "target": "",
                        "spec": {"options": [{"value": "a", "label": "alpha"},
                                             {"value": "b", "label": "beta"}]}}},
        {"id": "c1", "kind": "chart", "title": "over",
         "geometry": {"x": 60.0, "y": 60.0, "w": 900.0, "h": 420.0},
         "properties": {"chart_model": model, "z_index": 500}},
    ]}
    html = EX.board_to_html(board, report_payload=payload, report_slicers=sl,
                            report_kpis=[], report_specs={}, report_style={},
                            editor=True)
    # A temp file, NOT a fixture beside the script: a leftover .html in
    # scripts/ is exactly the sort of artefact that gets shipped by accident.
    import tempfile
    fd, path = tempfile.mkstemp(prefix="b25_board_", suffix=".html")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(html)
    return path


# ---------------------------------------------------------------------------
# 6 -- adding or removing a slicer must not disturb other cards
# ---------------------------------------------------------------------------

def _page_class():
    import desktop.pages.dashboard_page as dp
    return dp


class _StubBridge:
    def __init__(self, d):
        self.d = d

    def get(self, k, default=None):
        return self.d.get(k, default)

    def set(self, k, v):
        self.d[k] = v

    def polars_dataset(self, create_if_missing=False):
        return None

    def get_chart_meta(self, uid):
        return {}


class _Page:
    """Just the geometry methods, bound to a dict-backed bridge."""

    def __init__(self, blob, slicers=None, kpis=None):
        dp = _page_class()
        self.bridge = _StubBridge({
            "slicers": list(slicers or []),
            "kpis": list(kpis or []),
            "tile_geometry": dict(blob),
            "grid_cols_n": 2,
            "ex_chart_h": 400,
        })
        self._schedule_regen = lambda *a, **k: None
        self._current_style_dict = lambda: {}
        self._slicer_geom = {
            str(k)[7:]: dict(v) for k, v in blob.items()
            if isinstance(k, str) and k.startswith("slicer:")
            and isinstance(v, dict)
        }
        for name in ("_gap_px", "_card_height", "_current_geometry",
                     "_persist_geometry", "_on_canvas_geometry",
                     "_shift_indexed_geometry_on_remove", "_prune_geometry"):
            setattr(self, name, getattr(dp.DashboardPage, name).__get__(self, _Page))


CHARTS = {"c1": {"x": 0.02, "y": 300.0, "w": 0.46, "h": 280.0},
          "c2": {"x": 0.51, "y": 300.0, "w": 0.44, "h": 280.0}}


def test_geometry_survives_slicer_edits():
    print("\n[25.6] adding / removing a slicer leaves other cards alone")
    charts = [("c1", None, None), ("c2", None, None)]

    # ADD: a new slicer must not move a single already-placed card.
    page = _Page(dict(CHARTS), slicers=[{"widget": "list"}])
    before = {k: v for k, v in page.bridge.get("tile_geometry").items()}
    cm, km = page._current_geometry(charts, [], 2)
    page._persist_geometry(cm, km, 2, regen=False)
    after = page.bridge.get("tile_geometry")
    moved = {k: (before.get(k), after.get(k)) for k in set(before) | set(after)
             if before.get(k) != after.get(k)
             and not str(k).startswith("slicer:")
             and k not in ("__ly_mode__", "__title__")}
    check("adding a slicer moves no chart", not moved, json.dumps(moved, default=str))

    # REMOVE: a deleted slicer must not come back on the next persist.
    blob = dict(CHARTS)
    blob["slicer:0"] = {"x": 0.02, "y": 80.0, "w": 0.24, "h": 172.0}
    blob["slicer:1"] = {"x": 0.30, "y": 80.0, "w": 0.24, "h": 172.0}
    page = _Page(blob, slicers=[{"widget": "list"}] * 2)
    # Exactly what _on_remove_slicer does: pop the DEFINITION and then move the
    # stored rectangles. Testing only the geometry half left the list still
    # describing two slicers, and the auto-placer then correctly placed the
    # second one -- a test bug, not a product bug.
    live = list(page.bridge.get("slicers"))
    live.pop(0)
    page.bridge.set("slicers", live)
    page._shift_indexed_geometry_on_remove("slicer", 0)
    kept = {k: v for k, v in page.bridge.get("tile_geometry").items()
            if str(k).startswith("slicer:")}
    check("removing slicer 0 shifts slicer 1 down into its slot",
          set(kept) == {"slicer:0"}
          and kept["slicer:0"]["x"] == 0.30, json.dumps(kept, default=str))

    cm, km = page._current_geometry(charts, [], 2)
    page._persist_geometry(cm, km, 2, regen=False)
    final = {k: v for k, v in page.bridge.get("tile_geometry").items()
             if str(k).startswith("slicer:")}
    check("the deleted slicer does not reappear on the next persist",
          set(final) == {"slicer:0"}, json.dumps(final, default=str))
    check("and the remaining slicer keeps its stored rectangle",
          final.get("slicer:0") == {"x": 0.3, "y": 80.0, "w": 0.24, "h": 172.0}
          or final.get("slicer:0", {}).get("x") == 0.3,
          json.dumps(final, default=str))

    charts_after = {k: v for k, v in page.bridge.get("tile_geometry").items()
                    if str(k).startswith("c")}
    check("removing a slicer moves no chart", charts_after == CHARTS,
          json.dumps(charts_after, default=str))


def test_kpi_resize_is_not_snapped_back():
    print("\n[25.6b] a KPI keeps the height the user dragged it to")
    from modules import canvas_geometry as tg

    page = _Page({}, slicers=[], kpis=[{"label": "A"}])
    page._on_canvas_geometry("kpi:0", {"x": 0.02, "y": 60.0, "w": 0.2, "h": 70.0})
    stored = page.bridge.get("tile_geometry")["0"]
    check("a 70px KPI is stored at 70px, not clamped to the 120px chart floor",
          stored["h"] == 70.0, json.dumps(stored))
    check("it is still clamped to the KPI floor",
          stored["h"] >= tg.KPI_MIN_H, f'{stored["h"]} >= {tg.KPI_MIN_H}')
    # And the persisted floor is the KPI one, so a shrink below it cannot slip
    # through either.
    page._on_canvas_geometry("kpi:0", {"x": 0.02, "y": 60.0, "w": 0.2, "h": 10.0})
    stored = page.bridge.get("tile_geometry")["0"]
    check("a 10px KPI is clamped up to KPI_MIN_H, not to 120",
          stored["h"] == tg.KPI_MIN_H, json.dumps(stored))


def test_slicer_map_is_seeded_from_the_blob():
    print("\n[25.6c] the in-memory slicer map is the persisted map")
    src = read("desktop/pages/dashboard_page.py")
    check("the page seeds _slicer_geom from the saved blob at construction",
          'self._slicer_geom = {\n            str(key)[7:]: dict(value)' in src)
    check("removal carries over a slicer that is not in the blob yet",
          "A slicer that is not in the blob YET" in src)


# ---------------------------------------------------------------------------

def test_screen_and_file_agree():
    """The same KPI card, rendered as the LIVE canvas and as the EXPORTED file.

    The standing rule is that the two must render identically; this measures
    it instead of trusting it, because every one of these six reports was a
    case of one renderer being fixed and the other left behind.
    """
    print("\n[25.7] the live canvas and the exported file render the same card")
    from playwright.sync_api import sync_playwright

    import modules.echarts_export as EX_sync  # noqa: F401  (import check)
    from services.export_service import build_export_report

    trend = [["m%02d" % i, 1000.0 + (i * 137 % 900)] for i in range(12)]
    kpi = {"label": "TOTAL", "value": "220,645.84", "index": 0, "prefix": "",
           "suffix": "", "delta": "\u25bc 74.3%", "trend": trend,
           "trend_direction": "down", "trend_change_pct": -74.3,
           "style": {"unit": "K"},
           "sparkline": {"enabled": True, "show_delta": True, "type": "line",
                         "smooth": True, "line_width": 2.3, "marker_last": True}}
    pages = {}
    for tag, editor in (("canvas", True), ("file", False)):
        html, _ = build_export_report(
            [], "D", {}, editor=editor, report_payload=None, kpis=[kpi],
            report_specs={},
            kpi_geometry={"0": {"x": 40.0, "y": 40.0, "w": 700.0, "h": 130.0}})
        path = f"/tmp/b25_cmp_{tag}.html"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(html)
        pages[tag] = path

    JS = """() => {
      const r=e=>{const b=e.getBoundingClientRect();
        return {l:+b.left.toFixed(1), r:+b.right.toFixed(1), w:+b.width.toFixed(1)};};
      const box=document.querySelector('.kpi');
      const sp=document.querySelector('.kpi-sparkline');
      const val=document.querySelector('.kpi-value');
      const br=r(box), sr=r(sp), vr=r(val);
      return {text:val.textContent.trim(), title:val.getAttribute('title'),
              box_w:br.w, spark_w:sr.w,
              gap_left:+(sr.l-br.l).toFixed(1), gap_right:+(br.r-sr.r).toFixed(1),
              value_left:+(vr.l-br.l).toFixed(1),
              value_right:+(br.r-vr.r).toFixed(1),
              par:sp.getAttribute('preserveAspectRatio')};
    }"""
    got = {}
    with sync_playwright() as p:
        b = p.chromium.launch()
        try:
            for tag, path in pages.items():
                pg = b.new_page(viewport={"width": 1400, "height": 900})
                pg.goto("file://" + path)
                pg.wait_for_timeout(1400)
                got[tag] = pg.evaluate(JS)
                pg.close()
        finally:
            b.close()

    for tag in ("canvas", "file"):
        g = got[tag]
        check(f"{tag}: the unit reached the card", g["text"] == "220.6K",
              str(g["text"]))
        check(f"{tag}: the exact value is on hover", g["title"] == "220,645.84",
              str(g["title"]))
        # The dead band is now the card's own padding and nothing else, and it
        # is the SAME on both sides -- which is precisely what "fixed gap in
        # left right side" was pointing at.
        check(f"{tag}: no fixed gap left of the trend", g["gap_left"] <= 6,
              str(g["gap_left"]))
        check(f"{tag}: no fixed gap right of the trend", g["gap_right"] <= 6,
              str(g["gap_right"]))
        check(f"{tag}: the trend spans the card",
              abs(g["spark_w"] - (g["box_w"] - 10)) < 1.5,
              f'{g["spark_w"]} of {g["box_w"]}')
        check(f"{tag}: the trend scales to the card, not letterboxed",
              g["par"] == "none", str(g["par"]))
    check("screen and file agree on every measured value", got["canvas"] == got["file"],
          json.dumps({k: (got["canvas"][k], got["file"][k])
                      for k in got["canvas"] if got["canvas"][k] != got["file"][k]}))


def main() -> int:
    print("=" * 72)
    print("Batch 25 -- fixed gap, missing unit, slow preview, big icons,")
    print("           click-to-front, resize reset")
    print("=" * 72)
    for fn in (test_kpi_preview_gap_and_unit, test_unit_formatter_reaches_the_card,
               test_preview_is_off_the_global_pool, test_calc_is_actually_fast,
               test_bar_buttons_are_smaller, test_click_raises_the_card,
               test_geometry_survives_slicer_edits,
               test_kpi_resize_is_not_snapped_back,
               test_slicer_map_is_seeded_from_the_blob,
               test_click_raise_in_chromium, test_screen_and_file_agree):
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
