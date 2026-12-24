"""tests/test_ui_ux_refinements_r109.py -- Regression tests for R109 UI/UX & performance refinements."""

from __future__ import annotations

import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from desktop.widgets.code_completer import (
    build_sql_starter_snippet,
    extract_token_at_cursor,
    suggest_formula_completions,
    suggest_sql_completions,
)
from desktop.widgets.wheel_navigator import WheelStepAccumulator


class TestR109TypographyAndHeaders(unittest.TestCase):
    """Verify HiDPI contrast, bold KPI stat labels, inactive tabs, && escaping, and header removal."""

    def test_theme_contrast_and_bold_tokens(self) -> None:
        src = (REPO_ROOT / "desktop" / "theme.py").read_text(encoding="utf-8")
        self.assertIn('"text_muted": "#334155"', src)
        self.assertIn('"text_muted": "#cbd5e1"', src)
        self.assertIn('QLabel[class="statLabel"] {{ font-size: 12.5px; font-weight: 700; color: palette(window-text); }}', src)
        self.assertIn('QLabel[class="muted"] {{ color: palette(dark); font-weight: 500; }}', src)
        self.assertIn('QTabBar::tab {{ background: transparent; color: palette(dark); padding: 8px 14px; border: none; border-bottom: 2px solid transparent; font-weight: 700;', src)

    def test_data_studio_redundant_subtab_headers_removed(self) -> None:
        checks = (
            ("desktop/pages/column_classifier_panel.py", '"Column Classification"'),
            ("desktop/pages/column_manager_panel.py", 'QLabel("Column Manager")'),
            ("desktop/pages/metrics_panel.py", '"Semantic Metrics Studio"'),
            ("desktop/pages/data_cleaner_panel.py", '"Data Cleaning & Validation"'),
            ("desktop/pages/dtype_transformer_panel.py", '"Data Type Inspector & Transformer"'),
            ("desktop/widgets/applied_steps_panel.py", '"studio.applied_steps"'),
        )
        for rel, forbidden in checks:
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn(forbidden, src, f"Redundant header still present in {rel}")

    def test_qt_ampersand_mnemonics_escaped(self) -> None:
        mp_src = (REPO_ROOT / "desktop" / "pages" / "metrics_panel.py").read_text(encoding="utf-8")
        self.assertIn("Apply to Formula Editor && Preview ↓", mp_src)
        self.assertNotIn("Apply to Formula Editor & Preview", mp_src)

        ntd_src = (REPO_ROOT / "desktop" / "widgets" / "new_table_dialog.py").read_text(encoding="utf-8")
        self.assertIn('"Summarize && Score"', ntd_src)
        self.assertIn('"Filter && Computed"', ntd_src)
        self.assertNotIn('"Summarize & Score"', ntd_src)
        self.assertNotIn('"Filter & Computed"', ntd_src)


class TestR109FormulaAndSqlAutocomplete(unittest.TestCase):
    """Verify headless completion engines for Formula Editor and SQL Query Editor."""

    def test_formula_token_extraction_and_suggestions(self) -> None:
        self.assertEqual(extract_token_at_cursor("SUM(am", "formula"), ("am", 2))
        self.assertEqual(extract_token_at_cursor("DIVIDE([Net", "formula"), ("[Net", 4))

        cols = [
            ("amt", "amt", "numeric"),
            ("category", "category", "other"),
            ("trans_date", "trans_date", "temporal"),
            ("", "``", "numeric"),  # broken empty column must be ignored
        ]
        fns = [("SUM()", "Sum values"), ("AVG()", "Average values"), ("DIVIDE(, )", "Safe division")]
        metrics = ["Net Revenue", "Fraud Rate %"]

        # Column + function lookup
        items = suggest_formula_completions("SUM(am", columns=cols, metrics=metrics, functions=fns)
        labels = [i.insert_text for i in items]
        self.assertIn("amt", labels)
        self.assertNotIn("``", labels)

        # Metric-only lookup after '['
        m_items = suggest_formula_completions("DIVIDE([Fr", columns=cols, metrics=metrics, functions=fns)
        self.assertEqual([i.insert_text for i in m_items], ["[Fraud Rate %]"])

        # Function cursor placement inside parentheses
        f_items = suggest_formula_completions("SU", columns=cols, metrics=metrics, functions=fns)
        sum_item = next(i for i in f_items if i.insert_text == "SUM()")
        self.assertEqual(sum_item.cursor_back, 1)

    def test_sql_clause_aware_suggestions_and_starters(self) -> None:
        tables = ["fraudTrain", "merchants"]
        schema = {
            "fraudTrain": [("amt", "Float64"), ("category", "String"), ("state", "String")],
            "merchants": [("merchant_id", "Int64"), ("merchant_name", "String")],
        }

        # After FROM -> prioritizes table names
        from_items = suggest_sql_completions("SELECT * FROM fr", tables=tables, table_columns=schema)
        self.assertTrue(from_items)
        self.assertEqual(from_items[0].insert_text, "fraudTrain")
        self.assertEqual(from_items[0].category, "Table")

        # After table. -> returns only that table's columns
        dot_items = suggest_sql_completions("SELECT fraudTrain.ca", tables=tables, table_columns=schema)
        self.assertEqual([i.insert_text for i in dot_items], ["category"])

        # Starter snippets use real table & columns
        sql = build_sql_starter_snippet("group_sum", "fraudTrain", schema["fraudTrain"])
        self.assertIn("FROM fraudTrain", sql)
        self.assertIn("GROUP BY category", sql)
        self.assertIn("SUM(amt)", sql)


class TestR109WheelNavigatorAndVisualLabPerf(unittest.TestCase):
    """Verify wheel step accumulator and Visual Lab non-blocking/lazy contracts."""

    def test_wheel_accumulator_threshold_cooldown_and_clamping(self) -> None:
        now = [10.0]
        acc = WheelStepAccumulator(step_threshold=120, cooldown_sec=0.09, clock=lambda: now[0])

        # Half-notch accumulates without stepping
        self.assertEqual(acc.feed(-60), 0)
        # Completing notch steps forward (+1)
        self.assertEqual(acc.feed(-60), 1)
        # Immediate rapid inertial event inside cooldown is suppressed
        now[0] += 0.02
        self.assertEqual(acc.feed(-120), 0)
        # After cooldown, wheel up steps backward (-1)
        now[0] += 0.10
        self.assertEqual(acc.feed(120), -1)

        # Clamping at bounds
        self.assertEqual(WheelStepAccumulator.next_row(0, -1, 5), 0)
        self.assertEqual(WheelStepAccumulator.next_row(4, 1, 5), 4)
        self.assertEqual(WheelStepAccumulator.next_row(2, 1, 5), 3)

    def test_wheel_navigation_and_visual_lab_perf_wired(self) -> None:
        mw_src = (REPO_ROOT / "desktop" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn("attach_wheel_step_navigation(self.nav_list)", mw_src)

        ap_src = (REPO_ROOT / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertIn("attach_wheel_step_navigation(self.analysis_list)", ap_src)
        self.assertIn("class _GeoProfileWorker(QThread):", ap_src)
        self.assertIn("_ANALYSIS_SWITCH_DEBOUNCE_MS", ap_src)
        self.assertIn("def _start_geo_profile_worker", ap_src)

        cp_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_config_panel.py").read_text(encoding="utf-8")
        self.assertIn("def _ensure_layout_built(self)", cp_src)
        self.assertIn("def _ensure_typo_built(self)", cp_src)
        self.assertIn("self._ensure_layout_built()", cp_src)
        self.assertIn("self._ensure_typo_built()", cp_src)


if __name__ == "__main__":
    unittest.main()
