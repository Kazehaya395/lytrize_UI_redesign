"""R129/R130 regression tests: Hardware Acceleration interactive icon next to theme toggle."""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestHardwareAccelMoveR129(unittest.TestCase):
    def test_custom_png_icon_exists_and_registered(self):
        icon_file = ROOT / "backend/assets/Icons/Lytrize main pages left bar/Hardware Acceleration.png"
        self.assertTrue(icon_file.exists(), "Hardware Acceleration.png missing")
        self.assertGreater(icon_file.stat().st_size, 1000)
        reg = (ROOT / "desktop/widgets/icon_registry.py").read_text(encoding="utf-8")
        self.assertIn('"hardware.acceleration": "Lytrize main pages left bar/Hardware Acceleration.png"', reg)

    def test_removed_from_vault_and_sync_profile_page(self):
        pp = (ROOT / "desktop/pages/profile_page.py").read_text(encoding="utf-8")
        self.assertNotIn("Hardware Acceleration", pp)
        self.assertNotIn("cmb_gpu_mode", pp)
        self.assertNotIn("_refresh_gpu_diagnostics", pp)

    def test_topbar_interactive_icon_menu_with_concise_modes(self):
        mw = (ROOT / "desktop/main_window.py").read_text(encoding="utf-8")
        self.assertIn("self.btn_gpu_mode = QToolButton()", mw)
        self.assertIn('get_icon("hardware.acceleration")', mw)
        self.assertIn('("Auto", "auto"), ("GPU", "force_gpu"), ("CPU", "software")', mw)
        self.assertIn("self.btn_gpu_mode.setMenu(self._gpu_menu)", mw)
        self.assertIn("self.btn_gpu_mode.setToolTip(tip)", mw)
        self.assertNotIn("self.cmb_gpu_mode = QComboBox()", mw)


if __name__ == "__main__":
    unittest.main()
