#!/usr/bin/env python3
"""Regression suite for Map Plot data representation accuracy (z-order, counts,
co-located tooltips, interactive legend, size legend, and proportional sampling).
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
for p in (str(ROOT), str(BACKEND)):
    if p not in sys.path:
        sys.path.insert(0, p)


class MapRepresentationTests(unittest.TestCase):
    def test_01_colocated_counts_location_share_and_size_legend(self) -> None:
        import polars as pl
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_map_plot_chart

        # Freedom has 99 non-fraud rows (amt=50) and 1 fraud row (amt=500) at identical lat/lon
        rows = (
            [{"city": "Freedom", "lat": 42.98, "long": -111.04, "is_fraud": 0, "amt": 50.0}] * 99
            + [{"city": "Freedom", "lat": 42.98, "long": -111.04, "is_fraud": 1, "amt": 500.0}]
            + [{"city": "Boulder", "lat": 40.01, "long": -105.27, "is_fraud": 0, "amt": 80.0}] * 50
        )
        ds = PolarsDataset.from_polars(pl.DataFrame(rows), source="fraud_unit", revision="r1")
        model = build_map_plot_chart(ds, {
            "lat_col": "lat", "lon_col": "long", "location_col": "city",
            "color_col": "is_fraud", "size_col": "amt", "agg_func": "Avg",
            "render_mode": "Density (all points)",
        })
        self.assertIsNotNone(model)
        disp = model["display"]
        self.assertEqual(disp["map_size_title"], "AVG(amt)")
        self.assertAlmostEqual(disp["map_size_min_val"], 50.0, places=2)
        self.assertAlmostEqual(disp["map_size_max_val"], 500.0, places=2)
        self.assertIn("Grouped 150 rows into 3 markers", disp.get("map_notice", ""))

        pts = {
            (p["displayName"], p["details"].get("is_fraud")): p
            for s in model["data"]["series"] for p in s["values"]
        }
        p0 = pts[("Freedom", "0")]
        p1 = pts[("Freedom", "1")]
        self.assertEqual(p0["count"], 99)
        self.assertAlmostEqual(p0["locationShare"], 99.0, places=1)
        self.assertEqual(p1["count"], 1)
        self.assertAlmostEqual(p1["locationShare"], 1.0, places=1)
        # Existing contract: details does not inject unsolicited "Rows" key
        self.assertNotIn("Rows", p0["details"])
        self.assertNotIn("Rows", p1["details"])

    def test_02_sample_5000_preserves_class_proportions(self) -> None:
        import polars as pl
        from services.polars_engine import PolarsDataset
        from services.polars_chart_service import build_map_plot_chart

        n0, n1 = 19800, 200  # 99% vs 1%
        df = pl.DataFrame({
            "lat": [35.0 + (i % 100) * 0.05 for i in range(n0 + n1)],
            "long": [-100.0 + (i // 100) * 0.05 for i in range(n0 + n1)],
            "is_fraud": [0] * n0 + [1] * n1,
            "amt": [50.0] * n0 + [500.0] * n1,
        })
        ds = PolarsDataset.from_polars(df, source="sample_unit", revision="r1")
        model = build_map_plot_chart(ds, {
            "lat_col": "lat", "lon_col": "long",
            "color_col": "is_fraud", "size_col": "amt",
            "render_mode": "Sample 5,000",
        })
        counts = {s["name"]: len(s["values"]) for s in model["data"]["series"]}
        c0, c1 = counts.get("0", 0), counts.get("1", 0)
        self.assertGreater(c1, 0, "Rare class must be preserved")
        # Proportional sample: minority class stays ~1% (<= 150), NOT 2,500 (50%)
        self.assertLess(c1, 150, f"Sample 5,000 over-inflated minority class: {counts}")
        self.assertGreater(c0, 4000, f"Sample 5,000 under-sampled majority class: {counts}")
        self.assertIn("Proportional sample:", model["display"].get("map_notice", ""))

    def test_03_maplibre_gl_zorder_colocated_tooltip_and_legends(self) -> None:
        gl_js = (ROOT / "backend" / "assets" / "echarts" / "lytrize_map_gl.js").read_text(encoding="utf-8")
        self.assertIn('"circle-sort-key": ["-", ["coalesce", ["get", "__lyRadius"], 5.5]]', gl_js)
        self.assertIn("ly-gl-leg-item", gl_js)
        self.assertIn("map.setFilter", gl_js)
        self.assertIn("Size: ", gl_js)
        self.assertIn("colocated.length > 1", gl_js)
        self.assertIn("Records: ", gl_js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
