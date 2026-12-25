"""Regression tests for Round 142–143: NewTableDialog panoramic scrollable card layout."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIALOG_PATH = ROOT / "desktop" / "widgets" / "new_table_dialog.py"


class TestNewTableDialogLayoutR142(unittest.TestCase):
    """Validate NewTableDialog uses top-bar Source selector and panoramic unclipped cards."""

    def setUp(self) -> None:
        self.src = DIALOG_PATH.read_text(encoding="utf-8")
        self.tree = ast.parse(self.src)
        self.methods = {
            node.name: ast.get_source_segment(self.src, node) or ""
            for node in ast.walk(self.tree)
            if isinstance(node, ast.FunctionDef)
        }

    def test_no_qgroupbox_and_no_cramped_max_height_in_new_table_dialog(self) -> None:
        # QGroupBox titles clip on top borders; every section must use _make_section_card.
        dialog_cls = next(
            n for n in self.tree.body if isinstance(n, ast.ClassDef) and n.name == "NewTableDialog"
        )
        dialog_src = ast.get_source_segment(self.src, dialog_cls) or ""
        self.assertNotIn("QGroupBox(", dialog_src)
        self.assertNotIn("setMaximumHeight(", dialog_src)
        self.assertIn("_make_section_card(", dialog_src)
        self.assertIn("_configure_editor_table(", dialog_src)

    def test_top_bar_source_and_panoramic_horizontal_panes(self) -> None:
        ui_src = self.methods["_build_ui"]
        self.assertIn("self.cmb_top_source = QComboBox()", ui_src)
        self.assertIn("self.sum_source = self.cmb_top_source", ui_src)
        self.assertIn("self.dist_source = self.cmb_top_source", ui_src)
        self.assertIn("self.fp_source = self.cmb_top_source", ui_src)
        self.assertIn("_on_top_source_changed", ui_src)

        sum_src = self.methods["_build_summarize_tab"]
        self.assertIn("self.sum_panes_splitter = QSplitter(Qt.Orientation.Horizontal)", sum_src)
        self.assertIn("self.sum_group_list.setMinimumHeight(210)", sum_src)
        self.assertIn("self._configure_editor_table(\n            self.sum_filters,", sum_src)
        self.assertIn("self._configure_editor_table(\n            self.sum_aggs,", sum_src)
        self.assertIn("self._configure_editor_table(\n            self.sum_post,", sum_src)


        # Compact 11px headers (28px tall) with hidden vertical gutter & short labels so nothing clips
        cfg_src = self.methods["_configure_editor_table"]
        self.assertIn("vh.setVisible(False)", cfg_src)
        self.assertIn("hh.setFixedHeight(28)", cfg_src)
        self.assertIn("font-size: 11px;", cfg_src)
        self.assertIn("QTableWidget QLineEdit", cfg_src)
        self.assertIn("QTableWidget QComboBox", cfg_src)
        self.assertIn("QTableWidget QPushButton", cfg_src)
        self.assertIn("padding: 2px 5px;", cfg_src)
        self.assertIn("padding: 2px 6px;", cfg_src)
        self.assertIn("max-height: 30px;", cfg_src)
        self.assertIn("(1, QHeaderView.ResizeMode.Interactive, 130)", sum_src)
        self.assertIn("(2, QHeaderView.ResizeMode.Fixed, 108)", sum_src)
        self.assertIn("cb_agg.view().setMinimumWidth(135)", self.methods["_add_agg_row"])
        self.assertIn("cb_agg.currentTextChanged.connect(cb_agg.setToolTip)", self.methods["_add_agg_row"])
        self.assertIn("cb_col.view().setMinimumWidth(220)", self.methods["_add_agg_row"])
        self.assertIn("cb_col.currentTextChanged.connect(cb_col.setToolTip)", self.methods["_add_agg_row"])
        self.assertIn('["Column", "Op", "Value"]', sum_src)
        self.assertIn('["Name", "Column", "Agg", "Condition"]', sum_src)
        self.assertIn('["Column", "Formula"]', sum_src)

        fp_src = self.methods["_build_filter_project_tab"]
        self.assertIn("self.fp_panes_splitter = QSplitter(Qt.Orientation.Horizontal)", fp_src)

    def test_all_six_tabs_are_scrollable_and_preserve_controls(self) -> None:
        tab_methods = (
            "_build_summarize_tab",
            "_build_distinct_tab",
            "_build_filter_project_tab",
            "_build_relational_tab",
            "_build_calendar_tab",
            "_build_sql_tab",
        )
        for m in tab_methods:
            self.assertIn(m, self.methods, f"Missing {m}")
            self.assertIn("return self._wrap_scroll(inner)", self.methods[m], f"{m} must wrap in QScrollArea")
            self.assertIn("self._make_section_card(", self.methods[m], f"{m} must use internal-title section cards")

        # Row height must accommodate QComboBox + _FilterValueCell without clipping
        self.assertIn("tbl.setRowHeight(r, 42)", self.methods["_add_filter_row"])
        self.assertIn("self.sum_aggs.setRowHeight(r, 42)", self.methods["_add_agg_row"])
        self.assertIn("tbl.setRowHeight(r, 42)", self.methods["_add_formula_row"])

        # All expected control attributes remain wired for recipe assembly
        for attr in (
            "self.sum_source", "self.sum_group_list", "self.sum_filters", "self.sum_aggs",
            "self.sum_post", "self.sum_out_cols", "self.sum_sort_by", "self.sum_sort_desc",
            "self.sum_limit", "self.dist_source", "self.dist_col_list", "self.dist_unique_first",
            "self.dist_drop_nulls", "self.fp_source", "self.fp_filters", "self.fp_computed",
            "self.fp_out_cols", "self.rel_op", "self.rel_left", "self.rel_right", "self.rel_how",
            "self.rel_left_key", "self.rel_right_key", "self.rel_dedup", "self.cal_source",
            "self.cal_date_col", "self.cal_start", "self.cal_end", "self.sql_editor",
            "self.preview_table",
        ):
            self.assertIn(attr, self.src, f"Missing expected control attribute {attr}")



    def test_normalize_agg_condition_shorthand_and_full_formulas(self) -> None:
        import sys
        if str(ROOT / "backend") not in sys.path:
            sys.path.insert(0, str(ROOT / "backend"))
        from services.derived_table_service import normalize_agg_condition

        self.assertEqual(normalize_agg_condition(">559", "sunshine_duration_s"), "sunshine_duration_s > 559")
        self.assertEqual(normalize_agg_condition(">= 100", "sales"), "sales >= 100")
        self.assertEqual(normalize_agg_condition("= 559", "Total Steps"), "[Total Steps] == 559")
        self.assertEqual(normalize_agg_condition("<> 0", "amount"), "amount != 0")
        self.assertEqual(
            normalize_agg_condition("sunshine_duration_s > 559 and city == 'Berlin'", "sunshine_duration_s"),
            "sunshine_duration_s > 559 and city == 'Berlin'",
        )
        self.assertEqual(normalize_agg_condition("", "sales"), "")
        with self.assertRaises(ValueError):
            normalize_agg_condition(">559", "")


if __name__ == "__main__":
    unittest.main()
