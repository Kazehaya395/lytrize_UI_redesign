"""Regression tests for R120 Batch 1 — Visual Lab dead controls, bugs & live-edit parity."""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestVisualLabBatch1R120(unittest.TestCase):
    def test_global_fstyles_bmodes_and_globe_cleanup(self):
        stat = (ROOT / "desktop/widgets/analysis_settings/statistical.py").read_text(encoding="utf-8")
        self.assertIn("FSTYLES = ['Normal', 'Bold', 'Italic', 'Bold Italic']", stat)
        self.assertNotIn("'Underline'", stat)
        self.assertIn("BMODES = ['group', 'stack', 'overlay']", stat)
        self.assertNotIn("col.setProperty('option_column', True)\n        col.setProperty('option_column', True)", stat)

        adv = (ROOT / "desktop/widgets/analysis_settings/advanced.py").read_text(encoding="utf-8")
        init_src = (ROOT / "desktop/widgets/analysis_settings/__init__.py").read_text(encoding="utf-8")
        self.assertNotIn("class GlobeMapSettings", adv)
        self.assertNotIn("GlobeMapSettings", init_src)

    def test_rose_mask_typo_and_funnel_min_max_clamp(self):
        adv = (ROOT / "desktop/widgets/analysis_settings/advanced.py").read_text(encoding="utf-8")
        self.assertIn('self._mask_rows(root, {"Donut", "Center value", "center_total_precision"})', adv)
        self.assertNotIn('"Centre total"', adv)
        self.assertIn('if k == "funnel_min_size":', adv)
        self.assertIn('elif k == "funnel_max_size":', adv)

    def test_outlier_scatter_categorical_pie_distribution_settings(self):
        outlier = (ROOT / "desktop/widgets/analysis_settings/outlier.py").read_text(encoding="utf-8")
        self.assertIn('"palette"', outlier)

        scatter = (ROOT / "desktop/widgets/analysis_settings/scatter_plot.py").read_text(encoding="utf-8")
        self.assertIn('"Y-axis (right)"', scatter)
        self.assertIn('lbl.setText("Y-axis")', scatter)
        self.assertIn("self._layout_opts['render_mode'] = rm", scatter)
        self.assertIn("self._layout_opts.get('render_mode', 'canvas')", scatter)

        dist = (ROOT / "desktop/widgets/analysis_settings/distribution.py").read_text(encoding="utf-8")
        self.assertIn("get('histogram_bins', 35)", dist)
        self.assertIn("get('histogram_opacity', 0.75)", dist)

        cat = (ROOT / "desktop/widgets/analysis_settings/categorical.py").read_text(encoding="utf-8")
        self.assertIn('self._mask_rows(root, ("show_value_labels", "bar_mode", "bar_opacity"))', cat)
        self.assertNotIn("row.setVisible(visible)", cat)

        pie = (ROOT / "desktop/widgets/analysis_settings/pie_chart.py").read_text(encoding="utf-8")
        self.assertEqual(pie.count('"Show border"'), 1)

    def test_correlation_heatmap_and_table_settings(self):
        corr = (ROOT / "desktop/widgets/analysis_settings/correlation.py").read_text(encoding="utf-8")
        self.assertNotIn('"#94a3b8"', corr)
        self.assertNotIn('"#cbd5e1"', corr)
        self.assertNotIn('"#ffffff"', corr)
        self.assertIn("getattr(self, '_mask_units', True)", corr)
        self.assertIn("getattr(self, '_mask_decimals_for_precision', True)", corr)

        mh = (ROOT / "desktop/widgets/analysis_settings/matrix_heatmap.py").read_text(encoding="utf-8")
        self.assertIn("_mask_units = False", mh)
        self.assertIn("self._pending['row_hierarchy'] = hier", mh)

        mt = (ROOT / "desktop/widgets/analysis_settings/matrix_table.py").read_text(encoding="utf-8")
        self.assertIn('"font_style",', mt)
        self.assertIn("_mask_units = False", mt)
        self.assertIn("_mask_decimals_for_precision = False", mt)

        mp = (ROOT / "desktop/widgets/analysis_settings/map_plot.py").read_text(encoding="utf-8")
        self.assertIn("_mask_units = False", mp)
        self.assertIn("_mask_decimals_for_precision = False", mp)

    def test_backend_service_parity_fixes(self):
        asvc = (ROOT / "backend/services/analysis_service.py").read_text(encoding="utf-8")
        self.assertNotIn("Histograms & boxplots", asvc)
        self.assertIn('"Category A→Z": "category_asc"', asvc)
        self.assertIn('"Category Z→A": "category_desc"', asvc)

        pcs = (ROOT / "backend/services/polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn('"cat_asc": "category_asc"', pcs)
        self.assertIn('"cat_desc": "category_desc"', pcs)
        self.assertIn('raw_ann_size = layout.get("heatmap_annotation_size")', pcs)
        self.assertNotIn('if annotation_size in (None, 10, "10"):', pcs)
        self.assertIn('render_mode: str = "canvas",', pcs)
        self.assertIn('"typography": _typography_display(typography),', pcs)
        self.assertIn('layout.get("table_header_color", "#4f46e5")', pcs)
        self.assertIn('layout.get("table_row_height", 28)', pcs)
        self.assertEqual(pcs.count('"map_projection": str((layout or {}).get("map_projection"'), 1)
        self.assertIn('layout["show_legend"] if "show_legend" in layout', pcs)

    def test_echarts_adapter_waterfall_sunburst_scatter_live_fixes(self):
        adapter = ROOT / "backend/assets/echarts/lytrize_adapter.js"
        js = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const ctx = { window: {}, console, Math, Number, String, Array, Object, Boolean, Date, isFinite, isNaN, parseFloat, parseInt };
ctx.self = ctx.window;
vm.runInNewContext(code, ctx);
const build = ctx.window.LytrizeEChartsAdapter.buildOption;

// 1. Waterfall live waterfall_start rebasing when waterfall_steps are pre-baked
const wfModel = {
  schema_version: 1, kind: "chart", chart_type: "waterfall",
  title: "Bridge",
  data: {
    waterfall_steps: [
      { name: "Rev", value: 100, step_type: "increase", start: 0, end: 100, is_total: false },
      { name: "Cost", value: -30, step_type: "decrease", start: 100, end: 70, is_total: false },
      { name: "Net", value: 70, step_type: "total", start: 0, end: 70, is_total: true, is_computed_total: true }
    ]
  },
  display: { waterfall_start: 50, waterfall_labels: true, waterfall_connectors: false }
};
const wfOpt = build(wfModel, 640, 400);
const baseSeries = wfOpt.series[0];
const totSeries = wfOpt.series.find(s => s.name === "Total");

// 2. Sunburst ring-1 label rotation honors sunburst_label_rotate
const sbModel = {
  schema_version: 1, kind: "chart", chart_type: "sunburst",
  title: "Sun",
  data: { sunburst: [{ name: "All", value: 10, children: [{ name: "A", value: 10 }] }] },
  display: { sunburst_label_rotate: "radial" }
};
const sbOpt = build(sbModel, 640, 400);

// 3. Scatter trendline honors display.line_style
const scModel = {
  schema_version: 1, kind: "chart", chart_type: "scatter_plot",
  title: "Sc",
  data: {
    series: [
      { id: "pts", name: "Pts", values: [[1, 2], [2, 4]] },
      { id: "trend", name: "Trend", type: "line", is_trendline: true, values: [[1, 2], [2, 4]] }
    ]
  },
  display: { line_style: "dotted" }
};
const scOpt = build(scModel, 640, 400);
const trendSeries = scOpt.series.find(s => s.type === "line");

console.log(JSON.stringify({
  wfBase0: baseSeries.data[0],
  wfTot2: totSeries.data[2].value,
  sbRing1Rotate: sbOpt.series[0].levels[1].label.rotate,
  scTrendDash: trendSeries.lineStyle.type
}));
"""
        proc = subprocess.run(
            ["node", "-e", js, str(adapter)],
            capture_output=True, text=True, check=True,
        )
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["wfBase0"], 50)
        self.assertEqual(out["wfTot2"], 120)
        self.assertEqual(out["sbRing1Rotate"], "radial")
        self.assertEqual(out["scTrendDash"], "dotted")


if __name__ == "__main__":
    unittest.main()
