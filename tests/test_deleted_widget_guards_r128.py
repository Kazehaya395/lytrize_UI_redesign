"""R128 regression tests: guard masked/deleted Qt widgets in Pie, Nightingale Rose, and Time Series."""

from __future__ import annotations

import importlib.util
import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
HAS_PYSIDE6 = importlib.util.find_spec("PySide6") is not None


class _DeletedWidget:
    def value(self):
        raise RuntimeError("libshiboken: Internal C++ object (PySide6.QtWidgets.QDoubleSpinBox) already deleted.")

    def isChecked(self):
        raise RuntimeError("libshiboken: Internal C++ object (PySide6.QtWidgets.QCheckBox) already deleted.")

    def setEnabled(self, _val):
        raise RuntimeError("libshiboken: Internal C++ object already deleted.")


class TestDeletedWidgetGuardsR128(unittest.TestCase):
    def test_source_guards_present(self):
        pie = (ROOT / "desktop/widgets/analysis_settings/pie_chart.py").read_text(encoding="utf-8")
        adv = (ROOT / "desktop/widgets/analysis_settings/advanced.py").read_text(encoding="utf-8")
        ts = (ROOT / "desktop/widgets/analysis_settings/time_series.py").read_text(encoding="utf-8")

        self.assertIn("except (TypeError, ValueError, RuntimeError):", pie)
        self.assertIn("center_checked = bool(checkbox.isChecked())", pie)
        self.assertIn("self._dh_spin = None", adv)
        self.assertIn("self._cb_center_total = None", adv)
        self.assertIn("self._sb_center_prec = None", adv)
        self.assertIn("ms_spin.setEnabled(bool(ck_markers.isChecked()))", ts)
        self.assertIn("except RuntimeError:\n                pass", ts)

    @unittest.skipUnless(HAS_PYSIDE6, "PySide6 not installed in headless sandbox")
    def test_nightingale_rose_layout_typo_and_prefill_do_not_crash(self):
        from PySide6.QtWidgets import QApplication
        from desktop.widgets.analysis_settings.advanced import NightingaleRoseSettings

        app = QApplication.instance() or QApplication([])
        s = NightingaleRoseSettings()
        layout_w = s.build_layout()
        self.assertIsNone(getattr(s, "_dh_spin", None))
        self.assertIsNone(getattr(s, "_cb_center_total", None))
        self.assertIsNone(getattr(s, "_sb_center_prec", None))
        typo_w = s.build_typography()
        s.prefill_layout({"rose_type": "area", "donut_hole": 0.4, "donut_center_total": True})
        self.assertIsNotNone(layout_w)
        self.assertIsNotNone(typo_w)

    @unittest.skipUnless(HAS_PYSIDE6, "PySide6 not installed in headless sandbox")
    def test_pie_sync_center_total_handles_deleted_widgets(self):
        from desktop.widgets.analysis_settings.pie_chart import PieChartSettings

        s = PieChartSettings()
        s._dh_spin = _DeletedWidget()
        s._cb_center_total = _DeletedWidget()
        s._sync_center_total_enabled()

    @unittest.skipUnless(HAS_PYSIDE6, "PySide6 not installed in headless sandbox")
    def test_time_series_prefill_handles_deleted_marker_controls(self):
        from desktop.widgets.analysis_settings.time_series import TimeSeriesSettings

        s = TimeSeriesSettings()
        s._ms_spin = _DeletedWidget()
        s._ck_markers = _DeletedWidget()
        s.prefill_layout({"line_style": "solid", "connect_nulls": False})


if __name__ == "__main__":
    unittest.main()
