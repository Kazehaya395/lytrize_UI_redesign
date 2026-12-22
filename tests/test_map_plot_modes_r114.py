"""Regression tests for R114 Map Plot mode-aware auto-fill, live guidance, and coordinate guards."""
from __future__ import annotations

import ast
from pathlib import Path
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_map_plot_helpers():
    """Extract and exec pure-Python helper functions from map_plot.py without needing PySide6."""
    src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "map_plot.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns: dict = {"__builtins__": __builtins__}
    want_names = {
        "MAP_MODES",
        "_DEST_LAT_HINTS", "_DEST_LON_HINTS",
        "_ORIG_LAT_HINTS", "_ORIG_LON_HINTS",
        "_ORIG_NAME_HINTS", "_DEST_NAME_HINTS",
        "_ROUTE_ID_HINTS", "_TIME_SEQ_HINTS",
        "_col_tokens", "_pick_by_hints", "suggest_flow_fields", "suggest_route_fields", "build_map_mode_guidance",
    }
    for node in tree.body:
        name = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        elif isinstance(node, ast.FunctionDef):
            name = node.name
        if name in want_names:
            mod = ast.Module(body=[node], type_ignores=[])
            exec(compile(mod, "map_plot.py", "exec"), ns)
    return ns


class TestR114MapPlotModes(unittest.TestCase):
    def test_flow_od_auto_fill_detects_fraudtrain_and_generic_od_columns(self) -> None:
        ns = _load_map_plot_helpers()
        suggest_flow = ns["suggest_flow_fields"]

        fraud_cols = [
            "trans_date_trans_time", "cc_num", "merchant", "category", "amt",
            "city", "state", "lat", "long", "unix_time", "merch_lat", "merch_long", "is_fraud",
        ]
        coord_cols = ["lat", "long", "merch_lat", "merch_long"]
        res = suggest_flow(fraud_cols, coord_cols)
        self.assertEqual(res["origin_lat_col"], "lat")
        self.assertEqual(res["origin_lon_col"], "long")
        self.assertEqual(res["dest_lat_col"], "merch_lat")
        self.assertEqual(res["dest_lon_col"], "merch_long")
        self.assertEqual(res["origin_col"], "city")
        self.assertEqual(res["dest_col"], "merchant")

    def test_routes_auto_fill_detects_route_id_and_time_seq(self) -> None:
        ns = _load_map_plot_helpers()
        suggest_route = ns["suggest_route_fields"]

        fraud_cols = [
            "trans_date_trans_time", "cc_num", "merchant", "amt",
            "lat", "long", "unix_time", "merch_lat", "merch_long",
        ]
        res = suggest_route(
            fraud_cols,
            ["merch_lat", "merch_long", "lat", "long"],
            {"best_lat": "merch_lat", "best_lon": "merch_long"},
        )
        self.assertEqual(res["lat_col"], "merch_lat")
        self.assertEqual(res["lon_col"], "merch_long")
        self.assertEqual(res["route_id_col"], "cc_num")
        self.assertEqual(res["time_col"], "trans_date_trans_time")

    def test_live_guidance_covers_all_five_screenshot_modes(self) -> None:
        ns = _load_map_plot_helpers()
        guide = ns["build_map_mode_guidance"]

        # 7.png: Flow missing Destination & coords
        msg_flow_miss = guide({"map_mode": "Flow / OD Arcs", "origin_col": "city"})
        self.assertIn("Destination", msg_flow_miss)
        self.assertIn("Origin Lat/Lon", msg_flow_miss)
        self.assertIn("Dest Lat/Lon", msg_flow_miss)

        # Flow ready
        msg_flow_ok = guide({
            "map_mode": "Flow / OD Arcs",
            "origin_lat_col": "lat", "origin_lon_col": "long",
            "dest_lat_col": "merch_lat", "dest_lon_col": "merch_long",
        })
        self.assertIn("✓", msg_flow_ok)
        self.assertIn("Sum", msg_flow_ok)

        # 8.jpeg: GeoJSON missing both Geometry Col & GeoJSON File
        msg_gj_miss = guide({"map_mode": "GeoJSON / Geometry", "location_col": "state"})
        self.assertIn("Geometry Col", msg_gj_miss)
        self.assertIn(".geojson", msg_gj_miss)
        self.assertIn("Choropleth", msg_gj_miss)

        # 9.png: 3D Globe guidance
        msg_3d = guide({"map_mode": "3D Globe (Location Names)", "location_col": "state"})
        self.assertIn("Colour", msg_3d)
        self.assertIn("Resolve Unmatched", msg_3d)

        # 10.png: Extruded Map guidance
        msg_ext = guide({"map_mode": "Extruded Map (Location Names)", "location_col": "state"})
        self.assertIn("bivariate", msg_ext)
        self.assertIn("Resolve Unmatched", msg_ext)

        # 11.jpeg: Routes missing Route ID & Time / Seq
        msg_rt_miss = guide({"map_mode": "Routes / Paths", "lat_col": "merch_lat", "lon_col": "merch_long"})
        self.assertIn("Route ID", msg_rt_miss)
        self.assertIn("Time / Seq", msg_rt_miss)

    def test_map_plot_has_no_missing_qt_imports_and_backend_guards_null_island(self) -> None:
        src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "map_plot.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        defined, used = set(), set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    defined.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                defined.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                defined.add(node.id)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                if node.id.startswith("Q") and len(node.id) > 1 and node.id[1].isupper():
                    used.add(node.id)
        self.assertEqual(sorted(used - defined), [])

        pm_src = (REPO_ROOT / "backend" / "services" / "polars_map_chart_service.py").read_text(encoding="utf-8")
        self.assertIn('(pl.col("__ly_lat") == 0.0) & (pl.col("__ly_lon") == 0.0)', pm_src)
        self.assertIn('(pl.col("__olat") == 0.0) & (pl.col("__olon") == 0.0)', pm_src)
        self.assertIn("def _agg_py", pm_src)
        self.assertIn('if agg_name == "median":', pm_src)


    def test_no_false_positive_substring_matches_on_non_geo_columns(self) -> None:
        ns = _load_map_plot_helpers()
        tricky = [
            "platform", "relative_humidity", "min_relative_humidity_percent",
            "population", "belonging", "collateral", "calculated_score",
            "inflation_rate", "order_id", "customer_name", "sales",
        ]
        self.assertEqual(ns["suggest_flow_fields"](tricky, tricky), {})
        self.assertEqual(ns["suggest_route_fields"](tricky, tricky, {}), {})

    def test_loop2_hover_fields_wired_and_safe_flow_guidance(self) -> None:
        ns = _load_map_plot_helpers()
        guide = ns["build_map_mode_guidance"]

        # Place-name-only Flow should give a helpful heads-up, not a blind checkmark
        msg_places_only = guide({"map_mode": "Flow / OD Arcs", "origin_col": "city", "dest_col": "merchant"})
        self.assertIn("place names only", msg_places_only)
        self.assertIn("Origin/Dest Lat & Lon", msg_places_only)

        # Verify Flow, Routes, and GeoJSON all wire hover_dims/hover_vals & safe float parsing
        pm_src = (REPO_ROOT / "backend" / "services" / "polars_map_chart_service.py").read_text(encoding="utf-8")
        self.assertIn("def _append_hover_aggs", pm_src)
        self.assertIn("def _safe_float", pm_src)
        self.assertIn("flow_extras = _append_hover_aggs", pm_src)
        self.assertIn("for dc in hover_dims:", pm_src)
        self.assertIn("for vc, va, vlbl in hover_vals:", pm_src)

        mp_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "map_plot.py").read_text(encoding="utf-8")
        self.assertIn("if getattr(self, '_suppress', False):", mp_src)

if __name__ == "__main__":
    unittest.main()
