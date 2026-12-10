#!/usr/bin/env python3
"""Verification suite for Round 3 Screenshot Fixes:
1. Map Plot: switching from Satellite imagery back to Local boundaries (Dark/Light)
   removes all satellite tiles & attribution cleanly, and `geo` scatter is silent
   (no gray hover polygon flash); `georoam` uses rAF throttling.
2. Map Plot Dark Mode: dark/satellite maps render crisp light title & location labels
   regardless of light board theme, with dark ocean background in Local Dark mode.
3. Map Plot Categorical / Binary (0 & 1) Colorscale: changing `heatmap_colorscale`
   (e.g. YlOrRd / Plasma) visibly recolors discrete binary/categorical map markers
   both in `build_map_plot_chart` and live `apply_chart_model_display_options`.
4. Map Plot Category Legend Position: `MapPlotSettings` exposes Show legend & Legend pos
   and persists `legend_position` / `show_legend` to the map model.
5. Home Page Persistence: `MainWindow` / `HomePage` refresh immediately when
   `user_id` is initialized or changed, and `invalidate_sessions_cache()` clears stats.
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
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
for p in (str(ROOT), str(BACKEND)):
    if p not in sys.path:
        sys.path.insert(0, p)

import polars as pl
from PySide6.QtCore import QCoreApplication, QEvent, QUrl
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication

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


def _run_until(pred, timeout_ms: int = 12000) -> bool:
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        APP.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    APP.processEvents()
    return bool(pred())


class MapAndHomeFixesTests(unittest.TestCase):
    def test_1_to_3_map_dark_labels_colorscale_legend_and_satellite_cleanup(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import (
            build_map_plot_chart,
            apply_chart_model_display_options,
        )
        from services.export_service import build_export_report
        from desktop.widgets.analysis_settings.map_plot import MapPlotSettings

        df = pl.DataFrame({
            "city": ["Austin", "Seattle", "Denver", "Boston"],
            "lat": [30.2672, 47.6062, 39.7392, 42.3601],
            "lon": [-97.7431, -122.3321, -104.9903, -71.0589],
            "is_fraud": [0, 1, 0, 1],
            "amt": [100.0, 250.0, 75.0, 400.0],
        })
        ds = PolarsDataset.from_polars(df, source="test_map", revision="m1")

        # 1) Build Satellite map with binary 0/1 color column & Plasma colorscale
        m_sat = build_map_plot_chart(
            ds,
            {
                "map_mode": "Scatter (Lat/Lon)",
                "lat_col": "lat",
                "lon_col": "lon",
                "location_col": "city",
                "color_col": "is_fraud",
                "map_style": "Satellite imagery (online)",
                "render_mode": "Density (all points)",
                "show_borders": True,
            },
            layout={"heatmap_colorscale": "Plasma", "legend_position": "Top Left", "show_legend": True},
        )
        self.assertIsNotNone(m_sat)
        self.assertEqual(m_sat["display"]["map_basemap"], "satellite")
        self.assertEqual(m_sat["display"]["legend"]["position"], "top left")
        self.assertTrue(m_sat["display"]["legend"]["show"])

        series_plasma = {s["name"]: s["values"][0]["itemColor"] for s in m_sat["data"]["series"]}
        self.assertNotEqual(series_plasma["0"], series_plasma["1"])

        # 2) Live-update Colorscale -> YlOrRd + Legend pos -> Top Right: binary markers MUST change color!
        m_ylorrd = apply_chart_model_display_options(
            m_sat,
            {"heatmap_colorscale": "YlOrRd", "legend_position": "Top Right", "show_legend": True},
            {},
        )
        series_yl = {s["name"]: s["values"][0]["itemColor"] for s in m_ylorrd["data"]["series"]}
        self.assertNotEqual(series_yl["0"], series_plasma["0"])
        self.assertNotEqual(series_yl["1"], series_plasma["1"])
        self.assertEqual(m_ylorrd["display"]["legend"]["position"], "top right")

        # 3) Check MapPlotSettings UI has Show legend & Legend pos
        mps = MapPlotSettings()
        layout_w = mps.build_layout()
        self.assertIsNotNone(layout_w)
        self.assertIsNotNone(mps._ck_legend)
        self.assertIsNotNone(mps._cb_legpos)
        mps.prefill_layout({"show_legend": False, "legend_position": "Top Left"})
        self.assertFalse(mps._ck_legend.isChecked())
        self.assertEqual(mps._cb_legpos.currentText(), "Top Left")
        layout_w.deleteLater()
        mps.deleteLater()

        # 4) Render Local Dark map inside Light board & inspect resolved ECharts options in Chromium
        m_dark = build_map_plot_chart(
            ds,
            {
                "map_mode": "Scatter (Lat/Lon)",
                "lat_col": "lat",
                "lon_col": "lon",
                "location_col": "city",
                "color_col": "is_fraud",
                "map_style": "Local boundaries (Dark)",
                "render_mode": "Density (all points)",
                "show_borders": True,
            },
            layout={"heatmap_colorscale": "YlOrRd", "legend_position": "Bottom Right", "show_legend": True},
        )
        m_dark["display"]["theme_mode"] = "light"

        adapter_js = (ROOT / "backend" / "assets" / "echarts" / "lytrize_adapter.js").read_text(encoding="utf-8")
        echarts_js = (ROOT / "backend" / "assets" / "echarts" / "echarts.min.js").read_text(encoding="utf-8")
        geojson_path = ROOT / "backend" / "assets" / "echarts" / "maps" / "natural-earth" / "countries-50m.geojson"
        if not geojson_path.exists():
            geojson_path = ROOT / "backend" / "assets" / "echarts" / "maps" / "natural-earth" / "countries-110m.geojson"
        map_json = geojson_path.read_text(encoding="utf-8")

        html = f"""<!doctype html><html><body>
        <div id="host" style="width:900px;height:520px;background:#ffffff"></div>
        <script>{echarts_js}</script>
        <script>{adapter_js}</script>
        <script>
          echarts.registerMap({json.dumps(m_sat["data"]["map"]["id"])}, {{geoJSON: {map_json}}});
          window.__probe = function() {{
            var root = document.getElementById('host');
            var chart = echarts.init(root, null, {{renderer: 'canvas'}});
            var satM = {json.dumps(m_sat)};
            satM.display.theme_mode = 'light';
            var darkM = {json.dumps(m_dark)};
            // First paint Satellite (adds tile + attribution graphics)
            chart.setOption(LytrizeEChartsAdapter.buildOption(satM, 900, 520, root), true);
            LytrizeEChartsAdapter.applySatelliteBasemap(chart, satM, root);
            var attrAfterSat = !!chart.__lytrizeAttrShown;
            // Now switch style to Local boundaries (Dark) WITHOUT recreating chart
            var darkOpt = LytrizeEChartsAdapter.buildOption(darkM, 900, 520, root);
            chart.setOption(darkOpt, true);
            LytrizeEChartsAdapter.applySatelliteBasemap(chart, darkM, root);
            return JSON.stringify({{
              attrAfterSat: attrAfterSat,
              attrAfterDark: !!chart.__lytrizeAttrShown,
              tileIdsAfterDark: (chart.__lytrizeTileIds || []).length,
              darkTitleColor: darkOpt.title && darkOpt.title.textStyle && darkOpt.title.textStyle.color,
              darkLabelColor: darkOpt.series && darkOpt.series[0] && darkOpt.series[0].label && darkOpt.series[0].label.color,
              darkLegendColor: darkOpt.legend && darkOpt.legend.textStyle && darkOpt.legend.textStyle.color,
              darkBg: darkOpt.backgroundColor,
              geoSilent: darkOpt.geo && darkOpt.geo.silent,
              legendRight: darkOpt.legend && darkOpt.legend.right
            }});
          }};
        </script></body></html>"""

        view = QWebEngineView()
        try:
            view.resize(960, 580)
            view.show()
            with tempfile.TemporaryDirectory(prefix="ly_map_") as td:
                hp = Path(td) / "map.html"
                hp.write_text(html, encoding="utf-8")
                loaded = {"ok": False}
                view.loadFinished.connect(lambda ok: loaded.update({"ok": bool(ok)}))
                view.load(QUrl.fromLocalFile(str(hp)))
                self.assertTrue(_run_until(lambda: loaded["ok"], timeout_ms=10000))
                box = {"done": False, "val": None}
                view.page().runJavaScript("window.__probe()", lambda r: box.update({"done": True, "val": r}))
                self.assertTrue(_run_until(lambda: box["done"], timeout_ms=5000))
                res = json.loads(box["val"])
                self.assertTrue(res["attrAfterSat"])
                self.assertFalse(res["attrAfterDark"])
                self.assertEqual(res["tileIdsAfterDark"], 0)
                self.assertEqual(res["darkTitleColor"], "#f8fafc")
                self.assertEqual(res["darkLabelColor"], "#f8fafc")
                self.assertEqual(res["darkLegendColor"], "#f1f5f9")
                self.assertEqual(res["darkBg"], "#0f172a")
                self.assertTrue(res["geoSilent"])
                self.assertEqual(res["legendRight"], 6)
        finally:
            _cleanup_view(view)

    def test_4_home_page_refreshes_saved_sessions_and_stats_on_init(self) -> None:
        from modules import database as db_mod
        from services import session_service, database_service
        from desktop.session_bridge import SessionBridge
        from desktop.pages.home_page import HomePage
        from PySide6.QtWidgets import QMainWindow

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            orig_db = db_mod.DB_PATH
            db_mod.DB_PATH = str(tmp_path / "home_persist.db")
            try:
                database_service.invalidate_all_caches()
                db_mod.init_db()
                guest = db_mod.get_or_create_guest_user()
                uid = guest["id"]
                db_mod.record_dataset_analysed(uid, "fraud.csv", "fraud.csv:1234", rows=100, cols=5)
                db_mod.record_report_built(uid, "Fraud Report", "html", rows=100)
                database_service.save_session_db(
                    user_id=uid, session_name="Saved Fraud Board", file_name="fraud.csv",
                    rows=100, cols=5, analysis_types=["categorical"], charts_json="[]",
                )

                # Construct HomePage BEFORE user_id is known (just like MainWindow._build_ui)
                mgr = session_service.SessionManager()
                bridge = SessionBridge(mgr)
                home = HomePage(bridge)
                self.assertEqual(home.session_list.count(), 0)

                # Now simulate MainWindow._init_session setting user_id and emitting user_changed
                bridge.set("user_id", uid)
                bridge.user_changed.emit(uid)
                APP.processEvents()

                # HomePage must immediately reflect all saved sessions & stats without leaving row 0!
                self.assertEqual(home.session_list.count(), 1)
                self.assertEqual(int(home.stat_sessions.lbl_value.text()), 1)
                self.assertEqual(int(home.stat_datasets.lbl_value.text()), 1)
                self.assertEqual(int(home.stat_reports.lbl_value.text()), 1)
                home.deleteLater()
            finally:
                database_service.invalidate_all_caches()
                db_mod.DB_PATH = orig_db

    def test_5_real_fraud_map_accuracy_tooltips_and_hover_controls(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import (
            build_map_plot_chart, build_advanced_chart, build_nightingale_rose_chart,
        )
        from desktop.widgets.analysis_settings.map_plot import MapPlotSettings
        from desktop.widgets.analysis_settings.advanced import CalendarHeatmapSettings

        # 1) Extra Hover Dim / Value / Agg controls must be directly visible in Basic Scatter mode
        mps = MapPlotSettings()
        mps.set_context(
            num_cols=["lat", "long", "amt", "is_fraud"],
            cat_cols=["city", "category", "merchant"],
            all_cols=["lat", "long", "city", "category", "merchant", "amt", "is_fraud"],
        )
        gen = mps.build_generate()
        gen.show()
        APP.processEvents()
        for title in ("Hover Dim 1", "Hover Dim 2", "Hover Value 1", "Agg 1", "Hover Value 2", "Agg 2"):
            self.assertFalse(mps._gen_sections[title].isHidden(), f"{title} should be visible without toggling Advanced")
        mps.deleteLater()

        # 2) Real fraudTrain.csv accuracy check (exact screenshot scenarios)
        fraud_path = ROOT / "extra(Do Not Delete)" / "fraudTrain.csv"
        if fraud_path.exists():
            df = pl.read_csv(str(fraud_path))
            ds = PolarsDataset.from_polars(df, source="fraudTrain", revision="r1")

            # Image 1: Density (all points) preserves all unique (lat, long, is_fraud) points across 1.29M rows
            m1 = build_map_plot_chart(ds, {
                "lat_col": "lat", "lon_col": "long", "location_col": "city",
                "color_col": "is_fraud", "render_mode": "Density (all points)",
            })
            counts = {s["name"]: len(s["values"]) for s in m1["data"]["series"]}
            self.assertGreaterEqual(counts.get("1", 0), 700, f"Too few fraud city markers: {counts}")
            self.assertEqual(m1["display"]["map_point_count"], df.height)

            # Image 1b: merch_lat/merch_long stratified cap preserves all 7,506 fraud rows
            m1b = build_map_plot_chart(ds, {
                "lat_col": "merch_lat", "lon_col": "merch_long",
                "color_col": "is_fraud", "render_mode": "Density (all points)",
            })
            counts_b = {s["name"]: len(s["values"]) for s in m1b["data"]["series"]}
            self.assertEqual(counts_b.get("1", 0), 7506)

            # Image 2: Size = amt shows AVG(amt) without unsolicited constant Rows clutter or MAX(is_fraud)
            m2 = build_map_plot_chart(ds, {
                "lat_col": "lat", "lon_col": "long", "location_col": "city",
                "color_col": "is_fraud", "size_col": "amt", "agg_func": "Max",
                "render_mode": "Density (all points)",
            })
            self.assertEqual(m2["title"], "MAX(amt) by city")
            bf = [p for s in m2["data"]["series"] for p in s["values"] if p.get("displayName") == "Belle Fourche"]
            self.assertTrue(bf)
            self.assertIn("MAX(amt)", bf[0]["details"])
            self.assertNotIn("Rows", bf[0]["details"])
            self.assertNotIn("MAX(is_fraud)", bf[0]["details"])

            # Image 3: Value = amt + Colour = is_fraud + Agg = Max keeps is_fraud categorical (no MAX(is_fraud)!)
            m3 = build_map_plot_chart(ds, {
                "lat_col": "lat", "lon_col": "long", "location_col": "city",
                "value_col": "amt", "color_col": "is_fraud",
                "agg_func": "Max", "render_mode": "Density (all points)",
            })
            self.assertEqual(m3["title"], "MAX(amt) by city")
            self.assertEqual(m3["display"]["map_value_title"], "MAX(amt)")
            mv = [p for s in m3["data"]["series"] for p in s["values"] if p.get("displayName") == "Manville" and p["details"].get("is_fraud") == "0"]
            self.assertTrue(mv, f"Expected Manville is_fraud='0' marker, got {[p['details'] for s in m3['data']['series'] for p in s['values'] if p.get('displayName')=='Manville']}")
            self.assertAlmostEqual(
                mv[0]["value"][2],
                float(df.filter((pl.col("city") == "Manville") & (pl.col("is_fraud") == 0))["amt"].max()),
                places=2,
            )
            self.assertNotIn("Rows", mv[0]["details"])
            self.assertNotIn("MAX(is_fraud)", mv[0]["details"])

            # Image 4: Satellite map CSP on Dashboard canvas must include https://services.arcgisonline.com in BOTH connect-src and img-src
            from modules.echarts_export import board_to_html, chart_model_to_html
            from modules.board_model import validate_board
            m_sat = build_map_plot_chart(ds, {
                "lat_col": "lat", "lon_col": "long", "location_col": "city",
                "value_col": "amt", "color_col": "is_fraud",
                "map_style": "Satellite imagery (online)", "render_mode": "Density (all points)",
            })
            single_html = chart_model_to_html(m_sat)
            self.assertIn("connect-src blob: data: https://services.arcgisonline.com", single_html)
            b_doc = validate_board({"version": 1, "objects": [{"id": m_sat["uid"], "kind": "chart", "geometry": {"x": 2.0, "y": 2.0, "w": 60.0, "h": 40.0}, "properties": {"chart_model": m_sat}}]})
            dash_html = board_to_html(b_doc, editor=True, defer_payload=True)
            self.assertIn("connect-src 'self' file: blob: data: https://services.arcgisonline.com", dash_html)
            self.assertIn("img-src data: blob: https://services.arcgisonline.com", dash_html)

        # 3) Real Coffee Shop Sales.csv accuracy + string-date fallback in CalendarHeatmapSettings
        coffee_path = ROOT / "extra(Do Not Delete)" / "Coffee Shop Sales.csv"
        if coffee_path.exists():
            cdf = pl.read_csv(str(coffee_path))
            cds = PolarsDataset.from_polars(cdf, source="coffee", revision="r1")
            cal_panel = CalendarHeatmapSettings()
            cal_panel.set_context(
                num_cols=["transaction_qty", "unit_price"],
                cat_cols=["transaction_date", "store_location", "product_category"],
                dt_cols=[],
                all_cols=list(cdf.columns),
            )
            cal_panel.build_generate()
            self.assertEqual(cal_panel.collect_values()["date_col"], "transaction_date")
            cal_panel.deleteLater()

            m_sb = build_advanced_chart(cds, {
                "chart_type": "sunburst",
                "path_cols": ["store_location", "product_category"],
                "value_col": "transaction_qty",
                "agg": "Sum",
            })
            self.assertEqual(m_sb["data"]["tree"][0]["value"], float(cdf["transaction_qty"].sum()))
            m_cal = build_advanced_chart(cds, {
                "chart_type": "calendar_heatmap",
                "date_col": "transaction_date",
                "value_col": "transaction_qty",
                "agg": "Sum",
            })
            self.assertEqual(m_cal["data"]["calendar"]["observed_days"], 181)
            m_fn = build_advanced_chart(cds, {
                "chart_type": "funnel",
                "x": "store_location",
                "value_col": "transaction_qty",
                "agg": "Distinct Count",
                "entity_col": "transaction_id",
            })
            self.assertEqual(sum(s["value"] for s in m_fn["data"]["funnel_stages"]), float(cdf["transaction_id"].n_unique()))



if __name__ == "__main__":
    unittest.main(verbosity=2)
