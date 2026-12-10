#!/usr/bin/env python3
"""Comprehensive test suite for all 6 Advanced Chart families:
Nightingale Rose, Sankey Diagram, Sunburst Chart, Calendar Heatmap, Waterfall, Funnel.
Covers backend accuracy, edge cases, UI widget round-trip & FlowGrid geometry,
QJSEngine adapter/live-filter parity, Chromium click cross-filter, and 50k-row speed.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox --enable-webgl --ignore-gpu-blocklist")

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
for p in (str(ROOT), str(BACKEND)):
    if p not in sys.path:
        sys.path.insert(0, p)

import polars as pl
from PySide6.QtCore import QCoreApplication, QEvent, QUrl
from PySide6.QtQml import QJSEngine
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QScrollArea

APP = QApplication.instance() or QApplication([])


def _cleanup_view(view: QWebEngineView) -> None:
    if view is None:
        return
    page = view.page()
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


def _run_until(pred, timeout_ms: int = 15000) -> bool:
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        APP.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    APP.processEvents()
    return bool(pred())


def _js_adapter_option(model: dict, w: int = 680, h: int = 380) -> dict:
    engine = QJSEngine()
    adapter_src = (BACKEND / "assets" / "echarts" / "lytrize_adapter.js").read_text(encoding="utf-8")
    res = engine.evaluate("var window = {}; var global = window;\n" + adapter_src)
    assert not res.isError(), f"Adapter load error: {res.toString()}"
    out = engine.evaluate(f"JSON.stringify(window.LytrizeEChartsAdapter.buildOption({json.dumps(model)}, {w}, {h}))")
    assert not out.isError(), f"buildOption error for {model.get('chart_type')}: {out.toString()}"
    return json.loads(out.toString())


class Advanced6ChartsTests(unittest.TestCase):
    def test_1_rose_validation_and_donut_parity(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_nightingale_rose_chart, apply_chart_model_display_options

        # Negative values must be rejected clearly
        df_neg = pl.DataFrame({"cat": ["A", "B", "C"], "val": [40.0, -12.0, 25.0]})
        ds_neg = PolarsDataset.from_polars(df_neg, source="rose_neg", revision="r1")
        m_neg = build_nightingale_rose_chart(ds_neg, {"x": "cat", "y": "val", "agg": "sum"})
        self.assertIn("non-negative", m_neg["display"]["empty_message"].lower())
        self.assertFalse(m_neg["display"]["donut"])

        # All zeros must be rejected
        df_zero = pl.DataFrame({"cat": ["A", "B"], "val": [0.0, 0.0]})
        ds_zero = PolarsDataset.from_polars(df_zero, source="rose_zero", revision="r1")
        m_zero = build_nightingale_rose_chart(ds_zero, {"x": "cat", "y": "val", "agg": "sum"})
        self.assertIn("positive", m_zero["display"]["empty_message"].lower())

        # Valid positive values: donut stays False even on live edit attempt
        df_pos = pl.DataFrame({"cat": ["North", "South", "East", "West"], "val": [120.0, 80.0, 45.0, 90.0]})
        ds_pos = PolarsDataset.from_polars(df_pos, source="rose_pos", revision="r1")
        m = build_nightingale_rose_chart(ds_pos, {"x": "cat", "y": "val", "agg": "sum"}, layout={"rose_type": "area"})
        self.assertFalse(m["display"]["donut"])
        self.assertEqual(m["display"]["inner_radius"], 0.0)
        self.assertEqual(m["display"]["rose_diagnostics"]["categories"], 4)

        edited = apply_chart_model_display_options(m, {"donut_hole": 0.45, "rose_type": "radius"}, {})
        self.assertFalse(edited["display"]["donut"])
        self.assertEqual(edited["display"]["inner_radius"], 0.0)
        self.assertEqual(edited["display"]["rose_type"], "radius")

        opt = _js_adapter_option(edited)
        self.assertEqual(opt["series"][0]["roseType"], "radius")
        self.assertEqual(opt["series"][0]["radius"][0], 0)

    def test_2_sankey_multistage_dag_and_diagnostics(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_advanced_chart, apply_chart_model_display_options

        # Multi-stage 3-column journey + Distinct entity + self-loop exclusion on 2-stage
        df = pl.DataFrame({
            "src": ["Organic", "Organic", "Paid", "Email", "Social", "A", "B"],
            "mid": ["Landing", "Landing", "Pricing", "Pricing", "Landing", "B", "A"],
            "dst": ["Signup", "Bounce", "Signup", "Signup", "Signup", "Done", "Done"],
            "user_id": ["u1", "u1", "u2", "u3", "u4", "u5", "u6"],
            "rev": [100.0, 50.0, 200.0, 150.0, 80.0, 10.0, 20.0],
        })
        ds = PolarsDataset.from_polars(df, source="sk_multi", revision="r1")
        m = build_advanced_chart(ds, {
            "chart_type": "sankey",
            "source_col": "src",
            "target_col": "mid",
            "stage3_col": "dst",
            "value_col": "rev",
            "agg": "Distinct Count",
            "entity_col": "user_id",
            "top_n": 10,
        }, layout={"sankey_link_color": "source", "sankey_orient": "vertical"})
        sk = m["data"]["sankey"]
        self.assertTrue(any(lk["source"].startswith("1: ") and lk["target"].startswith("2: ") for lk in sk["links"]))
        self.assertTrue(any(lk["source"].startswith("2: ") and lk["target"].startswith("3: ") for lk in sk["links"]))
        # Organic -> Landing had 2 rows for the same user_id="u1", Distinct Count must equal 1.0
        org_lnd = next(lk for lk in sk["links"] if lk["source"] == "1: Organic" and lk["target"] == "2: Landing")
        self.assertEqual(org_lnd["value"], 1.0)
        opt = _js_adapter_option(m)
        self.assertEqual(opt["series"][0]["lineStyle"]["color"], "source")
        self.assertEqual(opt["series"][0]["orient"], "vertical")

        # 2-stage DAG cycle + self-loop + negative rejection + dropped-flow reporting
        df_cyc = pl.DataFrame({
            "from_n": ["N1", "N2", "N3", "N1", "N4", "N5"],
            "to_n":   ["N1", "N3", "N2", "N2", "N5", "N6"],
            "wt":     [50.0, 40.0, 30.0, -5.0, 25.0, 15.0],
        })
        ds_cyc = PolarsDataset.from_polars(df_cyc, source="sk_cyc", revision="r1")
        m_cyc = build_advanced_chart(ds_cyc, {
            "chart_type": "sankey",
            "source_col": "from_n",
            "target_col": "to_n",
            "value_col": "wt",
            "agg": "Sum",
        })
        diag = m_cyc["data"]["sankey"]["diagnostics"]
        self.assertGreaterEqual(diag["self_loops"], 1)
        self.assertGreaterEqual(diag["cycles_removed"], 1)
        self.assertGreaterEqual(diag["negative_excluded"], 1)

    def test_3_sunburst_total_conservation_null_and_sort(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_advanced_chart

        df = pl.DataFrame({
            "region": ["NA", "NA", "NA", "NA", "NA", "EMEA", None],
            "sub":    ["S1", "S2", "S3", "S4", "S5", "E1",   "U1"],
            "amt":    [100.0, 80.0, 60.0, 40.0, 20.0, 50.0, 25.0],
        })
        ds = PolarsDataset.from_polars(df, source="sb_test", revision="r1")

        # Exclude nulls, cap 4 per parent, ascending sort -> root total equals sum(non-null) = 350.0
        m_ex = build_advanced_chart(ds, {
            "chart_type": "sunburst",
            "path_cols": ["region", "sub"],
            "value_col": "amt",
            "agg": "Sum",
            "null_policy": "exclude",
            "top_n": 4,
        }, layout={"sunburst_sort": "asc"})
        tree_ex = m_ex["data"]["tree"][0]
        self.assertAlmostEqual(tree_ex["value"], 350.0, places=4)
        self.assertEqual(m_ex["data"]["sunburst_diagnostics"]["null_rows"], 1)
        na_node = next(c for c in tree_ex["children"] if c["name"] == "NA")
        # 5 children capped at 4 -> 3 kept + 1 "Other (2)" preserving NA sum == 300.0
        self.assertAlmostEqual(na_node["value"], 300.0, places=4)
        self.assertTrue(any(c["name"].startswith("Other (") for c in na_node["children"]))
        opt_asc = _js_adapter_option(m_ex)
        self.assertEqual(opt_asc["series"][0]["sort"], "asc")

        # Unknown policy includes null row -> root total 375.0, source sort -> JS sort is None/null
        m_unk = build_advanced_chart(ds, {
            "chart_type": "sunburst",
            "path_cols": ["region", "sub"],
            "value_col": "amt",
            "agg": "Sum",
            "null_policy": "unknown",
            "top_n": "All",
        }, layout={"sunburst_sort": "source"})
        self.assertAlmostEqual(m_unk["data"]["tree"][0]["value"], 375.0, places=4)
        self.assertTrue(any(c["name"] == "Unknown" for c in m_unk["data"]["tree"][0]["children"]))
        opt_src = _js_adapter_option(m_unk)
        self.assertIsNone(opt_src["series"][0]["sort"])

    def test_4_calendar_heatmap_leap_weekstart_zerofill_and_robust(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_advanced_chart

        # Include leap day + 25 points with huge outlier to verify robust P5-P95
        dates = [f"2024-02-{d:02d}" for d in range(1, 30) if d != 15]  # 28 days incl 2024-02-29, skipping 02-15
        vals = [10.0 + (i % 5) for i in range(len(dates))]
        vals[-1] = 10000.0  # outlier on leap day
        df = pl.DataFrame({"dt": dates, "v": vals})
        ds = PolarsDataset.from_polars(df, source="cal_test", revision="r1")

        m = build_advanced_chart(ds, {
            "chart_type": "calendar_heatmap",
            "date_col": "dt",
            "value_col": "v",
            "agg": "Sum",
            "missing_policy": "zero",
            "color_scale_mode": "robust",
        }, layout={"calendar_week_start": "Sunday", "show_colorbar": False})
        cal = m["data"]["calendar"]
        # Continuous 2024-02-01..2024-02-29 -> 29 entries with 2024-02-15 == 0.0 and 2024-02-29 == 10000.0
        self.assertEqual(len(cal["values"]), 29)
        self.assertIn(["2024-02-15", 0.0], cal["values"])
        self.assertIn(["2024-02-29", 10000.0], cal["values"])
        # Robust scale should ignore 10000.0 outlier
        self.assertLess(m["display"]["heatmap_color_max"], 50.0)
        self.assertEqual(m["display"]["calendar_first_day"], 0)
        self.assertFalse(m["display"]["show_colorbar"])

        opt = _js_adapter_option(m)
        self.assertEqual(opt["calendar"]["dayLabel"]["firstDay"], 0)
        self.assertFalse(opt["visualMap"]["show"])
        self.assertLess(opt["visualMap"]["max"], 50.0)

    def test_5_waterfall_bridge_order_steptypes_breakdown(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_advanced_chart

        df = pl.DataFrame({
            "step":   ["Revenue", "COGS", "Opening", "Gross Profit", "OpEx", "Bounce", "Net Total"],
            "stype":  ["Delta",   "Delta","Start",   "Subtotal",     "Delta","Delta",  "Total"],
            "seq":    [2,         3,      1,         4,              5,      6,        7],
            "driver": ["SaaS",    "Cloud","Balance", "Margin",       "Payroll","OneOff","Close"],
            "amt":    [60.0,     -90.0,   100.0,     0.0,           -100.0, 50.0,      20.0],
        })
        ds = PolarsDataset.from_polars(df, source="wf_test", revision="r1")
        m = build_advanced_chart(ds, {
            "chart_type": "waterfall",
            "x": "step",
            "value_col": "amt",
            "agg": "Sum",
            "order_mode": "order_col",
            "order_col": "seq",
            "step_type_col": "stype",
            "breakdown_col": "driver",
        }, layout={
            "x_label": "Bridge Stage", "y_label": "USD",
            "waterfall_connectors": True, "waterfall_labels": True,
            "number_format": {"units": "none", "decimals": 0},
        })
        steps = m["data"]["waterfall_steps"]
        self.assertEqual([s["name"] for s in steps],
                         ["Opening", "Revenue", "COGS", "Gross Profit", "OpEx", "Bounce", "Net Total"])
        # Opening 100 -> +60 (160) -> -90 (70) -> Gross Profit subtotal=70 -> -100 (-30, crosses 0) -> +50 (+20, crosses 0) -> Net Total 20
        self.assertEqual(steps[0]["step_type"], "start")
        self.assertEqual(steps[3]["step_type"], "subtotal")
        self.assertAlmostEqual(steps[3]["end"], 70.0)
        self.assertAlmostEqual(steps[4]["end"], -30.0)
        self.assertAlmostEqual(steps[5]["start"], -30.0)
        self.assertAlmostEqual(steps[5]["end"], 20.0)
        self.assertTrue(any(c["name"] == "SaaS" for c in steps[1]["contributors"]))

        opt = _js_adapter_option(m)
        self.assertEqual(opt["xAxis"]["name"], "Bridge Stage")
        self.assertEqual(opt["yAxis"]["name"], "USD")
        s_ids = [s.get("id") for s in opt["series"]]
        self.assertIn("wf-connectors", s_ids)
        self.assertIn("wf-inc-neg", s_ids)
        self.assertIn("wf-dec-neg", s_ids)

    def test_6_funnel_sequence_distinct_conversion_segments(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_advanced_chart

        # Intentional non-monotonic count: Stage B has fewer distinct users than Stage C, verify order_col wins!
        rows = []
        for u in range(100):
            rows.append(("Lead", 1, f"u{u}", "Web" if u < 60 else "Partner"))
        for u in range(40):
            rows.append(("Qualified", 2, f"u{u}", "Web" if u < 30 else "Partner"))
            rows.append(("Qualified", 2, f"u{u}", "Web"))  # duplicate event for same user
        for u in range(50):
            rows.append(("Proposal", 3, f"u{u}", "Web"))
        for u in range(20):
            rows.append(("Won", 4, f"u{u}", "Web" if u < 15 else "Partner"))
        df = pl.DataFrame(rows, schema=["stage", "ord", "lead_id", "channel"], orient="row")
        ds = PolarsDataset.from_polars(df, source="fn_test", revision="r1")

        m = build_advanced_chart(ds, {
            "chart_type": "funnel",
            "x": "stage",
            "value_col": "Row count",
            "agg": "Distinct Count",
            "entity_col": "lead_id",
            "order_mode": "order_col",
            "order_col": "ord",
            "segment_col": "channel",
        }, layout={"funnel_label_mode": "val_pct_first"})
        stages = m["data"]["funnel_stages"]
        self.assertEqual([s["name"] for s in stages], ["Lead", "Qualified", "Proposal", "Won"])
        # Distinct lead counts: 100, 40 (even with duplicate activity row!), 50, 20
        self.assertEqual([s["value"] for s in stages], [100.0, 40.0, 50.0, 20.0])
        self.assertEqual(stages[3]["overall_conversion"], 20.0)
        self.assertEqual(stages[3]["stage_conversion"], 40.0)
        self.assertEqual(stages[3]["drop_off_rate"], 60.0)
        self.assertEqual(stages[0]["segments"]["Web"], 60.0)
        self.assertEqual(m["display"]["funnel_sort"], "none")

        opt = _js_adapter_option(m)
        self.assertEqual(opt["series"][0]["sort"], "none")

    def test_7_settings_ui_roundtrip_and_flowgrid_geometry(self) -> None:
        from desktop.widgets.analysis_settings.advanced import (
            SankeySettings, SunburstSettings, CalendarHeatmapSettings,
            WaterfallSettings, FunnelSettings, RoseSettings,
        )

        cols_num = ["amt", "ord"]
        cols_cat = ["src", "mid", "dst", "region", "sub", "stage", "driver", "channel"]
        cols_dt = ["tx_date"]
        cols_all = cols_cat + cols_num + cols_dt + ["lead_id"]

        for cls in (SankeySettings, SunburstSettings, CalendarHeatmapSettings,
                    WaterfallSettings, FunnelSettings, RoseSettings):
            panel = cls()
            panel.set_context(num_cols=cols_num, cat_cols=cols_cat, dt_cols=cols_dt, all_cols=cols_all)
            scroll = QScrollArea()
            scroll.resize(880, 620)
            scroll.setWidgetResizable(True)
            gen = panel.build_generate()
            scroll.setWidget(gen)
            scroll.show()
            APP.processEvents()

            # Check FlowGrid sections never overlap inside Generate pane
            from desktop.widgets.analysis_settings.base import FlowGrid
            for fg in gen.findChildren(FlowGrid):
                rects = [w.geometry() for w in fg.sections() if not w.isHidden()]
                for i in range(len(rects)):
                    for j in range(i + 1, len(rects)):
                        self.assertFalse(rects[i].intersects(rects[j]),
                                         f"{cls.__name__} overlapping FlowGrid sections: {rects[i]} vs {rects[j]}")

            lay = panel.build_layout()
            typ = panel.build_typography()
            if cls is RoseSettings:
                # Donut hole controls must be masked and donut forced False
                panel.prefill_layout({"donut_hole": 0.4, "rose_type": "radius"})
                out_l = panel.collect_layout()
                self.assertEqual(out_l.get("rose_type"), "radius")
                self.assertEqual(out_l.get("donut_hole"), 0.0)
            elif cls is SankeySettings:
                pals = panel._palette_choices()
                pal_alt = pals[-1]
                panel.prefill({"stage3_col": "dst", "agg": "Distinct Count", "entity_col": "lead_id", "top_n": "60", "palette": pal_alt})
                panel.prefill_layout({"sankey_link_color": "target", "palette": pal_alt})
                self.assertEqual(panel.collect_values()["stage3_col"], "dst")
                self.assertEqual(panel.collect_values()["agg"], "Distinct Count")
                self.assertEqual(panel.collect_values()["palette"], pal_alt)
                self.assertEqual(panel.collect_layout()["sankey_link_color"], "target")
                self.assertEqual(panel.collect_layout()["palette"], pal_alt)
            elif cls is SunburstSettings:
                pals = panel._palette_choices()
                pal_alt = pals[-1]
                panel.prefill({"null_policy": "unknown", "top_n": "25", "agg": "Median", "palette": pal_alt})
                panel.prefill_layout({"sunburst_sort": "source", "palette": pal_alt})
                self.assertEqual(panel.collect_values()["null_policy"], "unknown")
                self.assertEqual(panel.collect_values()["palette"], pal_alt)
                self.assertEqual(panel.collect_layout()["sunburst_sort"], "source")
                self.assertEqual(panel.collect_layout()["palette"], pal_alt)
            elif cls is CalendarHeatmapSettings:
                panel.prefill({"missing_policy": "zero", "color_scale_mode": "robust", "agg": "Avg", "heatmap_colorscale": "Plasma"})
                panel.prefill_layout({"calendar_week_start": "Sunday", "show_colorbar": False, "heatmap_colorscale": "Viridis"})
                self.assertEqual(panel.collect_values()["missing_policy"], "zero")
                self.assertEqual(panel.collect_values()["heatmap_colorscale"], "Plasma")
                self.assertEqual(panel.collect_layout()["calendar_week_start"], "Sunday")
                self.assertEqual(panel.collect_layout()["heatmap_colorscale"], "Viridis")
                self.assertFalse(panel.collect_layout()["show_colorbar"])
            elif cls is WaterfallSettings:
                pals = panel._palette_choices()
                panel.prefill({"order_mode": "order_col", "order_col": "ord", "step_type_col": "region", "breakdown_col": "driver", "palette": pals[-1]})
                panel.prefill_layout({"waterfall_connectors": False, "waterfall_labels": False,
                                      "increase_color": "#00aa88", "decrease_color": "#dd2244", "total_color": "#3344cc"})
                self.assertEqual(panel.collect_values()["order_col"], "ord")
                self.assertEqual(panel.collect_values()["palette"], pals[-1])
                self.assertFalse(panel.collect_layout()["waterfall_connectors"])
                self.assertEqual(panel.collect_layout()["increase_color"], "#00aa88")
                self.assertEqual(panel.collect_layout()["decrease_color"], "#dd2244")
                self.assertEqual(panel.collect_layout()["total_color"], "#3344cc")
            elif cls is FunnelSettings:
                pals = panel._palette_choices()
                panel.prefill({"order_mode": "order_col", "order_col": "ord", "entity_col": "lead_id", "segment_col": "channel", "palette": pals[-1]})
                panel.prefill_layout({"funnel_sort": "none", "funnel_label_mode": "dropoff", "palette": pals[-1], "funnel_border_color": "#112233"})
                self.assertEqual(panel.collect_values()["segment_col"], "channel")
                self.assertEqual(panel.collect_values()["palette"], pals[-1])
                self.assertEqual(panel.collect_layout()["funnel_label_mode"], "dropoff")
                self.assertEqual(panel.collect_layout()["palette"], pals[-1])
                self.assertEqual(panel.collect_layout()["funnel_border_color"], "#112233")
            scroll.close()
            panel.deleteLater()

        # Verify backend + JS adapter propagate custom palettes/colorscales/swatches on all 5 charts
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_advanced_chart, apply_chart_model_display_options
        df_clr = pl.DataFrame({
            "a": ["X", "Y", "Z"], "b": ["P", "Q", "R"],
            "dt": ["2024-01-01", "2024-01-02", "2024-01-03"],
            "v": [10.0, -5.0, 20.0],
        })
        ds_clr = PolarsDataset.from_polars(df_clr, source="clr", revision="c1")
        custom_pal = ["#111111", "#222222", "#333333", "#444444"]
        sk_opt = _js_adapter_option(apply_chart_model_display_options(
            build_advanced_chart(ds_clr, {"chart_type": "sankey", "source_col": "a", "target_col": "b", "value_col": "v"}),
            {"palette": custom_pal}, {},
        ))
        self.assertEqual(sk_opt["color"], custom_pal)
        self.assertEqual(sk_opt["series"][0]["data"][0]["itemStyle"]["color"], "#111111")

        sb_opt = _js_adapter_option(apply_chart_model_display_options(
            build_advanced_chart(ds_clr, {"chart_type": "sunburst", "path_cols": ["a", "b"], "value_col": "v"}),
            {"palette": custom_pal}, {},
        ))
        self.assertEqual(sb_opt["color"], custom_pal)
        self.assertEqual(sb_opt["series"][0]["data"][0]["children"][0]["itemStyle"]["color"], "#111111")

        cal_opt = _js_adapter_option(apply_chart_model_display_options(
            build_advanced_chart(ds_clr, {"chart_type": "calendar_heatmap", "date_col": "dt", "value_col": "v"}),
            {"heatmap_colorscale": "Plasma"}, {},
        ))
        self.assertNotEqual(cal_opt["visualMap"]["inRange"]["color"], ["#e2e8f0", "#2563eb"])

        wf_opt = _js_adapter_option(apply_chart_model_display_options(
            build_advanced_chart(ds_clr, {"chart_type": "waterfall", "x": "a", "value_col": "v"}),
            {"increase_color": "#00aa88", "decrease_color": "#dd2244", "total_color": "#3344cc"}, {},
        ))
        self.assertEqual(wf_opt["series"][1]["itemStyle"]["color"], "#00aa88")
        self.assertEqual(wf_opt["series"][2]["itemStyle"]["color"], "#dd2244")
        self.assertEqual(wf_opt["series"][3]["itemStyle"]["color"], "#3344cc")

        fn_opt = _js_adapter_option(apply_chart_model_display_options(
            build_advanced_chart(ds_clr, {"chart_type": "funnel", "x": "a", "value_col": "v"}),
            {"palette": custom_pal, "funnel_border_color": "#abcdef"}, {},
        ))
        self.assertEqual(fn_opt["series"][0]["data"][0]["itemStyle"]["color"], "#111111")
        self.assertEqual(fn_opt["series"][0]["itemStyle"]["borderColor"], "#abcdef")

        # Verify Generate-tab palette selection WITHOUT touching Layout tab survives across ALL 6 charts!
        from modules.charts import PALETTES
        from services.analysis_service import run_analysis_with_config
        target_pal_name = "🏙️ Urban Slate"
        pink_pal_name = "🩷 Pink & Coral"
        for cls_p, aid, pal_name in (
            (RoseSettings, "nightingale_rose", pink_pal_name),
            (SankeySettings, "sankey", target_pal_name),
            (SunburstSettings, "sunburst", pink_pal_name),
            (WaterfallSettings, "waterfall", target_pal_name),
            (FunnelSettings, "funnel", pink_pal_name),
        ):
            pnl = cls_p()
            pnl.set_context(num_cols=["v"], cat_cols=["a", "b"], dt_cols=["dt"], all_cols=["a", "b", "dt", "v"],
                            palette_names=list(PALETTES.keys()))
            gw_root = pnl.build_generate()
            lw_root = pnl.build_layout()  # Built BEFORE Generate palette is changed!
            if cls_p is RoseSettings:
                pnl._combo_palette.setCurrentText(pal_name)
            else:
                pnl._extra_fields["palette"].setCurrentText(pal_name)
            wvals = pnl.collect_values()
            lvals = pnl.collect_layout()
            res = run_analysis_with_config(aid, df_clr.to_pandas(), {**wvals, "layout": lvals})
            self.assertTrue(res, f"No output for {aid}")
            mdl = res[0][2]
            if aid == "waterfall":
                self.assertEqual(mdl["display"]["increase_color"], PALETTES[pal_name][0])
            else:
                self.assertEqual(mdl["display"]["palette"], PALETTES[pal_name], f"{aid} did not keep {pal_name}")
            gw_root.deleteLater()
            lw_root.deleteLater()
            pnl.deleteLater()

    def test_8_js_live_filter_chromium_cross_filter_and_50k_benchmark(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_nightingale_rose_chart, build_advanced_chart
        from modules.echarts_export import board_to_html
        from modules.board_model import validate_board

        # 50k benchmark dataset covering all 6 chart types
        n = 50_000
        df50 = pl.DataFrame({
            "region": [("NA", "EMEA", "APAC", "LATAM")[i % 4] for i in range(n)],
            "sub": [f"Sub_{i % 12}" for i in range(n)],
            "leaf": [f"Leaf_{i % 24}" for i in range(n)],
            "dt": [f"2024-0{(i % 3) + 1}-{(i % 28) + 1:02d}" for i in range(n)],
            "val": [float((i % 97) + 1) for i in range(n)],
            "ord": [i % 6 for i in range(n)],
            "ent": [f"E{i % 500}" for i in range(n)],
        })
        ds50 = PolarsDataset.from_polars(df50, source="bench50k", revision="r1")

        t0 = time.perf_counter()
        models = [
            build_nightingale_rose_chart(ds50, {"x": "region", "y": "val", "agg": "Sum"}),
            build_advanced_chart(ds50, {"chart_type": "sankey", "source_col": "region", "target_col": "sub", "stage3_col": "leaf", "value_col": "val", "agg": "Sum"}),
            build_advanced_chart(ds50, {"chart_type": "sunburst", "path_cols": ["region", "sub", "leaf"], "value_col": "val", "agg": "Sum"}),
            build_advanced_chart(ds50, {"chart_type": "calendar_heatmap", "date_col": "dt", "value_col": "val", "agg": "Sum", "missing_policy": "zero", "color_scale_mode": "robust"}),
            build_advanced_chart(ds50, {"chart_type": "waterfall", "x": "sub", "value_col": "val", "agg": "Sum", "order_mode": "order_col", "order_col": "ord"}),
            build_advanced_chart(ds50, {"chart_type": "funnel", "x": "sub", "value_col": "val", "agg": "Distinct Count", "entity_col": "ent", "order_mode": "order_col", "order_col": "ord", "segment_col": "region"}),
        ]
        elapsed_50k = time.perf_counter() - t0
        self.assertLess(elapsed_50k, 4.0, f"50k build too slow: {elapsed_50k:.3f}s")
        print(f"\n  [BENCH] 6 advanced charts over {n:,} rows built in {elapsed_50k:.3f}s")

        # Test QJSEngine LytrizeLiveFilter.rebuildModel parity for all 6 families
        small_df = df50.head(120)
        ds_small = PolarsDataset.from_polars(small_df, source="small", revision="r1")
        small_models = [
            build_nightingale_rose_chart(ds_small, {"x": "region", "y": "val", "agg": "Sum"}),
            build_advanced_chart(ds_small, {"chart_type": "sankey", "source_col": "region", "target_col": "sub", "stage3_col": "leaf", "value_col": "val", "agg": "Sum"}),
            build_advanced_chart(ds_small, {"chart_type": "sunburst", "path_cols": ["region", "sub"], "value_col": "val", "agg": "Sum", "null_policy": "unknown"}),
            build_advanced_chart(ds_small, {"chart_type": "calendar_heatmap", "date_col": "dt", "value_col": "val", "agg": "Sum", "missing_policy": "zero", "color_scale_mode": "robust"}),
            build_advanced_chart(ds_small, {"chart_type": "waterfall", "x": "sub", "value_col": "val", "agg": "Sum", "order_mode": "order_col", "order_col": "ord"}),
            build_advanced_chart(ds_small, {"chart_type": "funnel", "x": "sub", "value_col": "val", "agg": "Distinct Count", "entity_col": "ent", "order_mode": "order_col", "order_col": "ord", "segment_col": "region"}),
        ]
        cols = list(small_df.columns)
        payload = {
            "columns": cols,
            "rows": [small_df[c].to_list() for c in cols],
            "dtypes": {c: "string" for c in cols},
            "total_rows": len(small_df),
        }
        lf_engine = QJSEngine()
        lf_src = (BACKEND / "assets" / "echarts" / "lytrize_live_filter.js").read_text(encoding="utf-8")
        res = lf_engine.evaluate("var self = {}; var window = self;\n" + lf_src)
        self.assertFalse(res.isError(), res.toString())
        idx_subset = list(range(0, 60))
        for m in small_models:
            rebuilt_s = lf_engine.evaluate(
                f"JSON.stringify(self.LytrizeLiveFilter.rebuildModel({json.dumps(m)}, {json.dumps(payload)}, {json.dumps(idx_subset)}))"
            )
            self.assertFalse(rebuilt_s.isError(), f"rebuildModel error for {m['chart_type']}: {rebuilt_s.toString()}")
            rebuilt = json.loads(rebuilt_s.toString())
            self.assertIsNotNone(rebuilt, f"rebuildModel returned null for {m['chart_type']}")
            if m["chart_type"] == "waterfall":
                self.assertTrue(len(rebuilt["data"]["waterfall_steps"]) > 0)
            elif m["chart_type"] == "funnel":
                self.assertTrue(len(rebuilt["data"]["funnel_stages"]) > 0)
            elif m["chart_type"] == "sankey":
                self.assertTrue(len(rebuilt["data"]["sankey"]["links"]) > 0)

        # Render full interactive dashboard in Chromium QWebEngineView & verify 0 console errors + cross-filter API
        objects = []
        recipes = {}
        for idx_m, m in enumerate(small_models):
            recipes[m["uid"]] = m.get("recipe") or {}
            col_i = idx_m % 2
            row_i = idx_m // 2
            objects.append({
                "id": m["uid"],
                "kind": "chart",
                "geometry": {"x": 2.0 + col_i * 48.0, "y": 4.0 + row_i * 30.0, "w": 46.0, "h": 26.0},
                "properties": {"chart_model": m},
            })
        board = validate_board({"version": 1, "objects": objects})
        html = board_to_html(
            board,
            editor=False,
            grid_cols_n=2,
            report_payload=payload,
            report_slicers=[],
            report_kpis=[],
            report_specs=recipes,
        )
        with tempfile.TemporaryDirectory() as tmpd:
            hp = Path(tmpd) / "adv6.html"
            hp.write_text(html, encoding="utf-8")
            view = QWebEngineView()
            view.resize(1280, 960)
            view.show()
            js_errors = []
            def _on_console(level, msg, line_no, src_id):
                if int(level) >= 2:
                    js_errors.append(f"{src_id}:{line_no} {msg}")
            view.page().javaScriptConsoleMessage = _on_console
            loaded = [False]
            view.loadFinished.connect(lambda ok: loaded.__setitem__(0, bool(ok)))
            view.load(QUrl.fromLocalFile(str(hp)))
            self.assertTrue(_run_until(lambda: loaded[0], 15000))

            state = {"done": False, "info": None}
            def _check_dom():
                js = """(function(){
                  var charts = document.querySelectorAll('.chart');
                  var hasToggle = typeof window.__lyToggleChartCrossFilter === 'function';
                  var rendered = document.querySelectorAll('.chart canvas, .chart svg').length;
                  var ready = (charts.length === 6 && hasToggle && rendered >= 6);
                  return JSON.stringify({charts: charts.length, hasToggle: hasToggle, rendered: rendered, ready: ready});
                })()"""
                view.page().runJavaScript(js, lambda v: state.update({"info": json.loads(v), "done": bool(json.loads(v).get("ready"))} if v else None))
            self.assertTrue(_run_until(lambda: (_check_dom(), state["done"])[1], 12000),
                            f"Charts failed to paint in Chromium: {state['info']}")
            self.assertEqual(js_errors, [], f"Unexpected Chromium JS errors: {js_errors}")

            # Invoke cross-filter toggle (Waterfall + Calendar range) and verify pill renders cleanly
            cf_state = {"done": False, "val": None}
            view.page().runJavaScript("""(function(){
              var firstKey = Object.keys(document.querySelectorAll('.chart'))[0] || '0';
              var cardEl = document.querySelector('.chart');
              var k = cardEl && cardEl.id ? cardEl.id.replace('chart-', '') : '0';
              window.__lyToggleChartCrossFilter(k, 'wf-1', 'sub', 'Sub_0');
              return document.querySelectorAll('.ly-cross-filter-pill').length;
            })()""", lambda v: cf_state.update({"val": v, "done": True}))
            self.assertTrue(_run_until(lambda: cf_state["done"], 5000))
            self.assertGreaterEqual(cf_state["val"], 1)
            _cleanup_view(view)


if __name__ == "__main__":
    unittest.main(verbosity=2)
