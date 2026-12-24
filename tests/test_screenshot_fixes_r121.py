"""Regression tests for R121 screenshot fixes."""

from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent


class TestScreenshotFixesR121(unittest.TestCase):
    def test_descriptive_overview_computes_top_value_for_numeric_columns(self):
        src = (ROOT / "backend/modules/analysis/descriptive.py").read_text(encoding="utf-8")
        # Must not skip numeric columns when computing top_map
        self.assertNotIn("if num_flags[idx]:\n            continue", src)
        self.assertIn("s_val = format_auto_stat(val, unit=detect_column_unit(col))", src)
        self.assertIn('top_map.get(col, "—")', src)

    def test_data_cleaner_profiler_prevents_stats_clipping(self):
        src = (ROOT / "desktop/pages/data_cleaner_panel.py").read_text(encoding="utf-8")
        self.assertIn("QSizePolicy,", src.split("class ")[0])
        self.assertIn("self._prof_inner = prof_inner", src)
        self.assertIn("side_layout.setContentsMargins(6, 6, 6, 10)", src)
        self.assertIn("self.lbl_prof_stats.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)", src)
        self.assertIn("self._prof_inner.adjustSize()", src)

    def test_categorical_top_n_zero_shows_all_and_other_uses_exact_agg(self):
        pe = (ROOT / "backend/services/polars_engine.py").read_text(encoding="utf-8")
        self.assertIn('if operation in ("count", "sum"):', pe)
        self.assertIn(".filter(dimension_valid & pl.col(dimension).is_in(rest_keys))", pe)

        pcs = (ROOT / "backend/services/polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn("top_n = int(_raw_cat_top_n) if int(_raw_cat_top_n or 0) > 0 else None", pcs)

        cat = (ROOT / "desktop/widgets/analysis_settings/categorical.py").read_text(encoding="utf-8")
        self.assertIn("0 = show all", cat)


if __name__ == "__main__":
    unittest.main()
