"""Regression tests for Round 138 — Data Studio Metrics & Data Cleaner UI Layout Polish."""
from __future__ import annotations

import ast
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestUiLayoutPolishR138(unittest.TestCase):
    """Verify R138 layout, header-width, spacing, and container fixes."""

    def test_resizable_table_fit_headers_to_width_prevents_header_clipping(self) -> None:
        """Wide headers like 'Key / Sample Row' must expand beyond DEFAULT_SECTION_WIDTH (140px)."""
        src = (ROOT / "desktop/widgets/resizable_table.py").read_text(encoding="utf-8")
        self.assertIn("def fit_headers_to_width(", src)
        self.assertIn("fit_headers_to_width(table)", src)

        # Execute fit_headers_to_width directly with lightweight stubs (no PySide6 needed)
        tree = ast.parse(src)
        fn_node = next(
            n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "fit_headers_to_width"
        )
        ns = {
            "DEFAULT_SECTION_WIDTH": 140,
            "MAX_SECTION_WIDTH": 420,
            "Qt": types.SimpleNamespace(Horizontal=1, DisplayRole=0),
        }
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "resizable_table.py", "exec"), ns)

        headers = ["Key / Sample Row", "Status"]
        widths = [140, 140]

        class _FakeFM:
            def horizontalAdvance(self, text: str) -> int:
                return len(text) * 10  # "Key / Sample Row" -> 160px; "Status" -> 60px

        class _FakeHeader:
            def fontMetrics(self):
                return _FakeFM()

            def sectionSize(self, col: int) -> int:
                return widths[col]

            def resizeSection(self, col: int, w: int) -> None:
                widths[col] = w

        class _FakeModel:
            def columnCount(self) -> int:
                return len(headers)

            def headerData(self, col: int, _orient, _role):
                return headers[col]

        fake_tbl = types.SimpleNamespace(
            horizontalHeader=lambda: _FakeHeader(),
            model=lambda: _FakeModel(),
        )
        ns["fit_headers_to_width"](fake_tbl)
        self.assertEqual(widths[0], 208)  # 160 + 48 padding > 140
        self.assertEqual(widths[1], 140)  # stays at DEFAULT_SECTION_WIDTH

    def test_metrics_panel_grid_layout_internal_formatting_title_and_splitter(self) -> None:
        """Metrics Guided Builder must use 3-col QGridLayout, hover tooltip helper, internal Default Formatting QFrame, and equal centered preview table."""
        src = (ROOT / "desktop/pages/metrics_panel.py").read_text(encoding="utf-8")
        self.assertIn("g_lay = QGridLayout(guided_tab)", src)
        self.assertIn("g_lay.setColumnStretch(2, 1)", src)
        self.assertIn("self._lbl_guided_explain.setToolTip(desc)", src)
        self.assertNotIn("self._lbl_guided_explain.setText(", src)
        self.assertNotIn('fmt_box = QGroupBox("Default Formatting")', src)
        self.assertIn('fmt_box.setObjectName("metrics_fmt_box")', src)
        self.assertIn('fmt_title = QLabel("Default Formatting")', src)
        self.assertIn("self._tbl_preview.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)", src)
        self.assertIn("self._tbl_preview.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)", src)
        self.assertIn("self._tbl_preview.horizontalHeader().setDefaultAlignment(Qt.AlignCenter)", src)
        self.assertIn("it_ov_k.setTextAlignment(Qt.AlignCenter)", src)
        self.assertIn("it_ov_v.setTextAlignment(Qt.AlignCenter)", src)
        self.assertIn("right_splitter.setStretchFactor(1, 1)", src)
        self.assertIn("right_splitter.setSizes([340, 220])", src)

    def test_data_cleaner_two_col_actions_compact_gaps_and_duplicates_dropdown(self) -> None:
        """Data Cleaner tabs must stack actions top-right, remove wide gaps, and use dropdown in Duplicates."""
        src = (ROOT / "desktop/pages/data_cleaner_panel.py").read_text(encoding="utf-8")
        self.assertIn("def _build_two_col_side_body(", src)
        # Used by Find & Replace, Validate, String Ops, Numeric Clean, and Profile (5 tabs)
        self.assertGreaterEqual(src.count("self._build_two_col_side_body("), 5)

        # Compact spacing + trailing stretch on Find & Replace checkboxes and Validate metrics
        self.assertIn("opts_row.setSpacing(16)", src)
        self.assertIn("opts_row.addStretch(1)", src)
        self.assertIn("metrics_row.setSpacing(16)", src)
        self.assertIn("metrics_row.addStretch(1)", src)

        # Duplicates & Rows uses dropdown instead of 4 radio buttons, and full-height column list
        self.assertIn("self.cmb_dup_action = QComboBox()", src)
        self.assertNotIn("self.rb_dup_first", src)
        self.assertNotIn("self.list_dup_cols.setMaximumHeight(130)", src)
        self.assertIn('action_code = str(self.cmb_dup_action.currentData() or "first")', src)


    def test_descriptive_overview_resolves_relational_model_frames_via_get_frame(self) -> None:
        """DescriptiveOverviewPanel must resolve tables via model.get_frame(), not ModelTable.frame."""
        src = (ROOT / "desktop/pages/descriptive_overview_panel.py").read_text(encoding="utf-8")
        self.assertIn("def _resolve_model_frame(", src)
        self.assertIn('self._resolve_model_frame(model, str(table_name))', src)
        self.assertNotIn('df = tbl.frame if hasattr(tbl, "frame") else None', src)

        # Exercise _resolve_model_frame directly with a RelationshipModel-like stub (ModelTable has no .frame)
        tree = ast.parse(src)
        cls_node = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DescriptiveOverviewPanel"
        )
        fn_node = next(
            n for n in cls_node.body if isinstance(n, ast.FunctionDef) and n.name == "_resolve_model_frame"
        )
        ns = {}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "descriptive_overview_panel.py", "exec"), ns)

        fake_self = types.SimpleNamespace(
            bridge=types.SimpleNamespace(get=lambda _k: "", df=None)
        )
        fake_df = types.SimpleNamespace(height=940)
        fake_model = types.SimpleNamespace(
            tables={"daily_data": types.SimpleNamespace(name="daily_data")},  # no .frame attr
            frames={"daily_data": fake_df},
            get_frame=lambda name: fake_df if name == "daily_data" else None,
        )
        resolved = ns["_resolve_model_frame"](fake_self, fake_model, "daily_data")
        self.assertIs(resolved, fake_df)

if __name__ == "__main__":
    unittest.main()
