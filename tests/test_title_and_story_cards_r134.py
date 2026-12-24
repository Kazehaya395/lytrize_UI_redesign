"""Regression tests for Round 134: Title Card & Story/Visual Card fixes."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_export_defaults() -> dict:
    """Import EXPORT_DEFAULTS directly when polars is present, else parse its AST literal."""
    try:
        from services.export_service import EXPORT_DEFAULTS
        return dict(EXPORT_DEFAULTS)
    except ModuleNotFoundError:
        src = (REPO_ROOT / "backend" / "services" / "export_service.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "EXPORT_DEFAULTS":
                        return ast.literal_eval(node.value)
        raise AssertionError("EXPORT_DEFAULTS not found in export_service.py")


class TestTitleCardFixesR134(unittest.TestCase):
    """Verify Title Card transparency, fixed centering, zero bottom gap, and stretch fit."""

    def test_export_defaults_title_stretch_center_and_transparent_flag(self) -> None:
        defaults = _load_export_defaults()
        self.assertEqual(defaults["ex_title_image_fit"], "stretch")
        self.assertEqual(defaults["ex_title_align"], "center")
        self.assertIs(defaults["ex_title_bg_transparent"], False)

    def test_title_card_transparent_bg_centering_zero_pad_and_stretch_in_html(self) -> None:
        from modules.board_model import make_board
        from modules.echarts_export import board_to_html

        board = make_board(
            [
                {
                    "id": "__title__",
                    "kind": "text",
                    "geometry": {"x": 0, "y": 0, "w": 800, "h": 48},
                    "properties": {
                        "text": "Dashboard Title",
                        "role": "title",
                        "font_size": 21,
                        "color": "#000000",
                        "visible": True,
                    },
                }
            ],
            style={
                "background": "#4fa3a5",
                "card": "#ffffff",
                "border": "#cbd5e1",
                "text": "#0f172a",
                "accent": "#4f46e5",
                "title_bg_transparent": True,
                "title_gap": 0,
                "title_pad": 0,
                "card_images": {
                    "title": {
                        "image": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
                        "opacity": 100,
                        "blend": "normal",
                        "fit": "stretch",
                        "position": "center",
                    }
                },
            },
            background={"color": "#4fa3a5"},
            metadata={"width": 1600, "height": 900, "title": "Dashboard Title"},
        )
        html = board_to_html(
            board,
            report_style={"ex_title_bg_transparent": True, "ex_title_pad": 0, "ex_title_gap": 0},
        )

        # 1. Transparent title card surface
        self.assertIn(".title-card{background:transparent;border-color:transparent;box-shadow:none}", html)
        # 2. Fixed vertical + horizontal centering, zero padding, tight line-height, no !important override
        self.assertIn(
            ".title-card .text-object{padding:0px;font-weight:600;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;line-height:1}",
            html,
        )
        self.assertNotIn(".title-card .text-object{padding:3px 8px !important", html)
        # 3. Title card background image defaults to stretch fit (100% 100%)
        self.assertIn("--ly-title-tile-image-fit:100% 100%;", html)
        self.assertIn("--tile-image-fit:var(--ly-title-tile-image-fit,100% 100%)", html)

    def test_dashboard_page_title_controls_wiring(self) -> None:
        src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        ast.parse(src)
        self.assertIn('"ex_title_bg_transparent"', src)
        self.assertIn('QCheckBox("Transparent background")', src)
        self.assertIn('self.bridge.set("ex_title_image_fit", "stretch")', src)
        self.assertNotIn('self.ex_title_align = self._make_align_combo("ex_title_align")', src)


class TestStoryCardFixesR134(unittest.TestCase):
    """Verify Story & Visual Card free H+V resize, stretch default, and bg color/opacity."""

    def test_story_card_stretch_fit_and_rgba_transparency_render(self) -> None:
        from modules.echarts_export import story_tile_html

        png_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="

        # Default image_fit -> object-fit:fill (free H+V resize)
        html_default = story_tile_html(
            {"uid": "card_img1", "image_uri": png_uri, "bg_color": "transparent", "bg_opacity": 0, "show_shadow": False},
            {"x": 0.1, "y": 20, "w": 0.2, "h": 80},
        )
        self.assertIn("object-fit:fill;", html_default)
        self.assertIn("background:transparent;", html_default)
        self.assertIn("box-shadow:none;", html_default)
        self.assertIn('data-ly-nostyle-bg="1"', html_default)

        # Custom color + 50% background opacity -> rgba(...)
        html_semi = story_tile_html(
            {"uid": "card_txt1", "text": "Hello", "bg_color": "#112233", "bg_opacity": 50, "show_shadow": False},
            {"x": 0.1, "y": 20, "w": 0.3, "h": 120},
        )
        self.assertIn("background:rgba(17,34,51,0.500);", html_semi)
        self.assertIn('data-ly-nostyle-bg="1"', html_semi)

        # Theme card + 40% background opacity -> rgba of card_bg
        html_theme_semi = story_tile_html(
            {"uid": "card_txt2", "text": "Hello", "bg_color": "auto", "bg_opacity": 40, "show_shadow": False},
            {"x": 0.1, "y": 20, "w": 0.3, "h": 120},
            card_bg="#ffffff",
        )
        self.assertIn("background:rgba(255,255,255,0.400);", html_theme_semi)

    def test_story_card_free_horizontal_and_vertical_resize_floors(self) -> None:
        from modules.canvas_geometry import STORY_MIN_H, STORY_MIN_W, min_h_for_uid, min_w_for_uid
        from modules.report_editor import EDITOR_JS

        self.assertLessEqual(STORY_MIN_W, 0.04)
        self.assertLessEqual(STORY_MIN_H, 36.0)
        self.assertEqual(min_w_for_uid("card_abc123"), STORY_MIN_W)
        self.assertEqual(min_h_for_uid("card_abc123"), STORY_MIN_H)
        self.assertIn("var STORY_MIN_W = 0.03;", EDITOR_JS)
        self.assertIn("if (el.classList.contains('story-card')) return STORY_MIN_W;", EDITOR_JS)

    def test_story_card_dialog_has_bg_color_and_opacity_on_both_tabs_and_stretch_fit(self) -> None:
        src = (REPO_ROOT / "desktop" / "widgets" / "story_card_dialog.py").read_text(encoding="utf-8")
        ast.parse(src)
        self.assertIn("self.cmb_text_bg_mode", src)
        self.assertIn("self.sld_text_bg_opacity", src)
        self.assertIn("self.sld_bg_opacity", src)
        self.assertIn('self.cmb_fit.addItems(["stretch", "cover", "contain"])', src)
        self.assertIn('"bg_opacity": bg_op', src)


if __name__ == "__main__":
    unittest.main()
