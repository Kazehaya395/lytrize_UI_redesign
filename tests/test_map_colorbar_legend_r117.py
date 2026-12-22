"""Regression tests for R117 Map Plot colorbar & legend layout parity across all map renderers."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestMapColorbarAndLegendR117(unittest.TestCase):
    def test_gl_and_3d_js_syntax_valid(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        for rel in (
            "backend/assets/echarts/lytrize_map_gl.js",
            "backend/assets/echarts/lytrize_map_3d.js",
            "backend/assets/echarts/lytrize_adapter.js",
        ):
            res = subprocess.run([node, "--check", str(REPO_ROOT / rel)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"node --check failed for {rel}: {res.stderr}")

    def test_gl_and_3d_renderers_wire_all_colorbar_and_legend_layout_options(self) -> None:
        cb_keys = (
            "colorbar_title",
            "colorbar_title_size",
            "colorbar_title_color",
            "colorbar_tick_size",
            "colorbar_tick_color",
            "colorbar_position",
            "colorbar_orientation",
            "colorbar_border",
        )
        gl_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_map_gl.js").read_text(encoding="utf-8")
        for k in cb_keys:
            self.assertIn(k, gl_src, f"Missing {k} in lytrize_map_gl.js")
        self.assertIn("ly-gl-colorbar", gl_src)
        self.assertIn("flex-direction:column", gl_src)
        self.assertIn("legend.layout", gl_src)
        self.assertIn("linear-gradient(0deg,", gl_src)

        m3d_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_map_3d.js").read_text(encoding="utf-8")
        for k in cb_keys:
            self.assertIn(k, m3d_src, f"Missing {k} in lytrize_map_3d.js")

    def test_polars_map_service_passes_colorbar_options_across_all_mode_builders(self) -> None:
        pm_src = (REPO_ROOT / "backend" / "services" / "polars_map_chart_service.py").read_text(encoding="utf-8")
        # All 4 builders (coordinate_fallback, choropleth/3D/extruded, extended flow/routes/geojson, scatter)
        for key in (
            "colorbar_title_size",
            "colorbar_title_color",
            "colorbar_tick_size",
            "colorbar_tick_color",
            "colorbar_position",
            "colorbar_orientation",
            "colorbar_border",
        ):
            self.assertGreaterEqual(pm_src.count(key), 4, f"Expected >=4 occurrences of {key} in polars_map_chart_service.py")


if __name__ == "__main__":
    unittest.main()
