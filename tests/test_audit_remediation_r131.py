"""Regression tests for R131 Post-R130 A-Z Audit Remediation (F-501 through F-516)."""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))


class TestAuditRemediationR131(unittest.TestCase):
    """Verify Batch 1-3 audit fixes without requiring GUI/Polars runtime."""

    def test_f501_column_classifier_defines_and_emits_classification_changed(self) -> None:
        src = (ROOT / "desktop/pages/column_classifier_panel.py").read_text(encoding="utf-8")
        self.assertIn("classification_changed = Signal(dict)", src)
        # Must emit on load, drag-drop, button move, and confirm
        self.assertGreaterEqual(src.count("self.classification_changed.emit("), 4)

    def test_f502_analysis_and_dashboard_pages_retire_all_worker_pools(self) -> None:
        ana = (ROOT / "desktop/pages/analysis_page.py").read_text(encoding="utf-8")
        self.assertIn("def cancel_workers(self) -> None:", ana)
        self.assertIn("_geo_profile_workers", ana)
        self.assertIn("retire_worker(w)", ana)
        self.assertNotIn('row_id=getattr(ds, "row_id", None),\n            parent=self,', ana)

        dash = (ROOT / "desktop/pages/dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("def cancel_workers(self) -> None:", dash)
        for attr in ("_payload_col_workers", "_dash_cloud_read_worker", "_dash_compose_worker"):
            self.assertIn(attr, dash)
        self.assertNotIn("polars_dataset=dataset, df=df, parent=self,", dash)
        self.assertNotIn("sheet_name=self._pending_dash_sheet_name, parent=self)", dash)
        self.assertNotIn("DatasetComposeWorker(rebuilt, self)", dash)

        mw = (ROOT / "desktop/main_window.py").read_text(encoding="utf-8")
        self.assertIn('"_dash_cloud_read_worker"', mw)
        self.assertIn('"_dash_compose_worker"', mw)

    def test_f508_deleted_widget_guards_and_nulling_in_visual_lab(self) -> None:
        adv = (ROOT / "desktop/widgets/analysis_settings/advanced.py").read_text(encoding="utf-8")
        for attr in ("self._vls_spin = None", "self._ck_vl_auto = None", "self._sw_vl_col = None"):
            self.assertIn(attr, adv)
        for attr in (
            "self._pie_center_size = None",
            "self._ck_center_auto = None",
            "self._pie_center_color = None",
            "self._pie_center_font = None",
            "self._pie_center_style = None",
        ):
            self.assertIn(attr, adv)

        cat = (ROOT / "desktop/widgets/analysis_settings/categorical.py").read_text(encoding="utf-8")
        mp = (ROOT / "desktop/widgets/analysis_settings/map_plot.py").read_text(encoding="utf-8")
        # Both _sync_* methods must guard ck.isChecked() against RuntimeError
        for rel_src, fn_name in ((cat, "_sync_cat_value_label_typo"), (mp, "_sync_colorbar_controls_enabled")):
            tree = ast.parse(rel_src)
            fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == fn_name)
            fn_src = ast.get_source_segment(rel_src, fn) or ""
            self.assertIn("except RuntimeError:", fn_src)

    def test_f511_categorical_prefill_typography_retints_swatch_and_restores_suppress(self) -> None:
        cat = (ROOT / "desktop/widgets/analysis_settings/categorical.py").read_text(encoding="utf-8")
        self.assertNotIn('hasattr(sw, "set_color")', cat)
        self.assertIn('hasattr(sw, "_retint")', cat)
        self.assertIn('sw._retint("auto" if is_auto else cval)', cat)
        self.assertIn('_prev_suppress = getattr(self, "_suppress", False)', cat)
        self.assertIn("self._suppress = _prev_suppress", cat)

    def test_f512_dashboard_slicer_bounds_streaming_and_row_count_caching(self) -> None:
        dash = (ROOT / "desktop/pages/dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn('_b_lf.collect(engine="streaming").row(0)', dash)
        self.assertIn('setattr(dataset, "_row_count", n)', dash)


if __name__ == "__main__":
    unittest.main()
