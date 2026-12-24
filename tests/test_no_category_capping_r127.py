"""R127 regression tests: remove silent Top 12 / Other capping on categorical legends."""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestNoCategoryCappingR127(unittest.TestCase):
    def test_polars_resolve_top_n_defaults_to_unfolded(self):
        pcs = (ROOT / "backend/services/polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn("return None if value == 0 else value", pcs)
        self.assertNotIn("return AUTO_TOP_N_CAP if value == 0 else value", pcs)

    def test_line_area_color_split_no_head_12_cap(self):
        pcs = (ROOT / "backend/services/polars_chart_service.py").read_text(encoding="utf-8")
        self.assertNotIn('.head(12)["__g"].to_list()', pcs)
        self.assertIn('["__g"].to_list()', pcs)

    def test_live_filter_js_defaults_topn_to_zero(self):
        lf = (ROOT / "backend/assets/echarts/lytrize_live_filter.js").read_text(encoding="utf-8")
        self.assertIn("topN = 0;", lf)
        self.assertNotIn("topN = 12;  // Match Python's AUTO_TOP_N_CAP = 12", lf)

    def test_pie_chart_top_n_caption_matches_behavior(self):
        pie = (ROOT / "desktop/widgets/analysis_settings/pie_chart.py").read_text(encoding="utf-8")
        self.assertIn("0 = show all; > 0 folds rest into Other", pie)


if __name__ == "__main__":
    unittest.main()
