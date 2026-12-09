#!/usr/bin/env python3
"""Comprehensive regression & benchmark suite for Map Plot Phases 1–3."""
from __future__ import annotations

import json
import os
import random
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


class Map2026UpgradeTests(unittest.TestCase):
    def test_1_phase1_zero_coord_boolean_reject_dms_swap_diagnostics_and_size(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_map_plot_chart

        df = pl.DataFrame({
            "city": ["Null Island", "New York", "London", "BadRow"],
            "lat": [0.0, 40.7128, 51.5074, 120.0],
            "lon": [0.0, -74.0060, -0.1278, -10.0],
            "flag": [True, False, True, False],
            "amt": [50.0, 120.0, 80.0, 20.0],
            "weight": [10.0, 40.0, 25.0, 5.0],
        })
        ds = PolarsDataset.from_polars(df, source="p1_test", revision="r1")

        # (0,0) preserved, BadRow reported in diagnostics, size_col scales markers
        m = build_map_plot_chart(ds, {
            "map_mode": "Scatter (Lat/Lon)",
            "lat_col": "lat",
            "lon_col": "lon",
            "location_col": "city",
            "value_col": "amt",
            "size_col": "weight",
            "color_col": "flag",
            "render_mode": "Sample 5,000",
        })
        self.assertIsNotNone(m)
        diag = m["data"]["map"]["diagnostics"]
        self.assertEqual(diag["zero_coord_rows"], 1)
        self.assertEqual(diag["valid_rows"], 3)
        self.assertEqual(diag["excluded_rows"], 1)
        self.assertTrue(m["display"]["map_size_by_value"])
        pts = [pt for s in m["data"]["series"] for pt in s["values"]]
        self.assertTrue(any(p["value"][0] == 0.0 and p["value"][1] == 0.0 for p in pts))
        self.assertEqual(len({round(p["value"][3], 2) for p in pts}), 3)

        # Boolean column MUST NOT be accepted as lat/lon coordinate source
        m_bool = build_map_plot_chart(ds, {
            "map_mode": "Scatter (Lat/Lon)",
            "lat_col": "flag",
            "lon_col": "flag",
            "location_col": "city",
            "value_col": "amt",
        })
        # Falls back to real lat/lon, NOT the Boolean column!
        self.assertIsNotNone(m_bool)
        self.assertNotIn("flag", m_bool["data"]["dimensions"])

        # DMS coordinate parsing
        df_dms = pl.DataFrame({
            "place": ["NYC", "Zero"],
            "lat_dms": ['40°26\'46.3"N', "0°0'0\"N"],
            "lon_dms": ['74°00\'21.6"W', "0°0'0\"E"],
            "val": [100.0, 50.0],
        })
        ds_dms = PolarsDataset.from_polars(df_dms, source="dms", revision="r2")
        m_dms = build_map_plot_chart(ds_dms, {
            "map_mode": "Scatter (Lat/Lon)",
            "lat_col": "lat_dms",
            "lon_col": "lon_dms",
            "location_col": "place",
            "value_col": "val",
            "render_mode": "Sample 5,000",
        })
        self.assertIsNotNone(m_dms)
        self.assertEqual(m_dms["data"]["map"]["diagnostics"]["valid_rows"], 2)
        p_nyc = next(p for s in m_dms["data"]["series"] for p in s["values"] if p["name"] == "NYC")
        self.assertAlmostEqual(p_nyc["value"][1], 40.44619, places=3)
        self.assertAlmostEqual(p_nyc["value"][0], -74.006, places=3)

        # Swapped lat/lon auto-detection + explicit swap recovery
        df_swapped = pl.DataFrame({
            "city": ["Seattle", "Denver"],
            "lat": [-122.33, -104.99],
            "lon": [47.61, 39.74],
            "val": [10, 20],
        })
        ds_sw = PolarsDataset.from_polars(df_swapped, source="swap", revision="r3")
        m_sw_warn = build_map_plot_chart(ds_sw, {"lat_col": "lat", "lon_col": "lon", "value_col": "val"})
        self.assertTrue(m_sw_warn["data"]["map"]["diagnostics"]["swap_likely"])
        self.assertIn("swapped", m_sw_warn["display"]["empty_message"].lower())
        m_sw_fixed = build_map_plot_chart(ds_sw, {
            "lat_col": "lat", "lon_col": "lon", "swap_lat_lon": True,
            "location_col": "city", "value_col": "val", "render_mode": "Sample 5,000",
        })
        self.assertEqual(m_sw_fixed["data"]["map"]["diagnostics"]["valid_rows"], 2)

    def test_2_phase2_profiler_settings_classification_normalization_aliases_and_layers(self) -> None:
        from services.geo_engine import profile_geo_columns
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_map_plot_chart, _natural_earth_lookup
        from desktop.widgets.analysis_settings.map_plot import MapPlotSettings

        df = pl.DataFrame({
            "country_code": ["United States", "Canada", "Atlantis_Typo", "Germany", "Brazil"],
            "cases": [1000, 200, 50, 400, 600],
            "pop": [330, 38, 10, 83, 214],
            "lat": [38.0, 56.0, 10.0, 51.0, -14.0],
            "lon": [-97.0, -106.0, 10.0, 10.0, -51.0],
            "geom": [
                "POLYGON((-98 37, -96 37, -96 39, -98 39, -98 37))",
                "POINT(-106 56)", None, "POINT(10 51)", "POINT(-51 -14)",
            ],
        })
        ds = PolarsDataset.from_polars(df, source="p2", revision="r4")
        prof = profile_geo_columns(ds.frame, ds.schema, lookup=_natural_earth_lookup())
        self.assertEqual(prof["best_lat"], "lat")
        self.assertEqual(prof["best_lon"], "lon")
        self.assertEqual(prof["best_geometry"], "geom")

        # Choropleth rate normalization + Quantile classification + Manual geo alias
        ch = build_map_plot_chart(ds, {
            "map_mode": "Choropleth (Location Names)",
            "location_col": "country_code",
            "value_col": "cases",
            "denominator_col": "pop",
            "normalization": "per_1k",
            "classification": "quantile",
            "classification_classes": 4,
            "geo_aliases": {"Atlantis_Typo": "FRA"},
        })
        self.assertIsNotNone(ch)
        self.assertGreaterEqual(len(ch["display"]["heatmap_breaks"]), 3)
        self.assertIn("FRA", ch["data"]["map"]["key_map"].values())
        self.assertEqual(len(ch["data"]["map"]["unresolved_names"] if "unresolved_names" in ch["data"]["map"] else ch["display"]["map_unresolved"]), 0)

        # Hexbin, Flow / OD Arcs, Routes, GeoJSON / WKT layers
        hx = build_map_plot_chart(ds, {
            "map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "lon",
            "value_col": "cases", "render_mode": "Hexbin Aggregation", "hex_radius": 2.0,
        })
        self.assertEqual(hx["data"]["map"]["mode"], "hexbin")
        self.assertTrue(len(hx["data"]["series"][0]["values"]) >= 1)

        gj = build_map_plot_chart(ds, {
            "map_mode": "GeoJSON / Geometry", "geometry_col": "geom",
            "location_col": "country_code", "value_col": "cases",
        })
        self.assertEqual(gj["data"]["map"]["mode"], "geojson")
        self.assertEqual(len(gj["data"]["map"]["custom_geojson"]["features"]), 4)

        df_flow = pl.DataFrame({
            "src": ["United States", "Germany"],
            "dst": ["Canada", "Brazil"],
            "vol": [500, 300],
        })
        fl = build_map_plot_chart(PolarsDataset.from_polars(df_flow, source="fl", revision="f1"), {
            "map_mode": "Flow / OD Arcs", "origin_col": "src", "dest_col": "dst", "value_col": "vol",
        })
        self.assertEqual(fl["data"]["map"]["mode"], "flows")
        self.assertEqual(len(fl["data"]["series"][0]["values"]), 2)

        # MapPlotSettings UI exposes Size, Swap Lat/Lon, Advanced, Classification, Normalization
        from desktop.widgets.analysis_settings.map_plot import MAP_MODES
        from PySide6.QtWidgets import QScrollArea
        mps = MapPlotSettings()
        mps.set_context(all_cols=df.columns, num_cols=["cases", "pop", "lat", "lon"], geo_profile=prof)
        w = mps.build_generate()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(w)
        scroll.resize(1120, 360)
        scroll.show()
        APP.processEvents()

        # Cycle every mode, toggle Advanced ON/OFF, click Auto-Fill Geo -> ZERO crashes & ZERO overlaps!
        for adv_state in (True, False, True):
            mps._btn_adv.setChecked(adv_state)
            APP.processEvents()
            for mode in MAP_MODES:
                mps._combo_mode.setCurrentText(mode)
                APP.processEvents()
                vis = list(mps._gen_flow.visible_sections())
                rects = [b.geometry() for b in vis]
                for i in range(len(rects)):
                    self.assertGreater(rects[i].width(), 80, f"{mode} adv={adv_state} zero-width box {i}")
                    self.assertGreater(rects[i].height(), 30, f"{mode} adv={adv_state} zero-height box {i}")
                    for j in range(i + 1, len(rects)):
                        self.assertFalse(
                            rects[i].intersects(rects[j]),
                            f"Overlapping boxes in mode={mode} adv={adv_state}: {rects[i]} vs {rects[j]}",
                        )
        mps._btn_apply_geo.click()
        APP.processEvents()
        mps._combo_mode.setCurrentText("Scatter (Lat/Lon)")
        mps.prefill({"map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "lon", "size_col": "pop", "swap_lat_lon": True})
        vals = mps.collect_values()
        self.assertEqual(vals["size_col"], "pop")
        self.assertTrue(vals["swap_lat_lon"])
        scroll.close()
        scroll.deleteLater()
        mps.deleteLater()

    def test_3_phase2_live_filter_and_cross_filter_exclusion(self) -> None:
        from services.slicer_service import slicers_for_chart, affected_charts
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_map_plot_chart

        cf = [{"uid": "__cf_m1", "column": "state", "kind": "in", "widget": "list", "scope": "report", "values": ["TX"], "spec": {"kind": "in", "column": "state", "values": ["TX"]}, "exclude_target": "map_1"}]
        recipes = {"map_1": {"chart_type": "map_plot", "config": {"location_col": "state"}}, "bar_1": {"chart_type": "categorical", "config": {"x": "category"}}}
        self.assertEqual(slicers_for_chart(cf, "map_1"), [])
        self.assertEqual(len(slicers_for_chart(cf, "bar_1")), 1)
        self.assertEqual(affected_charts(recipes, cf), ["bar_1"])

        # Also test lytrize_live_filter.js inside Chromium WebEngine: preserves (0,0), size_col, color_col, density
        df = pl.DataFrame({
            "city": ["NullIsland", "Austin", "Seattle"],
            "lat": [0.0, 30.2672, 47.6062],
            "lon": [0.0, -97.7431, -122.3321],
            "grp": ["A", "B", "A"],
            "amt": [50.0, 200.0, 120.0],
            "weight": [10.0, 40.0, 20.0],
        })
        ds = PolarsDataset.from_polars(df, source="lf_map", revision="lf1")
        m_base = build_map_plot_chart(ds, {
            "map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "lon",
            "location_col": "city", "color_col": "grp", "size_col": "weight",
            "value_col": "amt", "render_mode": "Sample 5,000", "hover_dim1": "grp",
        })
        lf_js = (ROOT / "backend" / "assets" / "echarts" / "lytrize_live_filter.js").read_text(encoding="utf-8")
        payload = {
            "columns": df.columns,
            "rows": [df[c].to_list() for c in df.columns],
            "dtypes": {"city": "string", "lat": "numeric", "lon": "numeric", "grp": "string", "amt": "numeric", "weight": "numeric"},
            "total_rows": 3,
        }
        view = QWebEngineView()
        try:
            loaded = []
            view.loadFinished.connect(lambda ok: loaded.append(ok))
            html = (
                "<!doctype html><html><body><script>" + lf_js + "</script>"
                "<script>window.__runTest=function(){"
                f"var m={json.dumps(m_base)};var p={json.dumps(payload)};"
                "var out=window.LytrizeLiveFilter.rebuildModel(m,p,[0,2]);"
                "return JSON.stringify({seriesCount:out.data.series.length,pt0:out.data.series[0].values[0]});"
                "};</script></body></html>"
            )
            view.setHtml(html)
            self.assertTrue(_run_until(lambda: bool(loaded), 10000))
            res = []
            view.page().runJavaScript("window.__runTest()", lambda v: res.append(v))
            self.assertTrue(_run_until(lambda: bool(res), 6000))
            parsed = json.loads(res[0])
            self.assertEqual(parsed["seriesCount"], 1)
            self.assertEqual(parsed["pt0"]["value"][0], 0.0)
            self.assertEqual(parsed["pt0"]["value"][1], 0.0)
            self.assertEqual(parsed["pt0"]["details"]["grp"], "A")
        finally:
            _cleanup_view(view)

    def test_4_phase3_webgl_maplibre_rendering_and_non_map_pruning(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_map_plot_chart, make_chart_model, apply_chart_model_display_options
        from modules.echarts_export import chart_model_to_html
        from services.export_service import build_export_report

        df = pl.DataFrame({
            "city": ["Austin", "Seattle", "Denver", "Boston"],
            "lat": [30.2672, 47.6062, 39.7392, 42.3601],
            "lon": [-97.7431, -122.3321, -104.9903, -71.0589],
            "is_fraud": [0, 1, 0, 1],
            "amt": [100.0, 250.0, 75.0, 400.0],
        })
        ds = PolarsDataset.from_polars(df, source="gl_test", revision="g1")
        m_cluster = build_map_plot_chart(ds, {
            "map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "lon",
            "location_col": "city", "color_col": "is_fraud", "value_col": "amt",
            "render_mode": "Clustered Points", "map_style": "Local boundaries (Dark)",
        })
        m_cluster = apply_chart_model_display_options(
            m_cluster, {}, {"tooltip_size": 24, "tooltip_color": "#22c55e", "header_size": 22, "header_color": "#ff8800"}
        )
        html_map = chart_model_to_html(m_cluster)
        self.assertIn("maplibregl", html_map)
        self.assertIn("LytrizeGLMap", html_map)

        # Non-map static export MUST embed 0 bytes of maplibre-gl
        cat_m = make_chart_model(
            uid="cat1", chart_type="categorical", title="Sales",
            data={"dimensions": ["A"], "series": [{"id": "s1", "name": "S", "type": "bar", "values": [["A", 10]]}]},
        )
        html_nonmap, _ = build_export_report(
            [("cat1", "Sales", cat_m)], "nonmap_sess", {},
            tile_geometry={"cat1": {"x": 0.0, "y": 0.0, "w": 0.5, "h": 400.0}},
        )
        self.assertNotIn("maplibregl", html_nonmap)

        # Verify MapLibre GL canvas initializes & draws cleanly inside Chromium WebEngine
        view = QWebEngineView()
        try:
            view.resize(900, 520)
            view.show()
            with tempfile.TemporaryDirectory(prefix="ly_gl_") as td:
                hp = Path(td) / "map_gl.html"
                hp.write_text(html_map, encoding="utf-8")
                loaded = []
                view.loadFinished.connect(lambda ok: loaded.append(ok))
                view.load(QUrl.fromLocalFile(str(hp)))
                self.assertTrue(_run_until(lambda: bool(loaded), 12000))
                out = []
                def _poll():
                    view.page().runJavaScript(
                        "(function(){var tip=document.querySelector('.ly-gl-tip');return JSON.stringify({hasMl:!!window.maplibregl,wgl:window.LytrizeGLMap&&window.LytrizeGLMap.supportsWebGL(),used:!!document.querySelector('.maplibregl-canvas'),hud:!!document.querySelector('.ly-gl-hud'),tipSize:tip?tip.style.fontSize:'',tipColor:tip?tip.style.color:''});})()",
                        lambda v: out.append(v) if v else None,
                    )
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    _poll()
                    APP.processEvents()
                    if out:
                        parsed = json.loads(out[-1])
                        if parsed.get("used") and parsed.get("tipSize"):
                            break
                    time.sleep(0.1)
                self.assertTrue(out, "Did not receive DOM probe from WebEngine")
                probe = json.loads(out[-1])
                self.assertTrue(probe["hasMl"])
                self.assertTrue(probe["wgl"])
                self.assertTrue(probe["used"], f"Expected .maplibregl-canvas, got {probe}")
                self.assertTrue(probe["hud"])
                self.assertEqual(probe["tipSize"], "24px", f"Expected 24px tooltip, got {probe}")
                self.assertIn("34, 197, 94", probe["tipColor"], f"Expected green tooltip color, got {probe}")
        finally:
            _cleanup_view(view)

    def test_5_scale_benchmark_100k_points(self) -> None:
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_map_plot_chart
        from services.geo_engine import profile_geo_columns

        rng = random.Random(42)
        n = 100_000
        df = pl.DataFrame({
            "city": [f"C{i % 250}" for i in range(n)],
            "lat": [rng.uniform(25.0, 49.0) for _ in range(n)],
            "lon": [rng.uniform(-124.0, -67.0) for _ in range(n)],
            "amt": [rng.uniform(1.0, 500.0) for _ in range(n)],
        })
        ds = PolarsDataset.from_polars(df, source="bench_100k", revision="b1")

        t0 = time.perf_counter()
        prof = profile_geo_columns(ds.frame, ds.schema)
        t_prof = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        m_den = build_map_plot_chart(ds, {
            "map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "lon",
            "value_col": "amt", "render_mode": "Density (all points)",
        })
        t_den = (time.perf_counter() - t1) * 1000.0

        t2 = time.perf_counter()
        m_hex = build_map_plot_chart(ds, {
            "map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "lon",
            "value_col": "amt", "render_mode": "Hexbin Aggregation", "hex_radius": 1.5,
        })
        t_hex = (time.perf_counter() - t2) * 1000.0

        print(f"\n[BENCH 100k pts] profile={t_prof:.1f}ms, density={t_den:.1f}ms, hexbin={t_hex:.1f}ms")
        self.assertTrue(prof["has_geography"])
        self.assertIsNotNone(m_den)
        self.assertIsNotNone(m_hex)
        self.assertLess(t_prof, 1500.0)
        self.assertLess(t_den, 2500.0)
        self.assertLess(t_hex, 2500.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
