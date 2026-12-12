#!/usr/bin/env python3
"""Responsive layout, DPR asset scaling, theme parity & functional suite for HomePage."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
for p in (str(ROOT), str(BACKEND)):
    if p not in sys.path:
        sys.path.insert(0, p)

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtWidgets import QApplication, QBoxLayout

_APP = QApplication.instance() or QApplication([])


class HomeResponsiveTests(unittest.TestCase):
    def test_01_responsive_controller_thresholds_and_debounce(self) -> None:
        from desktop.widgets.responsive_layout import (
            HeightDensity,
            ResponsiveController,
            ResponsiveMode,
            density_for_height,
            mode_for_width,
        )

        self.assertEqual(mode_for_width(720), ResponsiveMode.COMPACT)
        self.assertEqual(mode_for_width(899), ResponsiveMode.COMPACT)
        self.assertEqual(mode_for_width(900), ResponsiveMode.STANDARD)
        self.assertEqual(mode_for_width(1299), ResponsiveMode.STANDARD)
        self.assertEqual(mode_for_width(1300), ResponsiveMode.WIDE)
        self.assertEqual(mode_for_width(1699), ResponsiveMode.WIDE)
        self.assertEqual(mode_for_width(1700), ResponsiveMode.ULTRA_WIDE)
        self.assertEqual(density_for_height(600), HeightDensity.TIGHT)
        self.assertEqual(density_for_height(800), HeightDensity.COMFORTABLE)

        ctrl = ResponsiveController()
        modes: list[str] = []
        ctrl.mode_changed.connect(modes.append)
        ctrl.update_for_size(QSize(1100, 800))  # already STANDARD -> no emit
        ctrl.update_for_size(QSize(1150, 800))  # still STANDARD -> no emit
        ctrl.update_for_size(QSize(1400, 800))  # -> WIDE
        ctrl.update_for_size(QSize(1500, 800))  # still WIDE -> no emit
        ctrl.update_for_size(QSize(800, 800))   # -> COMPACT
        self.assertEqual(modes, [ResponsiveMode.WIDE, ResponsiveMode.COMPACT])

    def test_02_theme_tokens_and_qss_for_light_and_dark(self) -> None:
        from desktop.theme import THEMES, build_qss

        for required_key in (
            "hero_bg",
            "hero_border",
            "hero_badge_bg",
            "resume_bg",
            "resume_border",
            "resume_text",
            "empty_border",
        ):
            self.assertIn(required_key, THEMES["light"])
            self.assertIn(required_key, THEMES["dark"])

        self.assertNotEqual(THEMES["light"]["hero_bg"], THEMES["dark"]["hero_bg"])
        q_light = build_qss("light")
        q_dark = build_qss("dark")
        self.assertIn("QFrame#home_hero", q_light)
        self.assertIn("QFrame#home_resume_bar", q_dark)
        self.assertIn(THEMES["light"]["hero_bg"], q_light)
        self.assertIn(THEMES["dark"]["hero_bg"], q_dark)

    def test_03_home_breakpoints_kpi_grid_hero_and_no_horizontal_scroll(self) -> None:
        from desktop.pages.home_page import HomePage
        from desktop.session_bridge import SessionBridge
        from desktop.widgets.responsive_layout import ResponsiveMode
        from services.analysis_service import ANALYSIS_OPTIONS

        page = HomePage(SessionBridge())
        try:
            page.show()
            _APP.processEvents()

            # Test logical size matrix across compact, small laptop, desktop, FHD, QHD
            for w, h, expected_mode, expected_cols in (
                (480, 700, ResponsiveMode.COMPACT, 1),
                (760, 700, ResponsiveMode.COMPACT, 2),
                (1060, 720, ResponsiveMode.STANDARD, 4),
                (1440, 900, ResponsiveMode.WIDE, 4),
                (1920, 1080, ResponsiveMode.ULTRA_WIDE, 4),
                (2560, 1440, ResponsiveMode.ULTRA_WIDE, 4),
            ):
                page.resize(w, h)
                _APP.processEvents()
                self.assertEqual(page._responsive.mode, expected_mode, f"w={w}")
                self.assertEqual(page._kpi_cols, expected_cols, f"w={w}")
                self.assertEqual(page.scroll_area.horizontalScrollBar().maximum(), 0, f"hscroll at {w}x{h}")

                # Hero layout direction matches mode
                expected_dir = (
                    QBoxLayout.TopToBottom
                    if expected_mode == ResponsiveMode.COMPACT
                    else QBoxLayout.LeftToRight
                )
                self.assertEqual(page.hero._root.direction(), expected_dir)

                # Banner preserves native aspect ratio and stays within ceiling
                pm = page.banner.pixmap()
                if page.banner.isVisible() and not pm.isNull():
                    ar = pm.width() / pm.height()
                    native_ar = 1080.0 / 462.0
                    self.assertLess(abs(ar - native_ar) / native_ar, 0.025)
                    self.assertLessEqual(page.banner.height(), 220)

            # In FHD wide mode cards expand to distribute width cleanly (> 220px each vs old 160px)
            page.resize(1600, 900)
            _APP.processEvents()
            self.assertGreater(page.stat_sessions.width(), 220)
            self.assertAlmostEqual(
                page.stat_sessions.width(), page.stat_analyses.width(), delta=6
            )
            self.assertEqual(int(page.stat_analyses.lbl_value.text()), len(ANALYSIS_OPTIONS))
            self.assertLessEqual(page._content_wrap.width(), 1640)
        finally:
            page.close()
            page.deleteLater()
            _APP.processEvents()

    def test_04_sessions_resume_and_sidebar_collapse_flow(self) -> None:
        from modules import database as db
        from desktop.pages.home_page import HomePage
        from desktop.session_bridge import SessionBridge

        orig_db = db.DB_PATH
        with tempfile.TemporaryDirectory() as tmp:
            db.DB_PATH = str(Path(tmp) / "home_resp.db")
            try:
                db.init_db()
                db.save_session_db(
                    1, "Long Quarterly Financial Analytics Overview — 2026 Q4 Final",
                    "weather.csv", 14868, 42, ["Statistical"], "[]",
                )
                bridge = SessionBridge()
                bridge.set("user_id", 1)
                page = HomePage(bridge)
                nav_events: list[str] = []
                page.navigate_requested.connect(nav_events.append)
                try:
                    page.resize(1400, 900)
                    page.show()
                    _APP.processEvents()
                    self.assertEqual(page.session_list.count(), 1)
                    self.assertFalse(page.empty_state.isVisible())

                    # Dynamic session row width uses available width (> old 420px fixed limit)
                    rw = page._row_widgets[0]
                    self.assertGreater(rw.width(), 600)
                    self.assertFalse(rw.btn_more.isVisible())

                    # Compact breakpoint collapses row secondary buttons into overflow menu
                    page.resize(760, 800)
                    _APP.processEvents()
                    self.assertTrue(rw.btn_more.isVisible())
                    self.assertFalse(rw.btn_delete.isVisible())

                    # Resume bar & Start New Analysis still work identically
                    page.offer_resume("dashboard", "weather.csv")
                    self.assertTrue(page.resume_bar.isVisible())
                    page._on_resume()
                    self.assertEqual(nav_events[-1], "dashboard")
                    self.assertFalse(page.resume_bar.isVisible())

                    page.btn_new.click()
                    self.assertEqual(nav_events[-1], "upload")
                finally:
                    page.close()
                    page.deleteLater()
                    _APP.processEvents()
            finally:
                db.DB_PATH = orig_db


    def test_05_hero_no_vertical_clipping_and_dpi_change_event(self) -> None:
        from desktop.pages.home_page import HomePage
        from desktop.session_bridge import SessionBridge

        page = HomePage(SessionBridge())
        try:
            page.show()
            _APP.processEvents()
            for w, h in ((1280, 800), (1920, 1080), (2560, 1440)):
                page.resize(w, h)
                _APP.processEvents()
                hero = page.hero
                self.assertGreaterEqual(
                    hero.lbl_headline.height(),
                    hero.lbl_headline.sizeHint().height(),
                    f"headline clipped at {w}x{h}",
                )
                self.assertFalse(hasattr(hero, "btn_import"))
                self.assertGreaterEqual(
                    hero.lbl_subtitle.height(),
                    hero.lbl_subtitle.sizeHint().height(),
                    f"subtitle clipped at {w}x{h}",
                )
                self.assertGreaterEqual(
                    hero._copy_wrap.height(),
                    hero.lbl_headline.height() + hero.lbl_subtitle.height(),
                    f"_copy_wrap too short at {w}x{h}",
                )
                self.assertGreaterEqual(hero.height(), hero._copy_wrap.height())

            # Multi-monitor DPR switch triggers rescale without error
            page.banner.changeEvent(QEvent(QEvent.DevicePixelRatioChange))
            _APP.processEvents()
        finally:
            page.close()
            page.deleteLater()
            _APP.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
