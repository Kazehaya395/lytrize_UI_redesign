"""Reproduce the batch-26 paint measurement.

    python scripts/test_batch26_paint_bench.py [rows]

Builds a board twice -- payload embedded in the document (before) and deferred
to a sibling file (after) -- then loads each in its own child process and times
the FIRST PAINTED CARD and the moment the slicers come alive. Separate
processes on purpose: a 51 MB payload plus a QWebEngineView does not fit in
this sandbox's memory together with the second document, and one
``QApplication`` per process is a Qt invariant anyway.

The numbers this reproduces on a 1.3 M-row, 4-column board:

    before   first paint 2029 ms | slicers live 3025 ms | document 60.3 MB
    after    first paint  294 ms | slicers live 1162 ms | document  3.9 MB

Needs ~300 MB of free temp space (a 60 MB document plus a 57 MB dataset). On a
machine with little temp space, build once and then re-probe with
``--paint-only``, which reuses the documents already in the output directory.
"""

from __future__ import annotations

import gc
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (REPO, os.path.join(REPO, "backend"), os.path.join(REPO, "desktop")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

OUT = os.path.join(tempfile.gettempdir(), "lytrize_b26_bench")


def _frame(rows: int):
    import datetime as dt
    import polars as pl

    random.seed(1)
    cats = ["grocery_pos", "shopping_net", "shopping_pos", "gas_transport",
            "home", "health_fitness", "travel", "misc_net", "misc_pos",
            "food_dining", "kids_pets", "entertainment"]
    return pl.DataFrame({
        "category": [random.choice(cats) for _ in range(rows)],
        "amt": [round(random.random() * 200, 2) for _ in range(rows)],
        "is_fraud": [random.choice([0, 1]) for _ in range(rows)],
        "dt": [dt.datetime(2020, 1, 1) + dt.timedelta(seconds=7 * i)
               for i in range(rows)],
    }), cats


def build(rows: int) -> dict:
    """Write both documents and the shared dataset. Returns the sizes."""
    os.makedirs(OUT, exist_ok=True)
    from modules.chart_model import make_chart_model
    from modules.echarts_export import _dumps_payload_cached
    from modules.report_data import build_report_payload_for_columns
    from services import export_service as ES

    df, cats = _frame(rows)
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

    sizes = {}
    # One document at a time, written straight to disk and dropped: the
    # embedded board is 60 MB of string and holding both would matter on a
    # machine that is also running the tables above.
    for label, defer in (("before", False), ("after", True)):
        t0 = time.perf_counter()
        html, _ = ES.build_export_report(
            ec, "Bench", {}, editor=True, tile_geometry=geom, kpis=[],
            slicers=[], geometry_mode="free", report_payload=payload,
            report_specs={}, defer_payload=defer)
        elapsed = time.perf_counter() - t0
        path = os.path.join(OUT, f"{label}.html")
        doc_mb = len(html) / 1e6
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(html)
        del html
        gc.collect()
        sizes[label] = {"path": path, "doc_mb": doc_mb,
                        "build_ms": elapsed * 1000}
        print(f"  {label:6s} build {elapsed * 1000:6.0f} ms  "
              f"doc {doc_mb:6.2f} MB")

    text = _dumps_payload_cached(payload)
    with open(os.path.join(OUT, "payload.json"), "w", encoding="utf-8") as fh:
        fh.write(text)
    sizes["payload_mb"] = len(text) / 1e6
    print(f"  payload {len(text) / 1e6:.1f} MB (fetched by the deferred board)")
    return sizes


CHILD = r'''
import os, sys, time, shutil
REPO = os.environ["REPO"]
sys.path[:0] = [os.path.join(REPO, "backend"), os.path.join(REPO, "desktop"), REPO]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer, QEventLoop
app = QApplication(sys.argv[:1])
from widgets.report_canvas import ReportCanvas, _REPORT_DIR, _DATA_FILE

doc, payload_path, deferred = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
html = open(doc, encoding="utf-8").read()
payload_text = ""
if deferred:
    # Exactly what _ReportWriteTask does: the rows land beside the document.
    _REPORT_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy(payload_path, str(_REPORT_DIR / _DATA_FILE))
    payload_text = open(payload_path, encoding="utf-8").read()

canvas = ReportCanvas(); canvas.resize(1440, 900); canvas.show()
loop = QEventLoop(); t0 = time.perf_counter(); marks = {}
canvas.set_report(html, payload_text)

def poll(n=[0]):
    def cb(v):
        parts = str(v).split("|")
        if parts and int(parts[0] or 0) and "paint" not in marks:
            marks["paint"] = time.perf_counter() - t0
        banner = parts[1] if len(parts) > 1 else ""
        if "Interactive:" in banner or "unavailable" in banner:
            marks["live"] = time.perf_counter() - t0
            loop.quit(); return
        if n[0] > 4000:
            loop.quit(); return
        n[0] += 1
        QTimer.singleShot(10, poll)
    canvas._view.page().runJavaScript(
        "(function(){var n=document.querySelectorAll('.chart-card canvas,"
        ".chart-card svg').length;var b=document.getElementById('ly-live-banner');"
        "return n+'|'+(b?b.textContent:'');})()", cb)

poll()
QTimer.singleShot(180000, loop.quit); loop.exec()
print("RESULT " + str({k: round(v * 1000) for k, v in marks.items()}))
'''


def paint(label: str, info: dict, rows: int) -> dict:
    env = dict(os.environ)
    env["REPO"] = REPO
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    args = [sys.executable, "-c", CHILD, info["path"],
            os.path.join(OUT, "payload.json"), "1" if label == "after" else "0"]
    out = subprocess.run(args, capture_output=True, text=True, env=env,
                         timeout=300)
    line = next((ln for ln in out.stdout.splitlines()
                 if ln.startswith("RESULT ")), "")
    if not line:
        print(f"  {label}: no result\n{out.stderr[-800:]}")
        return {}
    marks = json.loads(line[len("RESULT "):].replace("'", '"'))
    print(f"  {label:6s} first paint {marks.get('paint', 0):6d} ms  "
          f"slicers live {marks.get('live', 0):6d} ms")
    return marks


def main() -> int:
    rows = int(sys.argv[1]) if len(sys.argv) > 1 else 1_300_000
    print(f"Batch 26 paint benchmark -- {rows:,} rows, 4 columns")
    if "--paint-only" in sys.argv:
        # Re-measure the two documents already in OUT without rebuilding them:
        # this sandbox has ~330 MB of temp space, and a 60 MB document plus a
        # 57 MB dataset does not fit alongside a second build.
        label_mb = {}
        for label in ("before", "after"):
            path = os.path.join(OUT, f"{label}.html")
            label_mb[label] = {"path": path,
                               "doc_mb": os.path.getsize(path) / 1e6}
            print(f"  {label:6s} doc {label_mb[label]['doc_mb']:6.2f} MB (cached)")
        info = {"before": label_mb["before"], "after": label_mb["after"],
                "payload_mb": os.path.getsize(
                    os.path.join(OUT, "payload.json")) / 1e6}
    else:
        info = build(rows)
    marks = {}
    for label in ("before", "after"):
        marks[label] = paint(label, info[label], rows)
    if marks.get("before") and marks.get("after"):
        b, a = marks["before"], marks["after"]
        print("\n  first painted card: "
              f"{b.get('paint', 0)} ms -> {a.get('paint', 0)} ms "
              f"({b.get('paint', 0) - a.get('paint', 0)} ms faster)")
        print("  slicers live:       "
              f"{b.get('live', 0)} ms -> {a.get('live', 0)} ms")
        print(f"  document:           {info['before']['doc_mb']:.1f} MB -> "
              f"{info['after']['doc_mb']:.1f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
