"""Regression tests for R116 Map Plot Auto-Fill across all 7 modes & Resolve Unmatched dialog sizing."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_map_plot_helpers():
    src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "map_plot.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns: dict = {"__builtins__": __builtins__}
    want = {
        "MAP_MODES", "_DEST_LAT_HINTS", "_DEST_LON_HINTS", "_ORIG_LAT_HINTS", "_ORIG_LON_HINTS",
        "_ORIG_NAME_HINTS", "_DEST_NAME_HINTS", "_ROUTE_ID_HINTS", "_TIME_SEQ_HINTS",
        "_GEOM_COL_HINTS", "_LOCATION_HINTS", "_COORD_OR_SEQ_TOKENS",
        "_col_tokens", "_pick_by_hints", "_is_coord_or_seq_col", "suggest_value_col",
        "suggest_flow_fields", "suggest_route_fields", "suggest_geometry_fields", "suggest_region_fields",
        "build_map_mode_guidance",
    }
    for node in tree.body:
        name = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        elif isinstance(node, ast.FunctionDef):
            name = node.name
        if name in want:
            exec(compile(ast.Module(body=[node], type_ignores=[]), "map_plot.py", "exec"), ns)
    return ns


class TestMapPlotAutoFillAndAliasDialogR116(unittest.TestCase):
    def test_extruded_and_region_autofill_never_picks_lat_as_value(self) -> None:
        ns = _load_map_plot_helpers()
        cols = ["month", "state", "region", "lat", "lon", "shipments", "weight_tonnes", "revenue_usd", "avg_transit_days", "on_time_pct"]
        nums = ["lat", "lon", "shipments", "weight_tonnes", "revenue_usd", "avg_transit_days", "on_time_pct"]
        res = ns["suggest_region_fields"](cols, nums, {}, bivariate=True)
        self.assertEqual(res["location_col"], "state")
        self.assertEqual(res["value_col"], "shipments")
        self.assertEqual(res["color_col"], "region")
        self.assertTrue(ns["_is_coord_or_seq_col"]("lat"))
        self.assertTrue(ns["_is_coord_or_seq_col"]("stop_seq"))
        self.assertFalse(ns["_is_coord_or_seq_col"]("shipments"))

    def test_od_arcs_prefers_city_names_over_ids_and_picks_flow_volume(self) -> None:
        ns = _load_map_plot_helpers()
        cols = [
            "origin_id", "origin_city", "origin_lat", "origin_lon",
            "dest_id", "dest_city", "dest_lat", "dest_lon",
            "flow_volume", "weight_kg", "transport_mode", "distance_km", "estimated_cost_usd",
        ]
        nums = ["origin_lat", "origin_lon", "dest_lat", "dest_lon", "flow_volume", "weight_kg", "distance_km", "estimated_cost_usd"]
        res = ns["suggest_flow_fields"](cols, cols, {})
        self.assertEqual(res["origin_col"], "origin_city")
        self.assertEqual(res["dest_col"], "dest_city")
        self.assertEqual(res["origin_lat_col"], "origin_lat")
        self.assertEqual(res["origin_lon_col"], "origin_lon")
        self.assertEqual(res["dest_lat_col"], "dest_lat")
        self.assertEqual(res["dest_lon_col"], "dest_lon")
        self.assertEqual(ns["suggest_value_col"](cols, nums, {}, set(res.values())), "flow_volume")

    def test_routes_and_geometry_autofill_work_without_geo_profile(self) -> None:
        ns = _load_map_plot_helpers()
        r_cols = ["route_id", "route_name", "vehicle", "driver", "stop_seq", "timestamp", "stop_name", "stop_type", "lat", "lon", "packages", "weight_kg", "leg_km", "cumulative_km", "status"]
        r_nums = ["stop_seq", "lat", "lon", "packages", "weight_kg", "leg_km", "cumulative_km"]
        r_res = ns["suggest_route_fields"](r_cols, r_cols, {})
        self.assertEqual(r_res["lat_col"], "lat")
        self.assertEqual(r_res["lon_col"], "lon")
        self.assertEqual(r_res["route_id_col"], "route_id")
        self.assertEqual(r_res["time_col"], "stop_seq")
        self.assertEqual(ns["suggest_value_col"](r_cols, r_nums, {}, set(r_res.values())), "packages")

        g_cols = ["zone_id", "zone_name", "hub_city", "state", "monthly_packages", "avg_delivery_hrs", "capacity_pct", "geometry"]
        g_nums = ["monthly_packages", "avg_delivery_hrs", "capacity_pct"]
        g_res = ns["suggest_geometry_fields"](g_cols, g_nums, {})
        self.assertEqual(g_res["geometry_col"], "geometry")
        self.assertEqual(g_res["location_col"], "zone_name")
        self.assertEqual(g_res["value_col"], "monthly_packages")

    def test_alias_dialog_sets_row_height_and_compact_editor_qss(self) -> None:
        src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "map_plot.py").read_text(encoding="utf-8")
        self.assertIn("setDefaultSectionSize(38)", src)
        self.assertIn("QTableWidget QLineEdit", src)
        self.assertIn("(All locations matched)", src)

        ge_src = (REPO_ROOT / "backend" / "services" / "geo_engine.py").read_text(encoding="utf-8")
        self.assertIn('roles.get(c, {}).get("role") not in ("latitude", "longitude"', ge_src)


if __name__ == "__main__":
    unittest.main()
