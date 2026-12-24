"""Regression tests for R120 Batch 2 — Theme-aware single palette & contextual enable/disable sync."""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestVisualLabBatch2R120(unittest.TestCase):
    def test_auto_theme_palette_backend_and_js_live_switch(self):
        from backend.modules.charts import (
            AUTO_THEME_PALETTE_KEY,
            THEME_DARK_COLORS,
            THEME_LIGHT_COLORS,
            theme_palette,
        )
        from backend.services._chart_helpers import _is_auto_palette, _palette

        self.assertEqual(AUTO_THEME_PALETTE_KEY, "Auto (Theme)")
        self.assertTrue(_is_auto_palette(None))
        self.assertTrue(_is_auto_palette(""))
        self.assertTrue(_is_auto_palette("Auto (Theme)"))
        self.assertFalse(_is_auto_palette("🌈 Vibrant"))
        self.assertEqual(_palette("Auto (Theme)", theme_mode="light"), list(THEME_LIGHT_COLORS))
        self.assertEqual(_palette("Auto (Theme)", theme_mode="dark"), list(THEME_DARK_COLORS))
        self.assertEqual(theme_palette("dark"), list(THEME_DARK_COLORS))

        adapter = ROOT / "backend/assets/echarts/lytrize_adapter.js"
        js = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const ctx = { window: {}, console, Math, Number, String, Array, Object, Boolean, Date, isFinite, isNaN, parseFloat, parseInt };
ctx.self = ctx.window;
vm.runInNewContext(code, ctx);
const build = ctx.window.LytrizeEChartsAdapter.buildOption;

const baseModel = {
  schema_version: 1, kind: "chart", chart_type: "categorical", title: "Sales",
  data: { dimensions: ["Region"], categories: ["North", "South"], series: [{ id: "s1", name: "Rev", values: [10, 20] }] }
};
const lightOpt = build({ ...baseModel, display: { palette_mode: "auto", theme_mode: "light", palette: ["#000000"] } }, 640, 400);
const darkOpt = build({ ...baseModel, display: { palette_mode: "auto", theme_mode: "dark", palette: ["#000000"] } }, 640, 400);
const customOpt = build({ ...baseModel, display: { palette_mode: "custom", theme_mode: "dark", palette: ["#112233", "#445566"] } }, 640, 400);
console.log(JSON.stringify({ light0: lightOpt.color[0], dark0: darkOpt.color[0], custom0: customOpt.color[0] }));
"""
        proc = subprocess.run(["node", "-e", js, str(adapter)], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["light0"], THEME_LIGHT_COLORS[0])
        self.assertEqual(out["dark0"], THEME_DARK_COLORS[0])
        self.assertEqual(out["custom0"], "#112233")

    def test_generate_tab_no_longer_duplicates_palette_or_area_mode(self):
        for fname in ("statistical.py", "distribution.py", "categorical.py", "pie_chart.py",
                      "time_series.py", "line_area.py", "scatter_plot.py"):
            src = (ROOT / "desktop/widgets/analysis_settings" / fname).read_text(encoding="utf-8")
            self.assertNotIn("\\U0001f3a8 Palette", src, msg=f"{fname} still has Generate Palette")

        la = (ROOT / "desktop/widgets/analysis_settings/line_area.py").read_text(encoding="utf-8")
        self.assertNotIn('"Chart Mode", "Line or filled Area', la)

        adv = (ROOT / "desktop/widgets/analysis_settings/advanced.py").read_text(encoding="utf-8")
        self.assertIn("return ['Auto (Theme)'] + [p for p in pals if p != 'Auto (Theme)']", adv)
        self.assertNotIn('("palette", pals, pals[0])', adv)
        self.assertNotIn('("heatmap_colorscale", list(COLORSCALES_ALL), "Blues")', adv)
        self.assertIn('"waterfall": [("palette", "Color palette", pals', adv)
        self.assertNotIn('("gauge_target", "Target value", "float"', adv)
        self.assertNotIn("from services.chart_service import PALETTES", adv)

    def test_contextual_enable_disable_sync_hooks_present(self):
        checks = {
            "statistical.py": ["def _sync_value_label_controls", "Auto (Theme)"],
            "categorical.py": ["def _sync_dual_y_controls", "cb_lpos.setEnabled(flag)"],
            "pie_chart.py": ["def _sync_pie_generate_controls", "_auto_color_control('pie_center_total_color'"],
            "time_series.py": ["def _sync_dual_y_controls"],
            "line_area.py": ["def _sync_line_area_controls", "def _on_markers_toggled"],
            "scatter_plot.py": ["def _sync_scatter_controls"],
            "distribution.py": ["def _sync_legend_controls"],
            "matrix_table.py": ['_sw_heat.setEnabled(mode_key != "clean")'],
            "data_table.py": ['self._dt_sort_dir.setEnabled(bool(cleaned))'],
            "map_plot.py": ["def _sync_legend_controls_enabled", "Invert colorscale"],
            "advanced.py": ["def _sync_advanced_generate_controls", 'agg == "distinct count"', 'om == "order_col"'],
        }
        for fname, needles in checks.items():
            src = (ROOT / "desktop/widgets/analysis_settings" / fname).read_text(encoding="utf-8")
            for needle in needles:
                self.assertIn(needle, src, msg=f"{fname} missing {needle!r}")


if __name__ == "__main__":
    unittest.main()
