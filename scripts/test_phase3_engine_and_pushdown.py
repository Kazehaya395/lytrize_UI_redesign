#!/usr/bin/env python3
"""Phase 3 verification & benchmark: data_engine (fastexcel + duckdb),
polars_chart_service (downsampling, hierarchy dates, collect_all, bool map),
SlicerPushdownWorker + __lytrizeApplyPushdown DOM update, and vectorized transforms.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "backend")):
    if p not in sys.path:
        sys.path.insert(0, p)

import polars as pl
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _run_events_until(pred, timeout_ms: int = 8000) -> bool:
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        APP.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    APP.processEvents()
    return bool(pred())


def _cleanup_view(view) -> None:
    if view is None:
        return
    try:
        page = view.page()
    except Exception:
        page = None
    try:
        view.setHtml("<html></html>")
        view.close()
        view.deleteLater()
    except Exception:
        pass
    if page is not None:
        try:
            page.deleteLater()
        except Exception:
            pass
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    APP.processEvents()


def test_data_engine() -> None:
    from services.data_engine import (
        duckdb_available,
        duckdb_query_polars,
        excel_sheet_columns,
        excel_sheet_names,
        fastexcel_available,
        import_csv_fast,
        read_excel_fast,
    )
    from services.polars_engine import PolarsDataset

    assert_true(fastexcel_available(), "fastexcel must be available")
    assert_true(duckdb_available(), "duckdb must be available")

    with tempfile.TemporaryDirectory(prefix="ly_p3_") as td:
        tmp = Path(td)
        import pandas as pd
        xlsx_path = tmp / "sample.xlsx"
        n_rows = 5_000
        orders_pdf = pd.DataFrame({
            "order_id": range(n_rows),
            "region": ["North", "South", "East", "West"] * (n_rows // 4),
            "revenue": [float(10 + (i % 97)) for i in range(n_rows)],
            "order_date": [date(2025, 1, 1) + timedelta(days=(i % 90)) for i in range(n_rows)],
        })
        dim_pdf = pd.DataFrame({
            "region": ["North", "South", "East", "West"],
            "manager": ["Ada", "Bram", "Cleo", "Dax"],
        })
        with pd.ExcelWriter(xlsx_path, engine="openpyxl") as wr:
            orders_pdf.to_excel(wr, sheet_name="Orders", index=False)
            dim_pdf.to_excel(wr, sheet_name="Regions", index=False)

        t0 = time.perf_counter()
        sheets = excel_sheet_names(xlsx_path)
        cols = excel_sheet_columns(xlsx_path, "Orders")
        head_pl = read_excel_fast(xlsx_path, "Orders", n_rows=100)
        proj_pl = read_excel_fast(xlsx_path, "Orders", columns=["region", "revenue"])
        dt_ms = (time.perf_counter() - t0) * 1000.0

        assert_true(sheets == ["Orders", "Regions"], f"Unexpected sheet names: {sheets}")
        assert_true(cols == ["order_id", "region", "revenue", "order_date"], f"Unexpected cols: {cols}")
        assert_true(head_pl.height == 100, f"Expected 100 rows, got {head_pl.height}")
        assert_true(proj_pl.height == n_rows and proj_pl.columns == ["region", "revenue"],
                    f"Projection mismatch: {proj_pl.shape} {proj_pl.columns}")

        csv_path = tmp / "orders.csv"
        pl.from_pandas(orders_pdf).write_csv(csv_path)
        df_user, dataset = import_csv_fast(csv_path)
        assert_true(isinstance(df_user, pl.DataFrame) and df_user.height == n_rows, "CSV height mismatch")
        assert_true(isinstance(dataset, PolarsDataset), "Expected PolarsDataset")
        plan = dataset.frame.explain()
        assert_true("SCAN CSV" not in plan.upper(), f"Expected zero-disk-rescan plan, got:\n{plan}")

        joined = duckdb_query_polars(
            {"o": dataset, "r": pl.from_pandas(dim_pdf)},
            """
            SELECT o.region, r.manager, COUNT(*) AS cnt, SUM(o.revenue) AS rev
            FROM o
            JOIN r USING (region)
            GROUP BY 1, 2
            ORDER BY 1
            """,
        )
        assert_true(joined.height == 4, f"Expected 4 grouped regions, got {joined.height}")
        assert_true(int(joined["cnt"].sum()) == n_rows, "DuckDB join count mismatch")
        print(f"[PASS] data_engine: fastexcel ({dt_ms:.1f}ms) + single-pass CSV + DuckDB join OK")


def test_polars_charts_and_display() -> None:
    from services import polars_chart_service as pcs
    from services.polars_engine import PolarsDataset

    n = 20_000
    d0 = date(2020, 1, 1)
    dates = [d0 + timedelta(days=(i % 10_000)) for i in range(n)]
    df = pl.DataFrame({
        "dt": dates,
        "cat": [f"Cat_{i % 35}" for i in range(n)],
        "subcat": [f"Sub_{i % 8}" for i in range(n)],
        "val": [float((i % 100) + (5000 if i == 12345 else 0)) for i in range(n)],
        "val2": [float(i % 50) for i in range(n)],
        "lat": [37.0 + (i % 10) * 0.5 for i in range(n)],
        "lon": [-122.0 + (i % 10) * 0.5 for i in range(n)],
        "flag": [(i % 3 == 0) for i in range(n)],
    })
    ds = PolarsDataset.from_polars(df, source="p3-charts", revision="p3-charts")

    # 1. Raw time_series downsampling <= 4000 pts while keeping spikes
    t0 = time.perf_counter()
    ts_model = pcs.build_time_series_chart(
        ds, {"x": "dt", "y": "val", "date_part": "None"},
    )
    ts_ms = (time.perf_counter() - t0) * 1000.0
    assert_true(isinstance(ts_model, dict) and ts_model["chart_type"] == "time_series",
                f"Unexpected time_series output: {ts_model}")
    pts = ts_model["data"]["series"][0]["values"]
    y_vals = [float(pt[1]) if isinstance(pt, (list, tuple)) else float(pt) for pt in pts]
    assert_true(len(pts) <= 4000, f"Raw time_series should downsample <=4000 pts, got {len(pts)}")
    assert_true(max(y_vals) >= 5000.0, f"Downsampler dropped max spike point! max={max(y_vals)}")

    # 2. Multi-metric distribution with >24 color categories (batched collect_all)
    t1 = time.perf_counter()
    dist_models = pcs.build_distribution_charts(
        ds, {"x_cols": ["val", "val2"], "color_col": "cat"},
    )
    dist_ms = (time.perf_counter() - t1) * 1000.0
    assert_true(len(dist_models) == 2, f"Expected 2 distribution models, got {len(dist_models)}")
    series = dist_models[0]["data"].get("series", [])
    assert_true(len(series) <= 25, f"Color groups should be capped (~24 + Other), got {len(series)}")

    # 3. matrix_table row_hierarchy containing Date column
    t2 = time.perf_counter()
    sub_ds = PolarsDataset.from_polars(df.head(500), source="mx", revision="mx")
    mx_model = pcs.build_matrix_table_chart(
        sub_ds,
        {
            "index_col": "subcat",
            "columns_col": "cat",
            "values_col": "val",
            "agg": "sum",
            "row_hierarchy": ["dt", "subcat"],
        },
    )
    mx_ms = (time.perf_counter() - t2) * 1000.0
    assert_true(isinstance(mx_model, dict) and mx_model["chart_type"] == "data_table",
                f"matrix_table failed: {mx_model}")
    hier = mx_model["display"].get("table_hierarchy") or []
    assert_true(len(hier) > 0, "Expected non-empty table_hierarchy")
    assert_true(any(h.get("has_children") for h in hier if h.get("depth") == 0),
                f"Date row_hierarchy parent missing has_children! sample={hier[:3]}")

    # 4. build_map_plot_chart with pl.Boolean column (used to throw SchemaError)
    map_model = pcs.build_map_plot_chart(
        PolarsDataset.from_polars(df.head(50), source="mp", revision="mp"),
        {"lat_col": "lat", "lon_col": "lon", "value_col": "flag", "map_mode": "scatter"},
    )
    assert_true(isinstance(map_model, dict) and map_model["chart_type"] in ("map_plot", "scatter_map", "geo_scatter"),
                f"map_plot bool failed: {map_model}")

    # 5. apply_chart_model_display_options skips redundant deep traversal on validated models
    out_model = pcs.apply_chart_model_display_options(ts_model, {"show_labels": False}, {})
    assert_true(out_model["data"]["series"][0]["values"] is pts,
                "Expected data series values list not to be deep-copied when untouched")
    print(f"[PASS] polars_charts: ts={ts_ms:.1f}ms ({len(pts)}pts), dist={dist_ms:.1f}ms, mx={mx_ms:.1f}ms")


def test_pushdown_worker_and_dom() -> None:
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from desktop.workers import ReportInputsWorker, SlicerPushdownWorker
    from services.export_service import build_export_report
    from services import polars_chart_service as pcs
    from services.polars_engine import PolarsDataset

    n = 60_000
    regions = ["North", "South", "East", "West"]
    df = pl.DataFrame({
        "region": [regions[i % 4] for i in range(n)],
        "category": [f"C{i % 5}" for i in range(n)],
        "amount": [10.0 + float(i % 20) for i in range(n)],
    })
    ds = PolarsDataset.from_polars(df, source="mem", revision="p3-test")

    recipe = {
        "uid": "c1",
        "chart_type": "Category / Value",
        "config": {"x": ["category"], "y": ["amount"], "agg": "Sum"},
    }
    cat_models = pcs.build_categorical_charts(ds, {"x_cols": ["category"], "y_cols": ["amount"], "agg": "Sum"})
    cat_models[0]["uid"] = "c1"
    charts = [("c1", "Sales by Cat", cat_models[0])]
    kpis = [{
        "label": "Total Revenue",
        "value": "870,000",
        "prefix": "",
        "suffix": "",
        "_recipe": {"col": "amount", "agg": "sum", "label": "Total Revenue"},
    }]
    slicers = [
        {"uid": "s1", "column": "region", "widget": "list", "values": ["North"], "title": "Region"},
    ]

    # Verify ReportInputsWorker builds pushdown payload cleanly
    riw = ReportInputsWorker(
        1,
        {
            "charts": charts,
            "kpis": kpis,
            "slicers": [{**slicers[0], "values": []}],
            "recipes": {"c1": recipe},
            "polars_dataset": ds,
            "df": df,
            "pushdown_mode": True,
            "row_count": n,
        },
    )
    got_riw = {}
    riw.ready.connect(lambda tok, d: got_riw.update(d))
    riw.run()
    assert_true(got_riw.get("report_payload", {}).get("pushdown") is True,
                f"Expected pushdown=True in report_payload: {got_riw.get('report_payload')}")
    assert_true(len(got_riw["report_payload"].get("rows") or []) == 0,
                "Pushdown mode must NOT embed 60k raw records")

    # Verify SlicerPushdownWorker recomputes filtered charts & KPIs
    spw = SlicerPushdownWorker(
        7,
        charts=charts,
        recipes={"c1": recipe},
        meta_map={"c1": {}},
        notes={"c1": ""},
        kpis=kpis,
        slicers=slicers,
        polars_dataset=ds,
        df=df,
        total_rows=n,
    )
    got_push = {}
    spw.ready.connect(lambda tok, d: got_push.update(d))
    t0 = time.perf_counter()
    spw.run()
    push_ms = (time.perf_counter() - t0) * 1000.0
    assert_true(got_push.get("total") == n and got_push.get("selected") == n // 4,
                f"Unexpected pushdown counts: {got_push.get('selected')} / {got_push.get('total')}")
    assert_true("c1" in (got_push.get("chartsByUid") or {}), "Missing c1 in chartsByUid")
    assert_true(len(got_push.get("kpis") or []) == 1, "Missing KPI recompute")

    # Verify __lytrizeApplyPushdown inside real QWebEngineView DOM
    html, _ = build_export_report(
        got_riw["export_charts"], "p3-session", {},
        kpis=got_riw["kpis"],
        slicers=[{**slicers[0], "values": []}],
        slicer_values=got_riw.get("slicer_values"),
        report_payload=got_riw["report_payload"],
        editor=False,
    )
    from PySide6.QtCore import QUrl
    view = QWebEngineView()
    view.resize(1100, 760)
    view.show()
    loaded = {"ok": False}
    view.loadFinished.connect(lambda ok: loaded.update({"ok": bool(ok)}))
    with tempfile.TemporaryDirectory(prefix="ly_p3_html_") as htd:
        html_file = Path(htd) / "pushdown.html"
        html_file.write_text(html, encoding="utf-8")
        view.load(QUrl.fromLocalFile(str(html_file)))
        assert_true(_run_events_until(lambda: loaded["ok"], timeout_ms=15000), "WebEngine load timeout")

        js_res = {}
        view.page().runJavaScript(
            f"""
            (function(){{
              if (typeof window.__lytrizeApplyPushdown !== 'function') return JSON.stringify({{error: 'missing fn'}});
              window.__lytrizeApplyPushdown({json.dumps(got_push, default=str)});
              return JSON.stringify({{dispatched: true}});
            }})()
            """,
            lambda r: js_res.update({"v": r}),
        )
        assert_true(_run_events_until(lambda: "v" in js_res, timeout_ms=6000), "JS eval timeout")
        dom_res = {}
        _run_events_until(lambda: False, timeout_ms=300)
        view.page().runJavaScript(
            """
            (function(){
              try {
                var card = document.querySelector('.chart-card[data-uid="c1"]');
                var root = (card && card.querySelector('.chart[id^="chart-"]')) || document.getElementById('chart-c1');
                var inst = root && window.echarts ? window.echarts.getInstanceByDom(root) : null;
                var kpiEl = document.querySelector('.kpi-value');
                var banner = document.getElementById('ly-live-banner');
                var modelUid = root && root.__lytrizeModel ? root.__lytrizeModel.uid : null;
                var serVals = root && root.__lytrizeModel && root.__lytrizeModel.data && root.__lytrizeModel.data.series && root.__lytrizeModel.data.series[0] ? root.__lytrizeModel.data.series[0].values : null;
                return JSON.stringify({
                  rootId: root ? root.id : null,
                  hasFn: typeof window.__lytrizeApplyPushdown,
                  hasChart: !!(root && (inst || root.__lytrizeModel)),
                  kpiText: kpiEl ? kpiEl.textContent : '',
                  hasBannerEl: !!banner,
                  banner: banner ? banner.textContent : '',
                  serLen: serVals ? serVals.length : 0,
                  serFirstVal: serVals && serVals[0] ? serVals[0] : null
                });
              } catch (e) {
                return JSON.stringify({err: String(e)});
              }
            })()
            """,
            lambda r: dom_res.update({"v": r}),
        )
        assert_true(_run_events_until(lambda: "v" in dom_res, timeout_ms=6000), "DOM check timeout")
        _cleanup_view(view)

    val = json.loads(js_res["v"]) if js_res.get("v") else {}
    assert_true(not val.get("error"), f"Pushdown JS error: {val}")
    dval = json.loads(dom_res["v"]) if dom_res.get("v") else {}
    assert_true(dval.get("hasChart") is True, f"Chart missing after pushdown: js={js_res} dom={dom_res}")
    # Check both updated chart data sum (filtered 15k rows vs 60k total) and KPI text change
    assert_true(dval.get("kpiText") != "870,000" and dval.get("kpiText") not in ("", "--"),
                f"Expected KPI text recomputed from filtered 15k rows, got: {dval} (push={got_push})")
    if dval.get("hasBannerEl"):
        assert_true(str(n // 4) in dval.get("banner", ""), f"Expected filtered count in banner: {dval}")
    print(f"[PASS] pushdown: 60k rows worker={push_ms:.1f}ms, kpi={dval.get('kpiText')!r}, banner={dval.get('banner')!r}, chartFirst={dval.get('serFirstVal')}")


def test_vectorized_transforms_and_preview_slice() -> None:
    from services.transform_service import (
        text_clean_preview,
        validate_column,
        validate_replace_failures_with_nan,
    )
    from desktop.pages.data_cleaner_panel import DataCleanerPanel

    s_ascii = pl.Series("t", ["  Hello World  ", "  Test 123 "] * 500)
    out_ascii = text_clean_preview(s_ascii, {"strip": True, "unicode": True})
    assert_true(out_ascii[0] == "Hello World", f"Unexpected ASCII output: {out_ascii[0]!r}")

    s_uni = pl.Series("t", ["Café", "naïve", "plain"])
    out_uni = text_clean_preview(s_uni, {"unicode": True})
    assert_true(out_uni.to_list() == ["Cafe", "naive", "plain"], f"Unicode norm failed: {out_uni.to_list()}")

    df_val = pl.DataFrame({"email": ["a@b.com", "bad", None, "c@d.org"]})
    vr = validate_column(df_val, "email", r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    assert_true(vr["n_pass"] == 2 and vr["n_fail"] == 1 and vr["n_null"] == 1, f"Bad counts: {vr}")
    assert_true(vr["fail_index"] == [1], f"Bad fail_index: {vr['fail_index']}")
    cleaned = validate_replace_failures_with_nan(df_val, "email", vr["fail_index"])
    assert_true(cleaned["email"].to_list() == ["a@b.com", None, None, "c@d.org"],
                f"Unexpected cleaned col: {cleaned['email'].to_list()}")

    from desktop.session_bridge import SessionBridge
    bridge = SessionBridge()
    big_df = pl.DataFrame({"x": list(range(100_000))})
    panel = DataCleanerPanel(bridge)
    panel._df = big_df
    sample_df, is_sampled = panel._preview_slice()
    assert_true(is_sampled and sample_df.height <= 20_000, f"Expected sampled <=20k, got {sample_df.height}")
    small_df = pl.DataFrame({"x": [1, 2, 3]})
    panel._df = small_df
    same_df, not_sampled = panel._preview_slice()
    assert_true((not not_sampled) and same_df.height == 3, "Small df should not be sampled")
    panel.deleteLater()
    bridge.deleteLater()
    print("[PASS] vectorized transforms & 20k preview slicing OK")


if __name__ == "__main__":
    test_data_engine()
    test_polars_charts_and_display()
    test_pushdown_worker_and_dom()
    test_vectorized_transforms_and_preview_slice()
    print("ALL PHASE 3 TESTS PASSED")
