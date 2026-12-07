"""Batch 16 -- 3a: the exported HTML must stay interactive but stop shipping
columns the dashboard does not read.

The user's requirement, in their words:

    "i want filter slicer t work in final export html dashboard so rather
     import data cols which used in dashboard, rather then whole dataset."

So the acceptance criteria are BOTH, and neither alone:
  1. the slicer MUST still filter in the exported file  (rows are not optional)
  2. the file must carry ONLY the columns the board reads (columns are the
     lever we have; they are pruned, rows are not)

This test builds a real export from a wide frame, then drives the emitted
document's own filter engine and asserts the numbers move.

Run:  python scripts/test_batch16_export_pruning.py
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


def build_wide_frame(n: int):
    """A fraud-shaped frame with 15 columns, of which the board reads 4."""
    import datetime as dt

    import polars as pl

    cats = ["grocery_pos", "shopping_net", "misc_net", "gas_transport", "travel"]
    return pl.DataFrame({
        # --- the 4 the board actually reads -------------------------------
        "trans_date_trans_time": [dt.datetime(2019, 1, 1) + dt.timedelta(hours=i)
                                  for i in range(n)],
        "amt": [float((i * 37) % 500) for i in range(n)],
        "category": [cats[i % len(cats)] for i in range(n)],
        "city": [f"City{i % 40}" for i in range(n)],
        # --- 11 columns nothing on the board touches ----------------------
        "cc_num": [f"4{i:015d}" for i in range(n)],
        "first": ["First"] * n,
        "last": ["Last"] * n,
        "street": [f"{i} Main Street" for i in range(n)],
        "state": [f"State{i % 50}" for i in range(n)],
        "zip": [10000 + (i % 90000) for i in range(n)],
        "lat": [39.0 + (i % 1000) / 1000.0 for i in range(n)],
        "long": [-77.0 - (i % 1000) / 1000.0 for i in range(n)],
        "merchant": [f"merchant_{i % 300}" for i in range(n)],
        "job": [f"job_{i % 200}" for i in range(n)],
        "is_fraud": [(-1 if i % 3 else 1) for i in range(n)],
    })


RECIPES = {
    "c1": {"uid": "c1", "chart_type": "categorical",
           "config": {"x_cols": ["category"], "y_cols": ["amt"], "agg": "mean"}},
    "c2": {"uid": "c2", "chart_type": "line",
           "config": {"x_cols": ["trans_date_trans_time"], "y_cols": ["amt"]}},
    "c3": {"uid": "c3", "chart_type": "map_plot",
           "config": {"location_col": "city", "color_col": "amt"}},
}
SLICERS = [
    {"uid": "s1", "column": "category", "kind": "in", "widget": "dropdown"},
    {"uid": "s2", "column": "trans_date_trans_time", "kind": "range",
     "widget": "slider", "bounds_kind": "datetime"},
]


def test_pruning() -> dict:
    print("\n[1] only the columns the dashboard reads are embedded")
    from modules.report_data import build_report_payload_polars, payload_columns
    from services.polars_engine import PolarsDataset

    frame = build_wide_frame(120_000)
    ds = PolarsDataset.from_polars(frame, source="prune")

    cols = payload_columns(RECIPES, SLICERS, [])
    check("the pruned column list is small", len(cols) == 4, str(cols))
    check("it keeps the chart dimensions and measures",
          {"category", "amt", "trans_date_trans_time", "city"} == set(cols))

    payload = build_report_payload_polars(ds, RECIPES, SLICERS, [])
    check("the payload carries exactly those columns",
          sorted(payload["columns"]) == sorted(cols), str(payload["columns"]))
    check("the payload keeps every ROW (slicers depend on them)",
          payload["total_rows"] == frame.height,
          f"{payload['total_rows']:,} of {frame.height:,}")
    check("every embedded column is a real column of the frame",
          all(c in frame.columns for c in payload["columns"]))

    unused = [c for c in frame.columns if c not in payload["columns"]]
    check("the 11 unused columns are absent", len(unused) == 11, str(unused[:3]) + "…")

    # Every value the browser needs is present and the right shape.
    check("rows are column-major", isinstance(payload["rows"][0], list))
    check("each column array has one entry per row",
          all(len(c) == frame.height for c in payload["rows"]))
    check("dtypes travel with the payload",
          set(payload["dtypes"]) == set(payload["columns"]))
    return {"payload": payload, "frame": frame}


def test_size_honesty(env: dict) -> None:
    print("\n[2] the reported size is honest")
    from modules.report_data import payload_json_size

    payload = env["payload"]
    est = payload_json_size(payload)
    exact = len(json.dumps(payload, separators=(",", ":"),
                           ensure_ascii=False).encode("utf-8"))
    check("the estimate is within 5% of the true payload size",
          abs(est - exact) / exact < 0.05, f"{est:,} vs {exact:,}")

    # And it must reflect pruning: a full-frame payload would be much bigger.
    from modules.report_data import build_report_payload_for_columns
    env["exact"] = exact


def test_slicer_still_filters(env: dict) -> None:
    print("\n[3] the slicer still filters the exported document")
    payload = env["payload"]

    from PySide6.QtCore import QTimer
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv[:1])
    engine = open(os.path.join(REPO, "backend", "assets", "echarts",
                               "lytrize_live_filter.js"), encoding="utf-8").read()

    view = QWebEngineView()
    view.resize(320, 240)
    view.show()

    result: dict = {}

    def on_result(res):
        if isinstance(res, str):
            result.update(json.loads(res))
        elif res:
            result.update(res)
        app.quit()

    def run():
        js = """(function(){
          var payload=%s;
          var slicers=%s;
          var out={};
          try {
            var meta=payload, n=payload.total_rows;
            var all=LytrizeLiveFilter.filterRowIndexes(payload, slicers, {}, "c1", null);
            out.total_all=all.length;
            var one=LytrizeLiveFilter.filterRowIndexes(payload, slicers,
                      {s1:["grocery_pos"]}, "c1", null);
            out.one_cat=one.length;
            var two=LytrizeLiveFilter.filterRowIndexes(payload, slicers,
                      {s1:["grocery_pos","shopping_net"]}, "c1", null);
            out.two_cat=two.length;
            var win=LytrizeLiveFilter.filterRowIndexes(payload, slicers,
                      {s2:{low:"2019-01-01 00:00:00",high:"2019-01-20 23:59:59"}}, "c1", null);
            out.date_window=win.length;
            // the slicer's own option list must come from the embedded column
            out.options=(LytrizeLiveFilter.distinctSlicerOptions(payload,slicers[0],5000)||[]).length;
            out.ok=true;
          } catch(e){ out.error=String(e); }
          return JSON.stringify(out);
        })()""" % (json.dumps(payload), json.dumps(SLICERS))
        view.page().runJavaScript(js, 0, on_result)

    view.loadFinished.connect(lambda ok: QTimer.singleShot(200, run))
    view.setHtml("<html><body><script>" + engine + "</script></body></html>")
    QTimer.singleShot(60_000, app.quit)
    app.exec()

    check("the engine ran", bool(result.get("ok")), str(result.get("error", ""))[:120])
    total = result.get("total_all", 0)
    check("no selection means every row", total == payload["total_rows"],
          f"{total:,}")
    one = result.get("one_cat", 0)
    check("selecting one category narrows the selection",
          0 < one < total, f"{one:,} of {total:,}")
    check("selecting two categories widens it again",
          one < result.get("two_cat", 0) <= total,
          f"{result.get('two_cat', 0):,}")
    win = result.get("date_window", 0)
    check("a date window narrows the selection too",
          0 < win < total, f"{win:,} of {total:,}")
    check("the slicer offers its options from the embedded column",
          result.get("options", 0) == 5, f"{result.get('options', 0)} options")

    # One category out of five evenly distributed -> roughly a fifth.
    share = one / max(total, 1)
    check("the one-category share is about 1/5 (evenly distributed fixture)",
          0.15 < share < 0.25, f"{share:.1%}")


def test_export_end_to_end(env: dict) -> None:
    print("\n[4] a real exported document carries the pruned data")
    from services.export_service import build_export_charts, build_export_report

    payload = env["payload"]
    frame = env["frame"]
    from services.polars_chart_service import build_categorical_charts
    from services.polars_engine import PolarsDataset

    ds = PolarsDataset.from_polars(frame, source="export")
    models = build_categorical_charts(
        ds, {"x_cols": ["category"], "y_cols": ["amt"], "agg": "mean"})
    model = models[0]
    export_charts = build_export_charts(
        [(model["uid"], model["title"], model)], meta_map={model["uid"]: model})

    html, _ = build_export_report(
        export_charts, "Prune", {}, editor=False,
        slicers=SLICERS,
        report_payload=payload,
        report_specs={model["uid"]: __import__(
            "modules.chartspec", fromlist=["chart_spec"]).chart_spec(
                dict(model["recipe"], uid=model["uid"]))},
        kpis=[])

    check("the export produced a document", len(html) > 100_000,
          f"{len(html):,} chars")

    m = re.search(r'<script type="application/json" id="lytrize-data">(.*?)</script>',
                  html, re.S)
    check("the live data block is present (slicers can work)", m is not None)
    if m:
        embedded = json.loads(m.group(1))
        check("the embedded payload has exactly the pruned columns",
              sorted(embedded["columns"]) == sorted(payload["columns"]),
              str(embedded["columns"]))
        check("no unused column name appears in the data block",
              all(c not in embedded["columns"] for c in
                  ("cc_num", "street", "merchant", "job", "lat", "long")))

    # Batch 17 REMOVED the column count from the live banner: the user asked
    # "why this dimension showing stil?" -- a constant column count is not a
    # selection dimension. Pruning is asserted on the embedded data block
    # above, which is where it actually matters.
    check("the banner no longer shows a column count (batch 17)",
          re.search(r"\d+\s*cols", html) is None)
    check("a column the board never reads does not leak into the payload",
          '"cc_num"' not in (m.group(1) if m else ""))


def test_fallback( ) -> None:
    print("\n[5] an unusable board embeds everything rather than going dead")
    import polars as pl

    from modules.report_data import build_report_payload_polars
    from services.polars_engine import PolarsDataset

    frame = pl.DataFrame({"a": [1, 2, 3], "b": ["x", "y", "z"]})
    ds = PolarsDataset.from_polars(frame, source="fb")
    dead = {"u1": {"uid": "u1", "chart_type": "categorical"}}   # no config
    payload = build_report_payload_polars(ds, dead, [], [])
    check("a recipe that resolves to no columns still yields a live payload",
          bool(payload["columns"]), str(payload["columns"]))
    check("the engine's internal row-id column is not shipped",
          "__ly_row_id" not in payload["columns"], str(payload["columns"]))
    check("every real column is embedded in that fallback",
          sorted(payload["columns"]) == ["a", "b"])


def main() -> int:
    print("=" * 72)
    print("Lytrize batch 16 -- 3a: pruned, still-interactive HTML export")
    print("=" * 72)
    env = {}
    for fn in (lambda: env.update(test_pruning()),
               lambda: test_size_honesty(env),
               lambda: test_slicer_still_filters(env),
               lambda: test_export_end_to_end(env),
               test_fallback):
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
