"""Regression tests for R120 Batch 4: Backend-Wired Exposures & Analytical Upgrades."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))


class TestVisualLabBatch4R120(unittest.TestCase):
    """Verify R120 Batch 4 UI controls, backend wiring, and ECharts adapter hooks."""

    def test_fast_win_exposures_in_settings_panels(self):
        pie = (ROOT / "desktop" / "widgets" / "analysis_settings" / "pie_chart.py").read_text()
        self.assertIn("center_total_precision", pie)
        self.assertIn("_sb_center_prec", pie)

        cat = (ROOT / "desktop" / "widgets" / "analysis_settings" / "categorical.py").read_text()
        self.assertIn("value_label_size", cat)
        self.assertIn("value_label_color", cat)
        self.assertIn("_sync_cat_value_label_typo", cat)

        ts = (ROOT / "desktop" / "widgets" / "analysis_settings" / "time_series.py").read_text()
        self.assertIn("'line_style'", ts)
        self.assertIn("'marker_size'", ts)
        self.assertIn("'connect_nulls'", ts)

        stat = (ROOT / "desktop" / "widgets" / "analysis_settings" / "statistical.py").read_text()
        self.assertIn("bar_opacity", stat)
        self.assertIn("_on_bar_mode_changed", stat)

        adv = (ROOT / "desktop" / "widgets" / "analysis_settings" / "advanced.py").read_text()
        for expected in (
            '"stage4_col"',
            '"sankey_draggable"',
            '"sankey_link_opacity"',
            '"calendar_year_label"',
            '"colorbar_position"',
            '"show_legend"',
            '"legend_position"',
            '"funnel_border_width"',
            '"show_value_labels"',
            '_ck_rose_legend',
        ):
            self.assertIn(expected, adv)

    def test_analytical_upgrades_and_backend_wiring(self):
        corr = (ROOT / "desktop" / "widgets" / "analysis_settings" / "correlation.py").read_text()
        self.assertIn("'Pearson', 'Spearman'", corr)
        self.assertIn("'Full', 'Lower', 'Upper'", corr)

        out = (ROOT / "desktop" / "widgets" / "analysis_settings" / "outlier.py").read_text()
        self.assertIn("'IQR', 'Z-Score', 'MAD'", out)
        self.assertIn("'method': str(p.get('method') or 'IQR')", out)

        pcs = (ROOT / "backend" / "services" / "polars_chart_service.py").read_text()
        self.assertIn('corr_method == "spearman"', pcs)
        self.assertIn('triangle == "lower"', pcs)
        self.assertIn('triangle == "upper"', pcs)
        self.assertIn('mkey == "zscore"', pcs)
        self.assertIn('mkey == "mad"', pcs)
        self.assertIn('"notice":', pcs)
        self.assertIn("f\"{info.get('method', 'IQR')}", pcs)
        self.assertIn('_rose_leg["show"] = bool(layout.get("show_legend", True))', pcs)

        asvc = (ROOT / "backend" / "services" / "analysis_service.py").read_text()
        self.assertIn('method=str(config.get("method", "iqr") or "iqr")', asvc)

    def test_echarts_adapter_hooks(self):
        js = (ROOT / "backend" / "assets" / "echarts" / "lytrize_adapter.js").read_text()
        self.assertIn("display.sankey_link_opacity", js)
        self.assertIn("calBarTop", js)
        self.assertIn("display.show_legend !== false", js)



    def test_end_to_end_live_display_wiring(self):
        pcs = (ROOT / "backend/services/polars_chart_service.py").read_text(encoding="utf-8")
        adp = (ROOT / "backend/assets/echarts/lytrize_adapter.js").read_text(encoding="utf-8")
        # Categorical value_label_color from typography
        self.assertIn('typography.get("value_label_color")', pcs)
        # Statistical bar_opacity in backend + adapter
        self.assertIn('"bar_opacity":', pcs)
        self.assertIn('display.bar_mode === "overlay" && display.bar_opacity !== undefined', adp)
        # Donut center_total_precision in adapter
        self.assertIn("display.center_total_precision", adp)
        # Advanced live-edit keys in apply_chart_model_display_options
        for key in ('"sankey_draggable":', '"sankey_link_opacity":', '"calendar_year_label":', '"funnel_border_width":'):
            self.assertIn(key, pcs, f"Missing live-edit key {key} in polars_chart_service.py")
        # Time Series & Scatter line_style + Time Series connect_nulls
        self.assertGreaterEqual(pcs.count('"line_style":'), 5)
        self.assertGreaterEqual(pcs.count('"connect_nulls":'), 4)
        adv = (ROOT / "desktop/widgets/analysis_settings/advanced.py").read_text(encoding="utf-8")
        self.assertNotIn("_extra_layout_widgets", adv)
        cat = (ROOT / "desktop/widgets/analysis_settings/categorical.py").read_text(encoding="utf-8")
        self.assertIn("def prefill_typography", cat)
        stat = (ROOT / "desktop/widgets/analysis_settings/statistical.py").read_text(encoding="utf-8")
        self.assertIn('("_bop_spin", "bar_opacity", 0.75)', stat)

if __name__ == "__main__":
    unittest.main()
