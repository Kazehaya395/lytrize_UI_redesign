"""Batch 15 -- end-to-end proof that the live preview renders.

Issue 1a says every _on_inputs_ready call raised

    TypeError: ReportPreviewWorker.__init__() got an unexpected keyword
    argument 'pages'

so the live canvas never rendered at all. This drives the REAL constructor
with the argument set the real call site now uses, runs it, and asserts the
worker emits HTML instead of failing.

It is deliberately not a widget test: the defect is in the wiring between the
page and the worker, so the meaningful assertion is "the worker the page builds
produces a document", not "a QWebEngineView draws pixels".

Run:  python scripts/test_batch15_preview_render.py
"""
from __future__ import annotations

import os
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


def main() -> int:
    print("=" * 72)
    print("Lytrize batch 15 -- live preview renders (issue 1a/1b)")
    print("=" * 72)

    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    import polars as pl

    app = QApplication.instance() or QApplication(sys.argv[:1])

    from services.polars_chart_service import build_categorical_charts
    from services.polars_engine import PolarsDataset
    from services.export_service import build_export_charts
    from workers import ReportPreviewWorker

    # A frame shaped like the fraud dataset the user actually loads.
    n = 600
    frame = pl.DataFrame({
        "category": [f"cat{i % 5}" for i in range(n)],
        "amt": [float((i * 37) % 500) for i in range(n)],
        "is_fraud": [(-1 if i % 3 else 1) for i in range(n)],
    })
    ds = PolarsDataset.from_polars(frame, source="preview-e2e")

    models = build_categorical_charts(
        ds, {"x_cols": ["category"], "y_cols": ["amt"], "agg": "mean"})
    chart = models[0]
    # Third slot is the ChartModel itself, not a figure and not None -- the
    # board builder reads chart[:3] as (uid, title, model).
    export_charts = build_export_charts(
        [(chart["uid"], chart["title"], chart)],
        meta_map={chart["uid"]: chart},
        notes={})
    check("a chart exports as a tuple", bool(export_charts), str(len(export_charts)))

    # Exactly what DashboardPage._timestamp_tile returns: a board object with
    # "id" (not "uid") and a geometry, which validate_board requires.
    stamp = {"id": "__timestamp__", "kind": "timestamp",
             "title": "Report timestamp",
             "geometry": {"x": 1120, "y": 10, "w": 460, "h": 34},
             "properties": {"text": "Generated 26 Nov 2026, 10:30 IST",
                            "role": "timestamp"}}

    # The EXACT argument set the fixed call site builds. Adding pages= here is
    # what used to make every preview raise.
    kwargs = dict(
        orientation="landscape",
        kpis=[],
        dashboard_title="Batch 15",
        grid_cols_n=2,
        tile_geometry={},
        kpi_geometry={},
        slicers=[],
        slicer_geometry={},
        slicer_values={},
        geometry_mode="free",
        extra_css="",
        report_payload=None,
        report_specs={},
        timestamp=stamp,
    )

    worker = None
    try:
        worker = ReportPreviewWorker(export_charts, "Batch 15", {}, 1, **kwargs)
        built = True
        err = ""
    except TypeError as exc:
        built = False
        err = str(exc)
    check("the preview worker constructs with the page's argument set",
          built, err)

    if not built:
        print("\n" + "=" * 72)
        print(f"Results: {_PASS} passed, {_FAIL} failed")
        print("=" * 72)
        return 1

    loop = QEventLoop()
    got: dict = {}

    def on_ready(token, html):
        got["token"] = token
        got["html"] = html
        loop.quit()

    def on_failed(token, error):
        got["error"] = error
        loop.quit()

    worker.ready.connect(on_ready)
    worker.failed.connect(on_failed)
    worker.start()
    QTimer.singleShot(60_000, loop.quit)
    loop.exec()
    worker.wait(5_000)

    check("the worker did not fail", "error" not in got,
          str(got.get("error", ""))[:120])
    html = got.get("html") or ""
    check("the worker emitted a document", bool(html), f"{len(html):,} chars")
    check("it carries the token it was given", got.get("token") == 1)

    if html:
        check("the document is a real HTML page",
              html.lstrip().lower().startswith("<!doctype html")
              or "<html" in html[:400].lower())
        check("the chart's data reached the canvas",
              "cat0" in html, "chart column present")
        check("the ECharts runtime is embedded",
              "echarts" in html.lower())
        check("the timestamp card reaches the LIVE canvas (issue 1b)",
              "Generated 26 Nov 2026, 10:30 IST" in html)

    print("\n" + "=" * 72)
    print(f"Results: {_PASS} passed, {_FAIL} failed out of {_PASS + _FAIL}")
    for name in _FAILURES:
        print(f"  - {name}")
    print("=" * 72)
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
