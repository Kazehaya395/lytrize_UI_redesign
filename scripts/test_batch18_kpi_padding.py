"""Batch 18 -- the KPI card must not be padded out.

The user's report, in their words:

    "mother fucker , why still padding in KPI card?"

with arrows pointing at the dead space on all four sides of a KPI card showing
"TOTAL FRAUD COUNT 7,506". It was not padding in the CSS sense: the card was
PINNED 120px tall (the CHART floor) while its label and value needed ~55px, and
`.kpi` centres its content, so the surplus appeared as an equal dead band above
and below the number.

Measured before the fix, in real Chromium: card 120px, content 71px, 46% dead.

This is the same mistake TITLE_MIN_H and SLICER_MIN_H exist to prevent, one card
type later -- so the fix follows the same shape: a per-card floor, honoured by
Python, the canvas JS and the export, plus grow-to-fit so a user who raises the
type size cannot clip the number.

Run:  python scripts/test_batch18_kpi_padding.py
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


# --- the floor exists and is per-card-type ---------------------------------

def test_floors():
    print("\n[18] a KPI has its own floor, below the chart floor")
    from modules.canvas_geometry import (KPI_MIN_H, MIN_H, TITLE_MIN_H,
                                         SLICER_MIN_H, min_h_for_uid)
    check("a KPI floor exists", isinstance(KPI_MIN_H, float), str(KPI_MIN_H))
    check("the KPI floor is below the CHART floor", KPI_MIN_H < MIN_H,
          f"{KPI_MIN_H} < {MIN_H}")
    check("the KPI floor is above the title floor", KPI_MIN_H > TITLE_MIN_H,
          f"{KPI_MIN_H} > {TITLE_MIN_H}")
    # Batch 21 reduced the card's padding from 8px to 5px a side, so the
    # content it has to fit dropped by 6px (71 -> 66). The floor must still fit
    # the content -- that is the invariant, not the number.
    from modules.echarts_export import kpi_content_height as _kch
    check("the KPI floor fits the estimated default content",
          KPI_MIN_H >= _kch(), f"{KPI_MIN_H} >= {_kch():.1f}")

    # Every spelling that reaches the floor helper must resolve to KPI_MIN_H.
    for uid in ("0", "1", "kpi:0", "kpi-0"):
        check(f"floor({uid!r}) is the KPI floor",
              min_h_for_uid(uid) == KPI_MIN_H, str(min_h_for_uid(uid)))
    check("a chart uid still gets the CHART floor",
          min_h_for_uid("c3a1b") == MIN_H, str(min_h_for_uid("c3a1b")))
    check("the title keeps its own floor",
          min_h_for_uid("__title__") == TITLE_MIN_H)
    check("a slicer keeps its own floor",
          min_h_for_uid("slicer:0") == SLICER_MIN_H)

    # And clamping cannot push a KPI back up to the chart floor.
    from modules.canvas_geometry import clamp_all
    out = clamp_all({"0": {"x": 0.02, "y": 10, "w": 0.3, "h": 40}})
    check("a too-short stored KPI clamps to the KPI floor, not 120",
          out["0"]["h"] == KPI_MIN_H, str(out["0"]["h"]))


# --- a NEW kpi is placed at that floor -------------------------------------

def test_auto_place():
    print("\n[18] a brand-new KPI is placed at the KPI floor")
    from modules.canvas_geometry import (auto_place, KPI_MIN_H, GAP_PX,
                                         canvas_height)
    placed = auto_place(["kpi-0"], existing={}, gap_px=GAP_PX,
                        h=KPI_MIN_H, min_h=KPI_MIN_H,
                        floor_px=canvas_height({}, GAP_PX))
    check("auto_place honours the KPI height", placed["kpi-0"]["h"] == KPI_MIN_H,
          str(placed["kpi-0"]["h"]))

    # The trap: auto_place defaults min_h to MIN_H, which silently overrode h.
    naive = auto_place(["kpi-0"], existing={}, gap_px=GAP_PX, h=KPI_MIN_H,
                       floor_px=0.0)
    check("passing h WITHOUT min_h is the bug this guards against",
          naive["kpi-0"]["h"] == 120.0, str(naive["kpi-0"]["h"]))

    for rel in ("desktop/pages/dashboard_page.py",
                "backend/services/export_service.py"):
        src = read(rel)
        idx = src.find("kpi_map = tile_geometry.auto_place")
        if idx < 0:
            idx = src.find("kpi_uids if u not in merged")
        check(f"{rel} passes min_h as well as h", "min_h=" in src[idx:idx + 400],
              rel)


# --- the export renders it at the floor ------------------------------------

def test_export_height():
    print("\n[18] the exported card is the KPI height, not 120")
    import polars as pl
    from modules.report_data import build_report_payload_for_columns
    from modules.canvas_geometry import KPI_MIN_H
    from services.export_service import build_export_report

    df = pl.DataFrame({"category": ["a", "b"] * 50,
                       "amt": [float(i) for i in range(100)]})
    payload = build_report_payload_for_columns(df, ["amt", "category"])
    kpi = {"id": "0", "kind": "kpi", "title": "T",
           "properties": {"label": "TOTAL FRAUD COUNT", "value": "7,506",
                          "value_col": "amt", "agg": "sum"}}
    html, _ = build_export_report([], "K", {"ex_kpi_pad": 8}, editor=False,
                                  slicers=[], report_payload=payload,
                                  kpis=[kpi], report_specs={})
    m = re.search(r'class="tile kpi-card"[^>]*style="([^"]*)"', html)
    check("the KPI tile rendered", m is not None)
    got = float(re.search(r"height:([\d.]+)px", m.group(1)).group(1))
    check("the default export uses the KPI floor", got == KPI_MIN_H,
          f"{got} vs floor {KPI_MIN_H}")
    check("the default export is NOT the old 120px chart floor", got != 120.0,
          str(got))

    # Grow-to-fit: a raised value font must make the card taller, not clip.
    grown = []
    for size in (40, 48):
        h, _ = build_export_report([], "K",
                                   {"ex_kpi_pad": 8, "ex_kpi_val_size": size},
                                   editor=False, slicers=[],
                                   report_payload=payload, kpis=[kpi],
                                   report_specs={})
        mm = re.search(r'class="tile kpi-card"[^>]*style="([^"]*)"', h)
        grown.append((size, float(re.search(r"height:([\d.]+)px",
                                            mm.group(1)).group(1))))
    for size, h in grown:
        check(f"a {size}px value makes the card taller than the floor",
              h > KPI_MIN_H, f"{h}")
    check("the height rises with the font size",
          grown[0][1] < grown[1][1], str(grown))

    # The estimator must agree with what the browser actually measured.
    from modules.echarts_export import kpi_content_height
    plain = kpi_content_height()
    # 66px = 16 label + 38 value + 2x5 padding + 2 border. The 71px this used
    # to assert was the same card carrying 8px of padding.
    check("the estimator matches the browser's measured 66px (+-2)",
          64 <= plain <= 68, str(plain))


# --- the canvas cannot clip it either --------------------------------------

def test_canvas_js():
    print("\n[18] the canvas floor and grow-to-fit are wired")
    src = read("backend/modules/report_editor.py")
    check("the overlay mirrors the KPI floor", "var KPI_MIN_H = 66" in src)
    check("one helper resolves the per-card floor", "function floorFor(" in src)
    check("clampGeom uses the helper", "Math.max(floorFor(el), g.h)" in src)
    check("the resize path uses the SAME helper (they used to drift)",
          src.count("floorFor(el)") >= 2, str(src.count("floorFor(el)")))
    check("a KPI's default height is not the 120 chart floor",
          "Number(geom.h || 120)" not in src)

    # fitKpiCard must run AFTER the per-card font overrides, or it measures the
    # default 32px and grows too little -- which is exactly what happened.
    i_fit = src.index("function fitKpiCard")
    i_size = src.index("valueNode.style.fontSize")
    check("fitKpiCard runs after the font overrides are applied",
          i_fit > i_size, f"fit at {i_fit}, font at {i_size}")
    check("fitKpiCard runs inside syncKpis",
          src.index("function syncKpis") < i_fit
          < src.index("window.__lytrizeSyncKpis"),
          "position inside the sync function body")
    check("fitKpiCard only ever grows the card", "data-ly-selfsize" in src)


# --- and it looks right in a real browser ----------------------------------

def test_browser():
    print("\n[18] measured in real Chromium")
    import tempfile

    import polars as pl
    from PySide6.QtCore import QTimer, QUrl
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication

    from modules.canvas_geometry import KPI_MIN_H
    from modules.report_data import build_report_payload_for_columns
    from services.export_service import build_export_report

    df = pl.DataFrame({"category": ["a", "b"] * 50,
                       "amt": [float(i) for i in range(100)]})
    payload = build_report_payload_for_columns(df, ["amt", "category"])
    kpi = {"id": "0", "kind": "kpi", "title": "T",
           "properties": {"label": "TOTAL FRAUD COUNT", "value": "7,506",
                          "value_col": "amt", "agg": "sum"}}
    html, _ = build_export_report([], "K", {"ex_kpi_pad": 8}, editor=False,
                                  slicers=[], report_payload=payload,
                                  kpis=[kpi], report_specs={})
    path = os.path.join(tempfile.mkdtemp(), "kpi.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)

    app = QApplication.instance() or QApplication(sys.argv[:1])
    view = QWebEngineView()
    view.resize(1200, 400)
    view.show()
    out: dict = {}

    def done(res):
        out.update(json.loads(res) if isinstance(res, str) else (res or {}))
        app.quit()

    def probe():
        view.page().runJavaScript("""JSON.stringify((function(){
          var card=document.querySelector('.kpi-card');
          if(!card) return {none:true};
          var k=card.querySelector('.kpi');
          var kids=[].slice.call(k.children).filter(function(c){
            return c.getBoundingClientRect().height>0;});
          var need=kids.reduce(function(a,c){
            return a+c.getBoundingClientRect().height;},0);
          var cs=getComputedStyle(k);
          need+=parseFloat(cs.paddingTop)+parseFloat(cs.paddingBottom);
          need+=parseFloat(cs.rowGap||0)*Math.max(0,k.children.length-1);
          var cr=card.getBoundingClientRect();
          var last=Math.max.apply(null,kids.map(function(c){
            return c.getBoundingClientRect().bottom;}));
          return {card_h:Math.round(cr.height), need:Math.round(need),
                  clipped:last>cr.bottom+0.5,
                  slack:Math.round((cr.height-need)*10)/10};
        })())""", 0, done)

    view.loadFinished.connect(lambda ok: QTimer.singleShot(500, probe))
    view.load(QUrl.fromLocalFile(path))
    QTimer.singleShot(45_000, app.quit)
    app.exec()

    check("the KPI card rendered", out.get("card_h") is not None, str(out))
    check(f"the card is the KPI floor ({KPI_MIN_H}px), not 120",
          out.get("card_h") == KPI_MIN_H, str(out.get("card_h")))
    used = (out.get("need") or 0) / max(1, out.get("card_h") or 1)
    check("at least 85% of the card is real content (was 54%)", used >= 0.85,
          f"{used:.0%} used")
    check("the card is not clipped", out.get("clipped") is False,
          f"slack {out.get('slack')}px")


def main() -> int:
    print("=" * 72)
    print("Batch 18 -- KPI card padding")
    print("=" * 72)
    for fn in (test_floors, test_auto_place, test_export_height,
               test_canvas_js, test_browser):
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
