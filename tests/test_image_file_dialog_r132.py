"""Regression tests for R132/R133: Image file dialog live preview, unclipped list names & scroll zoom."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))


class TestImageFileDialogR132(unittest.TestCase):
    def test_pure_helpers_and_platform_routing(self) -> None:
        from desktop.widgets.image_file_dialog import (
            clamp_preview_zoom,
            clamp_thumb_size,
            format_file_size,
            is_previewable_image_path,
            should_use_preview_dialog,
        )

        self.assertTrue(is_previewable_image_path("banner.PNG"))
        self.assertTrue(is_previewable_image_path("anim.gif"))
        self.assertTrue(is_previewable_image_path("photo.webp"))
        self.assertFalse(is_previewable_image_path("sales.csv"))
        self.assertFalse(is_previewable_image_path("archive.zip"))

        self.assertEqual(format_file_size(512), "512 B")
        self.assertEqual(format_file_size(2048), "2.0 KB")
        self.assertEqual(format_file_size(2 * 1024 * 1024), "2.00 MB")

        # Windows keeps native Explorer dialog
        self.assertFalse(should_use_preview_dialog("win32", ""))
        # Linux / KDE / GNOME / XFCE / Cinnamon use preview-enabled dialog by default
        self.assertTrue(should_use_preview_dialog("linux", "kde"))
        self.assertTrue(should_use_preview_dialog("linux", ""))
        # Explicit xdgdesktopportal opt-in keeps native portal dialog
        self.assertFalse(should_use_preview_dialog("linux", "xdgdesktopportal"))

        # Thumbnail resize bounds (Ctrl+Scroll on list view)
        self.assertEqual(clamp_thumb_size(48, 1), 60)
        self.assertEqual(clamp_thumb_size(48, -10), 24)
        self.assertEqual(clamp_thumb_size(150, 5), 160)

        # Preview image zoom bounds (Scroll on preview pane)
        self.assertGreater(clamp_preview_zoom(1.0, 120), 1.0)
        self.assertLess(clamp_preview_zoom(1.0, -120), 1.0)
        self.assertEqual(clamp_preview_zoom(3.0, 120), 3.0)
        self.assertEqual(clamp_preview_zoom(0.5, -120), 0.5)

    def test_no_fixed_cramped_gridsize_and_wheel_event_filter_present(self) -> None:
        src = (ROOT / "desktop/widgets/image_file_dialog.py").read_text(encoding="utf-8")
        # Fixed cramped gridSize(112, 96) caused "resi..." / "..." clipping in ListMode
        self.assertNotIn("setGridSize(QSize(112, 96))", src)
        self.assertIn("setGridSize(QSize())", src)
        self.assertIn("def eventFilter(", src)
        self.assertIn("QEvent.Type.Wheel", src)
        self.assertIn("QScrollArea", src)

    def test_all_image_pickers_use_pick_image_file(self) -> None:
        dash = (ROOT / "desktop/pages/dashboard_page.py").read_text(encoding="utf-8")
        self.assertEqual(dash.count("pick_image_file("), 4)
        for caption in (
            "Choose a card background image",
            "Choose a background image",
            "Choose a title card background image",
            "Choose a page tab background image or GIF",
        ):
            self.assertIn(caption, dash)

        slicer = (ROOT / "desktop/widgets/slicer_dialog.py").read_text(encoding="utf-8")
        self.assertIn("pick_image_file(", slicer)

        story = (ROOT / "desktop/widgets/story_card_dialog.py").read_text(encoding="utf-8")
        self.assertIn("pick_image_file(", story)


if __name__ == "__main__":
    unittest.main()
