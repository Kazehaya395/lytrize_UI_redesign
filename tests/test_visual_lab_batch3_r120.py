"""Regression tests for R120 Batch 3: Descriptive -> Data Studio, Naming Unification & UI Ergonomics."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))


class TestVisualLabBatch3R120(unittest.TestCase):
    """Verify R120 Batch 3 contracts without requiring GUI or polars runtime."""

    def test_descriptive_removed_from_visual_lab_and_added_to_data_studio(self):
        analysis_svc = (ROOT / "backend" / "services" / "analysis_service.py").read_text()
        self.assertNotIn('{"id": "descriptive",', analysis_svc)
        # Backward-compat runtime path remains for legacy saved sessions
        self.assertIn('if aid == "descriptive":', analysis_svc)

        upload = (ROOT / "desktop" / "pages" / "upload_page.py").read_text()
        idx_cls = upload.index('"Column Classification"')
        idx_desc = upload.index('"Descriptive Overview"')
        idx_cm = upload.index('"Column Manager"')
        self.assertLess(idx_cls, idx_desc, "Descriptive Overview must come after Column Classification")
        self.assertLess(idx_desc, idx_cm, "Descriptive Overview must come before Column Manager")

        # Real-time sync + multi-table + worker retirement wired
        self.assertIn("classification_changed.connect", upload)
        self.assertIn("_descriptive_overview_panel.set_classification", upload)
        self.assertIn("_descriptive_overview_panel.sync_tables()", upload)
        self.assertIn('"_descriptive_overview_panel"', upload)

        panel_src = (ROOT / "desktop" / "pages" / "descriptive_overview_panel.py").read_text()
        self.assertIn("class DescriptiveOverviewPanel", panel_src)
        self.assertIn("self.cmb_table", panel_src)
        self.assertIn("self.cmb_role", panel_src)
        self.assertIn("cancel_workers", panel_src)

        clf_src = (ROOT / "desktop" / "pages" / "column_classifier_panel.py").read_text()
        self.assertIn("classification_changed = Signal(dict)", clf_src)

        icons = (ROOT / "desktop" / "widgets" / "icon_registry.py").read_text()
        self.assertIn('"studio.descriptive_overview"', icons)

    def test_descriptive_auto_decimals_and_units(self):
        from modules.analysis.descriptive import detect_column_unit, format_auto_stat

        self.assertEqual(detect_column_unit("Revenue ($)"), ("$", ""))
        self.assertEqual(detect_column_unit("Price_EUR"), ("€", ""))
        self.assertEqual(detect_column_unit("Margin (%)"), ("", "%"))
        self.assertEqual(detect_column_unit("Weight (kg)"), ("", " kg"))
        self.assertEqual(detect_column_unit("Customer_ID"), ("", ""))

        self.assertEqual(format_auto_stat(None), "—")
        self.assertEqual(format_auto_stat(float("nan")), "—")
        self.assertEqual(format_auto_stat(12500, is_count=True), "12,500")
        self.assertEqual(format_auto_stat(0.0, is_percent=True), "0%")
        self.assertEqual(format_auto_stat(12.34, is_percent=True), "12.3%")
        self.assertEqual(format_auto_stat(0.456, is_percent=True), "0.46%")
        self.assertEqual(format_auto_stat(1_250_000, unit=("$", "")), "$1.25M")
        self.assertEqual(format_auto_stat(42_500, unit=("$", "")), "$42.5K")
        self.assertEqual(format_auto_stat(1200.0), "1,200")
        self.assertEqual(format_auto_stat(3.14159), "3.14")
        self.assertEqual(format_auto_stat(0.00421), "0.0042")

    def test_global_naming_unification_and_key_based_masking(self):
        base_src = (ROOT / "desktop" / "widgets" / "analysis_settings" / "base.py").read_text()
        self.assertIn("def grid_row(label, widget, label_w=120, row_key=None):", base_src)
        self.assertIn("row.setProperty('row_key', str(row_key))", base_src)
        self.assertIn("rk = w.property('row_key')", base_src)
        self.assertIn("PLACEHOLDER = 'Select…'", base_src)
        self.assertIn("wrap._has_hint = bool(hint_text)", base_src)
        self.assertIn("any_hint = any(bool(getattr(w, '_has_hint', False))", base_src)

        stat_src = (ROOT / "desktop" / "widgets" / "analysis_settings" / "statistical.py").read_text()
        for expected in (
            "'Chart title size'",
            "'Chart title color'",
            "'Chart title font'",
            "'Chart title style'",
            "'Chart title align'",
            "'Axis title size'",
            "'Axis title color'",
            "'Axis tick size'",
            "'Axis tick color'",
            "'Color palette'",
            "'Label position'",
            "row_key='axis_title_size'",
            "row_key='axis_tick_size'",
            "row_key='palette'",
            "row_key='bar_mode'",
        ):
            self.assertIn(expected, stat_src)

        for old_ambig in ("grid_row('Header size'", "grid_row('Title size'", "grid_row('Axis size'"):
            self.assertNotIn(old_ambig, stat_src)

        for fname in ("pie_chart.py", "map_plot.py", "correlation.py", "matrix_table.py", "advanced.py"):
            txt = (ROOT / "desktop" / "widgets" / "analysis_settings" / fname).read_text()
            self.assertIn("axis_title_size", txt, f"{fname} should mask by canonical key")

    def test_chart_card_limit_notice_helper(self):
        card_src = (ROOT / "desktop" / "widgets" / "chart_card.py").read_text()
        self.assertIn("def extract_limit_notice(", card_src)
        self.assertIn("self.lbl_limit_badge", card_src)
        # Execute extract_limit_notice purely via AST/exec without requiring PySide6
        ns: dict = {"Optional": object}
        start = card_src.index("def extract_limit_notice(")
        end = card_src.index("\nclass ChartCard(")
        exec(card_src[start:end], ns)
        fn = ns["extract_limit_notice"]
        self.assertEqual(fn({"display": {"notice": "10 steps omitted (cap=60)"}}), "10 steps omitted (cap=60)")
        self.assertEqual(fn({"source": {"diagnostics": {"folded_children": 5}}}), "Folded 5 tail item(s) into Other")
        self.assertEqual(fn({"source": {"truncated": True, "shown_rows": 40, "total_rows": 120}}), "Showing top 40 of 120")
        self.assertEqual(fn({"data": {"dimensions": ["A", "B", "Other (14)"]}}), "Tail folded into Other (14)")
        self.assertEqual(fn({"data": {"dimensions": ["A", "B"]}}), "")


if __name__ == "__main__":
    unittest.main()
