"""Regression tests for R115 Final A-Z Audit Remediation (F-301 through F-317)."""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_parse_wkt():
    src = (REPO_ROOT / "backend" / "services" / "geo_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns: dict = {"__builtins__": __builtins__, "re": re, "json": json}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "parse_wkt_or_geojson_geometry":
            exec(compile(ast.Module(body=[node], type_ignores=[]), "geo_engine.py", "exec"), ns)
            break
    return ns["parse_wkt_or_geojson_geometry"]


class TestAuditRemediationR115(unittest.TestCase):
    def test_f301_f305_f310_f316_f317_data_engine_and_composer(self) -> None:
        src = (REPO_ROOT / "backend" / "services" / "data_engine.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = set()
        tempfile_imports = 0
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
                    if alias.name == "tempfile":
                        tempfile_imports += 1
        self.assertIn("hashlib", imported)
        self.assertEqual(tempfile_imports, 1)
        self.assertIn("allow_external_access: bool = False", src)
        self.assertIn('con.execute("SET enable_external_access = false")', src)
        self.assertIn("preview_rows: Optional[int] = None", src)
        self.assertIn("tmp_pq.unlink(missing_ok=True)", src)

        dc_src = (REPO_ROOT / "backend" / "services" / "dataset_composer.py").read_text(encoding="utf-8")
        self.assertIn("duckdb_connection(memory_limit=memory_limit, allow_external_access=True)", dc_src)

    def test_f302_theme_no_invalid_dpt_units(self) -> None:
        src = (REPO_ROOT / "desktop" / "theme.py").read_text(encoding="utf-8")
        self.assertNotIn("dpt;", src)
        self.assertIn("font-size: {BASE_FONT_PT}pt;", src)
        self.assertIn("font-size: {HEADER_FONT_PT}pt;", src)

    def test_f303_f315_app_version_and_main_thread_timer_receiver(self) -> None:
        src = (REPO_ROOT / "desktop" / "app.py").read_text(encoding="utf-8")
        self.assertIn('QApplication.setApplicationVersion("2.0.0")', src)
        self.assertIn("QTimer.singleShot(0, window, lambda: _register_chunk(0))", src)
        self.assertNotIn("QTimer.singleShot(0, lambda: _register_chunk(0))", src)

    def test_f304_metrics_panel_worker_retirement_and_upload_page_forwarding(self) -> None:
        mp_src = (REPO_ROOT / "desktop" / "pages" / "metrics_panel.py").read_text(encoding="utf-8")
        self.assertIn("from desktop.workers import retire_worker", mp_src)
        self.assertIn("retire_worker(w)", mp_src)
        self.assertIn("def cancel_workers(self) -> None:", mp_src)
        self.assertIn("parent=None", mp_src)

        up_src = (REPO_ROOT / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        self.assertIn("def cancel_workers(self) -> None:", up_src)
        self.assertIn("mp.cancel_workers()", up_src)

    def test_f306_packaging_icons_present_and_non_empty(self) -> None:
        png = REPO_ROOT / "backend" / "assets" / "lytrize.png"
        ico = REPO_ROOT / "backend" / "assets" / "lytrize.ico"
        self.assertTrue(png.is_file() and png.stat().st_size > 1024)
        self.assertTrue(ico.is_file() and ico.stat().st_size > 1024)

    def test_f307_perf_temp_cleanup_and_lazy_head_pushdown(self) -> None:
        src = (REPO_ROOT / "backend" / "modules" / "utils" / "perf.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(src.count("Path(tmp_path).unlink(missing_ok=True)"), 2)
        self.assertIn("frame = ds.frame.head(int(max_rows))", src)

    def test_f308_multipoint_wkt_parsing(self) -> None:
        parse_wkt = _load_parse_wkt()
        g1 = parse_wkt("MULTIPOINT ((10 40), (40 30), (20 20))")
        self.assertEqual(g1, {"type": "MultiPoint", "coordinates": [[10.0, 40.0], [40.0, 30.0], [20.0, 20.0]]})
        g2 = parse_wkt("MULTIPOINT (10 40, 40 30)")
        self.assertEqual(g2, {"type": "MultiPoint", "coordinates": [[10.0, 40.0], [40.0, 30.0]]})

    def test_f309_time_intel_chronological_sort_and_prev_year_guard(self) -> None:
        src = (REPO_ROOT / "backend" / "services" / "semantic_query_planner.py").read_text(encoding="utf-8")
        self.assertIn('__ly_ti_sort_date', src)
        self.assertIn('.sort(part_cols + ["__ly_ti_sort_date", dim_col], nulls_last=True)', src)
        self.assertIn('if kind == "prev_year":', src)

    def test_f311_f313_derived_sql_fallback_bounded_and_surfaces_errors(self) -> None:
        src = (REPO_ROOT / "backend" / "services" / "derived_table_service.py").read_text(encoding="utf-8")
        self.assertIn("data_engine.duckdb_connection(allow_external_access=False)", src)
        self.assertIn("DuckDB fallback:", src)

    def test_f312_map_plot_prefill_block_signals_finally_guards(self) -> None:
        src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "map_plot.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(src.count("finally:\n"), 5)

    def test_f314_duckdb_plugin_fails_closed_on_hardening_error(self) -> None:
        src = (REPO_ROOT / "plugins" / "duckdb.py").read_text(encoding="utf-8")
        self.assertIn("Failed to enforce DuckDB external-access lockdown", src)

    def test_modified_desktop_files_have_no_missing_qt_imports(self) -> None:
        for rel in (
            "desktop/theme.py",
            "desktop/app.py",
            "desktop/pages/metrics_panel.py",
            "desktop/pages/upload_page.py",
            "desktop/widgets/analysis_settings/map_plot.py",
        ):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src)
            defined, used = set(), set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        defined.add(alias.asname or alias.name.split(".")[0])
                elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    defined.add(node.name)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    defined.add(node.id)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    if node.id.startswith("Q") and len(node.id) > 1 and node.id[1].isupper():
                        used.add(node.id)
            self.assertEqual(sorted(used - defined), [], f"Missing Qt imports in {rel}")


if __name__ == "__main__":
    unittest.main()
