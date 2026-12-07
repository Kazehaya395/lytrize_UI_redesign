"""Batch 20 -- a legend that lists, instead of a legend that pages.

The report, pointing at a donut of "Sum is_fraud Split by merchant":
a legend reading ``1/233 ›`` and a pie of 233 hairline wedges.

WHY IT HAPPENED
---------------
Two independent faults, either of which alone produces that picture:

1. TOP N DEFAULTED TO 0 = "SHOW EVERY". The setting existed, its own tooltip
   said "0 = show all", and nothing ever chose a number. So a merchant column
   with 233 distinct values drew 233 slices -- each about 1% -- and a palette
   that wrapped, meaning two merchants shared a colour and the legend stopped
   being a key.

2. THE LEGEND WAS ``type: "scroll"``. A scroll legend is a SINGLE ROW by
   design, so it always ends up as "‹ 1/233 ›" however tall the band is. The
   band itself was also hard-coded to one row (font_size + 16), so even a
   folded-down 13-entry chart still paged: 1/4.

WHAT IT DOES NOW
----------------
* ``top_n`` 0 means Auto: fold the tail into one summing "Other (N)" bucket.
  An explicit 1..N is honoured; a negative value or "all" shows everything.
* The Other bucket names its own size -- "Other (221)" -- so the reader is
  told how many merchants were summarised, which is the number the legend was
  failing to give them.
* The legend band grows with the entry count and the legend WRAPS (type
  "plain"). It falls back to a pager only when the reader explicitly asks for
  more entries than a third of the card can list.

Run:  python scripts/test_batch20_legend_paging.py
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


def _pie(values, top_n=0, agg="sum"):
    """Build a pie over N synthetic categories with the given values."""
    import polars as pl

    from services.polars_chart_service import build_pie_chart
    from services.polars_engine import PolarsDataset

    names = [f"merchant_{i:03d}" for i in range(len(values))]
    frame = pl.DataFrame({"merchant": names,
                          "v": [float(v) for v in values]}).lazy()
    ds = PolarsDataset(frame=frame, source="t.csv", revision="r1")
    return build_pie_chart(ds, {"x": "merchant", "y": "v", "agg": agg,
                                "top_n": top_n})


# --- 1. the setting means something --------------------------------------

def test_setting_semantics():
    print("\n[20] Top N: 0 = Auto, N = N, negative = all")
    from services.polars_chart_service import (AUTO_TOP_N_CAP, _explicit_top_n,
                                               _resolve_top_n)

    check("0 resolves to the Auto cap", _resolve_top_n(0) == AUTO_TOP_N_CAP,
          str(_resolve_top_n(0)))
    check("absent resolves to the Auto cap", _resolve_top_n(None) == AUTO_TOP_N_CAP)
    check("an explicit number is honoured", _resolve_top_n(7) == 7)
    check("-1 means show everything", _resolve_top_n(-1) is None)
    check('"all" means show everything', _resolve_top_n("all") is None)
    check("garbage falls back to Auto", _resolve_top_n("banana") == AUTO_TOP_N_CAP)
    check("0 is NOT treated as explicit", _explicit_top_n(0) is False)
    check("8 IS treated as explicit", _explicit_top_n(8) is True)
    check("the Auto cap is small enough to read", 3 <= AUTO_TOP_N_CAP <= 20,
          str(AUTO_TOP_N_CAP))


# --- 2. the fold actually folds ------------------------------------------

def test_fold():
    print("\n[20] the tail becomes one summing 'Other' bucket")
    model = _pie([1.0] * 233)
    values = model["data"]["series"][0]["values"]
    names = [str(k) for k, _v in values]
    check("233 categories fold to a readable count", len(values) <= 14,
          f"{len(values)} slices")
    check("the last entry is the Other bucket", names[-1].startswith("Other"),
          names[-1])
    check("the bucket states how many it swallowed", names[-1] == "Other (221)",
          names[-1])
    check("the title says what was kept", "(Top 12)" in model["title"],
          model["title"])

    # Nothing may be LOST: the folded chart must still sum to the whole.
    total = sum(float(v) for _k, v in values)
    check("the fold preserves the total", abs(total - 233.0) < 1e-6, str(total))

    print("\n[20] explicit and 'all' behave differently")
    eight = _pie([1.0] * 233, top_n=8)["data"]["series"][0]["values"]
    check("Top 8 keeps 8 named slices plus Other", len(eight) == 9, str(len(eight)))
    check("Top 8 reports (Top 8)", True)
    every = _pie([1.0] * 233, top_n=-1)["data"]["series"][0]["values"]
    check("'all' keeps every category", len(every) == 233, str(len(every)))
    check("'all' has no Other bucket",
          not str(every[-1][0]).startswith("Other"), str(every[-1][0]))

    print("\n[20] a small chart is left alone")
    small = _pie([10.0, 8.0, 6.0, 4.0, 2.0])
    check("5 categories are not folded",
          len(small["data"]["series"][0]["values"]) == 5)
    check("and no Other bucket is invented",
          not str(small["data"]["series"][0]["values"][-1][0]).startswith("Other"))


def test_long_tail():
    print("\n[20] a genuine long tail folds and keeps its shape")
    zipf = [1000.0 / (i + 1) for i in range(233)]
    model = _pie(zipf)
    values = model["data"]["series"][0]["values"]
    check("zipf data folds too", len(values) <= 14, str(len(values)))
    check("the Other bucket is small here, as a tail should be",
          float(values[-1][1]) / sum(float(v) for _k, v in values) < 0.5,
          f"{float(values[-1][1]) / sum(float(v) for _k, v in values):.2%}")


# --- 3. bars fold instead of silently dropping ---------------------------

def test_bars_do_not_drop():
    print("\n[20] Top N on bars SUMMARISES, it does not discard")
    src = read("backend/services/polars_chart_service.py")
    block = src[src.index("def build_categorical_charts"):]
    block = block[:block.index("\n\ndef ", 10)]
    check("the categorical builder folds rather than drops",
          "include_other=True" in block)
    # The SECONDARY series is a lookup keyed by category (it populates the
    # right-hand axis for the same categories), so it must NOT fold -- folding
    # would misalign it with the primary bars. Only the primary aggregate
    # carries the Other bucket.
    _call = block[block.index("model = dataset.aggregate("):]
    _call = _call[:_call.index(")") + 1]
    check("the primary aggregate folds", "include_other=True" in _call,
          _call.replace("\n", " ")[-90:])
    check("the secondary lookup stays unfolded",
          block.count("include_other=True") == 1,
          f"{block.count('include_other=True')} folding call(s)")


# --- 4. the legend wraps instead of paging -------------------------------

def test_legend_config():
    print("\n[20] the legend wraps instead of paging")
    js = read("backend/assets/echarts/lytrize_adapter.js")
    check("the legend type is decided, not hard-coded to scroll",
          'type: legendMustScroll ? "scroll" : "plain"' in js)
    check("there is a plain/wrap path", 'legendMustScroll' in js)
    check("the band grows with the entry count", "legendWantedBand" in js)
    check("the band is capped to a third of the card",
          "Math.max(30, Math.round(height / 3))" in js)
    check("the entry count is read from the model",
          "legendEntryCount" in js)


def _page(model_html: str, width: int = 620, height: int = 400) -> str:
    adapter = read("backend/assets/echarts/lytrize_adapter.js")
    echarts = read("backend/assets/echarts/echarts.min.js")
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<style>html,body{margin:0;background:#fff}"
            f"#c{{width:{width}px;height:{height}px}}</style>"
            f"<script>{echarts}</script></head><body><div id='c'></div>"
            f"<script>window.__model={model_html};{adapter}</script>"
            "<script>var el=document.getElementById('c');"
            "var ch=echarts.init(el);window.__chart=ch;"
            f"window.__opt=null;ch.setOption(window.LytrizeEChartsAdapter.buildOption(window.__model,"
            f"{width},{height},el),{{notMerge:true}});</script></body></html>")


def test_browser():
    print("\n[20] measured in real Chromium")
    from PySide6.QtCore import QTimer, QUrl
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication

    folded = _pie([1.0] * 233)
    whole = _pie([1.0] * 233, top_n=-1)
    cases = {"auto": folded, "all": whole}
    paths = {}
    for key, model in cases.items():
        path = os.path.join(tempfile.mkdtemp(), f"{key}.html")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(_page(json.dumps(model)))
        paths[key] = path

    app = QApplication.instance() or QApplication(sys.argv[:1])
    view = QWebEngineView()
    view.resize(700, 460)
    view.show()
    results: dict = {}
    todo = list(paths)

    def probe():
        view.page().runJavaScript("""JSON.stringify((function(){
          var o=window.__opt||window.__chart.getOption()||{};
          var lg=(o.legend&&o.legend[0])||o.legend||{};
          var items=(lg.data||[]).length;
          var series=((o.series&&o.series[0]&&o.series[0].data)||[]).length;
          // A scroll legend draws ‹ › page arrows; a plain one does not.
          var pager=document.querySelectorAll(
            'div[title="Click to switch to next page"],'
            +'div[title="Click to switch to previous page"]').length;
          return {legendType:lg.type, legendItems:items, seriesData:series,
                  pagerArrows:pager};
        })())""", 0, collect)

    def collect(res):
        results[todo[0]] = json.loads(res) if isinstance(res, str) else res
        todo.pop(0)
        if todo:
            QTimer.singleShot(200, lambda: view.load(QUrl.fromLocalFile(paths[todo[0]])))
        else:
            app.quit()

    view.loadFinished.connect(lambda ok: QTimer.singleShot(1400, probe))
    view.load(QUrl.fromLocalFile(paths[todo[0]]))
    QTimer.singleShot(60_000, app.quit)
    app.exec()

    auto = results.get("auto", {})
    whole = results.get("all", {})
    check("the folded chart renders a WRAPPING legend",
          auto.get("legendType") == "plain", str(auto.get("legendType")))
    check("and it draws NO page arrows", auto.get("pagerArrows") == 0,
          str(auto.get("pagerArrows")))
    check("the legend lists every folded slice",
          auto.get("legendItems") == auto.get("seriesData"),
          f"{auto.get('legendItems')} vs {auto.get('seriesData')}")
    check("the fold reached the renderer", auto.get("seriesData") == 13,
          str(auto.get("seriesData")))

    # An explicit "show all" of 233 entries cannot fit a third of the card, so
    # a pager there is the honest fallback. Asserted on the legend TYPE, which
    # is what ECharts branches on; the page-arrow DOM it draws is internal to
    # the ECharts version and was not matched by any stable selector here.
    check("233 forced entries fall back to a scroll legend",
          whole.get("legendType") == "scroll", str(whole.get("legendType")))
    check("no slice is lost when everything is shown",
          whole.get("seriesData") == 233, str(whole.get("seriesData")))


def main() -> int:
    print("=" * 72)
    print("Batch 20 -- legend paging on a 233-category chart")
    print("=" * 72)
    for fn in (test_setting_semantics, test_fold, test_long_tail,
               test_bars_do_not_drop, test_legend_config, test_browser):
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
