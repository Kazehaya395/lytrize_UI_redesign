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


class TestR110SqlNormalizationShortcutsAndMetricsDataPreview(unittest.TestCase):
    """Verify R110 SQL quote/operator normalization, clean errors, Ctrl+Enter, and Metrics data preview."""

    def test_sql_normalization_handles_double_quoted_literals_and_eq_eq(self) -> None:
        import sys
        backend_dir = str(REPO_ROOT / "backend")
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        from services.derived_table_service import format_sql_error, normalize_polars_sql

        known = {"fraudTrain", "category", "amt", "state"}

        # Exact query from user screenshot: double-quoted string literal -> single-quoted
        q1 = 'SELECT * FROM fraudTrain where category = "misc_net"'
        self.assertEqual(
            normalize_polars_sql(q1, known_identifiers=known),
            "SELECT * FROM fraudTrain where category = 'misc_net'",
        )

        # Preserve real double-quoted identifiers and AS aliases, normalize == and IN (...)
        q2 = 'SELECT "category" AS "Cat Label", `amt` FROM fraudTrain WHERE "category" == "misc_net" OR state IN ("NY", "CA")'
        self.assertEqual(
            normalize_polars_sql(q2, known_identifiers=known),
            """SELECT "category" AS "Cat Label", "amt" FROM fraudTrain WHERE "category" = 'misc_net' OR state IN ('NY', 'CA')""",
        )

        # Strip verbose Polars plan dump from error messages
        noisy = Exception(
            'unable to find column "foo"; valid columns: ["a", "b"]\n\n'
            'Resolved plan until failure:\n\t---> FAILED HERE RESOLVING THIS_NODE <---\n\tDF ["a", "b"]'
        )
        clean = format_sql_error(noisy)
        self.assertIn('unable to find column "foo"', clean)
        self.assertNotIn("Resolved plan until failure", clean)

    def test_ctrl_enter_shortcut_clean_preview_banner_and_metrics_table(self) -> None:
        ntd_src = (REPO_ROOT / "desktop" / "widgets" / "new_table_dialog.py").read_text(encoding="utf-8")
        self.assertIn('QKeySequence("Ctrl+Return")', ntd_src)
        self.assertIn('QKeySequence("Ctrl+Enter")', ntd_src)
        self.assertIn("self.lbl_preview_error", ntd_src)
        self.assertIn("def _show_preview_error", ntd_src)

        cc_src = (REPO_ROOT / "desktop" / "widgets" / "code_completer.py").read_text(encoding="utf-8")
        self.assertIn("Qt.KeyboardModifier.ControlModifier", cc_src)

        mp_src = (REPO_ROOT / "desktop" / "pages" / "metrics_panel.py").read_text(encoding="utf-8")
        self.assertIn("self._tbl_preview = QTableWidget", mp_src)
        self.assertIn("self._cb_preview_dim = QComboBox()", mp_src)
        self.assertIn("execute_semantic_query(", mp_src)


    def test_groupbox_titles_render_inside_border_globally(self) -> None:
        theme_src = (REPO_ROOT / "desktop" / "theme.py").read_text(encoding="utf-8")
        self.assertIn("subcontrol-origin: padding;", theme_src)
        self.assertNotIn("subcontrol-origin: margin;", theme_src)

        ntd_src = (REPO_ROOT / "desktop" / "widgets" / "new_table_dialog.py").read_text(encoding="utf-8")
        self.assertNotIn("subcontrol-origin: margin;", ntd_src)

    def test_r112_relational_join_validation_sql_aliases_and_duckdb_fallback(self) -> None:
        import sys
        backend_dir = str(REPO_ROOT / "backend")
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        from services.derived_table_service import validate_derived_recipe
        from desktop.widgets.code_completer import (
            build_sql_join_starter,
            extract_sql_table_aliases,
            suggest_sql_completions,
        )

        # 1. Relational / Union join recipe with left_table/right_table must validate cleanly
        rec = validate_derived_recipe({
            "mode": "join",
            "left_table": "daily_data",
            "right_table": "hourly_data",
            "how": "inner",
            "left_key": "",
            "right_key": "",
        })
        self.assertEqual(rec["mode"], "join")
        self.assertEqual(rec["left_table"], "daily_data")

        # 2. SQL alias resolution: `h.` must resolve to `hourly_data`, NOT `daily_data`
        sql = "SELECT * FROM daily_data d LEFT JOIN hourly_data h ON d.Id = h."
        aliases = extract_sql_table_aliases(sql, ["sleepday_data", "hourly_data", "daily_data"])
        self.assertEqual(aliases, {"d": "daily_data", "h": "hourly_data"})

        items = suggest_sql_completions(
            sql,
            tables=["sleepday_data", "hourly_data", "daily_data"],
            table_columns={
                "daily_data": [("Id", "Int64"), ("TotalSteps", "Int64")],
                "hourly_data": [("Id", "Int64"), ("ActivityHour", "String"), ("StepTotal", "Int64")],
            },
        )
        self.assertTrue(items)
        self.assertTrue(all(it.detail == "hourly_data" for it in items))
        self.assertIn("ActivityHour", [it.label for it in items])
        self.assertNotIn("TotalSteps", [it.label for it in items])

        # 3. Join starter generates clean syntax without stray WHERE
        starter = build_sql_join_starter("daily_data", "hourly_data", "Id", "Id")
        self.assertIn("FROM daily_data AS d", starter)
        self.assertIn("LEFT JOIN hourly_data AS h", starter)
        self.assertIn("ON d.Id = h.Id", starter)

        # 4. Sandboxed DuckDB fallback exists and enforces enable_external_access = false
        dts_src = (REPO_ROOT / "backend" / "services" / "derived_table_service.py").read_text(encoding="utf-8")
        self.assertIn("def _exec_sql_duckdb_fallback", dts_src)
        self.assertTrue(
            "SET enable_external_access = false" in dts_src
            or "duckdb_connection(allow_external_access=False)" in dts_src
        )

    def test_r113_metrics_adaptive_tab_height_and_vertical_preview_splitter(self) -> None:
        mp_src = (REPO_ROOT / "desktop" / "pages" / "metrics_panel.py").read_text(encoding="utf-8")
        self.assertIn("class _AdaptiveTabWidget(QTabWidget):", mp_src)
        self.assertIn("self._mode_tabs = _AdaptiveTabWidget()", mp_src)
        self.assertIn("right_splitter = QSplitter(Qt.Vertical)", mp_src)
        self.assertIn("self._tbl_preview.setMinimumHeight(140)", mp_src)

if __name__ == "__main__":
    unittest.main()
