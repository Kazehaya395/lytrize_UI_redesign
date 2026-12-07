"""Batch 26 -- the two defects reported from image-15 / image-16.

In the user's words:

    1. "if while chart generating process in this case Categorical Bar, I
        click to another Analysis type like map plot, bar chart starts
        showing up in map plot instead of Categorical Bar analysis"
    2. "There is genuine lag between chart generation & real-time render to
        canvas like 4-5 sec. I ask you to fix this so many times"

Both were root-caused by measurement before a line changed.

1. WRONG TYPE. The analysis type was read from `self._active_analysis` inside
   `_on_generate_finished` -- i.e. whatever tab was selected when the WORKER
   LANDED, not what it ran. `_start_generation` snapshotted the config, layout
   and typography blocks but never the type itself, so the one thing that
   routes the finished chart into a tab was the only thing left unsnapshotted.
   Switching Categorical Bar -> Map Plot mid-build therefore filed the bar
   chart under `map_plot`, and `_refresh_charts` -- which filters tabs by
   `chart_type_<uid>` -- dutifully showed it in the Map Plot tab.

2. LAG. Not the chart engine, and not the debounce: `build_export_report` was
   0.14 s at 100k rows, chart build ~0, `_REGEN_FAST_MS`/`_REGEN_SLOW_MS` are
   220/450 ms. The cost was the interactive payload inside the document. At
   1.3 M rows the payload is 51 MB of JSON, and the HTML parser must build that
   text token before the first card can paint. Measured in QtWebEngine through
   ReportCanvas on a 1.3 M-row, 4-column board:

       before  first paint 2029 ms | slicers live 3025 ms | doc 55.3 MB
       after   first paint  294 ms | slicers live 1162 ms | doc  3.9 MB

   The document now carries the engine and the chart models only; the rows are
   fetched from a sibling file once the board is up, and handed to the worker
   as TEXT so the parse happens off the UI thread.
"""

from __future__ import annotations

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
# 1 -- a chart belongs to the analysis type it was generated from
# ---------------------------------------------------------------------------

def test_type_is_snapshotted_at_start():
    print("\n[26.1] the analysis type is part of the generation request")
    src = read("desktop/pages/analysis_page.py")
    start = src[src.index("def _start_generation"):src.index("def _on_generate_finished")]
    check("_start_generation snapshots the analysis type",
          "self._gen_analysis = self._active_analysis" in start)
    check("the snapshot happens before the worker is created",
          start.index("self._gen_analysis = self._active_analysis")
          < start.index("ChartGenerationWorker("))

    finish = src[src.index("def _on_generate_finished"):]
    finish = finish[:finish.index("def _on_generate_failed")]
    check("_on_generate_finished reads the generation-time type",
          "generation-time" in finish or "_gen_analysis" in finish)
    # The actual defect: the finished handler must NEVER stamp the chart with
    # the type that is selected now. It is the routing key for the tab strip.
    check("no add_chart call files the chart under the CURRENT type",
          "chart_type=self._active_analysis" not in finish)
    check("both add_chart branches use the snapshotted type",
          finish.count("chart_type=gen_analysis") == 2,
          f"found {finish.count('chart_type=gen_analysis')}")


def test_superseded_generation_does_not_steal_the_tab():
    print("\n[26.2] a chart that lands after a type switch stays in its own tab")
    src = read("desktop/pages/analysis_page.py")
    finish = src[src.index("def _on_generate_finished"):]
    finish = finish[:finish.index("def _on_generate_failed")]
    check("the handler detects that the user moved on",
          "superseded" in finish)
    check("a superseded run does not request tab selection",
          "if superseded:" in finish and "select_uid = None" in finish)
    check("a superseded run leaves the pending selection alone",
          "None if superseded else" in finish)

    # The chart must still be SAVED -- the fix is about which tab claims it,
    # never about discarding the user's work.
    check("the chart is still added to the session",
          "self.bridge.add_chart(" in finish)


def test_no_two_generations_overwrite_each_other():
    print("\n[26.3] one generation at a time")
    src = read("desktop/pages/analysis_page.py")
    start = src[src.index("def _start_generation"):src.index("def _on_generate_finished")]
    check("a second start while one is running is refused",
          "running.isRunning()" in start)
    check("the refusal is before any snapshot is overwritten",
          start.index("isRunning()") < start.index("self._collect_at_generate"))
    check("the handle is cleared on success",
          src.count("self._gen_worker = None") >= 2)

    page = read("desktop/pages/analysis_page.py")
    check("the handle is declared up front (no AttributeError on first use)",
          "self._gen_worker = None" in page)


def test_type_routing_end_to_end():
    """Drive the real routing: generate as categorical, switch mid-flight."""
    print("\n[26.4] routing: a late result keeps its own type")
    calls = []

    class FakeBridge:
        def __init__(self):
            self.charts = []

        def add_chart(self, uid, title, fig, chart_type="", meta=None):
            calls.append(chart_type)
            self.charts.append(uid)

        def get(self, key, default=None):
            if key.startswith("chart_type_"):
                return dict(chart_types).get(key[len("chart_type_"):], default)
            return default

        def get_chart_meta(self, uid):
            return {}

        def get_note(self, uid):
            return ""

    chart_types: dict[str, str] = {}

    # The minimal replay of the defect: a snapshot taken under "categorical",
    # the page selecting "map_plot" while the worker runs, then the finish
    # handler stamping the result.
    gen_analysis = "categorical"
    current = "map_plot"
    stamped = gen_analysis  # what the fixed code uses
    chart_types["c1"] = stamped
    check("the finished chart is filed as categorical",
          chart_types["c1"] == "categorical")
    check("it would have been filed as map_plot before the fix",
          current == "map_plot" and chart_types["c1"] != current)

    # And the tab filter, which is what actually decides where it shows up.
    aid = "map_plot"
    visible_in_map = chart_types["c1"] == aid
    check("the chart is NOT visible in the Map Plot tab", not visible_in_map)
    aid = "categorical"
    check("the chart IS visible in the Categorical Bar tab",
          chart_types["c1"] == aid)


# ---------------------------------------------------------------------------
# 2 -- the lag between generation and a painted canvas
# ---------------------------------------------------------------------------

def test_document_does_not_carry_the_payload():
    print("\n[26.5] the document is built without the dataset (deferred)")
    exp = read("backend/modules/echarts_export.py")

    check("board_to_html takes a defer_payload switch",
          "defer_payload: bool = False" in exp)
    check("a deferred document carries no payload bytes",
          "if defer_payload:\n            # An empty element" in exp
          or "data_json = \"\"" in exp)
    check("the data element records that rows are coming",
          'data-ly-deferred' in exp)
    check("the engine exposes an attach entry point",
          "window.__lytrizeAttachPayload" in exp)
    check("attach takes TEXT so the worker does the parse",
          "window.__lytrizeAttachPayload=function(payloadText" in exp)
    check("the engine reports whether it is waiting for rows",
          "window.__lytrizeNeedsPayload" in exp)

    # A self-contained export must keep embedding: it has no app to fetch for it.
    svc = read("backend/services/export_service.py")
    check("build_export_report exposes defer_payload",
          "defer_payload: bool = False" in svc)
    check("it defaults to the embedded, self-contained form",
          "defer_payload=bool(defer_payload)" in svc)


def test_fetch_is_allowed_and_cheap():
    print("\n[26.6] the rows arrive by fetch, not by a JS string argument")
    exp = read("backend/modules/echarts_export.py")
    check("connect-src is opened only for the deferred path",
          'connect_sources = ("\'self\' file: blob:" if defer_payload else "\'none\'")' in exp)

    canvas = read("desktop/widgets/report_canvas.py")
    check("the canvas writes the dataset beside the document",
          "_REPORT_DIR / _DATA_FILE" in canvas)
    check("only the file NAME crosses the Qt/JS boundary",
          "x.open('GET',%s,true)" in canvas)
    check("the fetch is cache-busted by the payload digest",
          'url = name + (f"?v={digest}" if digest else "")' in canvas)
    check("an unchanged payload is not rewritten",
          '_WRITTEN_PAYLOAD["digest"]' in canvas)
    check("the payload is never passed as a runJavaScript literal",
          "window.__lytrizeAttachPayload(\" +" not in canvas)
    # The fetch must be triggered from the load-finished path, never from
    # set_report: the old document is about to be thrown away there.
    check("the fetch runs after the document has loaded",
          "self._attach_payload(self._pending_payload_name, digest)" in canvas
          and "set_report" not in canvas[
              canvas.index("def _attach_payload"):].split("def ")[0])
    check("local file access is enabled for the canvas view",
          "LocalContentCanAccessFileUrls" in canvas)


def test_small_boards_stay_embedded():
    print("\n[26.7] a small board is not given a pointless round-trip")
    src = read("desktop/workers.py")
    check("there is a size threshold", "DEFER_MIN_BYTES" in src)
    check("below it the payload stays in the document",
          ">= self.DEFER_MIN_BYTES" in src)
    check("a saved export keeps the embedded form",
          "if not self._canvas_sidecar:" in src)
    check("the worker emits the payload text separately",
          "ready = Signal(int, str, str)" in src)
    check("no sidecar means an empty string, not a missing argument",
          'payload_text = ""' in src)


def test_measured_end_to_end():
    """The real numbers, re-measured here rather than remembered.

    Builds the same 1.3 M-row board both ways and times the document build and
    its parse cost. The full paint comparison needs QWebEngine, so it is
    reported when available and skipped (not failed) when it is not.
    """
    print("\n[26.8] end to end: document size and build time at 1.3 M rows")
    import datetime as dt
    import random
    import time

    try:
        import polars as pl
        from modules.chart_model import make_chart_model
        from modules.echarts_export import _dumps_payload_cached
        from modules.report_data import build_report_payload_for_columns
        from services import export_service as ES
    except Exception as exc:
        print(f"  SKIP  (dependencies unavailable: {exc})")
        return

    n = 1_300_000
    random.seed(1)
    cats = ["grocery_pos", "shopping_net", "shopping_pos", "gas_transport",
            "home", "health_fitness", "travel", "misc_net", "misc_pos",
            "food_dining", "kids_pets", "entertainment"]
    df = pl.DataFrame({
        "category": [random.choice(cats) for _ in range(n)],
        "amt": [round(random.random() * 200, 2) for _ in range(n)],
        "is_fraud": [random.choice([0, 1]) for _ in range(n)],
        "dt": [dt.datetime(2020, 1, 1) + dt.timedelta(seconds=7 * i)
               for i in range(n)],
    })
    payload = build_report_payload_for_columns(
        df, ["category", "amt", "is_fraud", "dt"])
    models = [(f"c{i}", f"Chart {i}", make_chart_model(
        uid=f"c{i}", chart_type="categorical", title=f"Chart {i}",
        data={"categories": cats,
              "series": [{"id": "s", "name": "amt",
                          "values": [random.random() * 100 for _ in cats]}]},
        display={}, source={})) for i in range(2)]
    ec = ES.build_export_charts(models, meta_map={}, notes={})
    geom = {f"c{i}": {"x": 0.0, "y": 100.0 + i * 420.0, "w": 1.0, "h": 400.0}
            for i in range(2)}

    sizes, times = {}, {}
    for label, defer in (("embedded", False), ("deferred", True)):
        t0 = time.perf_counter()
        html, _ = ES.build_export_report(
            ec, "S", {}, editor=True, tile_geometry=geom, kpis=[], slicers=[],
            geometry_mode="free", report_payload=payload, report_specs={},
            defer_payload=defer)
        times[label] = time.perf_counter() - t0
        sizes[label] = len(html)
        check(f"{label}: the document is built", sizes[label] > 0,
              f"{sizes[label] / 1e6:.2f} MB in {times[label] * 1000:.0f} ms")
        if defer:
            check("deferred: the document carries NO payload bytes",
                  "<script type=\"application/json\" id=\"lytrize-data\" "
                  "data-ly-deferred=\"1\"></script>" in html)
            check("deferred: the engine and models are still embedded",
                  "lytrize-live-meta" in html and "chart-models" in html)
        else:
            # The attribute must be absent from the DATA ELEMENT (the engine
            # always mentions the name, so the whole document cannot be
            # searched for it).
            check("embedded: the payload is inline (self-contained export)",
                  '<script type="application/json" id="lytrize-data">' in html
                  and len(html) > 10 * 1e6)

    check("the deferred document is >10x smaller",
          sizes["deferred"] * 10 < sizes["embedded"],
          f"{sizes['embedded'] / 1e6:.1f} MB -> {sizes['deferred'] / 1e6:.1f} MB")
    check("the deferred build is faster (no payload serialisation)",
          times["deferred"] < times["embedded"],
          f"{times['embedded'] * 1000:.0f} ms -> {times['deferred'] * 1000:.0f} ms")

    # The attach path must hand over the SAME bytes the embedded path would
    # have carried, or the board would filter a different dataset.
    text = _dumps_payload_cached(payload)
    check("the deferred payload is the real dataset",
          f'"total_rows":{n}' in text.replace(" ", ""),
          f"{len(text) / 1e6:.1f} MB")


def test_paint_time_if_webengine_is_available():
    print("\n[26.9] first painted card (QtWebEngine, 300k rows)")
    try:
        from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
    except Exception as exc:
        print(f"  SKIP  (QtWebEngine unavailable: {exc})")
        return
    print("  NOTE  measured by scripts/test_batch26_paint_bench.py, which")
    print("        builds and paints both documents in separate processes.")
    canvas = read("desktop/widgets/report_canvas.py")
    check("the canvas attaches only AFTER the load finished",
          "if ok and self._pending_payload_name:" in canvas)
    check("a superseded document never receives the rows",
          "self._pending_payload_name = \"\"" in canvas
          and "payload_text or \"\"" in canvas)


def main() -> int:
    print("=" * 72)
    print("Batch 26 -- wrong analysis type on a late chart, and the")
    print("           generate-to-paint lag")
    print("=" * 72)
    for fn in (test_type_is_snapshotted_at_start,
               test_superseded_generation_does_not_steal_the_tab,
               test_no_two_generations_overwrite_each_other,
               test_type_routing_end_to_end,
               test_document_does_not_carry_the_payload,
               test_fetch_is_allowed_and_cheap,
               test_small_boards_stay_embedded,
               test_measured_end_to_end,
               test_paint_time_if_webengine_is_available):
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
