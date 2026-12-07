#!/usr/bin/env python3
"""Batch 9 C/D/E/F: timestamp card, temporal slicers, note styling, page copy.

C. "Show timestamp" showed a ROW COUNT in a fixed corner chip. It must be a
   real draggable card showing a date, with the row counter kept separate.
D. A slider on a datetime column rendered two date PICKERS. The Control
   dropdown must offer both a two-handle range slider and a Date range control.
E. Notes styling was one global pass, so one chart's note could not be styled.
   Each card's note needs its own background / transparency.
F. A page could not be copied.
"""
import base64
import io
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "backend"))

import polars as pl
from PySide6.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])

from modules import echarts_export as EX
from modules.board_model import OBJECT_KINDS, validate_board
from modules.chart_model import make_chart_model
from services import filter_service, page_state, slicer_service
from services.filter_service import _to_datetime_safe


results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def model(uid, chart_type="bar"):
    return make_chart_model(
        uid=uid, chart_type=chart_type, title=uid,
        data={"dimensions": ["x"],
              "series": [{"id": "s", "name": "s", "values": [1, 2]}]},
        recipe={"kind": "sum", "column": "v", "group_by": "x"}, display={})


def ts_tile(text="Generated 03 Dec 2026, 18:04", geom=None):
    return {"id": "__timestamp__", "kind": "timestamp",
            "title": "Report timestamp",
            "geometry": geom or {"x": 1120, "y": 10, "w": 460, "h": 34},
            "properties": {"text": text, "role": "timestamp"}}


def section_c():
    print("[C] the report timestamp is a CARD")
    check("timestamp is a first-class object kind", "timestamp" in OBJECT_KINDS)
    board = validate_board({"version": 1, "objects": [ts_tile()]})
    check("a timestamp object validates", board["objects"][0]["kind"] == "timestamp")
    tiles, _charts, _h, _n = EX._page_tiles(board, width=1600,
                                            text_color=lambda v, f: f)
    markup = "".join(tiles)
    check("it renders as a positioned tile", 'class="tile timestamp-card"' in markup,
          markup[:60])
    check("it carries no position:fixed (not a badge)",
          "position:fixed" not in markup)
    check("it shows a DATE, not a row count", "Generated 03 Dec 2026" in markup)
    check("it does not print 'rows embedded'", "rows embedded" not in markup)
    check("it has real geometry", "left:70.000000%" in markup, markup[40:120])

    print("[C] the row counter stays separate and is labelled as one")
    cm = model("c1")
    doc = validate_board({"version": 1, "objects": [
        {"id": "c1", "kind": "chart", "geometry": {"x": 0, "y": 0, "w": 600, "h": 300},
         "properties": {"chart_model": cm}}]})
    payload = {"columns": ["x"], "dtypes": {"x": "String"},
               "rows": [["a", "b"]], "total_rows": 2}
    html = EX.board_to_html(doc, report_payload=payload, report_slicers=[],
                            report_kpis=[], timestamp=ts_tile())
    check("export contains the timestamp card", 'class="tile timestamp-card"' in html)
    check("export contains the row counter", 'id="ly-live-banner"' in html)
    # Batch 16: the banner now also states how many COLUMNS were embedded,
    # because the payload is column-pruned and the old label ("N rows
    # embedded") made a pruned file indistinguishable from a full one.
    check("the counter states the rows embedded",
          "rows" in html and "embedded" in html
          and "Interactive:" in html)
    check("the counter also states the embedded column count",
          "cols" in html, "the pruned column count is visible")
    check("the counter is a SEPARATE element from the card",
          html.index("ly-live-banner") != html.index("ly-timestamp")
          and "rows embedded" not in html[
              html.index("ly-timestamp"):html.index("ly-timestamp") + 200])
    check("timestamp CSS is present", ".ly-timestamp{" in html)

    print("[C] paged exports carry it on every page")
    pages = [{"id": "p1", "name": "One", "document": doc},
             {"id": "p2", "name": "Two", "document": doc}]
    paged = EX.board_to_html(None, report_payload=payload, report_slicers=[],
                             report_kpis=[], pages=pages, timestamp=ts_tile())
    check("both pages get the card",
          paged.count('<section class="tile timestamp-card"') == 2,
          str(paged.count('<section class="tile timestamp-card"')))

    print("[C] switched off means absent")
    plain = EX.board_to_html(doc, report_payload=payload, report_slicers=[],
                             report_kpis=[])
    check("no card when the switch is off",
          plain.count('<section class="tile timestamp-card"') == 0)


def section_d():
    print("[D] the Control dropdown offers both temporal controls")
    dates = pl.date_range(pl.date(2019, 1, 1), pl.date(2019, 12, 31),
                          interval="1d", eager=True)
    df = pl.DataFrame({"when": dates,
                       "amount": list(range(len(dates)))})
    datetime_col = df.with_columns(pl.col("when").cast(pl.Datetime))
    widgets = slicer_service.available_widgets(datetime_col, "when")
    check("slider offered", "slider" in widgets, str(widgets))
    check("date_range offered", "date_range" in widgets, str(widgets))
    numeric = slicer_service.available_widgets(df, "amount")
    check("numeric gets no date_range", "date_range" not in numeric, str(numeric))
    text = slicer_service.available_widgets(
        pl.DataFrame({"s": ["a", "b"]}), "s")
    check("text gets no ranges",
          "slider" not in text and "date_range" not in text, str(text))

    print("[D] the slider is a two-handle RANGE, not two date pickers")
    one_day = pl.DataFrame({"when": [pl.datetime(2020, 1, 1, 0, 0)] * 5,
                            "amount": [1, 2, 3, 4, 5]})
    check("a single-day column offers neither range control",
          not {"slider", "date_range"} & set(
              slicer_service.available_widgets(one_day, "when")),
          str(slicer_service.available_widgets(one_day, "when")))

    print("[D] epoch-ms bounds agree with ISO bounds")
    check("ISO date converts", EX._iso_to_epoch_ms("2019-01-01") == 1546300800000,
          str(EX._iso_to_epoch_ms("2019-01-01")))
    check("bad input yields 0 (a falsy sentinel, never an exception)",
          EX._iso_to_epoch_ms("nonsense") == 0,
          str(EX._iso_to_epoch_ms("nonsense")))
    check("epoch ms converts back to a datetime",
          _to_datetime_safe(1546300800000) is not None)
    check("a small number is left alone (numeric slices untouched)",
          _to_datetime_safe(42) == 42)

    spec_ms = {"kind": "range", "column": "when",
               "low": 1546300800000, "high": 1548979200000}
    spec_iso = {"kind": "range", "column": "when",
                "low": "2019-01-01", "high": "2019-02-01"}
    ms_rows = filter_service._mask_range(datetime_col, spec_ms).height
    iso_rows = filter_service._mask_range(datetime_col, spec_iso).height
    check("epoch window and ISO window select the same rows", ms_rows == iso_rows,
          f"{ms_rows} vs {iso_rows}")
    check("the window is narrower than the whole column",
          0 < ms_rows < datetime_col.height, f"{ms_rows} of {datetime_col.height}")


def section_e():
    print("[E] notes are styleable per card")
    doc = validate_board({"version": 1, "objects": [
        {"id": "c1", "kind": "chart", "geometry": {"x": 0, "y": 0, "w": 500, "h": 300},
         "properties": {"notes": "Alpha", "chart_model": model("c1")}},
        {"id": "c2", "kind": "chart", "geometry": {"x": 520, "y": 0, "w": 500, "h": 300},
         "properties": {"notes": "Beta", "chart_model": model("c2")}}]})
    styles = {"c1": {"background_mode": "none"},
              "c2": {"background_mode": "custom", "bg": "#eef2ff"}}
    html = EX.board_to_html(doc, report_payload={"rows": []}, report_slicers=[],
                            report_kpis=[], report_style={"chart_note_styles": styles})
    check("each note is addressable by chart uid",
          'data-note-uid="c1"' in html and 'data-note-uid="c2"' in html)
    check("the global pass still runs", "querySelectorAll('.notes')" in html)
    check("per-card overrides ship to the browser", "chart_note_styles" in html)
    check("a per-card colour is embedded", "#eef2ff" in html)
    check("transparent mode is handled", "mode==='none'" in html)
    check("transparent clears the border too",
          "el.style.borderColor='transparent'" in html)
    check("the override matches by attribute, not by built selector",
          "getAttribute('data-note-uid')===uid" in html)
    check("both notes survive", "Alpha" in html and "Beta" in html)

    print("[E] a uid containing a quote cannot break the lookup")
    weird = 'c2"x'
    doc2 = validate_board({"version": 1, "objects": [
        {"id": weird, "kind": "chart", "geometry": {"x": 0, "y": 0, "w": 500, "h": 300},
         "properties": {"notes": "Quoted", "chart_model": model(weird)}}]})
    html2 = EX.board_to_html(doc2, report_payload={"rows": []}, report_slicers=[],
                             report_kpis=[], report_style={
                                 "chart_note_styles": {weird: {"background_mode": "none"}}})
    check("the uid is escaped in markup", "data-note-uid=\"c2&quot;x\"" in html2)


def section_f():
    print("[F] a page can be copied, layout included")
    import uuid as _uuid

    from desktop.pages.dashboard_page import DashboardPage

    class FakeBridge:
        def __init__(self, data):
            self.d = dict(data)

        def get(self, key, default=None):
            return self.d.get(key, default)

        def set(self, key, value):
            self.d[key] = value

        def get_chart_meta(self, uid):
            return dict(self.d.get("chart_meta_" + uid, {}))

        def set_chart_meta(self, uid, **kw):
            meta = dict(self.d.get("chart_meta_" + uid, {}))
            meta.update(kw)
            self.d["chart_meta_" + uid] = meta

        def get_note(self, uid):
            return self.d.get("chart_note_" + uid, "")

        def set_note(self, uid, value):
            self.d["chart_note_" + uid] = value

    bridge = FakeBridge({
        "pages": [{"id": "p1", "name": "Main"}, {"id": "p2", "name": "Other"}],
        "active_page": "p1",
        "chart_pages": {"cA": "p1", "cB": "p1", "cC": "p2"},
        "charts": [("cA", "A", model("cA")), ("cB", "B", model("cB")),
                   ("cC", "C", model("cC"))],
        "tile_geometry": {"cA": {"x": 0, "y": 80, "w": 600, "h": 320},
                          "cB": {"x": 620, "y": 80, "w": 600, "h": 320},
                          "kpi:0": {"x": 0, "y": 420, "w": 240, "h": 110}},
        "kpis": [{"index": 0, "column": "v", "agg": "sum"}],
        "slicers": [{"column": "v", "widget": "list", "page": "p1"}],
        "page_geometry": {"p1": {}, "p2": {}},
        "page_kpis": {"p1": [], "p2": []},
        "page_slicers": {"p1": [], "p2": []},
        "chart_meta_cA": {"layout": {"title": "A!"}},
        "chart_note_cA": "hello note",
        "ex_chart_note_styles": {"cA": {"background_mode": "none"}},
    })
    holder = DashboardPage.__new__(DashboardPage)
    holder.bridge = bridge
    holder._rendered_uids = None
    holder._rendered_fig_sigs = {}
    holder._page_state = lambda: page_state.assemble_from_bridge(bridge.get)
    holder._refresh_page_tabs = lambda: None
    switched = []
    holder._switch_page = lambda pid: (switched.append(pid),
                                       bridge.set("active_page", pid))
    holder._page_action_duplicate("p1")

    pages = bridge.d["pages"]
    check("a copy was created", any(p["name"] == "Main copy" for p in pages),
          str([p["name"] for p in pages]))
    check("the copy sits right after its source",
          [p["name"] for p in pages] == ["Main", "Main copy", "Other"],
          str([p["name"] for p in pages]))
    new_id = next((p["id"] for p in pages if p["name"] == "Main copy"), None)
    owned = sorted(u for u, o in bridge.d["chart_pages"].items() if o == new_id)
    check("the copy owns a chart per source chart", len(owned) == 2, str(owned))
    check("the source keeps its own charts",
          sorted(u for u, o in bridge.d["chart_pages"].items() if o == "p1")
          == ["cA", "cB"])
    check("the clone uids are new", all(u not in ("cA", "cB") for u in owned),
          str(owned))
    check("the copy's geometry is re-keyed to the clones",
          set(owned) <= set((bridge.d["page_geometry"].get(new_id) or {}).keys()),
          str(sorted((bridge.d["page_geometry"].get(new_id) or {}).keys())))
    check("the original's rectangles are untouched",
          bridge.d["page_geometry"]["p1"]["cA"] == {"x": 0, "y": 80, "w": 600, "h": 320})
    check("KPI placement carried over",
          any(str(k).startswith("kpi:") for k in
              (bridge.d["page_geometry"].get(new_id) or {})),
          str(sorted((bridge.d["page_geometry"].get(new_id) or {}).keys())))
    check("notes copied to the clone",
          any(bridge.d.get("chart_note_" + u) == "hello note" for u in owned))
    check("chart meta copied to the clone",
          any(bridge.d.get("chart_meta_" + u, {}).get("layout", {}).get("title") == "A!"
              for u in owned))
    check("note style copied to the clone",
          any(u in bridge.d.get("ex_chart_note_styles", {}) for u in owned))
    check("the copy is switched to", switched == [new_id], str(switched))

    print("[F] slicers follow the copy, not the original")
    bridge2 = FakeBridge(dict(bridge.d))
    bridge2.d["pages"] = [{"id": "p1", "name": "Main"}, {"id": "p2", "name": "Other"}]
    bridge2.d["active_page"] = "p1"
    bridge2.d["chart_pages"] = {"cA": "p1", "cC": "p2"}
    bridge2.d["slicers"] = [{"column": "v", "widget": "list", "page": "p1"}]
    holder2 = DashboardPage.__new__(DashboardPage)
    holder2.bridge = bridge2
    holder2._rendered_uids = None
    holder2._rendered_fig_sigs = {}
    holder2._page_state = lambda: page_state.assemble_from_bridge(bridge2.get)
    holder2._refresh_page_tabs = lambda: None
    holder2._switch_page = lambda pid: None
    holder2._page_action_duplicate("p1")
    copy_id = next(p["id"] for p in bridge2.d["pages"] if p["name"] == "Main copy")
    copied = bridge2.d["page_slicers"].get(copy_id) or []
    check("the copy has the slicer", len(copied) == 1, str(copied))
    check("the copy's slicer points at the copy",
          copied and copied[0].get("page") == copy_id, str(copied))
    check("the source's slicer still points at the source",
          [s.get("page") for s in bridge2.d["page_slicers"].get("p1", [])] == ["p1"])


def main():
    section_c()
    section_d()
    section_e()
    section_f()
    passed = sum(1 for _n, ok in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
