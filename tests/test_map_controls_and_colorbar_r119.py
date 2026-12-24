"""Regression tests for R119 map colorbar, annotation, and axis control fixes."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestMapControlsAndColorbarR119(unittest.TestCase):
    """Verify UI masking, colorbar enabling, and JS renderer parity across all 7 map modes."""

    def test_map_plot_masks_unused_annotation_and_axis_rows(self):
        """MapPlotSettings masks correlation-only annotation rows and irrelevant axis rows."""
        src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "map_plot.py").read_text(encoding="utf-8")
        for label in ('"Annotations"', '"Ann size"', '"Ann color"', '"Precision"'):
            self.assertIn(label, src)
        self.assertIn("def build_typography(self):", src)
        for label in ('"axis_title_size"', '"axis_title_color"', '"axis_tick_size"', '"axis_tick_color"'):
            self.assertIn(label, src)
        self.assertIn("def _sync_colorbar_controls_enabled(self)", src)
        self.assertIn("self._ck_cbar.toggled.connect(self._on_cbar_toggled)", src)

    def test_map_gl_colorbar_supports_flow_route_and_title_fallback(self):
        """lytrize_map_gl.js includes flow/route modes and falls back to map_value_title."""
        gl_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_map_gl.js").read_text(encoding="utf-8")
        self.assertIn('=== "flow"', gl_src)
        self.assertIn('=== "route"', gl_src)
        self.assertIn("var cbTitleText = String(disp.colorbar_title || disp.map_value_title || \"\").trim();", gl_src)

    def test_map_3d_colorbar_guards_constant_and_categorical(self):
        """lytrize_map_3d.js hides colorbar when map_colour_constant is true or map_numeric_color is false."""
        m3d_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_map_3d.js").read_text(encoding="utf-8")
        self.assertIn(
            "model.display.show_colorbar !== false && model.display.map_colour_constant !== true && model.display.map_numeric_color !== false && nums.length",
            m3d_src,
        )

    def test_adapter_preserves_visualmap_for_numeric_flow_and_route(self):
        """lytrize_adapter.js only clears visualMap for non-numeric flow/route maps."""
        ad_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_adapter.js").read_text(encoding="utf-8")
        self.assertIn("if (mapDisplay.map_numeric_color !== true) {", ad_src)

    def test_map_plot_sync_colorbar_controls_enabled_runtime(self):
        """_sync_colorbar_controls_enabled toggles enabled state of all colorbar styling widgets."""
        src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "map_plot.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        cls_node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MapPlotSettings")
        fn_node = next(
            n for n in cls_node.body if isinstance(n, ast.FunctionDef) and n.name == "_sync_colorbar_controls_enabled"
        )
        ns = {}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "<test>", "exec"), ns)
        sync_fn = ns["_sync_colorbar_controls_enabled"]

        class _FakeWidget:
            def __init__(self, checked=True):
                self.checked = checked
                self.enabled = True

            def isChecked(self):
                return self.checked

            def setEnabled(self, flag):
                self.enabled = bool(flag)

        class _FakePanel:
            def __init__(self, checked):
                self._ck_cbar = _FakeWidget(checked)
                self._cb_cbpos = _FakeWidget()
                self._le_cb = _FakeWidget()
                self._ck_border = _FakeWidget()

        p_off = _FakePanel(False)
        sync_fn(p_off)
        self.assertFalse(p_off._cb_cbpos.enabled)
        self.assertFalse(p_off._le_cb.enabled)
        self.assertFalse(p_off._ck_border.enabled)

        p_on = _FakePanel(True)
        sync_fn(p_on)
        self.assertTrue(p_on._cb_cbpos.enabled)
        self.assertTrue(p_on._le_cb.enabled)
        self.assertTrue(p_on._ck_border.enabled)


if __name__ == "__main__":
    unittest.main()
