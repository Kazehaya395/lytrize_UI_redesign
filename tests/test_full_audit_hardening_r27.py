"""Patch r27: Full Codebase Audit, Bug Fixes & Engineering Hardening regression suite.

Covers:
- Light-mode Page Tab contrast across Board Canvas, export defaults, and HTML export
- DuckDB @contextmanager reliability fix
- RelationshipModel semi_joined_tables, cross-subtype Date/Datetime & Int/Float join alignment, rename dtypes
- Semantic query planner QTD quarter grouping
- Slicer cache key collision fix & session_refresh_service pipeline_errors / data_model forwarding
- SQLite PRAGMA user_version schema versioning, foreign_keys=ON, atomic rollback counters
- Versioned lytrize_recipe_v1 export + legacy bare-array backward compatibility
- HTML export CSS injection sanitization, dark/light dropdown option contrast, PDF/PNG MapLibre settle
- Cloud auth_store ImportError-only fallback & Excel XML 10 MB cap
- Persistent real-dataset integration checks on historical_weather_data.csv and Coffee Shop Sales.xlsx
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import sqlite3
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
WEATHER_CSV = FIXTURES_DIR / "historical_weather_data.csv"
COFFEE_XLSX = FIXTURES_DIR / "Coffee Shop Sales.xlsx"


@contextlib.contextmanager
def _optional_dep_stubs():
    """Provide minimal stubs for optional native deps (polars, duckdb) when absent in headless CI."""
    added = []
    for mod_name in ("polars", "duckdb"):
        if mod_name in sys.modules:
            continue
        if importlib.util.find_spec(mod_name) is not None:
            continue
        stub = types.ModuleType(mod_name)
        if mod_name == "polars":
            class _DummyType:
                pass
            for attr in ("DataFrame", "LazyFrame", "Series", "Expr", "DataType",
                         "Date", "Datetime", "Time", "Duration", "Int64", "Float64",
                         "String", "Utf8", "Boolean", "Categorical"):
                setattr(stub, attr, _DummyType)
        sys.modules[mod_name] = stub
        added.append(mod_name)
    try:
        yield
    finally:
        for mod_name in added:
            sys.modules.pop(mod_name, None)


def _load_module(name: str, rel_path: str):
    with _optional_dep_stubs():
        spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod


class TestFullAuditHardeningR27(unittest.TestCase):
    """End-to-end verification of Patch r27 audit fixes and engineering hardening."""

    def test_01_light_mode_page_tab_contrast(self) -> None:
        es = _load_module("export_service_r27", "backend/services/export_service.py")
        self.assertEqual(es.EXPORT_DEFAULTS_LIGHT.get("ex_tab_active_text"), "#0f172a")
        self.assertEqual(es.EXPORT_DEFAULTS_LIGHT.get("ex_tab_text"), "#334155")
        self.assertEqual(es.EXPORT_DEFAULTS.get("ex_tab_active_text"), "#ffffff")

        dp_src = (
            (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
            + "\n"
            + (REPO_ROOT / "desktop" / "widgets" / "page_tab_bar.py").read_text(encoding="utf-8")
        )
        self.assertIn("is_light_surface", dp_src)
        self.assertIn("self._sync_tab_accent()", dp_src)

        ee = _load_module("echarts_export_r27", "backend/modules/echarts_export.py")
        self.assertGreater(ee._hex_luminance("#f3f6fb"), 0.8)
        self.assertLess(ee._hex_luminance("#0f172a"), 0.2)
        ui_light = ee._tab_ui(
            {"ex_tab_active_bg": "#fce7f3", "ex_tab_active_text": ""},
            {"accent": "#ec4899", "text": "#0f172a", "border": "#cbd5e1", "card": "#ffffff"},
            "#f8fafc",
        )
        self.assertEqual(ui_light["active_text"], "#0f172a")
        ui_dark = ee._tab_ui(
            {"ex_tab_active_bg": "#1e1b4b", "ex_tab_active_text": ""},
            {"accent": "#4f46e5", "text": "#f5f7ff", "border": "#334155", "card": "#111827"},
            "#0f172a",
        )
        self.assertEqual(ui_dark["active_text"], "#ffffff")

    def test_02_duckdb_contextmanager_fix(self) -> None:
        de_src = (REPO_ROOT / "backend" / "services" / "data_engine.py").read_text(encoding="utf-8")
        self.assertNotIn("@contextmanager\ndef _default_duckdb_memory_limit", de_src)
        self.assertIn("@contextmanager\ndef duckdb_connection(", de_src)

        de = _load_module("data_engine_r27", "backend/services/data_engine.py")
        mem = de._default_duckdb_memory_limit()
        self.assertIsInstance(mem, str)
        self.assertTrue(mem.endswith("MB"), f"Unexpected memory limit: {mem!r}")

    def test_03_relationship_model_semi_join_and_cross_subtype_keys(self) -> None:
        rm_src = (REPO_ROOT / "backend" / "services" / "relationship_model.py").read_text(encoding="utf-8")
        self.assertIn("semi_joined_tables: set[str] = set()", rm_src)
        self.assertIn("right_lf.with_columns(pl.col(right_col).dt.date())", rm_src)
        self.assertIn("meta.dtypes[new_c] = meta.dtypes.pop(old_c)", rm_src)

    def test_04_semantic_query_planner_qtd_quarter_grouping(self) -> None:
        sqp_src = (REPO_ROOT / "backend" / "services" / "semantic_query_planner.py").read_text(encoding="utf-8")
        self.assertIn('if kind == "qtd":', sqp_src)
        self.assertIn('pl.lit("-Q")', sqp_src)
        self.assertNotIn('key_len = 7 if kind == "mtd" else 4', sqp_src)

    def test_05_slicer_cache_key_and_session_refresh_fixes(self) -> None:
        ss_src = (REPO_ROOT / "backend" / "services" / "slicer_service.py").read_text(encoding="utf-8")
        self.assertIn("json.dumps(slicer_spec(s), sort_keys=True, default=str)", ss_src)

        srs_src = (REPO_ROOT / "backend" / "services" / "session_refresh_service.py").read_text(encoding="utf-8")
        self.assertIn("data_model=model, semantic_catalog=getattr(model, 'semantic_catalog', None)", srs_src)
        self.assertIn("frame_cache.get((model.default_table, True))", srs_src)
        self.assertNotIn('"pipeline_errors": [],', srs_src)

    def test_06_polars_encoding_cache_and_lru_temporal_checks(self) -> None:
        pe_src = (REPO_ROOT / "backend" / "services" / "polars_engine.py").read_text(encoding="utf-8")
        self.assertIn("bad_chunk.decode(enc)\n            return _remember(enc)", pe_src)

        fs_src = (REPO_ROOT / "backend" / "services" / "filter_service.py").read_text(encoding="utf-8")
        self.assertIn("OrderedDict()", fs_src)
        self.assertIn("while len(_DISTINCT_CACHE) > 32:", fs_src)
        self.assertNotIn("dtype in (pl.Date, pl.Datetime, pl.Time, pl.Duration)", fs_src)

        ts_src = (REPO_ROOT / "backend" / "services" / "transform_service.py").read_text(encoding="utf-8")
        self.assertIn("dtype.is_temporal()", ts_src)

    def test_07_sqlite_schema_versioning_foreign_keys_and_atomic_import(self) -> None:
        db_src = (REPO_ROOT / "backend" / "modules" / "database.py").read_text(encoding="utf-8")
        self.assertIn("CURRENT_SCHEMA_VERSION = 2", db_src)
        self.assertIn('conn.execute("PRAGMA foreign_keys=ON")', db_src)
        self.assertIn("PRAGMA user_version", db_src)
        self.assertIn("mode=0o700", db_src)

        # Live test against isolated temporary SQLite database
        db = _load_module("database_r27", "backend/modules/database.py")
        with tempfile.TemporaryDirectory() as td:
            orig_path = db.DB_PATH
            try:
                db.DB_PATH = str(Path(td) / "test_lytrize.db")
                db.init_db()
                conn = sqlite3.connect(db.DB_PATH)
                try:
                    uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    self.assertEqual(uv, db.CURRENT_SCHEMA_VERSION)
                finally:
                    conn.close()
            finally:
                db.DB_PATH = orig_path

    def test_08_versioned_recipe_envelope_and_legacy_backward_compat(self) -> None:
        ps = _load_module("pipeline_service_r27", "backend/services/pipeline_service.py")
        pipe = ps.TransformationPipeline()
        pipe.record_step("dtype_convert", "Type: date -> date", {"col": "date", "target": "date"}, None)

        # Versioned portable recipe round-trip
        recipe_raw = pipe.to_recipe_json()
        parsed = json.loads(recipe_raw)
        self.assertEqual(parsed["format"], "lytrize_recipe_v1")
        self.assertEqual(parsed["schema_version"], 1)
        self.assertEqual(len(parsed["steps"]), 1)

        pipe2 = ps.TransformationPipeline()
        pipe2.load_json(recipe_raw, replace=True)
        self.assertEqual(len(pipe2.steps), 1)
        self.assertEqual(pipe2.steps[0].step_type, "dtype_convert")

        # Legacy bare-list JSON remains 100% backward compatible
        legacy_raw = pipe.to_json()
        self.assertIsInstance(json.loads(legacy_raw), list)
        pipe3 = ps.TransformationPipeline()
        pipe3.load_json(legacy_raw, replace=True)
        self.assertEqual(len(pipe3.steps), 1)

    def test_09_html_export_css_injection_sanitization_and_settle_hardening(self) -> None:
        ee = _load_module("echarts_export_r27_sec", "backend/modules/echarts_export.py")
        self.assertEqual(ee._safe_color("red; background-image: url(javascript:alert(1))", ""), "")
        self.assertEqual(ee._safe_color("#4f46e5", ""), "#4f46e5")

        ee_src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn('kpi_card_bg = _safe_color(kpi_style.get("card_bg"), "")', ee_src)
        self.assertIn('slicer_card_bg = _safe_color(slicer_style.get("card_bg"), "")', ee_src)
        self.assertIn(".slicer-select option{{background:{card_bg};color:{text_color}}}", ee_src)

        re_src = (REPO_ROOT / "desktop" / "widgets" / "report_exporter.py").read_text(encoding="utf-8")
        self.assertIn("canvas.maplibregl-canvas,canvas.lytrize-map-3d", re_src)
        self.assertIn("return 'ok:'+maps;", re_src)

        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("canvas.maplibregl-canvas,canvas.lytrize-map-3d", dp_src)

        ap_src = (REPO_ROOT / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertIn("def _apply_splitter_theme(", ap_src)

    def test_10_cloud_auth_store_and_excel_xml_cap(self) -> None:
        as_src = (REPO_ROOT / "backend" / "services" / "cloud_connectors" / "auth_store.py").read_text(encoding="utf-8")
        self.assertIn("except ImportError:", as_src)

        xl_src = (REPO_ROOT / "desktop" / "pages" / "excel_loader_panel.py").read_text(encoding="utf-8")
        self.assertIn("_MAX_XML_BYTES = 10 * 1024 * 1024", xl_src)
        self.assertIn("exceeds 10 MB safety limit", xl_src)

    def test_11_real_dataset_weather_csv_and_coffee_xlsx_integrity(self) -> None:
        """Persistent regression test against real user datasets."""
        import pandas as pd

        self.assertTrue(WEATHER_CSV.exists(), f"Missing regression fixture: {WEATHER_CSV}")
        if WEATHER_CSV.exists():
            wdf = pd.read_csv(WEATHER_CSV)
            self.assertEqual(len(wdf), 14840)
            self.assertIn("city", wdf.columns)
            self.assertIn("date", wdf.columns)
            self.assertIn("mean_temp_c", wdf.columns)
            parsed_dates = pd.to_datetime(wdf["date"], errors="coerce")
            self.assertEqual(int(parsed_dates.isna().sum()), 0)

        self.assertTrue(COFFEE_XLSX.exists(), f"Missing regression fixture: {COFFEE_XLSX}")
        if COFFEE_XLSX.exists():
            # Verify bounded XML sheet resolution works on real 6.9 MB Coffee Shop Sales.xlsx
            with zipfile.ZipFile(COFFEE_XLSX) as zf:
                wb_info = zf.getinfo("xl/workbook.xml")
                self.assertLess(wb_info.file_size, 10 * 1024 * 1024)
                wb = ElementTree.fromstring(zf.read("xl/workbook.xml"))
                sheets = [el.get("name") for el in wb.iter() if el.tag.endswith("}sheet")]
                self.assertTrue(len(sheets) >= 1)

            cdf = pd.read_excel(COFFEE_XLSX, nrows=500)
            self.assertIn("transaction_date", cdf.columns)
            self.assertIn("transaction_time", cdf.columns)
            self.assertIn("transaction_qty", cdf.columns)
            self.assertIn("unit_price", cdf.columns)
            self.assertEqual(len(cdf), 500)



class TestTechnicalDebtHardeningR28(unittest.TestCase):
    """End-to-end verification of Patch r28 technical debt hardening."""

    def test_12_connector_plugins_opt_in_and_posix_permissions(self) -> None:
        import os
        cp = _load_module("connector_plugins_r28", "backend/services/connector_plugins.py")
        with tempfile.TemporaryDirectory() as td:
            custom_dir = Path(td) / "ext_plugins"
            custom_dir.mkdir(mode=0o700)
            plugin_file = custom_dir / "demo.py"
            plugin_file.write_text("# demo\n", encoding="utf-8")

            orig_dir = os.environ.get("LYTRIZE_PLUGINS_DIR")
            orig_allow = os.environ.get("LYTRIZE_ALLOW_CUSTOM_PLUGINS")
            try:
                os.environ["LYTRIZE_PLUGINS_DIR"] = str(custom_dir)
                os.environ.pop("LYTRIZE_ALLOW_CUSTOM_PLUGINS", None)
                dirs_blocked = cp.plugin_dirs()
                self.assertNotIn(custom_dir, dirs_blocked)

                os.environ["LYTRIZE_ALLOW_CUSTOM_PLUGINS"] = "1"
                dirs_allowed = cp.plugin_dirs()
                self.assertIn(custom_dir, dirs_allowed)
            finally:
                if orig_dir is None:
                    os.environ.pop("LYTRIZE_PLUGINS_DIR", None)
                else:
                    os.environ["LYTRIZE_PLUGINS_DIR"] = orig_dir
                if orig_allow is None:
                    os.environ.pop("LYTRIZE_ALLOW_CUSTOM_PLUGINS", None)
                else:
                    os.environ["LYTRIZE_ALLOW_CUSTOM_PLUGINS"] = orig_allow

            if os.name == "posix":
                os.chmod(plugin_file, 0o600)
                cp._check_plugin_permissions(plugin_file)  # safe: owner-only
                os.chmod(plugin_file, 0o666)
                with self.assertRaises(PermissionError):
                    cp._check_plugin_permissions(plugin_file)

    def test_13_data_source_safe_where_filters_and_readonly_enforcement(self) -> None:
        ds = _load_module("data_source_r28", "backend/services/data_source.py")
        clause = ds.build_safe_where([
            ("region", "=", "O'Hare"),
            ("qty", ">=", 5),
            ("cat", "IN", ["Coffee", "Tea"]),
            ("notes", "IS NOT NULL"),
        ])
        self.assertEqual(
            clause,
            """"region" = 'O''Hare' AND "qty" >= 5 AND "cat" IN ('Coffee', 'Tea') AND "notes" IS NOT NULL""".strip(),
        )

        # Verify SQL injection / DDL keywords are rejected in raw where
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE sales (region TEXT, amount REAL)")
            src = ds.SqlSource(connection=conn, table="sales")
            sql_ok = src.aggregate_query("region", "sum", "amount", filters=[("region", "=", "North")])
            self.assertIn("""WHERE "region" = 'North'""", sql_ok)

            for bad_where in (
                "1=1; DROP TABLE sales",
                "1=1 UNION SELECT 1,2",
                "region = 'a' -- comment",
                "1=1 /* block */",
            ):
                with self.assertRaises(ds.DataSourceError):
                    src.aggregate_query("region", "sum", "amount", where=bad_where)

            # Enforce read-only on live SQLite connection blocks subsequent writes
            ds._enforce_readonly_connection(conn)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO sales VALUES ('West', 10.0)")
        finally:
            conn.close()

        # Verify non-SQLite DBAPI connection gets readonly=True
        class _FakePgConn:
            readonly = False
        pg = _FakePgConn()
        ds._enforce_readonly_connection(pg)
        self.assertTrue(pg.readonly)

    def test_14_session_service_snapshot_lock_and_session_bundle_weakref(self) -> None:
        ss = _load_module("session_service_r28", "backend/services/session_service.py")
        sm = ss.SessionManager()
        self.assertTrue(hasattr(sm, "_snapshot_lock"))
        ss_src = (REPO_ROOT / "backend" / "services" / "session_service.py").read_text(encoding="utf-8")
        self.assertIn("with self._snapshot_lock:", ss_src)
        self.assertIn("os.replace(tmp_path, path)", ss_src)

        sb = _load_module("session_bundle_r28", "backend/services/session_bundle.py")
        class _DummyFrame:
            shape = (10, 2)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "abc.parquet").write_bytes(b"PAR1")
            f1 = _DummyFrame()
            f2 = _DummyFrame()
            k1 = sb._save_memo_key(f1, "eager")
            sb._last_save_store(f1, k1, "abc", "abc.parquet")
            self.assertEqual(sb._last_save_lookup(f1, k1, root), ("abc", "abc.parquet"))
            self.assertIsNone(sb._last_save_lookup(f2, k1, root))

    def test_15_profile_page_atomic_backup_staging_and_theme_badge(self) -> None:
        pp_src = (REPO_ROOT / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        self.assertIn("def _stage_backup(", pp_src)
        self.assertIn("def _commit_staged_backup(", pp_src)
        self.assertIn("def _cleanup_staged_backup(", pp_src)
        idx_import = pp_src.index("import_sessions_from_dict(user_id, sessions)")
        idx_commit = pp_src.index("_commit_staged_backup(staged)", idx_import)
        self.assertGreater(idx_commit, idx_import)
        self.assertIn("self.bridge.theme_changed.connect(self._apply_privacy_badge_theme)", pp_src)

    def test_16_dataset_composer_no_double_scan_or_dim_truncation(self) -> None:
        dc_src = (REPO_ROOT / "backend" / "services" / "dataset_composer.py").read_text(encoding="utf-8")
        self.assertIn("df.group_by(col_name).len().iter_rows()", dc_src)
        self.assertNotIn("load_source_lazy(dim_raw, n_rows=preview_rows)", dc_src)
        self.assertNotIn("before_rows = int(merged_lf.select(pl.len()).collect().item())", dc_src)

    def test_17_multipage_pdf_pre_print_reveal_and_static_slicer_disable(self) -> None:
        re_src = (REPO_ROOT / "desktop" / "widgets" / "report_exporter.py").read_text(encoding="utf-8")
        self.assertIn("PRE_PRINT_REVEAL_JS", re_src)
        self.assertIn("pages[p].classList.add('on')", re_src)
        self.assertIn("PRE_PRINT_REVEAL_JS,", re_src)

        ee_src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("static_dis = ' disabled aria-disabled=\"true\"' if not live else ''", ee_src)
        # Verify static_dis is wired across list, temporal slider, numeric slider, date_range, search, top_n
        self.assertGreaterEqual(ee_src.count("+ static_dis +"), 10)



class TestRadialGaugeVisualR46(unittest.TestCase):
    """Contract & Node.js runtime verification for Visual Lab Radial Gauge (r46)."""

    def test_radial_gauge_icon_asset_and_registry(self):
        icon_file = REPO_ROOT / "backend" / "assets" / "Icons" / "Visual Lab" / "Radial Gauge.png"
        self.assertTrue(icon_file.is_file(), "Radial Gauge.png missing from Visual Lab icon pack")
        reg = (REPO_ROOT / "desktop" / "widgets" / "icon_registry.py").read_text(encoding="utf-8")
        self.assertIn('"analysis.radial_gauge": "Visual Lab/Radial Gauge.png"', reg)
        self.assertIn('"radial_gauge": "analysis.radial_gauge"', reg)
        self.assertIn('"gauge": "analysis.radial_gauge"', reg)

    def test_radial_gauge_registered_in_analysis_service(self):
        src = (REPO_ROOT / "backend" / "services" / "analysis_service.py").read_text(encoding="utf-8")
        self.assertIn('"id": "radial_gauge"', src)
        self.assertIn('"radial_gauge": "build_advanced_chart"', src)
        self.assertIn('elif aid == "radial_gauge":', src)

    def test_radial_gauge_settings_registered_in_analysis_settings(self):
        adv = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "advanced.py").read_text(encoding="utf-8")
        init = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn('class RadialGaugeSettings(AdvancedChartSettings):', adv)
        self.assertIn('if self.family == "radial_gauge":', adv)
        self.assertIn('"gauge_style"', adv)
        self.assertIn('"gauge_arc"', adv)
        self.assertIn('"gauge_target"', adv)
        self.assertIn("_REGISTRY['radial_gauge'] = RadialGaugeSettings", init)

    def test_radial_gauge_builder_and_display_forwarding(self):
        src = (REPO_ROOT / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn('elif kind == "radial_gauge":', src)
        self.assertIn('"gauge_style":', src)
        self.assertIn('"gauge_arc":', src)
        self.assertIn('"gauge_target_color":', src)

    def test_radial_gauge_node_adapter_and_live_filter_runtime(self):
        import shutil
        import subprocess
        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        script = r"""
const fs = require('fs');
const vm = require('vm');
const adapterCode = fs.readFileSync('backend/assets/echarts/lytrize_adapter.js', 'utf8');
const ctx = { window: {}, document: {}, console, Math, Number, String, Array, Object, Boolean, RegExp, Date, JSON, isFinite, isNaN, parseFloat, parseInt };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(adapterCode, ctx);
const m = {
  schema_version: 1, kind: 'chart', uid: 'g1', chart_type: 'radial_gauge',
  title: 'Radial Gauge: Avg(Score)',
  data: {
    dimensions: [],
    series: [{ id: 'Score', name: 'Avg(Score)', type: 'gauge', values: [['Avg(Score)', 75]] }],
    gauge: { value: 75, min: 0, max: 100, target: 85, target_label: 'Target (Goal)', metric_name: 'Avg(Score)' }
  },
  display: { palette: ['#6366f1', '#06b6d4'], gauge_style: 'zones', gauge_arc: '220', units: '%', decimals: 1 },
  recipe: { version: 1, chart_type: 'radial_gauge', config: { value_col: 'Score', target_col: 'Goal', agg: 'mean' }, layout: {}, typography: {} }
};
const opt = ctx.LytrizeEChartsAdapter.buildOption(m, { clientWidth: 400, clientHeight: 300 });
if (!opt.series || opt.series.length !== 2 || opt.series[0].type !== 'gauge') process.exit(2);
const lfCode = fs.readFileSync('backend/assets/echarts/lytrize_live_filter.js', 'utf8');
const lfCtx = { window: {}, self: {}, console, Math, Number, String, Array, Object, Boolean, RegExp, Date, JSON, Set, Map, isFinite, isNaN, parseFloat, parseInt };
lfCtx.window = lfCtx; lfCtx.self = lfCtx;
vm.createContext(lfCtx);
vm.runInContext(lfCode, lfCtx);
const rebuilt = lfCtx.LytrizeLiveFilter.rebuildModel(m, { columns: ['Score', 'Goal'], rows: [[80, 90, 40], [85, 85, 70]], row_count: 3 }, [0, 1]);
if (!rebuilt || Math.abs(rebuilt.data.gauge.value - 85) > 1e-6 || Math.abs(rebuilt.data.gauge.target - 85) > 1e-6) process.exit(3);
"""
        proc = subprocess.run([node, "-e", script], cwd=str(REPO_ROOT), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Node radial_gauge test failed: {proc.stderr}")




class TestDataStudioIconsAndCleanTextR59(unittest.TestCase):
    """Regression guards for r59 Data Studio PNG tab icons and clean text labels."""

    def test_01_studio_tab_png_icons_registered_and_exist(self) -> None:
        reg_src = (REPO_ROOT / "desktop" / "widgets" / "icon_registry.py").read_text(encoding="utf-8")
        expected = {
            "studio.excel_sheets": "Data Studio/Tabs/Excel Sheets.png",
            "studio.column_classification": "Data Studio/Tabs/Column Classification.png",
            "studio.column_manager": "Data Studio/Tabs/Column Manager.png",
            "studio.metrics": "Data Studio/Tabs/Metrics.png",
            "studio.data_cleaner": "Data Studio/Tabs/Data Cleaner.png",
            "studio.dtype_transformer": "Data Studio/Tabs/Dtype Transformer.png",
            "studio.applied_steps": "Data Studio/Tabs/Applied Steps.png",
        }
        icons_root = REPO_ROOT / "backend" / "assets" / "Icons"
        for key, rel in expected.items():
            self.assertIn(f'"{key}": "{rel}"', reg_src)
            png_path = icons_root / rel
            self.assertTrue(png_path.is_file(), f"Missing PNG icon: {png_path}")
            self.assertGreater(png_path.stat().st_size, 1000)

    def test_02_upload_page_uses_png_icons_and_clean_status_text(self) -> None:
        up_src = (REPO_ROOT / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        self.assertIn("self._transform_tabs.setIconSize(QSize(18, 18))", up_src)
        for key in (
            "studio.column_classification",
            "studio.column_manager",
            "studio.metrics",
            "studio.data_cleaner",
            "studio.dtype_transformer",
            "studio.excel_sheets",
            "studio.applied_steps",
        ):
            self.assertIn(f'get_icon("{key}")', up_src)
        # No emoji prefixes in loaded file status or column type summary
        self.assertNotIn('f"✅ {display}', up_src)
        self.assertNotIn("🔢 {len(num_cols)}", up_src)
        self.assertIn('f"{len(num_cols)} numeric  ·  {len(cat_cols)} text"', up_src)

    def test_03_excel_loader_low_level_buttons_and_info_text_only(self) -> None:
        xl_src = (REPO_ROOT / "desktop" / "pages" / "excel_loader_panel.py").read_text(encoding="utf-8")
        self.assertIn('"studio.excel_sheets"', xl_src)
        self.assertIn('QRadioButton("Single Sheet")', xl_src)
        self.assertIn('QRadioButton("Model Multiple Sheets (Join)")', xl_src)
        self.assertIn('QPushButton("Preview Sheet")', xl_src)
        self.assertIn('QPushButton("Use This Sheet →")', xl_src)
        self.assertIn('QPushButton("Preview Merge")', xl_src)
        self.assertIn('QPushButton("Build Merged Table →")', xl_src)
        self.assertIn('f"{shape_text}  ·  {n_num} numeric  ·  {n_cat} text  ·  {n_dt} datetime"', xl_src)
        for forbidden in ("📋 Single Sheet", "🔗 Model Multiple Sheets", "🔍 Preview Sheet", "✅ Use This Sheet", "🔢 {n_num}"):
            self.assertNotIn(forbidden, xl_src)

    def test_04_column_classifier_clean_buttons_and_bold_headers(self) -> None:
        cc_src = (REPO_ROOT / "desktop" / "pages" / "column_classifier_panel.py").read_text(encoding="utf-8")
        # R109: redundant repeated sub-tab header removed; icon lives in upload_page tab strip
        self.assertNotIn('"studio.column_classification"', cc_src)
        self.assertIn('QPushButton("Numeric")', cc_src)
        self.assertIn('QPushButton("Categorical")', cc_src)
        self.assertIn('QPushButton("Date/Time")', cc_src)
        self.assertIn('QPushButton("Apply Classification")', cc_src)
        self.assertIn('QLabel("Metrics Columns (Numeric)")', cc_src)
        self.assertIn('QLabel("Dimension Columns (Categorical)")', cc_src)
        self.assertIn('QLabel("Date/Time Columns")', cc_src)
        self.assertGreaterEqual(cc_src.count('setStyleSheet("font-weight: 700;")'), 3)
        for forbidden in ("📊 Numeric", "🏷️ Categorical", "📅 Date/Time", "📊 Metrics Columns", "🏷️ Dimension Columns", "📅 Date/Time Columns"):
            self.assertNotIn(forbidden, cc_src)

    def test_05_data_cleaner_subtab_png_icons_and_remove_link(self) -> None:
        reg_src = (REPO_ROOT / "desktop" / "widgets" / "icon_registry.py").read_text(encoding="utf-8")
        expected = {
            "cleaner.text_clean": "Data Studio/Data Cleaner/Text Clean.png",
            "cleaner.find_replace": "Data Studio/Data Cleaner/Find & Replace.png",
            "cleaner.validate": "Data Studio/Data Cleaner/Validate.png",
            "cleaner.string_ops": "Data Studio/Data Cleaner/String Ops.png",
            "cleaner.numeric_clean": "Data Studio/Data Cleaner/Numeric Clean.png",
            "cleaner.profile": "Data Studio/Data Cleaner/Profile.png",
            "cleaner.duplicates_rows": "Data Studio/Data Cleaner/Duplicates & Rows.png",
            "unify.remove_link": "Data Studio/Unify/Remove Link.png",
        }
        icons_root = REPO_ROOT / "backend" / "assets" / "Icons"
        for key, rel in expected.items():
            self.assertIn(f'"{key}": "{rel}"', reg_src)
            self.assertTrue((icons_root / rel).is_file(), f"Missing PNG icon: {rel}")

        dc_src = (REPO_ROOT / "desktop" / "pages" / "data_cleaner_panel.py").read_text(encoding="utf-8")
        self.assertIn("self.tabs.setIconSize(QSize(18, 18))", dc_src)
        for key in (
            "cleaner.text_clean",
            "cleaner.find_replace",
            "cleaner.validate",
            "cleaner.string_ops",
            "cleaner.numeric_clean",
            "cleaner.profile",
            "cleaner.duplicates_rows",
        ):
            self.assertIn(f'get_icon("{key}")', dc_src)
        for forbidden in ("🔤 Text Clean", "🔄 Find && Replace", "✅ Validate", "✂️ String Ops", "🔢 Numeric Clean", "📊 Profile", "🔁 Duplicates && Rows"):
            self.assertNotIn(forbidden, dc_src)

        cd_src = (REPO_ROOT / "desktop" / "widgets" / "combine_dialog.py").read_text(encoding="utf-8")
        self.assertIn('get_icon("unify.remove_link")', cd_src)
        self.assertNotIn('QPushButton("🗑 Remove Link")', cd_src)

    def test_06_unify_relationship_toolbar_png_icons(self) -> None:
        reg_src = (REPO_ROOT / "desktop" / "widgets" / "icon_registry.py").read_text(encoding="utf-8")
        expected = {
            "unify.auto_detect_keys": "Data Studio/Unify/Auto-Detect Keys.png",
            "unify.add_link": "Data Studio/Unify/Add Link.png",
            "unify.remove_link": "Data Studio/Unify/Remove Link.png",
        }
        icons_root = REPO_ROOT / "backend" / "assets" / "Icons"
        for key, rel in expected.items():
            self.assertIn(f'"{key}": "{rel}"', reg_src)
            self.assertTrue((icons_root / rel).is_file(), f"Missing PNG icon: {rel}")

        cd_src = (REPO_ROOT / "desktop" / "widgets" / "combine_dialog.py").read_text(encoding="utf-8")
        for key in expected:
            self.assertIn(f'get_icon("{key}")', cd_src)
        for forbidden in ('QPushButton("✨ Auto-Detect Keys")', 'QPushButton("➕ Add Link")', 'QPushButton("🗑 Remove Link")'):
            self.assertNotIn(forbidden, cd_src)

    def test_07_metrics_panel_clean_buttons_and_header(self) -> None:
        mp_src = (REPO_ROOT / "desktop" / "pages" / "metrics_panel.py").read_text(encoding="utf-8")
        # R109: redundant repeated sub-tab header removed; icon lives in upload_page tab strip
        self.assertNotIn('"Semantic Metrics Studio"', mp_src)
        self.assertIn('self._mode_tabs.addTab(guided_tab, "Guided Builder")', mp_src)
        self.assertIn('QPushButton("Validate && Preview")', mp_src)
        self.assertIn('QPushButton("Save Metric")', mp_src)
        for forbidden in ("✨ Guided Builder", "▶ Validate && Preview", "💾 Save Metric", "📐 Semantic Metrics Studio"):
            self.assertNotIn(forbidden, mp_src)

    def test_08_polars_chart_service_zero_undefined_globals_and_data_table_dropdown(self) -> None:
        import builtins
        import symtable

        pcs_path = REPO_ROOT / "backend" / "services" / "polars_chart_service.py"
        src = pcs_path.read_text(encoding="utf-8")
        st = symtable.symtable(src, str(pcs_path), "exec")
        top_globals = set(dir(builtins))
        for sym in st.get_symbols():
            if sym.is_assigned() or sym.is_imported() or sym.is_declared_global():
                top_globals.add(sym.get_name())

        missing = []
        def _walk(tbl):
            for sym in tbl.get_symbols():
                if sym.is_global() and sym.is_referenced() and not sym.is_assigned() and not sym.is_imported():
                    name = sym.get_name()
                    if name not in top_globals and name not in {"__file__", "__name__", "__package__"}:
                        missing.append((tbl.get_name(), name))
            for child in tbl.get_children():
                _walk(child)
        _walk(st)
        self.assertEqual(missing, [], f"Undefined globals in polars_chart_service.py: {missing}")

        dt_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "data_table.py").read_text(encoding="utf-8")
        self.assertIn("multi_select_combo", dt_src)
        self.assertNotIn("QListWidget", dt_src)

    def test_09_accent_labels_and_column_classifier_margins(self) -> None:
        th_src = (REPO_ROOT / "desktop" / "theme.py").read_text(encoding="utf-8")
        self.assertIn('QPushButton[accentLabel="true"]', th_src)
        self.assertIn('QRadioButton[accentLabel="true"]', th_src)

        cc_src = (REPO_ROOT / "desktop" / "pages" / "column_classifier_panel.py").read_text(encoding="utf-8")
        self.assertIn("root.setContentsMargins(12, 4, 12, 8)", cc_src)
        self.assertEqual(cc_src.count('setProperty("accentLabel", True)'), 3)

        xl_src = (REPO_ROOT / "desktop" / "pages" / "excel_loader_panel.py").read_text(encoding="utf-8")
        self.assertEqual(xl_src.count('setProperty("accentLabel", True)'), 2)

    def test_10_schema_tools_rename_and_live_calendar_preview(self) -> None:
        cd_src = (REPO_ROOT / "desktop" / "widgets" / "combine_dialog.py").read_text(encoding="utf-8")
        self.assertIn('self.btn_model_tools.setText("Schema Tools ▾")', cd_src)
        self.assertNotIn("⚙ Model Tools", cd_src)
        self.assertIn('self._act_auto_cal = tools_menu.addAction("Auto-Generate Calendar Date Table")', cd_src)
        self.assertIn('act_sort_by = tools_menu.addAction("Sort Column by Another Column…")', cd_src)
        self.assertIn("def _ensure_calendar_table_in_state(", cd_src)
        self.assertNotIn("__auto_calendar_preview__", cd_src)

        rm_src = (REPO_ROOT / "backend" / "services" / "relationship_model.py").read_text(encoding="utf-8")
        self.assertIn('"%m/%d/%Y"', rm_src)

    def test_11_advanced_charts_global_value_font_size(self) -> None:
        import json
        import subprocess
        adv_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "advanced.py").read_text(encoding="utf-8")
        stat_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "statistical.py").read_text(encoding="utf-8")
        self.assertIn('grid_row("Value size", val_size, 120)', adv_src)
        self.assertIn("self._auto_color_control(\n            'value_label_color', 'Value color', label_w=120", adv_src)
        self.assertIn("def prefill_typography(self, values):", adv_src)
        self.assertIn("def collect_typography(self):", adv_src)
        self.assertIn("label_w = 120", stat_src)

        adapter_path = str((REPO_ROOT / "backend/assets/echarts/lytrize_adapter.js").resolve())
        js_code = f"""
global.window = global;
require({json.dumps(adapter_path)});
const adapter = global.LytrizeEChartsAdapter;
const typo = {{ value_label_size: 19, value_label_color: "#22c55e", value_label_size_explicit: true, slice_value_size: 17, slice_value_color: "#ef4444" }};
const funnelOpt = adapter.buildOption({{
  schema_version: 1, kind: "chart", chart_type: "funnel", title: "Funnel",
  recipe: {{ typography: typo }}, display: {{ typography: typo, labels: {{ show: true }} }},
  data: {{ funnel_stages: [{{ name: "Coffee", value: 100 }}, {{ name: "Tea", value: 60 }}] }}
}}, 640, 380, null);
const sankeyOpt = adapter.buildOption({{
  schema_version: 1, kind: "chart", chart_type: "sankey", title: "Sankey",
  recipe: {{ typography: typo }}, display: {{ typography: typo }},
  data: {{ sankey: {{ nodes: [{{ name: "A" }}, {{ name: "B" }}], links: [{{ source: "A", target: "B", value: 10 }}] }} }}
}}, 640, 380, null);
const sunburstOpt = adapter.buildOption({{
  schema_version: 1, kind: "chart", chart_type: "sunburst", title: "Sunburst",
  recipe: {{ typography: typo }}, display: {{ typography: typo }},
  data: {{ tree: [{{ name: "Root", value: 10, children: [{{ name: "A", value: 10 }}] }}] }}
}}, 640, 380, null);
const calOpt = adapter.buildOption({{
  schema_version: 1, kind: "chart", chart_type: "calendar_heatmap", title: "Cal",
  recipe: {{ typography: typo }}, display: {{ typography: typo }},
  data: {{ calendar: {{ range: ["2024-01-01", "2024-12-31"], values: [["2024-01-01", 5]] }} }}
}}, 640, 380, null);
const wfOpt = adapter.buildOption({{
  schema_version: 1, kind: "chart", chart_type: "waterfall", title: "Waterfall",
  recipe: {{ typography: typo }}, display: {{ typography: typo }},
  data: {{ waterfall_steps: [{{ name: "Start", value: 10, step_type: "total", start: 0, end: 10, is_total: true }}] }}
}}, 640, 380, null);
const gaugeOpt = adapter.buildOption({{
  schema_version: 1, kind: "chart", chart_type: "radial_gauge", title: "Gauge",
  recipe: {{ typography: typo }}, display: {{ typography: typo }},
  data: {{ gauge: {{ value: 75, min: 0, max: 100, metric_name: "Score" }} }}
}}, 640, 380, null);
const roseOpt = adapter.buildOption({{
  schema_version: 1, kind: "chart", chart_type: "nightingale_rose", title: "Rose",
  recipe: {{ typography: typo }}, display: {{ typography: typo, labels: {{ show: true, font_size: 11 }} }},
  data: {{ series: [{{ id: "s0", name: "Sales", values: [["A", 10], ["B", 20]] }}] }}
}}, 640, 380, null);
process.stdout.write(JSON.stringify({{
  funnel: funnelOpt.series[0].label.fontSize,
  funnelColor: funnelOpt.series[0].label.color,
  sankey: sankeyOpt.series[0].label.fontSize,
  sunburst: sunburstOpt.series[0].label.fontSize,
  calMonth: calOpt.calendar.monthLabel.fontSize,
  calVisual: calOpt.visualMap.textStyle.fontSize,
  waterfall: wfOpt.series[1].label.fontSize,
  gauge: gaugeOpt.series[0].detail.fontSize,
  rose: roseOpt.series[0].label.fontSize,
  roseColor: roseOpt.series[0].label.color,
}}));
"""
        proc = subprocess.run(["node", "-e", js_code], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)
        self.assertEqual(out["funnel"], 19)
        self.assertEqual(out["funnelColor"], "#22c55e")
        self.assertEqual(out["sankey"], 19)
        self.assertEqual(out["sunburst"], 19)
        self.assertEqual(out["calMonth"], 19)
        self.assertEqual(out["calVisual"], 19)
        self.assertEqual(out["waterfall"], 19)
        self.assertEqual(out["gauge"], 19)
        self.assertEqual(out["rose"], 17)
        self.assertEqual(out["roseColor"], "#ef4444")

    def test_12_powerbi_star_schema_modeling_overhaul(self) -> None:
        import sys
        if str(REPO_ROOT / "backend") not in sys.path:
            sys.path.insert(0, str(REPO_ROOT / "backend"))
        from services.relationship_model import (
            _is_date_col_name,
            _is_calendar_table_name,
            RelationshipModel,
        )

        # Date & Calendar detection heuristics (Fitbit ActivityDate / ActivityDay)
        self.assertTrue(_is_date_col_name("ActivityDate"))
        self.assertTrue(_is_date_col_name("ActivityDay"))
        self.assertTrue(_is_date_col_name("OrderDate"))
        self.assertFalse(_is_date_col_name("DayOfWeek"))
        self.assertFalse(_is_date_col_name("DayNum"))
        self.assertTrue(_is_calendar_table_name("Calendar", ["Date", "Year", "Month"]))
        self.assertTrue(_is_calendar_table_name("DimDates", ["Date", "Year", "Quarter", "Month"]))
        self.assertFalse(_is_calendar_table_name("daily_data", ["Id", "ActivityDate", "Calories"]))

        # remove_table cleans Calendar + date_table + links cleanly
        m = RelationshipModel()
        m.tables["daily_data"] = __import__("services.relationship_model", fromlist=["ModelTable"]).ModelTable(
            name="daily_data", role="fact", columns=["Id", "ActivityDate"]
        )
        m.tables["Calendar"] = __import__("services.relationship_model", fromlist=["ModelTable"]).ModelTable(
            name="Calendar", role="dim", columns=["Date", "Year", "Month"]
        )
        m.default_table = "daily_data"
        m.mark_date_table("Calendar", "Date")
        m.add_relationship(__import__("services.relationship_model", fromlist=["Relationship"]).Relationship(
            from_table="daily_data", from_col="ActivityDate", to_table="Calendar", to_col="Date", cardinality="N:1"
        ))
        self.assertTrue(m.remove_table("Calendar"))
        self.assertNotIn("Calendar", m.tables)
        self.assertIsNone(m.get_date_table())
        self.assertEqual(len(m.relationships), 0)

        # Engine date join normalization, DIM->FACT sum, and Power BI auto-detect
        rm_src = (REPO_ROOT / "backend" / "services" / "relationship_model.py").read_text(encoding="utf-8")
        self.assertIn("def _parse_date_expr_polars(col_name: str):", rm_src)
        self.assertIn("def _normalize_date_series_polars(series: Any) -> Any:", rm_src)
        self.assertIn("agg_exprs.append(pl.col(c).sum().alias(c))", rm_src)
        self.assertIn("for ft, fc in fact_date_targets:", rm_src)

        # Power BI Model View canvas (drag-to-link, 1/* badges, context menus, auto-arrange)
        rc_src = (REPO_ROOT / "desktop" / "widgets" / "relationship_canvas.py").read_text(encoding="utf-8")
        for marker in (
            "link_requested = Signal(str, str, str, str)",
            "table_delete_requested = Signal(str)",
            "def _begin_column_drag(",
            "def _card_endpoints(",
            "def auto_arrange(self)",
            "def set_saved_positions(",
        ):
            self.assertIn(marker, rc_src)
        # r69: zero phantom preview links, real editable/deletable Calendar links, non-crossing Star Schema routing
        self.assertIn("def _compute_star_positions(", rc_src)
        self.assertIn("def edge_anchor_scene(", rc_src)
        self.assertIn("def _refresh_all_edge_geometries(", rc_src)
        wk_src = (REPO_ROOT / "desktop" / "workers.py").read_text(encoding="utf-8")
        self.assertIn("explicit_cal_rels", wk_src)

        # CombineDatasetsDialog: non-overwriting Create Relationship dialog + Calendar delete + clean labels
        cd_src = (REPO_ROOT / "desktop" / "widgets" / "combine_dialog.py").read_text(encoding="utf-8")
        for marker in (
            "def _open_create_relationship_dialog(",
            "def _create_link_with_diagnostics(",
            "def _on_delete_calendar_table(",
            "Delete Calendar Date Table",
            "Auto-Arrange Star Schema",
            "Date Dimension · DIM",
            "self.setMinimumSize(940, 720)",
        ):
            self.assertIn(marker, cd_src)

        ap_src = (REPO_ROOT / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertIn('QLabel("Table / Grain:")', ap_src)
        self.assertNotIn('QLabel("🧩 Table / Grain:")', ap_src)


if __name__ == "__main__":
    unittest.main()


class TestResponsiveCanvasAndExportFitR30(unittest.TestCase):
    """Patch r30: Power BI-grade responsive chart engine & multi-column PDF export fit."""

    def _run_adapter_node(self, js_snippet: str) -> dict:
        import json
        import subprocess
        adapter_path = str((REPO_ROOT / "backend/assets/echarts/lytrize_adapter.js").resolve())
        script = f"""
global.window = global;
require({json.dumps(adapter_path)});
const adapter = global.LytrizeEChartsAdapter;
const result = (() => {{
{js_snippet}
}})();
process.stdout.write(JSON.stringify(result));
"""
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_progressive_element_hiding_across_responsive_tiers(self):
        res = self._run_adapter_node("""
const model = {
  schema_version: 1,
  kind: "chart",
  chart_type: "time_series",
  title: "Sum transaction_qty by Month & Mean unit_price by Month",
  display: {
    x_title: "Month",
    y_title: "Quantity",
    show_grid: true,
    legend: { show: true, position: "top right" },
    labels: { show: true }
  },
  data: {
    series: [
      { id: "s1", name: "transaction_qty", type: "line", values: [
        ["Jan", 24870], ["Feb", 23550], ["Mar", 30410], ["Apr", 36470], ["May", 48230], ["Jun", 50940]
      ] }
    ]
  }
};
const wide = adapter.buildOption(model, 720, 380, null);
const tight = adapter.buildOption(model, 280, 210, null);
const ultra = adapter.buildOption(model, 210, 150, null);
return {
  wide: {
    titleWidth: wide.title.width,
    legendShow: wide.legend.show !== false,
    xName: wide.xAxis.name,
    yName: wide.yAxis.name,
    gridShow: wide.yAxis.splitLine.show,
    gridLeft: wide.grid.left
  },
  tight: {
    titleWidth: tight.title.width,
    legendShow: tight.legend.show !== false,
    xName: tight.xAxis.name,
    yName: tight.yAxis.name,
    gridShow: tight.yAxis.splitLine.show,
    gridLeft: tight.grid.left
  },
  ultra: {
    legendShow: ultra.legend.show !== false,
    xName: ultra.xAxis.name,
    yName: ultra.yAxis.name,
    gridShow: ultra.yAxis.splitLine.show
  }
};
""")
        # Wide card keeps legend, axis titles, gridlines, and tight outer grid padding
        self.assertTrue(res["wide"]["legendShow"])
        self.assertEqual(res["wide"]["xName"], "Month")
        self.assertEqual(res["wide"]["yName"], "Quantity")
        self.assertTrue(res["wide"]["gridShow"])
        self.assertGreaterEqual(res["wide"]["titleWidth"], 680)
        # Tight 4-col card drops axis titles while keeping plot clean and title unclipped
        self.assertEqual(res["tight"]["xName"], "")
        self.assertEqual(res["tight"]["yName"], "")
        self.assertLessEqual(res["tight"]["gridLeft"], 12)
        self.assertGreaterEqual(res["tight"]["titleWidth"], 250)
        # Ultra-compact card drops legend, axis titles, and gridlines
        self.assertFalse(res["ultra"]["legendShow"])
        self.assertEqual(res["ultra"]["xName"], "")
        self.assertEqual(res["ultra"]["yName"], "")
        self.assertFalse(res["ultra"]["gridShow"])

    def test_smart_date_skipping_bar_gap_compression_and_min_max_first_last_labels(self):
        res = self._run_adapter_node("""
const months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
const vals = [12000, 18000, 9500, 22000, 19000, 25000, 41000, 38000, 31000, 29000, 52000, 47000];
const lineModel = {
  schema_version: 1,
  kind: "chart",
  chart_type: "time_series",
  title: "Monthly Revenue",
  display: { labels: { show: true }, legend: { show: true } },
  data: {
    series: [{ id: "rev", name: "Revenue", type: "line", values: months.map((m, i) => [m, vals[i]]) }]
  }
};
const lineOpt = adapter.buildOption(lineModel, 340, 240, null);
const fmt = lineOpt.series[0].label.formatter;
const renderedLabels = vals.map((v, idx) => fmt({ dataIndex: idx, value: v }));

const barModel = {
  schema_version: 1,
  kind: "chart",
  chart_type: "categorical",
  title: "Dense Categories",
  display: { orientation: "vertical" },
  data: {
    series: [{ id: "b1", name: "Sales", type: "bar",
      values: Array.from({length: 18}, (_, i) => ["Cat " + (i + 1), (i + 1) * 100]) }]
  }
};
const barNarrow = adapter.buildOption(barModel, 320, 240, null);
const barWide = adapter.buildOption(barModel, 1000, 400, null);
return {
  xRotate: lineOpt.xAxis.axisLabel.rotate,
  xHideOverlap: lineOpt.xAxis.axisLabel.hideOverlap,
  xInterval: lineOpt.xAxis.axisLabel.interval,
  xShowMin: lineOpt.xAxis.axisLabel.showMinLabel,
  xShowMax: lineOpt.xAxis.axisLabel.showMaxLabel,
  labelLayout: lineOpt.series[0].labelLayout,
  renderedLabels,
  barGapNarrow: barNarrow.series[0].barCategoryGap,
  barGapWide: barWide.series[0].barCategoryGap
};
""")
        # Progressive auto-tilt (30/45/60 deg) on squeezed 12-month axis
        self.assertIn(res["xRotate"], (30, 45, 60))
        self.assertTrue(res["xHideOverlap"])
        # Collision detection: moveOverlap + Min (idx 2 = 9.5K), Max (idx 10 = 52K), First (idx 0 = 12K), Last (idx 11 = 47K)
        self.assertEqual(res["labelLayout"], {"hideOverlap": True, "moveOverlap": "shiftY"})
        labels = res["renderedLabels"]
        self.assertTrue(labels[0])   # First
        self.assertTrue(labels[2])   # Min (9500)
        self.assertTrue(labels[10])  # Max (52000)
        self.assertTrue(labels[11])  # Last
        self.assertEqual(labels[1], "")  # Suppressed interior point
        self.assertEqual(labels[5], "")  # Suppressed interior point
        # Bar gap compression: narrow dense chart compresses below wide default 28%
        self.assertIn(res["barGapNarrow"], ("8%", "14%"))
        self.assertEqual(res["barGapWide"], "28%")

    def test_donut_pixel_proportional_radius_and_non_overlapping_compact_legend(self):
        res = self._run_adapter_node("""
const donutModel = {
  schema_version: 1,
  kind: "chart",
  chart_type: "pie_chart",
  title: "Sales by Category",
  display: {
    donut: true,
    donut_ratio: 50,
    donut_center_total: true,
    legend: { show: true, position: "left" },
    labels: { show: true, formatter: "value" }
  },
  data: {
    series: [{
      id: "p1", name: "Sales", type: "pie",
      values: [
        ["Coffee", 89250], ["Tea", 69740], ["Bakery", 23210],
        ["Drinking Chocolate", 17460], ["Flavours", 10510],
        ["Coffee beans", 1830], ["Loose Tea", 1210],
        ["Branded", 747], ["Packaged Chocolate", 510]
      ]
    }]
  }
};
const opt = adapter.buildOption(donutModel, 300, 300, null);
return {
  radius: opt.series[0].radius,
  legendType: opt.legend.type,
  legendOrient: opt.legend.orient,
  hasGraphic: Array.isArray(opt.graphic) && opt.graphic.length > 0
};
""")
        inner, outer = res["radius"]
        self.assertIsInstance(inner, (int, float))
        self.assertIsInstance(outer, (int, float))
        self.assertGreater(outer, inner)
        self.assertGreaterEqual(outer - inner, 15)
        self.assertEqual(res["legendType"], "scroll")
        self.assertEqual(res["legendOrient"], "horizontal")
        self.assertTrue(res["hasGraphic"])

    def test_print_css_preserves_multicolumn_layout_and_refits_synchronously(self):
        exp_src = (REPO_ROOT / "backend/modules/echarts_export.py").read_text(encoding="utf-8")
        rep_src = (REPO_ROOT / "desktop/widgets/report_exporter.py").read_text(encoding="utf-8")
        self.assertIn("-webkit-print-color-adjust:exact;print-color-adjust:exact", exp_src)
        self.assertNotIn(".tile{position:relative !important;left:auto !important;top:auto !important;"
    "width:100% !important", exp_src)
        self.assertIn("beforeprint", exp_src)
        self.assertIn("LytrizeEChartsAdapter.buildOption", exp_src)
        self.assertIn("LytrizeEChartsAdapter.buildOption", rep_src)
        self.assertIn("data-min-height", rep_src)


class TestResponsivePolishR31(unittest.TestCase):
    """Patch r31: X-axis auto-tilt (30/45/60), phantom bar legend gap fix, vertical scroll pager."""

    def _run_adapter_node(self, js_snippet: str) -> dict:
        import json
        import subprocess
        adapter_path = str((REPO_ROOT / "backend/assets/echarts/lytrize_adapter.js").resolve())
        script = f"""
global.window = global;
require({json.dumps(adapter_path)});
const adapter = global.LytrizeEChartsAdapter;
const result = (() => {{
{js_snippet}
}})();
process.stdout.write(JSON.stringify(result));
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        return json.loads(proc.stdout)

    def test_progressive_xaxis_auto_tilt_and_horizontal_bar_tilt(self):
        res = self._run_adapter_node("""
const months6 = ["January","February","March","April","May","June"];
const m6 = {
  schema_version: 1, kind: "chart", chart_type: "time_series", title: "6 Months",
  display: { legend: { show: false } },
  data: { series: [{ id: "s1", name: "Sales", type: "line", values: months6.map((m, i) => [m, (i+1)*100]) }] }
};
const wide = adapter.buildOption(m6, 650, 300, null);
const med = adapter.buildOption(m6, 360, 260, null);
const tight = adapter.buildOption(m6, 260, 220, null);
const dense30 = {
  schema_version: 1, kind: "chart", chart_type: "categorical", title: "30 Products",
  display: { legend: { show: false } },
  data: { series: [{ id: "s1", name: "Sales", type: "bar",
    values: Array.from({length: 30}, (_, i) => ["Product " + (i+1), (i+1)*10]) }] }
};
const extreme = adapter.buildOption(dense30, 280, 220, null);
const hbar = {
  schema_version: 1, kind: "chart", chart_type: "categorical", title: "dsdsdsd",
  display: { orientation: "horizontal", legend: { show: true, position: "top center" } },
  data: { series: [{ id: "s1", name: "unit_price", type: "bar",
    values: [["Flavours", 1.5], ["Tea", 1.4], ["Coffee", 1.3], ["Bakery", 1.1]] }] }
};
const hbarNarrow = adapter.buildOption(hbar, 260, 240, null);
return {
  wideRot: wide.xAxis.axisLabel.rotate,
  medRot: med.xAxis.axisLabel.rotate,
  medInterval: med.xAxis.axisLabel.interval,
  tightRot: tight.xAxis.axisLabel.rotate,
  extremeRot: extreme.xAxis.axisLabel.rotate,
  extremeInterval: extreme.xAxis.axisLabel.interval,
  hbarRot: hbarNarrow.xAxis.axisLabel.rotate,
  hbarLegendShow: hbarNarrow.legend.show,
  hbarGridTop: hbarNarrow.grid.top
};
""")
        self.assertEqual(res["wideRot"], 0)
        self.assertIn(res["medRot"], (30, 45))
        self.assertEqual(res["medInterval"], 0)  # All 6 months shown via tilt!
        self.assertIn(res["tightRot"], (45, 60))
        self.assertEqual(res["extremeRot"], 60)
        self.assertGreaterEqual(res["extremeInterval"], 1)  # Only skips when even 60 deg would collide
        # Horizontal bar: numeric X-axis tilts on narrow card AND no phantom top legend gap
        self.assertIn(res["hbarRot"], (30, 45))
        self.assertFalse(res["hbarLegendShow"])
        self.assertLessEqual(res["hbarGridTop"], 40)

    def test_vertical_side_legend_uses_scroll_arrow_pager_when_overflowing(self):
        res = self._run_adapter_node("""
const donutModel = {
  schema_version: 1, kind: "chart", chart_type: "pie_chart", title: "dsdsddsd",
  display: {
    donut: true, donut_ratio: 48, donut_center_total: true,
    legend: { show: true, position: "left" },
    labels: { show: true, formatter: "value" }
  },
  data: { series: [{ id: "p1", name: "Sales", type: "pie", values: [
    ["Coffee", 89250], ["Tea", 69740], ["Bakery", 23210], ["Drinking Chocolate", 17460],
    ["Flavours", 10510], ["Coffee beans", 1830], ["Loose Tea", 1210],
    ["Branded", 747], ["Packaged Chocolate", 510]
  ] }] }
};
// 380x230 keeps side legend on left (width >= 340) while 9 items overflow height -> must scroll!
const opt = adapter.buildOption(donutModel, 380, 230, null);
return {
  legendType: opt.legend.type,
  legendOrient: opt.legend.orient,
  innerR: opt.series[0].radius[0],
  outerR: opt.series[0].radius[1]
};
""")
        self.assertEqual(res["legendOrient"], "vertical")
        self.assertEqual(res["legendType"], "scroll")
        self.assertGreater(res["outerR"], res["innerR"])

    def test_editor_hover_toolbar_fades_at_rest_to_keep_titles_readable(self):
        ed_src = (REPO_ROOT / "backend/modules/report_editor.py").read_text(encoding="utf-8")
        self.assertIn(".ly-editing .tile:hover .ly-bar", ed_src)
        self.assertIn("opacity: 1;", ed_src)


class TestCardContainerResponsiveR32(unittest.TestCase):
    """Patch r32: Container-query responsive squeeze rules for KPI, Slicer, Title, Story & Timestamp cards."""

    def test_card_responsive_css_contract_and_html_injection(self):
        exp_src = (REPO_ROOT / "backend/modules/echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("_CARD_RESPONSIVE_CSS", exp_src)
        self.assertIn("container-type:size", exp_src)
        # Single-select dropdown suppresses phantom scrollbar
        self.assertIn(".slicer-body:has(> .slicer-select:not([multiple])){overflow:hidden;align-items:center}", exp_src)
        # Progressive KPI sparkline compression & ultra-short hiding
        self.assertIn("@container (max-height:112px),(max-width:210px)", exp_src)
        self.assertIn("@container (max-height:88px)", exp_src)
        self.assertIn("@container (max-height:70px){", exp_src)
        self.assertIn(".kpi-sparkline{display:none !important}", exp_src)
        # Slim slicer bar switches to inline horizontal layout
        self.assertIn("@container (max-height:58px) and (min-width:150px)", exp_src)
        self.assertIn("flex-direction:row !important", exp_src)
        # Injected into exported HTML template
        self.assertIn("<style>{_CARD_RESPONSIVE_CSS}</style>", exp_src)


class TestAuditPhase1HardeningR35(unittest.TestCase):
    """Patch r35: Clean-checkout cloud credentials fallback, temporal slicer guard & doc/spec hygiene."""

    def test_cloud_connectors_fallback_imports_and_reads_env(self):
        import os
        from services.cloud_connectors import _credentials_fallback as fb
        from services.cloud_connectors import gdrive_provider, msgraph_provider

        self.assertIsNotNone(gdrive_provider.GoogleDriveProvider)
        self.assertIsNotNone(msgraph_provider.MSGraphProvider)
        prev = {
            k: os.environ.get(k)
            for k in ("LYTRIZE_GOOGLE_CLIENT_ID", "LYTRIZE_GOOGLE_PICKER_API_KEY", "LYTRIZE_MS_CLIENT_ID")
        }
        try:
            os.environ["LYTRIZE_GOOGLE_CLIENT_ID"] = "1234567890-abc.apps.googleusercontent.com"
            os.environ["LYTRIZE_GOOGLE_PICKER_API_KEY"] = "picker-key-test"
            os.environ["LYTRIZE_MS_CLIENT_ID"] = "ms-client-test"
            self.assertEqual(fb.get_google_app_id(), "1234567890")
            self.assertTrue(fb.is_google_configured())
            self.assertTrue(fb.is_microsoft_configured())
        finally:
            for k, v in prev.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_dashboard_slicer_bounds_uses_is_temporal(self):
        dash_src = (REPO_ROOT / "desktop/pages/dashboard_page.py").read_text(encoding="utf-8")
        self.assertNotIn("if dtype in (pl.Date, pl.Datetime):", dash_src)
        self.assertIn("dtype.is_temporal()", dash_src)

    def test_developer_guide_and_rpm_spec_hygiene(self):
        dev_guide = (REPO_ROOT / "docs/DEVELOPER_GUIDE.md").read_text(encoding="utf-8")
        self.assertNotIn("desktop/main.py", dev_guide)
        self.assertIn("desktop/app.py", dev_guide)
        self.assertIn("Lytrize.spec", dev_guide)
        self.assertTrue((REPO_ROOT / "rpm_packaging/lytrize.spec").is_file())
        self.assertFalse((REPO_ROOT / "packaging/rpm/lytrize.spec").exists())


class TestAuditPhase2ResponsivenessAndCIR36(unittest.TestCase):
    """Patch r36: Async model-table loading, cached slicer bounds/options, and GitHub Actions CI."""

    def test_combine_dialog_loads_new_model_tables_off_main_thread(self):
        src = (REPO_ROOT / "desktop/widgets/combine_dialog.py").read_text(encoding="utf-8")
        self.assertIn("class _ModelTableLoadWorker(QThread):", src)
        self.assertIn("self._preloaded_frames", src)
        self.assertIn("self._start_model_table_load(pending)", src)
        self.assertIn("worker.finished.connect(worker.deleteLater)", src)

    def test_dashboard_page_caches_slicer_bounds_and_uses_lru_distinct_values(self):
        src = (REPO_ROOT / "desktop/pages/dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("_slicer_bounds_cache", src)
        self.assertIn("b = numeric_bounds(dataset, col)", src)
        self.assertNotIn("numeric_bounds(dataset.frame.select(pl.col(col)).collect(), col)", src)
        self.assertIn("candidates = distinct_values(dataset, col_name, limit=500)", src)

    def test_github_actions_ci_workflow_exists_and_runs_suite(self):
        ci_path = REPO_ROOT / ".github/workflows/ci.yml"
        self.assertTrue(ci_path.is_file())
        ci_txt = ci_path.read_text(encoding="utf-8")
        self.assertIn("python3 -m compileall -q backend desktop plugins tests", ci_txt)
        self.assertIn("node --check backend/assets/echarts/lytrize_adapter.js", ci_txt)
        self.assertTrue(
            "pytest tests/" in ci_txt
            or "tests/test_packaging_and_contracts.py tests/test_full_audit_hardening_r27.py" in ci_txt
        )


class TestAuditPhase3ModularizationAndPlatformScopeR37(unittest.TestCase):
    """Patch r37: Windows/Linux-only docs (macOS omitted) and modular extraction of map service & page tab bar."""

    def test_docs_and_readme_omit_macos_completely(self):
        import re
        pattern = re.compile(r"\bmac\s*os\b|\.dmg\b|apple\s+silicon", re.IGNORECASE)
        targets = [REPO_ROOT / "README.md"] + [
            p for p in (REPO_ROOT / "docs").rglob("*")
            if p.is_file() and p.suffix.lower() in {".md", ".html", ".css", ".js", ".txt"}
        ]
        offenders = []
        for path in targets:
            text = path.read_text(encoding="utf-8", errors="ignore")
            if pattern.search(text):
                offenders.append(str(path.relative_to(REPO_ROOT)))
        self.assertEqual(offenders, [], f"Unexpected macOS references found in: {offenders}")

    def test_polars_map_chart_service_extraction_and_reexports(self):
        map_path = REPO_ROOT / "backend" / "services" / "polars_map_chart_service.py"
        pcs_path = REPO_ROOT / "backend" / "services" / "polars_chart_service.py"
        self.assertTrue(map_path.is_file())
        map_src = map_path.read_text(encoding="utf-8")
        pcs_src = pcs_path.read_text(encoding="utf-8")
        expected_exports = (
            "_natural_earth_lookup",
            "_resolve_place_lookup",
            "_geo_norm",
            "_map_binary_flag",
            "_map_agg_expr",
            "build_choropleth_chart",
            "_haversine_km",
            "_build_extended_geo_layer",
            "build_map_plot_chart",
        )
        for fn_name in expected_exports:
            self.assertIn(f"def {fn_name}(", map_src)
            self.assertIn(fn_name, pcs_src)
        self.assertIn("from services.polars_map_chart_service import (", pcs_src)
        self.assertLess(len(pcs_src.splitlines()), 4500)

    def test_page_tab_bar_extraction_and_dashboard_import(self):
        tab_path = REPO_ROOT / "desktop" / "widgets" / "page_tab_bar.py"
        dash_path = REPO_ROOT / "desktop" / "pages" / "dashboard_page.py"
        self.assertTrue(tab_path.is_file())
        tab_src = tab_path.read_text(encoding="utf-8")
        dash_src = dash_path.read_text(encoding="utf-8")
        self.assertIn("class _ResizableTabButton(", tab_src)
        self.assertIn("class _PageTabBar(", tab_src)
        self.assertIn("from desktop.widgets.page_tab_bar import _ResizableTabButton, _PageTabBar", dash_src)
        self.assertNotIn("class _ResizableTabButton(", dash_src)
        self.assertNotIn("class _PageTabBar(", dash_src)


class TestDerivedTablesAndDataTableVisualR38(unittest.TestCase):
    """Patch r38: Power BI-style Derived Tables + Data Table visual + custom icon."""

    def test_data_table_icon_asset_and_registry(self):
        icon_file = REPO_ROOT / "backend" / "assets" / "Icons" / "Visual Lab" / "Data Table.png"
        self.assertTrue(icon_file.is_file(), "Data Table.png missing from Visual Lab icons")
        self.assertGreater(icon_file.stat().st_size, 1024)
        reg_src = (REPO_ROOT / "desktop" / "widgets" / "icon_registry.py").read_text(encoding="utf-8")
        self.assertIn('"analysis.data_table": "Visual Lab/Data Table.png"', reg_src)
        self.assertIn('"data_table": "analysis.data_table"', reg_src)
        inv_src = (REPO_ROOT / "docs" / "ICON_INVENTORY.md").read_text(encoding="utf-8")
        self.assertIn("Visual Lab/Data Table.png", inv_src)

    def test_derived_table_recipe_validation_and_readonly_sql_guard(self):
        dts = _load_module("derived_table_service_r38", "backend/services/derived_table_service.py")
        # Valid summarize recipe
        rec = dts.validate_derived_recipe({
            "mode": "summarize",
            "source_table": "historical_weather_data",
            "group_by": ["city"],
            "aggregations": [{"name": "avg_solar", "column": "shortwave_radiation_sum_mj_m2", "agg": "avg"}],
        })
        self.assertEqual(rec["mode"], "summarize")

        # Valid read-only SQL
        self.assertIn("SELECT", dts.validate_readonly_sql("SELECT city, AVG(mean_temp_c) FROM weather GROUP BY city;"))
        self.assertIn("WITH", dts.validate_readonly_sql("WITH cte AS (SELECT * FROM weather) SELECT * FROM cte"))

        # Rejected write/DDL/multi-statement SQL
        for bad_sql in (
            "DROP TABLE weather",
            "DELETE FROM weather WHERE city = 'Oslo'",
            "INSERT INTO weather VALUES (1)",
            "SELECT * FROM weather; DROP TABLE weather",
            "PRAGMA table_info(weather)",
        ):
            with self.assertRaises(ValueError):
                dts.validate_readonly_sql(bad_sql)

    def test_topological_derived_order_and_cycle_detection(self):
        dts = _load_module("derived_table_service_topo_r38", "backend/services/derived_table_service.py")

        class _FakeMeta:
            def __init__(self, is_derived=False, recipe=None):
                self.is_derived = is_derived
                self.derivation_recipe = recipe or {}

        class _FakeModel:
            def __init__(self, tables):
                self.tables = tables

        # Acyclic chain: raw -> step1 -> step2
        m_ok = _FakeModel({
            "raw": _FakeMeta(False),
            "step2": _FakeMeta(True, {"mode": "filter_project", "source_table": "step1"}),
            "step1": _FakeMeta(True, {"mode": "summarize", "source_table": "raw"}),
        })
        self.assertEqual(dts.topological_derived_order(m_ok), ["step1", "step2"])

        # Cycle: a -> b -> a
        m_cyc = _FakeModel({
            "a": _FakeMeta(True, {"mode": "summarize", "source_table": "b"}),
            "b": _FakeMeta(True, {"mode": "summarize", "source_table": "a"}),
        })
        with self.assertRaises(ValueError):
            dts.topological_derived_order(m_cyc)

        # Self-cycle: a -> a
        m_self = _FakeModel({
            "a": _FakeMeta(True, {"mode": "summarize", "source_table": "a"}),
        })
        with self.assertRaises(ValueError):
            dts.topological_derived_order(m_self)

    def test_model_table_derived_serialization_and_wiring(self):
        rm_src = (REPO_ROOT / "backend" / "services" / "relationship_model.py").read_text(encoding="utf-8")
        self.assertIn("is_derived: bool = False", rm_src)
        self.assertIn("derivation_recipe: Dict[str, Any] = field(default_factory=dict)", rm_src)

        ref_src = (REPO_ROOT / "backend" / "services" / "session_refresh_service.py").read_text(encoding="utf-8")
        self.assertIn("recompute_derived_tables(model)", ref_src)

        as_src = (REPO_ROOT / "backend" / "services" / "analysis_service.py").read_text(encoding="utf-8")
        self.assertIn('"id": "data_table"', as_src)
        self.assertIn('"data_table": "build_data_table_chart"', as_src)

        pcs_src = (REPO_ROOT / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn("def build_data_table_chart(", pcs_src)

        init_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("_REGISTRY['data_table'] = DataTableSettings", init_src)
        self.assertTrue((REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "data_table.py").is_file())
        self.assertTrue((REPO_ROOT / "desktop" / "widgets" / "new_table_dialog.py").is_file())

        up_src = (REPO_ROOT / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        self.assertIn('self.btn_new_table = QPushButton("New Table")', up_src)
        self.assertIn("def _on_new_table(self)", up_src)
        self.assertIn("def _on_edit_derived_table(self)", up_src)

    def test_end_to_end_eu_energy_insights_derived_table_polars(self):
        try:
            import polars as pl
        except ImportError:
            self.skipTest("Polars not installed in lightweight test environment")
        csv_path = REPO_ROOT / "tests" / "fixtures" / "historical_weather_data.csv"
        if not csv_path.is_file():
            self.skipTest("historical_weather_data.csv fixture missing")
        from services.derived_table_service import (
            apply_derived_table,
            promote_single_table_to_model,
            recompute_derived_tables,
        )
        from services.polars_chart_service import build_data_table_chart
        from services.polars_engine import PolarsDataset

        raw_df = pl.read_csv(csv_path)
        model = promote_single_table_to_model(raw_df, table_name="historical_weather_data")
        recipe = {
            "mode": "summarize",
            "source_table": "historical_weather_data",
            "filters": [
                {"column": "city", "op": "in", "value": ["Athens", "Berlin", "London", "Madrid", "Oslo", "Paris", "Rome", "Warsaw"]},
            ],
            "group_by": ["city"],
            "aggregations": [
                {"name": "avg_solar", "column": "shortwave_radiation_sum_mj_m2", "agg": "avg"},
                {"name": "avg_wind", "column": "mean_wind_speed_10m_kmh", "agg": "avg"},
                {"name": "doldrums_pct", "column": "", "agg": "pct_if", "condition": "AND(shortwave_radiation_sum_mj_m2 < 5, mean_wind_speed_10m_kmh < 8)"},
            ],
            "post_columns": [
                {"name": "Generation Capacity Score", "formula": "ROUND(CLAMP(MIN_MAX_SCALE(avg_solar, 40, 90) * 0.7 + MIN_MAX_SCALE(avg_wind, 40, 90) * 0.3, 0, 100), 2)"},
                {"name": "Reliability Score", "formula": "ROUND(CLAMP(100 - doldrums_pct * 2.0, 0, 100), 2)"},
                {"name": "Investment Viability Score", "formula": "IF(AND([Generation Capacity Score] >= 70, [Reliability Score] >= 85), 'High Viability', 'Moderate Viability')"},
            ],
            "output_columns": ["city", "Generation Capacity Score", "Reliability Score", "Investment Viability Score"],
            "sort_by": "city",
            "sort_desc": False,
        }
        meta, out_df, rel = apply_derived_table(model, "EU_Energy_Insights", recipe, role="dim", auto_link=True)
        self.assertTrue(meta.is_derived)
        self.assertEqual(out_df.height, 8)
        self.assertEqual(
            out_df.columns,
            ["city", "Generation Capacity Score", "Reliability Score", "Investment Viability Score"],
        )
        self.assertIsNotNone(rel)
        self.assertEqual(recompute_derived_tables(model), ["EU_Energy_Insights"])
        ds = PolarsDataset.from_polars(out_df)
        chart = build_data_table_chart(ds, {"columns": out_df.columns, "sort_col": "city"})
        self.assertIsNotNone(chart)
        self.assertEqual(chart["chart_type"], "data_table")
        self.assertEqual(len(chart["data"]["series"][0]["values"]), 8)


class TestCrossModuleImportsAndDataTableContractR39(unittest.TestCase):
    """Patch r39: Verify cross-module imports in analysis_settings & new_table_dialog + DataTableSettings contract."""

    def test_data_table_settings_imports_and_base_contract(self):
        src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "data_table.py").read_text(encoding="utf-8")
        self.assertIn("from .statistical import NONE_SENTINEL", src)
        self.assertNotIn("self._set_generate(", src)
        self.assertIn("def collect_values(self)", src)
        self.assertIn("def prefill(self, values:", src)
        self.assertIn("self._mark_dirty(emit=True)", src)

    def test_new_table_dialog_uses_real_dataframe_model(self):
        src = (REPO_ROOT / "desktop" / "widgets" / "new_table_dialog.py").read_text(encoding="utf-8")
        self.assertIn("from desktop.widgets.dataframe_model import DataFrameModel", src)
        self.assertNotIn("DataFrameTableModel", src)


class TestDerivedTableFilterValuePickerR40(unittest.TestCase):
    """Patch r40: Searchable unique-values picker in NewTableDialog filter rows."""

    def test_new_table_dialog_has_unique_values_picker_and_auto_in_upgrade(self):
        src = (REPO_ROOT / "desktop" / "widgets" / "new_table_dialog.py").read_text(encoding="utf-8")
        self.assertIn("class _UniqueValuesPickerDialog(QDialog):", src)
        self.assertIn("class _FilterValueCell(QWidget):", src)
        self.assertIn("def _unique_values_for(", src)
        self.assertIn("def _open_value_picker(", src)
        self.assertIn('cb_op.setCurrentText("in")', src)


class TestBracketColumnFormulaSyntaxR41(unittest.TestCase):
    """Patch r41: Standalone [Column Name] references in expression_engine.formula_to_node."""

    def test_standalone_bracket_columns_parse_without_list_error(self):
        # Load formula_to_node cleanly even in Polars-less environments by stubbing polars if absent
        import sys, types
        added_stub = False
        if "polars" not in sys.modules:
            try:
                import polars  # noqa: F401
            except ImportError:
                _stub = types.ModuleType("polars")
                _stub.__getattr__ = lambda _n: object()
                sys.modules["polars"] = _stub
                added_stub = True
        try:
            ee = _load_module("expression_engine_r41", "backend/services/expression_engine.py")
            cols = ["city", "avg_solar", "avg_wind", "doldrums_pct",
                    "Generation Capacity Score", "Reliability Score", "__ly_macro_0"]
            node = ee.formula_to_node(
                'IF(AND([Generation Capacity Score] >= 70, [Reliability Score] >= 85), "🟢 High Viability", "🟡 Moderate Viability")',
                cols,
            )
            self.assertEqual(node["op"], "conditional")
            # Ensure bracketed text inside string literals is untouched
            node2 = ee.formula_to_node(
                'IF([Reliability Score] >= 85, "[High]", "[Mod]")',
                cols,
            )
            self.assertEqual(node2["branches"][0]["then"]["value"], "[High]")
            # Ensure macro temp identifier also parses cleanly
            node3 = ee.formula_to_node("ROUND(CLAMP(__ly_macro_0 * 0.7 + 10, 0, 100), 2)", cols)
            self.assertEqual(node3["op"], "math_func")
        finally:
            if added_stub:
                sys.modules.pop("polars", None)


class TestDerivedTableAutoLinkRelationshipContractR42(unittest.TestCase):
    """Patch r42: Verify derived_table_service uses real Relationship(from_col, to_col, cardinality='N:1')."""

    def test_derived_table_service_relationship_kwargs_match_dataclass(self):
        dts_src = (REPO_ROOT / "backend" / "services" / "derived_table_service.py").read_text(encoding="utf-8")
        self.assertNotIn("from_column", dts_src)
        self.assertNotIn("to_column", dts_src)
        self.assertNotIn("cross_filter=", dts_src)
        self.assertIn("from_col=cand_col", dts_src)
        self.assertIn("to_col=cand_col", dts_src)
        self.assertIn('cardinality="N:1"', dts_src)


class TestProductionHardeningR47(unittest.TestCase):
    """Patch r47: Single-page-fit PDF/PNG export, HTML export advisories, and file-format forward/backward compatibility."""

    def test_single_page_fit_pdf_and_png_exporter_contracts(self):
        re_mod = _load_module("report_exporter_r47", "desktop/widgets/report_exporter.py")
        js_land = re_mod.build_pre_print_fit_js("Landscape")
        js_port = re_mod.build_pre_print_fit_js("Portrait")
        self.assertIn("1035", js_land)
        self.assertIn("706", js_land)
        self.assertIn("706", js_port)
        self.assertIn("1035", js_port)
        self.assertIn("zoom", js_land)
        self.assertIn("breakInside", js_land)
        self.assertTrue(hasattr(re_mod, "OffscreenPngExporter"))
        self.assertTrue(hasattr(re_mod, "PRE_PRINT_REVEAL_JS"))

        ee_src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("page-break-inside:avoid;", ee_src)
        self.assertIn("break-inside:avoid;page-break-after:always", ee_src)

        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("OffscreenPngExporter", dp_src)
        self.assertIn("_html_export_advisories", dp_src)
        self.assertIn("250_000", dp_src)
        self.assertIn("USERELATIONSHIP(", dp_src)
        self.assertIn("_page{idx}_{slug}.png", dp_src)

    def test_blueprint_v2_derived_tables_and_migration(self):
        import types
        bp = _load_module("blueprint_service_r47", "backend/services/blueprint_service.py")
        self.assertEqual(bp.BLUEPRINT_SCHEMA_VERSION, 2)

        # Verify _extract_model_meta serializes derived_tables
        fake_entry = types.SimpleNamespace(
            role="fact",
            is_date_table=False,
            date_column="",
            sort_by={},
            is_derived=True,
            derivation_recipe={"mode": "group_aggregate", "source_table": "Sales"},
        )
        fake_dm = types.SimpleNamespace(
            default_table="Scorecard",
            tables={"Scorecard": fake_entry},
            relationships=[],
        )
        meta = bp._extract_model_meta(fake_dm)
        self.assertIn("derived_tables", meta)
        self.assertIn("Scorecard", meta["derived_tables"])
        self.assertEqual(meta["derived_tables"]["Scorecard"]["derivation_recipe"]["mode"], "group_aggregate")

        # Verify v1 -> v2 migration
        v1 = {
            "format": bp.BLUEPRINT_FORMAT,
            "name": "Legacy",
            "data_model_meta": {"default_table": "Sales", "relationships": []},
        }
        migrated = bp.migrate_blueprint(v1)
        self.assertEqual(migrated["schema_version"], 2)
        self.assertEqual(migrated["data_model_meta"]["derived_tables"], {})

        # Verify future version gives clear upgrade prompt
        with self.assertRaises(ValueError) as ctx:
            bp.migrate_blueprint({"format": bp.BLUEPRINT_FORMAT, "schema_version": 99})
        self.assertIn("newer version of Lytrize", str(ctx.exception))

    def test_backup_manifest_v1_to_v2_and_future_version_prompt(self):
        import ast
        src = (REPO_ROOT / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        ns = {"_BACKUP_FORMAT": "lytrize-backup", "_BACKUP_VERSION": 2, "Any": object}
        fn_node = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_migrate_backup_manifest"
        )
        mod = ast.Module(body=[fn_node], type_ignores=[])
        exec(compile(mod, "profile_page.py", "exec"), ns)
        migrate = ns["_migrate_backup_manifest"]

        v1 = {"format": "lytrize-backup", "version": 1, "sessions": []}
        out = migrate(v1)
        self.assertEqual(out["version"], 2)
        self.assertEqual(out["assets"], [])

        with self.assertRaises(ValueError) as ctx:
            migrate({"format": "lytrize-backup", "version": 99, "sessions": []})
        self.assertIn("newer version of Lytrize", str(ctx.exception))

    def test_chart_and_board_model_migration_hooks(self):
        cm = _load_module("chart_model_r47", "backend/modules/chart_model.py")
        bm = _load_module("board_model_r47", "backend/modules/board_model.py")

        sample_chart = cm.make_chart_model(
            uid="c1", chart_type="bar", title="Sales", data={"dimensions": [], "series": []}
        )
        self.assertEqual(cm.migrate_chart_model(sample_chart)["schema_version"], cm.CHART_MODEL_VERSION)
        with self.assertRaises(cm.ChartModelError) as ctx:
            cm.validate_chart_model({**sample_chart, "schema_version": 99})
        self.assertIn("newer version of Lytrize", str(ctx.exception))

        sample_board = bm.make_board([])
        self.assertEqual(bm.migrate_board_model(sample_board)["version"], bm.BOARD_VERSION)
        with self.assertRaises(bm.BoardModelError) as ctx2:
            bm.validate_board({**sample_board, "version": 99})
        self.assertIn("newer version of Lytrize", str(ctx2.exception))

    def test_pipeline_unknown_future_step_handling(self):
        import json as _json
        import sys, types
        added_stub = False
        if "polars" not in sys.modules:
            try:
                import polars  # noqa: F401
            except ImportError:
                _stub = types.ModuleType("polars")
                _stub.__getattr__ = lambda _n: object()
                sys.modules["polars"] = _stub
                added_stub = True
        try:
            ps = _load_module("pipeline_service_r47", "backend/services/pipeline_service.py")
            pipe = ps.TransformationPipeline()
            future_recipe = _json.dumps({
                "format": "lytrize_recipe_v1",
                "schema_version": 99,
                "steps": [
                    {"step_type": "rename_column", "label": "Rename", "params": {"old": "a", "new": "b"}},
                    {"step_type": "quantum_future_op", "label": "Future Op", "params": {}},
                ],
            })
            steps_skipped = pipe.load_json(future_recipe, skip_unknown=True)
            self.assertEqual(len(steps_skipped), 1)
            self.assertEqual(steps_skipped[0].step_type, "rename_column")
            self.assertTrue(any("newer Lytrize version" in w for w in pipe.last_import_warnings))
            self.assertTrue(any("quantum_future_op" in w for w in pipe.last_import_warnings))

            # execute_pipeline_step with skip_unknown=True returns df unchanged
            sentinel_df = object()
            unknown_step = ps.PipelineStep(id="s_fut", step_type="quantum_future_op", label="Future")
            self.assertIs(ps.execute_pipeline_step(sentinel_df, unknown_step, skip_unknown=True), sentinel_df)
            with self.assertRaises(ValueError):
                ps.execute_pipeline_step(sentinel_df, unknown_step, skip_unknown=False)
        finally:
            if added_stub:
                sys.modules.pop("polars", None)


class TestRadialGaugeDataDetectionFixR48(unittest.TestCase):
    """Patch r48: Fix radial_gauge chart_type dispatch and prefill() default preservation."""

    def test_radial_gauge_dispatch_and_prefill_defaults(self):
        as_src = (REPO_ROOT / "backend" / "services" / "analysis_service.py").read_text(encoding="utf-8")
        self.assertIn('"waterfall", "funnel", "radial_gauge"}:', as_src)

        adv_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "advanced.py").read_text(encoding="utf-8")
        self.assertIn("defaults_by_key = {k: dflt for k, _choices, dflt in self._choices()}", adv_src)

        cc_src = (REPO_ROOT / "desktop" / "widgets" / "chart_card.py").read_text(encoding="utf-8")
        self.assertIn('"radial_gauge": "Radial Gauge"', cc_src)

        self.assertIn('"target_mode"', adv_src)
        self.assertIn('"target_value"', adv_src)
        self.assertIn('"target_agg"', adv_src)
        self.assertIn("_sync_radial_target_controls", adv_src)

        pcs_src = (REPO_ROOT / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn('target_mode in {"manual", "manual number", ""}', pcs_src)
        self.assertIn('target_mode in {"column", "column aggregation", ""}', pcs_src)

    def test_radial_gauge_live_filter_manual_and_column_agg_targets(self):
        import json as _json, subprocess
        lf_path = REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_live_filter.js"
        script = f"""
        const fs = require('fs');
        const vm = require('vm');
        const ctx = {{ window: {{}}, console }};
        ctx.self = ctx;
        vm.createContext(ctx);
        vm.runInContext(fs.readFileSync({_json.dumps(str(lf_path))}, 'utf8'), ctx);
        const LF = ctx.LytrizeLiveFilter;
        const payload = {{
          columns: ['Region', 'Score', 'Goal', 'CustomerID'],
          rows: [
            ['North', 'North', 'South'],
            [70, 90, 60],
            [80, 100, 75],
            ['C1', 'C2', 'C1'],
          ],
          total_rows: 3,
        }};
        // 1. Manual target
        const mManual = {{
          uid: 'g1', chart_type: 'radial_gauge', title: 'Gauge',
          recipe: {{ config: {{ value_col: 'Score', agg: 'mean', target_mode: 'Manual number', target_value: '95' }} }},
          data: {{ dimensions: [], series: [{{ id: 'Score', name: 'Avg(Score)', type: 'gauge', values: [['Avg(Score)', 73.33]] }}],
                   gauge: {{ value: 73.33, min: 0, max: 100, target: 95 }} }},
          display: {{}},
        }};
        const rManual = LF.rebuildModel(mManual, payload, [0, 1]);
        // 2. Column aggregation target (distinct count on text column CustomerID)
        const mCol = {{
          uid: 'g2', chart_type: 'radial_gauge', title: 'Gauge',
          recipe: {{ config: {{ value_col: 'Score', agg: 'sum', target_mode: 'Column aggregation', target_col: 'CustomerID', target_agg: 'nunique' }} }},
          data: {{ dimensions: [], series: [{{ id: 'Score', name: 'Sum(Score)', type: 'gauge', values: [['Sum(Score)', 220]] }}],
                   gauge: {{ value: 220, min: 0, max: 300, target: 2 }} }},
          display: {{}},
        }};
        const rCol = LF.rebuildModel(mCol, payload, [0, 1]);
        console.log(JSON.stringify({{
          manualVal: rManual.data.gauge.value,
          manualTgt: rManual.data.gauge.target,
          colVal: rCol.data.gauge.value,
          colTgt: rCol.data.gauge.target,
        }}));
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        out = _json.loads(proc.stdout.strip())
        self.assertAlmostEqual(out["manualVal"], 80.0, places=3)
        self.assertAlmostEqual(out["manualTgt"], 95.0, places=3)
        self.assertAlmostEqual(out["colVal"], 160.0, places=3)
        self.assertAlmostEqual(out["colTgt"], 2.0, places=3)


class TestDatabasePluginsAndWindowsCompatR49(unittest.TestCase):
    """Regression suite for r49: bundled plugin loading, dialog UX, and Windows compatibility."""

    def test_bundled_plugins_load_cleanly_while_external_world_writable_is_rejected(self):
        import os
        import stat
        import tempfile
        from services import connector_plugins as cp

        res = cp.load_connector_plugins()
        self.assertEqual(res.failures, [], f"Bundled plugins failed to load: {res.failures}")
        kinds = set(res.kinds)
        self.assertIn("duckdb", kinds)
        self.assertIn("postgres", kinds)

        # External world-writable directory must still be strictly rejected on POSIX
        if os.name == "posix":
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                plugin_file = tmp_dir / "ext_dummy.py"
                plugin_file.write_text("# dummy\n", encoding="utf-8")
                os.chmod(tmp_dir, 0o777)
                try:
                    with self.assertRaises(PermissionError):
                        cp._check_plugin_permissions(plugin_file)
                finally:
                    os.chmod(tmp_dir, 0o700)

    def test_driver_status_human_friendly_for_builtin_connectors(self):
        from services import connector_plugins as cp

        spec = cp.ConnectorSpec(
            kind="sql",
            display_name="Other SQL (URI)",
            uri_template="sqlite:///{host}",
            driver_modules=(),
            factory=lambda **kw: None,
        )
        status = cp.driver_status(spec)
        self.assertIn("Built-in reader", status)
        self.assertNotIn("managed by the connector itself", status)

    def test_sqlite_and_duckdb_windows_path_and_uri_handling(self):
        import importlib.util
        from services.data_source import SqlSource

        # Verify SqlSource._read uses Path.as_uri() instead of urllib.parse.quote()
        ds_src = (Path(__file__).resolve().parent.parent / "backend" / "services" / "data_source.py").read_text(encoding="utf-8")
        self.assertIn("sqlite_path.resolve().as_uri()", ds_src)
        self.assertIn('re.match(r"^/[A-Za-z]:", raw_path)', ds_src)

        # Load plugins/duckdb.py and verify Windows backslash + drive-letter handling
        spec = importlib.util.spec_from_file_location("test_duckdb_plugin_r49", Path(__file__).resolve().parent.parent / "plugins" / "duckdb.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        uri = mod._compose_duckdb_uri(
            host=r"C:\Users\Alice\analytics.duckdb",
            port=0, database="", user="", password="", sslmode="",
        )
        self.assertEqual(uri, "duckdb:///C:/Users/Alice/analytics.duckdb")

        # Leading slash before drive letter is stripped cleanly in _resolve_duckdb_path
        duck_src = (Path(__file__).resolve().parent.parent / "plugins" / "duckdb.py").read_text(encoding="utf-8")
        self.assertIn('re.match(r"^/[A-Za-z]:", target_str)', duck_src)

    def test_desktop_app_and_font_discovery_windows_hardening(self):
        app_src = (Path(__file__).resolve().parent.parent / "desktop" / "app.py").read_text(encoding="utf-8")
        self.assertIn("configure_gpu_environment()", app_src)
        gpu_src = (Path(__file__).resolve().parent.parent / "desktop" / "gpu_bootstrap.py").read_text(encoding="utf-8")
        self.assertIn('sys.platform.startswith("linux")', gpu_src)
        self.assertIn('sys.platform == "win32"', gpu_src)
        self.assertIn('SetCurrentProcessExplicitAppUserModelID', app_src)
        self.assertIn('conf_path.read_text(encoding="utf-8")', app_src)
        self.assertIn('conf_path.write_text(conf, encoding="utf-8")', app_src)

        cd_src = (Path(__file__).resolve().parent.parent / "backend" / "chart_display.py").read_text(encoding="utf-8")
        self.assertIn('if sys.platform == "win32":', cd_src)
        self.assertIn('QFontDatabase.families()', cd_src)

    def test_database_dialog_ui_browse_and_layout_guards(self):
        dlg_src = (Path(__file__).resolve().parent.parent / "desktop" / "widgets" / "database_dialog.py").read_text(encoding="utf-8")
        self.assertIn("QSizePolicy.Ignored, QSizePolicy.Maximum", dlg_src)
        self.assertIn("self.btn_browse = QPushButton", dlg_src)
        self.assertIn("def _on_browse_file", dlg_src)
        self.assertIn('self.btn_test.setProperty("kind", "secondary")', dlg_src)
        self.assertIn("is_file_db = is_sql or is_duckdb", dlg_src)


class TestDatabaseCrashAndGaugeOverlapR50(unittest.TestCase):
    """Regression suite for r50: non-importing driver_status & compact radial gauge title clearance."""

    def test_driver_status_never_imports_native_driver_modules(self):
        from unittest import mock
        from services import connector_plugins as cp

        spec = cp.ConnectorSpec(
            kind="duckdb",
            display_name="DuckDB (.duckdb file)",
            uri_template="duckdb:///{database}",
            driver_modules=("duckdb", "json"),
            factory=lambda **kw: None,
        )
        with mock.patch("importlib.import_module", side_effect=AssertionError("driver_status must not import_module")):
            status = cp.driver_status(spec)
        self.assertIn("json", status)

    def test_radial_gauge_compact_card_never_overlaps_top_title(self):
        import json as _json
        import subprocess

        adapter_path = Path(__file__).resolve().parent.parent / "backend" / "assets" / "echarts" / "lytrize_adapter.js"
        script = f"""
        const fs = require('fs');
        const vm = require('vm');
        const code = fs.readFileSync({adapter_path.as_posix()!r}, 'utf8');
        const sandbox = {{
          window: {{}},
          document: {{
            createElement: () => ({{ style: {{}}, getBoundingClientRect: () => ({{ width: 220, height: 140 }}) }})
          }},
          getComputedStyle: () => ({{ backgroundColor: 'rgb(255, 255, 255)' }}),
          console,
          Math, Number, String, Array, Object, Boolean, Date, RegExp, JSON, isFinite, isNaN, parseFloat, parseInt,
        }};
        sandbox.window = sandbox;
        vm.runInNewContext(code, sandbox);
        const adapter = sandbox.LytrizeEChartsAdapter || sandbox.window.LytrizeEChartsAdapter;
        const fakeRoot = {{ clientWidth: 220, clientHeight: 140, getBoundingClientRect: () => ({{ width: 220, height: 140 }}) }};
        const model = {{
          schema_version: 1, kind: 'chart',
          uid: 'g_compact',
          chart_type: 'radial_gauge',
          title: 'title gauge',
          data: {{
            dimensions: [],
            series: [{{ id: 'v', name: 'Value', type: 'gauge', values: [['Value', 41.2]] }}],
            gauge: {{ value: 41.2, min: 0, max: 100, target: 35, metric_name: 'Value' }},
          }},
          display: {{ gauge_arc: '220', gauge_show_ticks: true }},
        }};
        const opt = adapter.buildOption(model, 220, 140, fakeRoot);
        const s0 = opt.series[0];
        console.log(JSON.stringify({{
          centerY: s0.center[1],
          radius: s0.radius,
          topOfArc: s0.center[1] - s0.radius,
        }}));
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        out = _json.loads(proc.stdout.strip())
        self.assertIsInstance(out["centerY"], (int, float))
        self.assertIsInstance(out["radius"], (int, float))
        # On a 220x140 card with title + ticks + target needle, top of arc must sit well below title (~28px)
        self.assertGreaterEqual(out["topOfArc"], 38, f"Gauge arc too close to title: {out}")


class TestDatabaseDialogSpacingAndResumeWorkR51(unittest.TestCase):
    """Regression suite for r51: DatabaseDialog vertical fit & Resume Work data/edit/chart restore."""

    def test_database_dialog_driver_banner_does_not_stretch_vertically(self):
        root = Path(__file__).resolve().parent.parent
        dlg_src = (root / "desktop" / "widgets" / "database_dialog.py").read_text(encoding="utf-8")
        self.assertIn("QSizePolicy.Ignored, QSizePolicy.Maximum", dlg_src)
        self.assertIn("def _fit_dialog_height", dlg_src)
        self.assertIn("self._fit_dialog_height()", dlg_src)

    def test_resume_work_restores_meta_normalizes_types_emits_signals_and_autoloads(self):
        root = Path(__file__).resolve().parent.parent
        sb_src = (root / "desktop" / "session_bridge.py").read_text(encoding="utf-8")
        self.assertIn('fallback_meta_map = json.loads(draft.get("chart_meta_json")', sb_src)
        self.assertIn("self.charts_changed.emit(charts)", sb_src)
        self.assertIn('"pie": "pie_chart"', sb_src)
        self.assertIn('"bar": "categorical"', sb_src)

        dp_src = (root / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("if self.bridge.df is None and draft_charts:", dp_src)
        self.assertIn("if draft_charts and not self._rendered_uids:", dp_src)

        ap_src = (root / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertIn("def _resolve_edit_chart_type", ap_src)

        mw_src = (root / "desktop" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn('elif key == "upload" and hasattr(self, "upload_page"):', mw_src)


class TestRadialGaugeTooltipColorsAndTicksR52(unittest.TestCase):
    """Regression suite for r52: Radial Gauge custom tooltips, Auto palette harmony, and tick typography/clearance."""

    def test_extract_tooltip_fields_radial_gauge_has_header_metric_target(self):
        from chart_display import extract_tooltip_fields
        model = {
            "chart_type": "radial_gauge",
            "data": {
                "gauge": {
                    "value": 214470,
                    "min": 0,
                    "max": 700000,
                    "target": 504340,
                    "metric_name": "Sum(transaction_qty)",
                    "target_label": "Target (Sum(unit_price))",
                }
            },
            "display": {},
        }
        fields = extract_tooltip_fields(model, {})
        keys = [f["key"] for f in fields]
        self.assertIn("__header__", keys)
        self.assertIn("__value__", keys)
        self.assertIn("__target__", keys)

    def test_radial_gauge_adapter_respects_custom_tooltips_palette_auto_and_tick_font_clearance(self):
        import json as _json
        import subprocess

        adapter_path = Path(__file__).resolve().parent.parent / "backend" / "assets" / "echarts" / "lytrize_adapter.js"
        script = f"""
        const fs = require('fs');
        const vm = require('vm');
        const code = fs.readFileSync({adapter_path.as_posix()!r}, 'utf8');
        const sandbox = {{
          window: {{}},
          document: {{
            createElement: () => ({{ style: {{}}, getBoundingClientRect: () => ({{ width: 520, height: 340 }}) }})
          }},
          getComputedStyle: () => ({{ backgroundColor: 'rgb(255, 255, 255)' }}),
          console,
          Math, Number, String, Array, Object, Boolean, Date, RegExp, JSON, isFinite, isNaN, parseFloat, parseInt,
        }};
        sandbox.window = sandbox;
        vm.runInNewContext(code, sandbox);
        const adapter = sandbox.LytrizeEChartsAdapter;
        const fakeRoot = {{ clientWidth: 520, clientHeight: 340, getBoundingClientRect: () => ({{ width: 520, height: 340 }}) }};
        const model = {{
          schema_version: 1,
          kind: 'chart',
          uid: 'g_r52',
          chart_type: 'radial_gauge',
          title: 'Radial Gauge: Sum(transaction_qty)',
          recipe: {{
            typography: {{
              family: 'Georgia',
              font_style: 'Bold Italic',
              axis_tick_size: 12,
              axis_tick_color: '#1e40af',
              tooltip_labels: {{
                __header__: 'cater',
                __value__: 'total tans qty',
                __target__: 'Sales Goal',
              }},
            }},
          }},
          data: {{
            dimensions: [],
            series: [{{ id: 'v', name: 'Sum(transaction_qty)', type: 'gauge', values: [['Sum(transaction_qty)', 214470]] }}],
            gauge: {{ value: 214470, min: 0, max: 700000, target: 504340, metric_name: 'Sum(transaction_qty)', target_label: 'Target (Sum(unit_price))' }},
          }},
          display: {{
            palette: ['#00c49f', '#0088fe', '#ff8042'],
            gauge_style: 'speedometer',
            gauge_arc: '300',
            gauge_value_color: '',
            gauge_target_color: '',
            gauge_show_ticks: true,
          }},
        }};
        const opt = adapter.buildOption(model, 520, 340, fakeRoot);
        const s0 = opt.series[0];
        const sTgt = opt.series[1];
        const tipHtml = opt.tooltip.formatter();
        console.log(JSON.stringify({{
          tipHtml,
          accentColor: s0.pointer.itemStyle.color,
          targetColor: sTgt.pointer.itemStyle.color,
          tickFontFamily: s0.axisLabel.fontFamily,
          tickFontWeight: s0.axisLabel.fontWeight,
          tickFontStyle: s0.axisLabel.fontStyle,
          tickColor: s0.axisLabel.color,
          tickDistance: s0.axisLabel.distance,
          lineWidth: s0.axisLine.lineStyle.width,
        }}));
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        out = _json.loads(proc.stdout.strip())
        self.assertIn("<b>cater</b>", out["tipHtml"])
        self.assertIn("total tans qty:", out["tipHtml"])
        self.assertIn("Sales Goal:", out["tipHtml"])
        self.assertEqual(out["accentColor"], "#00c49f")
        self.assertEqual(out["targetColor"], "#ff8042")
        self.assertIn("Georgia", out["tickFontFamily"])
        self.assertEqual(out["tickFontWeight"], 700)
        self.assertEqual(out["tickFontStyle"], "italic")
        self.assertEqual(out["tickColor"], "#1e40af")
        self.assertGreaterEqual(out["tickDistance"] - out["lineWidth"], 20)


class TestPivotTablePowerBiTableauR53(unittest.TestCase):
    """Regression suite for Patch r53: Power BI & Tableau grade Pivot Table."""

    def test_extract_tooltip_fields_pivot_table(self):
        from chart_display import extract_tooltip_fields
        model = {
            "chart_type": "data_table",
            "data": {"dimensions": ["store_location", "Bakery", "Coffee", "Overall Average"], "series": [{"name": "Pivot Table", "values": []}]},
            "display": {"table_is_pivot": True, "table_row_label": "store_location", "table_col_label": "product_category", "table_metric_name": "MEAN(unit_price)"},
            "recipe": {"chart_type": "matrix_table", "config": {"index_col": "store_location", "columns_col": "product_category", "values_col": "unit_price"}},
        }
        fields = extract_tooltip_fields(model, model["recipe"]["config"])
        keys = [f["key"] for f in fields]
        roles = [f["role"] for f in fields]
        self.assertEqual(keys, ["__row__", "__col__", "__value__"])
        self.assertEqual(roles, ["Row", "Column", "Metric"])

    def test_matrix_table_settings_exposes_powerbi_tableau_controls_and_tooltips(self):
        src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "matrix_table.py").read_text(encoding="utf-8")
        self.assertIn("Clean Grid", src)
        self.assertIn("Heat Scale", src)
        self.assertIn("Data Bars", src)
        self.assertIn("table_show_values_as", src)
        self.assertIn("table_show_row_totals", src)
        self.assertIn("table_show_col_totals", src)
        # Tooltip size & color must NOT be masked in Typography tab
        typo_section = src.split("def build_typography", 1)[1]
        self.assertNotIn("Tooltip size", typo_section)
        self.assertNotIn("Tooltip color", typo_section)

    def test_native_table_view_structural_features(self):
        src = (REPO_ROOT / "desktop" / "widgets" / "native_table_view.py").read_text(encoding="utf-8")
        self.assertIn("class _PivotCellDelegate", src)
        self.assertIn("def sort_by_column", src)
        self.assertIn("def _build_cell_tooltip_html", src)
        self.assertIn("QFontMetrics", src)
        self.assertIn("has_grand_total_row", src)
        self.assertIn("table_show_values_as", src)

    def test_echarts_export_table_fragment_clean_heat_databars_pct_grand_total_tooltip(self):
        from modules.echarts_export import _table_model_fragment
        base_model = {
            "schema_version": 1,
            "uid": "piv-1",
            "chart_type": "data_table",
            "title": "Matrix (AVG): unit_price",
            "data": {
                "dimensions": ["store_location", "Coffee beans", "Bakery", "Overall Average"],
                "series": [{
                    "id": "pivot",
                    "name": "Pivot Table",
                    "type": "table",
                    "values": [
                        ["Astoria", 20.0, 4.0, 12.0],
                        ["Lower Manhattan", 22.0, 6.0, 14.0],
                    ],
                }],
            },
            "recipe": {"chart_type": "matrix_table"},
            "display": {
                "theme_mode": "light",
                "table_is_pivot": True,
                "table_row_label": "store_location",
                "table_col_label": "product_category",
                "table_metric_name": "MEAN(unit_price)",
                "table_col_totals": ["Overall Average", 21.0, 5.0, 13.0],
                "table_has_row_total": True,
                "table_has_col_total": True,
                "table_style_mode": "clean",
                "table_show_values_as": "actual",
                "table_heat_color": "#3b82f6",
                "tooltip": {
                    "font_size": 13,
                    "color": "#111827",
                    "labels": {"__row__": "Store", "__col__": "Category", "__value__": "Avg Price"},
                },
            },
        }
        html_clean = _table_model_fragment(base_model, key="p1")
        self.assertIn('<tfoot><tr class="ly-grand-total">', html_clean)
        self.assertIn("Overall Average", html_clean)
        self.assertIn("font-variant-numeric:tabular-nums", html_clean)
        self.assertIn("ly-tbl-tip", html_clean)
        self.assertIn("Store: Astoria", html_clean)
        self.assertIn("Category: &lt;b&gt;Coffee beans&lt;/b&gt;", html_clean)
        self.assertIn("Avg Price: &lt;b&gt;20.00&lt;/b&gt;", html_clean)

        # Heat mode applies rgb() blend on numeric body cells
        heat_model = {**base_model, "display": {**base_model["display"], "table_style_mode": "heat"}}
        html_heat = _table_model_fragment(heat_model, key="p2")
        self.assertIn("background-color:rgb(", html_heat)

        # Data Bars mode emits inline linear-gradient bars
        bars_model = {**base_model, "display": {**base_model["display"], "table_style_mode": "data_bars"}}
        html_bars = _table_model_fragment(bars_model, key="p3")
        self.assertIn("background-image:linear-gradient(90deg,rgba(", html_bars)

        # Show Values As % of Row Total
        pct_model = {**base_model, "display": {**base_model["display"], "table_show_values_as": "pct_row"}}
        html_pct = _table_model_fragment(pct_model, key="p4")
        self.assertIn("83.3%", html_pct)
        self.assertIn("100.0%", html_pct)

    def test_live_filter_matrix_table_computes_col_totals(self):
        import json as _json
        import subprocess
        lf_path = REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_live_filter.js"
        script = f"""
        const fs = require('fs'), vm = require('vm');
        const ctx = {{ console, Math, Number, String, Array, Object, Set, Map, Date, RegExp, JSON, isFinite, isNaN, parseFloat, parseInt }};
        ctx.window = ctx; ctx.self = ctx;
        vm.runInNewContext(fs.readFileSync({str(lf_path)!r}, 'utf8'), ctx);
        const payload = {{
          columns: ['store', 'cat', 'price'],
          rows: [
            ['Astoria', 'Astoria', 'Lower Manhattan', 'Lower Manhattan'],
            ['Coffee', 'Tea', 'Coffee', 'Tea'],
            [10, 20, 30, 40]
          ]
        }};
        const model = {{
          chart_type: 'data_table',
          data: {{ dimensions: ['store', 'Coffee', 'Tea', 'Overall Total'], series: [{{ id: 'pivot', name: 'Pivot Table', type: 'table', values: [] }}] }},
          recipe: {{ chart_type: 'matrix_table', config: {{ index_col: 'store', columns_col: 'cat', values_col: 'price', agg: 'sum' }} }},
          display: {{ table_is_pivot: true, table_has_col_total: true }}
        }};
        const rebuilt = ctx.LytrizeLiveFilter.rebuildModel(model, payload, [0, 1, 2, 3]);
        console.log(JSON.stringify({{
          dims: rebuilt.data.dimensions,
          rows: rebuilt.data.series[0].values,
          colTotals: rebuilt.display.table_col_totals,
        }}));
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        out = _json.loads(proc.stdout.strip())
        self.assertEqual(out["colTotals"][0], "Grand Total")
        self.assertEqual(out["colTotals"][-1], 100)


class TestCorrectnessAndHygieneR54(unittest.TestCase):
    """Phase 1 (r54): Repo hygiene, expression engine, derived tables, relationship model & KPI hardening."""

    def test_repo_hygiene_dead_paths_removed(self):
        self.assertFalse((REPO_ROOT / "packaging" / "rpm" / "lytrize.spec").exists())
        self.assertFalse((REPO_ROOT / "desktop" / "widgets" / "data_tools_panel.py").exists())
        self.assertFalse((REPO_ROOT / "src" / "lytrize_ui_redesign").exists())

    def test_expression_engine_literal_dtype_currency_and_ordered_windows_contract(self):
        src = (REPO_ROOT / "backend" / "services" / "expression_engine.py").read_text(encoding="utf-8")
        # C-H1: float literals carry Float64 dtype and both_int requires explicit non-None integer dtypes
        self.assertIn("elif isinstance(val, float):", src)
        self.assertIn("lit_dt = pl.Float64", src)
        self.assertIn("ldt is not None", src)
        self.assertIn("and rdt is not None", src)
        # C-H3: currency number extractor handles ISO codes like EUR without stray 'e'/'E' corruption
        self.assertIn("_CURRENCY_NUMBER_EXTRACT_RE", src)
        self.assertIn("str.extract(_CURRENCY_NUMBER_EXTRACT_RE, 1)", src)
        # C-H2 & C-M4: ordered windows sort via arg_sort/gather before cum_sum/shift and restore order; pct_change uses abs()
        self.assertIn("perm = pl.col(order_col).arg_sort(descending=desc)", src)
        self.assertIn(".gather(perm.arg_sort())", src)
        self.assertIn("/ prev_num.abs()", src)
        # C-M1 & C-M3: DIVIDE guards NaN and RIGHT(null, 0) preserves null
        self.assertIn("(~den.is_nan())", src)
        self.assertIn('pl.when(s0.is_not_null()).then(pl.lit("")).otherwise(None)', src)

    def test_derived_table_readonly_sql_blocks_file_readers_and_allows_replace_fn(self):
        from services.derived_table_service import validate_readonly_sql

        # Valid SELECT with REPLACE() string function and semicolon inside string literal
        q_ok = "SELECT REPLACE(city, 'St.', 'Saint') AS clean_city FROM t WHERE note != 'a;b'"
        self.assertEqual(validate_readonly_sql(q_ok), q_ok)

        # File-reading functions must be blocked
        for bad_sql in [
            "SELECT * FROM read_csv('/etc/passwd')",
            "SELECT * FROM read_parquet('/tmp/secret.parquet')",
            "SELECT * FROM scan_csv('data.csv')",
            "REPLACE INTO t VALUES (1)",
            "SELECT 1; DROP TABLE t",
        ]:
            with self.assertRaises(ValueError, msg=f"Should reject: {bad_sql}"):
                validate_readonly_sql(bad_sql)

    def test_derived_table_filter_null_preservation_and_count_distinct_contract(self):
        src = (REPO_ROOT / "backend" / "services" / "derived_table_service.py").read_text(encoding="utf-8")
        self.assertIn("~(expr_col == _cast_val(val)).fill_null(False)", src)
        self.assertIn("~expr_col.is_in(items).fill_null(False)", src)
        self.assertIn("pl.col(col).drop_nulls().n_unique().alias(out_name)", src)

    def test_relationship_model_calendar_register_false_and_diagnose_pl_import(self):
        src = (REPO_ROOT / "backend" / "services" / "relationship_model.py").read_text(encoding="utf-8")
        self.assertIn("table_name: Optional[str] = None", src)
        self.assertIn("register: bool = True", src)
        self.assertIn("if not register:\n                return df", src)
        # diagnose_relationship imports polars as pl before pl.Date / pl.Float64 checks
        diag_start = src.index("def diagnose_relationship(")
        diag_end = src.index("def _dtype_family", diag_start) if "def _dtype_family" in src[diag_start:] else diag_start + 3500
        diag_body = src[diag_start:diag_end]
        self.assertIn("import polars as pl", diag_body)

    def test_kpi_service_currency_nan_and_temporal_dtype_contract(self):
        src = (REPO_ROOT / "backend" / "services" / "kpi_service.py").read_text(encoding="utf-8")
        self.assertIn("def _is_date_or_datetime(", src)
        self.assertNotIn("in (pl.Date, pl.Datetime)", src)
        self.assertIn(".fill_nan(None)", src)
        self.assertIn("from services.expression_engine import _to_numeric_expr", src)


class TestTimeIntelAndOfflineParityR55(unittest.TestCase):
    """Phase 2 (r55): Time Intelligence, Semantic Leaf Aggregates & Offline JS Parity."""

    def test_strip_filter_cols_respects_qualified_table_prefix(self):
        from services.semantic_query_planner import _strip_filter_cols

        filters = {
            "Orders": [{"column": "Status", "op": "in", "values": ["Paid"]}],
            "Customers": [{"column": "Status", "op": "in", "values": ["VIP"]}],
        }
        res = _strip_filter_cols(filters, ("Orders.Status",))
        self.assertNotIn("Orders", res or {})
        self.assertIn("Customers", res or {})
        self.assertEqual(res["Customers"][0]["column"], "Status")

        res_bare = _strip_filter_cols(filters, ("Status",))
        self.assertIsNone(res_bare)

    def test_shift_calendar_key_handles_dates_months_quarters_years(self):
        import datetime as _dt
        from services.semantic_query_planner import _shift_calendar_key

        self.assertEqual(_shift_calendar_key(_dt.date(2024, 2, 29), -12), _dt.date(2023, 2, 28))
        self.assertEqual(_shift_calendar_key("2025-03-31", -1), "2025-02-28")
        self.assertEqual(_shift_calendar_key("2025-01", -1), "2024-12")
        self.assertEqual(_shift_calendar_key("2025-Q1", -3), "2024-Q4")
        self.assertEqual(_shift_calendar_key("2025", -12), "2024")

    def test_semantic_planner_r55_contracts(self):
        src = (REPO_ROOT / "backend" / "services" / "semantic_query_planner.py").read_text(encoding="utf-8")
        self.assertIn("is_numeric_col", src)
        self.assertIn("is_acct_neg", src)
        self.assertIn("return num_base.min().alias(leaf.alias)", src)
        self.assertIn("return num_base.max().alias(leaf.alias)", src)
        self.assertIn("join_nulls=True", src)
        self.assertIn("partition_dims=part_dims", src)
        self.assertIn('ti_kind == "rolling_avg"', src)

    def test_live_filter_js_r55_runtime_parity(self):
        import json
        import shutil
        import subprocess

        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        js_path = REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_live_filter.js"
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(js_path))}, 'utf8');
const ctx = {{ window: {{}}, console }};
vm.createContext(ctx);
vm.runInContext(code, ctx);
const api = ctx.window.LytrizeLiveFilter;

// 1. Flat Data Table live filter + descending sort + totals
const payload = {{
  columns: ['Date', 'Region', 'Revenue', 'Margin'],
  dtypes: {{ Date: 'datetime', Region: 'string', Revenue: 'numeric', Margin: 'numeric' }},
  rows: [
    ['2024-01-01', '2024-02-01', '2025-01-01', '2025-02-01'],
    ['East', 'East', 'East', 'West'],
    ['EUR 1,200.50', '($200.00)', 'USD 3,000', '50%'],
    [10, 20, 30, 40],
  ],
}};
const dtModel = {{
  chart_type: 'data_table',
  recipe: {{ chart_type: 'data_table', config: {{ columns: ['Region', 'Revenue'], sort_by: 'Revenue', sort_dir: 'Descending ↓', show_totals: true }} }},
  data: {{ dimensions: ['Region', 'Revenue'], series: [{{ id: 'table', name: 'Data Table', type: 'table', values: [] }}] }},
  display: {{ table_col_totals: ['Total', 0] }},
}};
const dtOut = api.rebuildModel(dtModel, payload, [0, 1, 2, 3]);
if (!dtOut || dtOut.data.series[0].values.length !== 4) throw new Error('flat data_table failed');
if (dtOut.data.series[0].values[0][1] !== 'USD 3,000') throw new Error('flat data_table desc sort failed: ' + dtOut.data.series[0].values[0][1]);
if (Math.abs(dtOut.display.table_col_totals[1] - (1200.5 - 200 + 3000 + 50)) > 1e-6) throw new Error('flat data_table total mismatch: ' + dtOut.display.table_col_totals[1]);

// 2. KPI std with N=1 returns "--", N>=2 computes sample std
const std1 = api.recomputeKpi({{ kpi_type: 'std', col: 'Margin' }}, payload, [0]);
if (std1.value !== '--') throw new Error('std N=1 should be --, got ' + std1.value);
const std2 = api.recomputeKpi({{ kpi_type: 'std', col: 'Margin' }}, payload, [0, 1]);
if (std2.value === '--') throw new Error('std N=2 should compute value');

// 3. KPI trend std uses sample stddev, not sum
const trPayload = {{
  columns: ['Date', 'Val'],
  dtypes: {{ Date: 'datetime', Val: 'numeric' }},
  rows: [
    ['2025-01-05', '2025-01-10', '2025-02-05', '2025-02-10'],
    [10, 20, 100, 100],
  ],
}};
const trOut = api.recomputeKpi({{ kpi_type: 'std', col: 'Val', filter_col: 'Date', sparkline: {{ enabled: true, granularity: 'month' }} }}, trPayload, [0, 1, 2, 3]);
if (!trOut.trend || trOut.trend.length !== 2) throw new Error('std trend missing');
if (Math.abs(trOut.trend[1][1] - 0) > 1e-6) throw new Error('std trend fell through to sum: ' + trOut.trend[1][1]);

// 4. Grouped semantic metric with prev_year calendar offset & partition
const semMetric = {{
  leaves: [{{ alias: 'l0', table: 'Sales', column: 'Rev', func: 'sum', time_intel: {{ kind: 'prev_year', date_col: 'Month' }} }}],
  post_ast: {{ op: 'leaf', alias: 'l0' }},
}};
const semPayload = {{
  tables: {{
    Sales: {{
      columns: ['Month', 'Region', 'Rev'],
      rows: [
        ['2024-01', '2025-01', '2024-01', '2025-01'],
        ['East', 'East', 'West', 'West'],
        [100, 150, 500, 600],
      ],
    }},
  }},
}};
const gRes = ctx.window.__lytrizeEvalSemanticMetric(semMetric, semPayload, {{ Sales: [0, 1, 2, 3] }}, {{ Sales: [0, 1, 2, 3] }}, ['Month', 'Region']);
const mapG = {{}};
gRes.groups.forEach((g, i) => {{ mapG[g.join('|')] = gRes.values[i]; }});
if (mapG['2025-01|East'] !== 100 || mapG['2025-01|West'] !== 500) {{
  throw new Error('grouped prev_year partition mismatch: ' + JSON.stringify(mapG));
}}
console.log('OK_R55');
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=f"Node r55 test failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("OK_R55", proc.stdout)


class TestVisualsAndSettingsR56(unittest.TestCase):
    """Phase 3 (r56): Visual Charts, Data Table Parity & Settings Refinements."""

    def test_data_table_and_special_chart_display_contracts(self):
        dt_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "data_table.py").read_text(encoding="utf-8")
        self.assertIn("selection_changed.connect(self._on_columns_changed)", dt_src)
        self.assertIn("self._dt_col_combo.set_selection(wanted)", dt_src)

        pcs_src = (REPO_ROOT / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn('sort_dir.startswith("desc") or ("↓" in sort_dir)', pcs_src)
        self.assertIn('"table_col_totals": table_col_totals', pcs_src)
        self.assertIn('"table_has_row_total": False', pcs_src)
        self.assertIn('"table_style_mode": str(layout.get("table_style_mode", "default"))', pcs_src)
        self.assertIn('"typography": _typography_display(typography)', pcs_src)

        cd_src = (REPO_ROOT / "backend" / "chart_display.py").read_text(encoding="utf-8")
        self.assertIn('"calendar_heatmap"', cd_src)

        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn('("show_gridlines", "show_grid")', dp_src)
        self.assertIn('("title_font_size", "header_size")', dp_src)

        cc_src = (REPO_ROOT / "desktop" / "widgets" / "chart_card.py").read_text(encoding="utf-8")
        self.assertIn('"data_table": "Data Table"', cc_src)
        self.assertIn('"outlier": "Outliers"', cc_src)

    def test_adapter_and_maps_r56_runtime_contracts(self):
        import json
        import shutil
        import subprocess

        ad_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_adapter.js").read_text(encoding="utf-8")
        self.assertIn("display.heatmap_columns", ad_src)
        self.assertIn("alignTicks: true", ad_src)
        self.assertIn("option.visualMap = undefined;", ad_src)
        self.assertIn('axis.position === "top"', ad_src)
        self.assertIn("legend.force_show !== true", ad_src)

        gl_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_map_gl.js").read_text(encoding="utf-8")
        self.assertIn("props.__lyRawKey || props.__lyKey", gl_src)
        self.assertIn("disp.map_projection", gl_src)
        self.assertIn("isLightMap", gl_src)

        m3d_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_map_3d.js").read_text(encoding="utf-8")
        self.assertIn("var curDisp=(state.model&&state.model.display)||{};", m3d_src)
        self.assertIn("canvas.clientWidth||root.clientWidth", m3d_src)

        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        ad_path = REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_adapter.js"
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(ad_path))}, 'utf8');
const ctx = {{ window: {{}}, console }};
vm.createContext(ctx);
vm.runInContext(code, ctx);
const buildOption = ctx.window.LytrizeEChartsAdapter.buildOption;

// 1. empty_message clears legend/visualMap/grid
const empOpt = buildOption({{
  schema_version: 1, kind: 'chart', chart_type: 'heatmap',
  data: {{ series: [] }},
  display: {{ empty_message: 'No matching rows' }},
}}, 400, 300);
if (empOpt.legend !== undefined || empOpt.visualMap !== undefined || empOpt.grid !== undefined) {{
  throw new Error('empty_message did not clear overlays');
}}

// 2. heatmap tooltip resolves display.heatmap_columns / heatmap_rows
const hmOpt = buildOption({{
  schema_version: 1, kind: 'chart', chart_type: 'matrix_heatmap',
  data: {{ series: [{{ id: 'm', name: 'M', type: 'heatmap', values: [['Q1', 'East', 42]] }}] }},
  display: {{ heatmap_columns: ['Q1'], heatmap_rows: ['East'], heatmap_min: 0, heatmap_max: 50 }},
}}, 400, 300);
const tipHtml = hmOpt.tooltip.formatter({{ value: [0, 0, 42] }});
if (tipHtml.indexOf('Q1') < 0 || tipHtml.indexOf('East') < 0) {{
  throw new Error('heatmap tooltip fallback failed: ' + tipHtml);
}}

// 3. dual-Y secondary axis has alignTicks: true
const dualOpt = buildOption({{
  schema_version: 1, kind: 'chart', chart_type: 'categorical',
  data: {{ dimensions: ['Cat', 'Sales', 'Margin'], series: [
    {{ id: 's0', name: 'Sales', type: 'bar', axis: 0, values: [['A', 10], ['B', 20]] }},
    {{ id: 's1', name: 'Margin', type: 'line', axis: 1, values: [['A', 0.2], ['B', 0.3]] }},
  ] }},
  display: {{ dual_axis: true }},
}}, 500, 320);
if (!Array.isArray(dualOpt.yAxis) || dualOpt.yAxis[1].alignTicks !== true) {{
  throw new Error('secondary yAxis missing alignTicks: true');
}}
console.log('OK_R56');
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=f"Node r56 test failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("OK_R56", proc.stdout)


class TestPerformanceAndMemoryR57(unittest.TestCase):
    """Phase 4 (r57): Performance & 8 GB RAM Tuning."""

    def test_map_assets_use_lightweight_50m_and_110m_geojson(self):
        from modules.echarts_export import _map_geojson_for_models, _map_register_script

        assets = _map_geojson_for_models([
            {"chart_type": "map_plot", "data": {"map": {"asset": "countries-110m"}}},
            {"chart_type": "map_plot", "data": {"map": {"asset": "admin1-50m"}}},
        ])
        self.assertIn("countries-110m", assets)
        self.assertIn("admin1-50m", assets)
        # Stored as raw strings, not parsed dicts (5x lower RAM), and lightweight files (<3 MB each)
        self.assertIsInstance(assets["countries-110m"], str)
        self.assertIsInstance(assets["admin1-50m"], str)
        self.assertLess(len(assets["countries-110m"]), 500_000)
        self.assertLess(len(assets["admin1-50m"]), 3_000_000)
        reg_js = _map_register_script(assets)
        self.assertIn("lytrize_ne_countries_110m", reg_js)
        self.assertIn("lytrize_ne_admin1_50m", reg_js)

        ewv_src = (REPO_ROOT / "desktop" / "widgets" / "echarts_web_view.py").read_text(encoding="utf-8")
        self.assertIn('"countries-110m": ("countries-110m.geojson"', ewv_src)
        self.assertIn('"admin1-50m": ("admin1-50m.geojson"', ewv_src)

    def test_payload_dict_encoding_and_cache_budget(self):
        import pandas as pd
        from modules.report_data import build_report_payload, clear_payload_caches
        from modules.echarts_export import clear_export_caches

        clear_payload_caches()
        clear_export_caches()
        df = pd.DataFrame({
            "Region": ["North", "South", "East", "West"] * 150,
            "Sales": list(range(600)),
        })
        payload = build_report_payload(df, [], [{"column": "Region", "kind": "in"}, {"column": "Sales", "kind": "range"}])
        self.assertIn("dicts", payload)
        self.assertIn("Region", payload["dicts"])
        self.assertEqual(len(payload["dicts"]["Region"]), 4)
        clear_payload_caches()

    def test_lazy_distinct_and_js_perf_contracts(self):
        fs_src = (REPO_ROOT / "backend" / "services" / "filter_service.py").read_text(encoding="utf-8")
        self.assertIn("lf.select(pl.col(column)).drop_nulls().unique().sort(column)", fs_src)

        js_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_live_filter.js").read_text(encoding="utf-8")
        self.assertIn("new Uint8Array(n)", js_src)
        self.assertIn("payload._colIndex", js_src)
        self.assertIn("delete n._childMap", js_src)

        ad_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_adapter.js").read_text(encoding="utf-8")
        self.assertIn("var colIdxMap = Object.create(null);", ad_src)
        self.assertIn("var rowIdxMap = Object.create(null);", ad_src)

        pcs_src = (REPO_ROOT / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn("sample_dicts = sample.to_dicts()", pcs_src)


class TestUiLooksAndThemeR58(unittest.TestCase):
    """Phase 5 (r58): UI Looks, Theme Consistency & Polish."""

    def test_theme_qss_hierarchy_contrast_and_tokens(self):
        th_src = (REPO_ROOT / "desktop" / "theme.py").read_text(encoding="utf-8")
        self.assertIn("font-weight: 400; font-family: 'Inter', 'Noto Emoji';", th_src)
        self.assertIn('"warning_text": "#fbbf24"', th_src)
        self.assertIn('QLabel[class="muted"] {{ color: palette(dark); font-weight: 500; }}', th_src)
        self.assertIn('QPushButton[kind="primary"] {{ background: transparent; color: palette(window-text); border: 1.5px solid {ACCENT};', th_src)
        self.assertIn('background: {t["sidebar_bg"]}; border-right: 1px solid {t["sidebar_border"]};', th_src)
        self.assertIn('background: {t["scrollbar_bg"]};', th_src)
        self.assertNotIn('QSplitter[style="analysis_v"]::handle { background: #1e293b; }', th_src)
        self.assertNotIn('opacity: 0.72;', th_src)

    def test_dialogs_and_pages_no_invalid_qss_opacity_or_dark_only_notice(self):
        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn('self.data_notice.setProperty("class", "warning")', dp_src)
        self.assertNotIn("background:#3a2b12", dp_src)
        self.assertNotIn("opacity: 0.75;", dp_src)
        self.assertNotIn("⏳ Working", dp_src)

        for rel in ("desktop/widgets/kpi_dialog.py", "desktop/widgets/slicer_dialog.py", "desktop/widgets/database_dialog.py"):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("opacity: 0.75;", src, msg=f"Invalid QSS opacity left in {rel}")
            self.assertNotIn("opacity: 0.78;", src, msg=f"Invalid QSS opacity left in {rel}")

        pp_src = (REPO_ROOT / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        self.assertIn('from desktop.theme import PAGE_MARGINS, current_mode', pp_src)
        self.assertIn('current_mode()', pp_src)
        self.assertNotIn('theme.current_mode()', pp_src)

        cc_src = (REPO_ROOT / "desktop" / "widgets" / "chart_card.py").read_text(encoding="utf-8")
        self.assertIn('hub.session_rename', cc_src)
        self.assertIn('canvas.canvas_colours', cc_src)
        self.assertIn('desktop.widgets.icon_registry', cc_src)

    def test_report_editor_and_export_css_polish(self):
        re_src = (REPO_ROOT / "backend" / "modules" / "report_editor.py").read_text(encoding="utf-8")
        self.assertIn("inset: 0; pointer-events: none;", re_src)
        self.assertIn("border-radius: inherit;", re_src)
        self.assertIn(".ly-editing .tile.ly-selected .ly-bar", re_src)
        self.assertIn("width: 22px; height: 22px;", re_src)

        ee_src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("box-shadow:0 1px 3px rgba(15,23,42,0.08)", ee_src)
        self.assertIn(".slicer-search:focus", ee_src)
        self.assertIn(".kpi-delta.up{{color:#059669}}", ee_src)


class TestAuditRefinementsR70(unittest.TestCase):
    """Comprehensive regression suite for r70 (Phases 1-5 full audit implementation)."""

    def setUp(self) -> None:
        self.root = Path(__file__).resolve().parent.parent

    # --- Phase 1: Hygiene & Data Studio ---
    def test_phase1_obsolete_artifacts_removed(self) -> None:
        # Canonical RPM spec lives in rpm_packaging/lytrize.spec; packaging/rpm keeps only launcher + .desktop
        self.assertTrue((self.root / "rpm_packaging" / "lytrize.spec").is_file())
        self.assertFalse((self.root / "packaging" / "rpm" / "lytrize.spec").exists())
        self.assertTrue((self.root / "packaging" / "rpm" / "usr" / "local" / "bin" / "lytrize").is_file())
        self.assertTrue((self.root / "packaging" / "rpm" / "usr" / "share" / "applications" / "lytrize.desktop").is_file())
        # Legacy Streamlit / dead-code artifacts removed
        self.assertFalse((self.root / "desktop" / "widgets" / "data_tools_panel.py").exists())
        self.assertFalse((self.root / "src").exists())
        self.assertFalse((self.root / "service").exists())
        self.assertFalse((self.root / "backend" / "core").exists())
        self.assertFalse((self.root / "backend" / "assets" / "styles.css").exists())
        self.assertFalse((self.root / "backend" / "modules" / "utils" / "session_cache.py").exists())
        self.assertFalse((self.root / "backend" / "modules" / "analysis" / "apply_lytrize_standard.py").exists())

    def test_phase1_pipeline_multitable_undo_scoping(self) -> None:
        ps_src = (self.root / "backend" / "services" / "pipeline_service.py").read_text(encoding="utf-8")
        self.assertIn("last_restored_table", ps_src)
        self.assertIn("def push_checkpoint", ps_src)
        self.assertIn("def _unpack_checkpoint", ps_src)
        self.assertIn("def _trim_checkpoints", ps_src)

        sb_src = (self.root / "desktop" / "session_bridge.py").read_text(encoding="utf-8")
        self.assertIn("last_restored_table", sb_src)
        self.assertIn("push_checkpoint", sb_src)
        self.assertIn("clear_payload_caches", sb_src)
        self.assertIn("clear_export_caches", sb_src)

    def test_phase1_data_studio_ui_contracts(self) -> None:
        mp = (self.root / "desktop" / "pages" / "metrics_panel.py").read_text(encoding="utf-8")
        self.assertIn("SchemaCodeCompleter", mp)
        self.assertIn("_apply_quick_recipe", mp)
        self.assertIn('setSpecialValueText("Auto")', mp)
        self.assertIn("_is_dirty", mp)

        ap = (self.root / "desktop" / "widgets" / "applied_steps_panel.py").read_text(encoding="utf-8")
        self.assertIn("cmb_table_filter", ap)
        self.assertIn("Replace Existing Steps", ap)

    # --- Phase 2: Relationship Model, Derived Tables & Calendar ---
    def test_phase2_relationship_model_fanout_snowflake_calendar_and_cycles(self) -> None:
        rm_src = (self.root / "backend" / "services" / "relationship_model.py").read_text(encoding="utf-8")
        self.assertIn("cloud_ref", rm_src)
        self.assertIn("cross_filter", rm_src)
        self.assertIn("self.version", rm_src)
        self.assertIn("__ly_jk_l", rm_src)
        self.assertIn("mt.is_derived = True", rm_src)
        self.assertIn("cycle", rm_src.lower())

        dts_src = (self.root / "backend" / "services" / "derived_table_service.py").read_text(encoding="utf-8")
        self.assertIn("required_columns=req_cols", dts_src)
        self.assertIn("_is_date_col_name", dts_src)

        cd_src = (self.root / "desktop" / "widgets" / "combine_dialog.py").read_text(encoding="utf-8")
        self.assertIn("match_rate_from", cd_src)
        self.assertIn("cloud_ref", cd_src)

        rc_src = (self.root / "desktop" / "widgets" / "relationship_canvas.py").read_text(encoding="utf-8")
        self.assertIn("Key_Delete", rc_src)

    # --- Phase 3: Cloud Import & Session Refresh ---
    def test_phase3_cloud_and_session_refresh_contracts(self) -> None:
        from services import session_refresh_service as srs

        # Picker key must not gate Google Drive OAuth
        cf_src = (self.root / "backend" / "services" / "cloud_connectors" / "_credentials_fallback.py").read_text(encoding="utf-8")
        self.assertNotIn("get_google_picker_api_key", cf_src.split("def is_google_configured")[1].split("def ")[0])

        # interactive: bool = True across providers and interactive=False in sync_engine
        for rel in ("base.py", "gdrive_provider.py", "msgraph_provider.py"):
            src = (self.root / "backend" / "services" / "cloud_connectors" / rel).read_text(encoding="utf-8")
            self.assertIn("interactive: bool = True", src)
        se_src = (self.root / "backend" / "services" / "cloud_connectors" / "sync_engine.py").read_text(encoding="utf-8")
        self.assertIn("interactive=False", se_src)

        # .tsv supported and validate_replacement_dataset handles None cleanly without UnboundLocalError
        self.assertIn(".tsv", srs._SUPPORTED_FILE_EXTS)
        res = srs.validate_replacement_dataset(None, {})
        self.assertIsInstance(res, dict)
        self.assertEqual(res.get("pipeline_errors"), [])

        # session_refresh_service uses compose_union / compose_join and supports mode == "model"
        srs_src = (self.root / "backend" / "services" / "session_refresh_service.py").read_text(encoding="utf-8")
        self.assertNotIn("dc.union_datasets", srs_src)
        self.assertNotIn("dc.join_datasets", srs_src)
        self.assertIn("compose_union", srs_src)
        self.assertIn("compose_join", srs_src)
        self.assertIn('"model"', srs_src)

        # upload_page uses interval_sec= (not interval_seconds=)
        up_src = (self.root / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        self.assertNotIn("interval_seconds=", up_src)
        self.assertIn("interval_sec=", up_src)

        # dashboard_page has is_cloud_source and uses m.formula
        dp_src = (self.root / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("def is_cloud_source", dp_src)
        self.assertIn("btn_sync_cloud", dp_src)
        self.assertIn('getattr(m, "formula"', dp_src)

        # cloud_import_dialog copies probe.etag
        cid_src = (self.root / "desktop" / "widgets" / "cloud_import_dialog.py").read_text(encoding="utf-8")
        self.assertIn("ref.etag = probe.etag", cid_src)

    # --- Phase 4: Visual Charts & Settings Symmetry ---
    def test_phase4_chart_settings_symmetry_and_js_guards(self) -> None:
        la = (self.root / "desktop" / "widgets" / "analysis_settings" / "line_area.py").read_text(encoding="utf-8")
        self.assertNotIn(".selection()", la)
        self.assertIn(".current_selected()", la)

        mt = (self.root / "desktop" / "widgets" / "analysis_settings" / "matrix_table.py").read_text(encoding="utf-8")
        self.assertIn("def prefill_layout", mt)
        self.assertIn("def collect_layout", mt)

        js_adapter = (self.root / "backend" / "assets" / "echarts" / "lytrize_adapter.js").read_text(encoding="utf-8")
        self.assertNotIn("Math.min(...vals)", js_adapter)
        self.assertNotIn("Math.max(...vals)", js_adapter)

        js_live = (self.root / "backend" / "assets" / "echarts" / "lytrize_live_filter.js").read_text(encoding="utf-8")
        self.assertIn("sort_orders", js_live)

    # --- Phase 5: Dynamic Hardware Acceleration & Backend Performance ---
    def test_phase5_gpu_bootstrap_profiles_and_crash_guard(self) -> None:
        import os
        import tempfile
        from unittest import mock
        from desktop import gpu_bootstrap as gb

        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "gpu_state.json"
            with mock.patch.object(gb, "get_gpu_state_path", return_value=state_file):
                # 1. Headless / CI forces software SwiftShader
                with mock.patch.dict(os.environ, {"CI": "1"}, clear=False):
                    res = gb.configure_gpu_environment()
                self.assertEqual(res["effective_mode"], "software")
                self.assertIn("--disable-gpu", res["applied_env"]["QTWEBENGINE_CHROMIUM_FLAGS"])

                # 2. Windows NVIDIA/AMD/Intel uses D3D11/ANGLE
                fake_win_probe = {
                    "os": "win32", "headless": False, "headless_reason": "",
                    "display_server": "win32", "vendors": ["nvidia"],
                    "primary_vendor": "nvidia", "has_hardware_gpu": True,
                    "nvidia_driver_major": None, "nvidia_modeset": None,
                    "render_nodes": [], "devices": ["NVIDIA GeForce RTX"],
                }
                env_clean = {k: v for k, v in os.environ.items() if k not in (
                    "CI", "LYTRIZE_SOFTWARE_GL", "QTWEBENGINE_CHROMIUM_FLAGS",
                    "QSG_RHI_BACKEND", "QT_OPENGL", "QT_ANGLE_PLATFORM",
                )}
                state_file.unlink(missing_ok=True)
                with mock.patch.dict(os.environ, env_clean, clear=True),                      mock.patch.object(gb, "probe_gpu_environment", return_value=fake_win_probe):
                    res_win = gb.configure_gpu_environment()
                    self.assertEqual(res_win["effective_mode"], "gpu")
                    self.assertEqual(os.environ.get("QSG_RHI_BACKEND"), "d3d11")
                    self.assertIn("--use-angle=d3d11", res_win["applied_env"]["QTWEBENGINE_CHROMIUM_FLAGS"])

                # 3. Crash-loop auto-fallback after 2 unrecovered crashes in auto mode
                with mock.patch.dict(os.environ, env_clean, clear=True),                      mock.patch.object(gb, "probe_gpu_environment", return_value=fake_win_probe):
                    gb.configure_gpu_environment()
                    res_fb = gb.configure_gpu_environment()
                    self.assertEqual(res_fb["effective_mode"], "software")
                    self.assertTrue(bool(res_fb.get("auto_fallback_reason")))

    def test_phase5_backend_performance_contracts(self) -> None:
        de_src = (self.root / "backend" / "services" / "data_engine.py").read_text(encoding="utf-8")
        self.assertNotIn('memory_limit: str = "2GB"', de_src)

        dc_src = (self.root / "backend" / "services" / "dataset_composer.py").read_text(encoding="utf-8")
        self.assertNotIn('memory_limit: str = "2GB"', dc_src)
        self.assertIn(".pq", dc_src)

        fs_src = (self.root / "backend" / "services" / "filter_service.py").read_text(encoding="utf-8")
        self.assertIn("OrderedDict", fs_src)
        self.assertIn("move_to_end", fs_src)

        pp_src = (self.root / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        mw_src = (self.root / "desktop" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn("gpu_bootstrap", mw_src)
        self.assertIn("btn_sync_cloud", pp_src)


class TestFull5PhaseHardeningR72(unittest.TestCase):
    """Patch r72: 5-phase post-r70 8-track audit remediation contracts."""

    root = Path(__file__).resolve().parent.parent

    def test_r72_phase1_correctness_and_crash_guards(self) -> None:
        ntd = (self.root / "desktop" / "widgets" / "new_table_dialog.py").read_text(encoding="utf-8")
        self.assertIn("def _detach_preview_worker", ntd)
        self.assertIn("def done(self, result: int)", ntd)

        re_src = (self.root / "desktop" / "widgets" / "report_exporter.py").read_text(encoding="utf-8")
        self.assertIn("__lytrizeExportMode", re_src)

        pcs = (self.root / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn('"globe_extruded_map"', pcs)
        self.assertIn('"pie_center_total_family"', pcs)

        lf_js = (self.root / "backend" / "assets" / "echarts" / "lytrize_live_filter.js").read_text(encoding="utf-8")
        self.assertIn("nonDateIdxByTable", lf_js)
        self.assertIn("sort_orders", lf_js)

        ee = (self.root / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertNotIn("useDirtyRect:wanted==='canvas'", ee)
        self.assertNotIn("useDirtyRect:renderer==='canvas'", ee)

    def test_r72_phase2_relationship_model_and_calendar(self) -> None:
        rm = (self.root / "backend" / "services" / "relationship_model.py").read_text(encoding="utf-8")
        self.assertIn("def _detect_day_first_values", rm)
        self.assertIn("def _parse_date_expr_polars(col_name: str):", rm)
        self.assertIn("respect_cross_filter", rm)
        self.assertIn("preloaded_frames", rm)
        self.assertIn("Circular active relationship path detected", rm)
        self.assertIn("Duplicate active relationship", rm)

    def test_r72_phase3_cloud_and_hybrid_sync(self) -> None:
        gp = (self.root / "backend" / "services" / "cloud_connectors" / "gdrive_provider.py").read_text(encoding="utf-8")
        self.assertIn("text/tab-separated-values", gp)
        self.assertIn('".pq"', gp)

        cid = (self.root / "desktop" / "widgets" / "cloud_import_dialog.py").read_text(encoding="utf-8")
        self.assertIn("interactive: bool = True", cid)

        srs = (self.root / "backend" / "services" / "session_refresh_service.py").read_text(encoding="utf-8")
        self.assertIn("_refresh_model_slicers", srs)
        self.assertIn("list_metrics", srs)

        up = (self.root / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        self.assertIn("_on_multi_cloud_sync_partial_failed", up)
        self.assertIn('rebuilt["preloaded_frames"]', up)

        dp = (self.root / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("_on_dash_multi_cloud_partial_failed", dp)
        self.assertIn('rebuilt["preloaded_frames"]', dp)

        sb = (self.root / "desktop" / "session_bridge.py").read_text(encoding="utf-8")
        self.assertIn("recompute_derived_tables(_dm)", sb)

    def test_r72_phase4_chart_settings_symmetry(self) -> None:
        base_src = (self.root / "desktop" / "widgets" / "analysis_settings" / "base.py").read_text(encoding="utf-8")
        self.assertIn("spin._sync_slider = _sync_slider", base_src)
        self.assertIn("pair_w = min(int(width), 108)", base_src)

        stat_src = (self.root / "desktop" / "widgets" / "analysis_settings" / "statistical.py").read_text(encoding="utf-8")
        self.assertIn('want.strip().lower() == "webgl"', stat_src)
        self.assertIn('w._sync_slider(coerced)', stat_src)

        out_src = (self.root / "desktop" / "widgets" / "analysis_settings" / "outlier.py").read_text(encoding="utf-8")
        self.assertIn("if 'render_mode' in v:", out_src)

        an_src = (self.root / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertIn('new_model["default_title"] = default_title', an_src)

    def test_r72_phase5_gpu_bootstrap_performance_and_data_studio(self) -> None:
        import os
        import tempfile
        from unittest import mock
        from desktop import gpu_bootstrap as gb

        gpu_src = (self.root / "desktop" / "gpu_bootstrap.py").read_text(encoding="utf-8")
        self.assertNotIn("--ozone-platform=wayland", gpu_src)
        self.assertNotIn("--use-angle=gl", gpu_src)
        self.assertNotIn("QT_ANGLE_PLATFORM", gpu_src)
        self.assertIn("QTWEBENGINE_FORCE_USE_GBM", gpu_src)
        self.assertIn("os.getpid()", gpu_src)

        # Verify default auto mode on Linux Wayland Mesa does NOT inject invalid or blocklist-bypassing flags
        with tempfile.TemporaryDirectory() as td:
            state_file = Path(td) / "gpu_state.json"
            fake_linux_probe = {
                "os": "linux", "headless": False, "headless_reason": "",
                "display_server": "wayland", "vendors": ["amd"],
                "primary_vendor": "amd", "has_hardware_gpu": True,
                "nvidia_proprietary": False, "nvidia_driver_major": None,
                "nvidia_drm_modeset": None, "render_nodes": ["/dev/dri/renderD128"],
                "devices": ["AMD Radeon"],
            }
            env_clean = {k: v for k, v in os.environ.items() if k not in (
                "CI", "LYTRIZE_SOFTWARE_GL", "QTWEBENGINE_CHROMIUM_FLAGS", "QSG_RHI_BACKEND",
            )}
            with mock.patch.object(gb, "get_gpu_state_path", return_value=state_file),                  mock.patch.dict(os.environ, env_clean, clear=True),                  mock.patch.object(gb, "probe_gpu_environment", return_value=fake_linux_probe):
                res_lin = gb.configure_gpu_environment()
                flags = res_lin["applied_env"]["QTWEBENGINE_CHROMIUM_FLAGS"]
                self.assertEqual(res_lin["effective_mode"], "gpu")
                self.assertNotIn("--ozone-platform=wayland", flags)
                self.assertNotIn("--ignore-gpu-blocklist", flags)
                self.assertNotIn("--use-angle=gl", flags)

        app_src = (self.root / "desktop" / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("app.aboutToQuit.connect(mark_boot_healthy)", app_src)

        rc_src = (self.root / "desktop" / "widgets" / "report_canvas.py").read_text(encoding="utf-8")
        self.assertIn("renderProcessTerminated.connect(self._on_render_process_terminated)", rc_src)
        self.assertIn("_last_html_digest", rc_src)

        mg_src = (self.root / "backend" / "assets" / "echarts" / "lytrize_map_gl.js").read_text(encoding="utf-8")
        self.assertIn("failIfMajorPerformanceCaveat: !global.__lytrizeForceWebGL", mg_src)

        dcp_src = (self.root / "desktop" / "pages" / "data_cleaner_panel.py").read_text(encoding="utf-8")
        self.assertIn("re.compile(pattern).groups > 0", dcp_src)

        ps_src = (self.root / "backend" / "services" / "pipeline_service.py").read_text(encoding="utf-8")
        self.assertIn("_re.compile(pattern).groups > 0", ps_src)

        dpr_src = (self.root / "backend" / "services" / "data_profiler.py").read_text(encoding="utf-8")
        self.assertIn('raw_mn, raw_mx = row.get("min"), row.get("max")', dpr_src)

        asp_src = (self.root / "desktop" / "widgets" / "applied_steps_panel.py").read_text(encoding="utf-8")
        self.assertIn("except OSError as exc:", asp_src)


class TestProductionAuditFixesR73(unittest.TestCase):
    """Patch r73: P0 circular-import DAG fix, Composable Guided Metrics, QComboBox polish, iGPU runtime."""

    root = Path(__file__).resolve().parent.parent

    def test_r73_cold_subprocess_import_both_orders_no_circular_import(self) -> None:
        import subprocess
        import sys

        for mod in ("services.polars_chart_service", "services.polars_map_chart_service"):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    f"import sys; sys.path.insert(0, {str(self.root / 'backend')!r}); "
                    f"import {mod} as m; assert callable(m._number_format)",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"Cold import failed for {mod}:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}",
            )

        pm_src = (self.root / "backend" / "services" / "polars_map_chart_service.py").read_text(encoding="utf-8")
        self.assertIn("from services._chart_helpers import", pm_src)
        self.assertNotIn("from services.polars_chart_service import", pm_src)

    def test_r73_composable_guided_metrics_and_fx_toolbar_placeholders(self) -> None:
        mp = (self.root / "desktop" / "pages" / "metrics_panel.py").read_text(encoding="utf-8")
        self.assertIn("— Insert column —", mp)
        self.assertIn("— Insert metric —", mp)
        self.assertIn("— Insert function —", mp)
        self.assertIn("def _compose_guided_formula", mp)
        self.assertIn("def _format_condition_literal", mp)
        self.assertIn("class _MetricPreviewWorker", mp)
        self.assertIn("cursor_back=back", mp)
        self.assertNotIn("DIVIDE(SUM(Exited), COUNT_ROWS()) * 100", mp)

    def test_r73_combobox_first_open_lag_fixes(self) -> None:
        app_src = (self.root / "desktop" / "app.py").read_text(encoding="utf-8")
        self.assertIn("UI_AnimateCombo", app_src)
        self.assertIn("UI_FadeMenu", app_src)

        th_src = (self.root / "desktop" / "theme.py").read_text(encoding="utf-8")
        self.assertIn("def polish(self, widget):", th_src)
        self.assertIn("setUniformItemSizes(True)", th_src)
        self.assertIn("ScrollPerPixel", th_src)

    def test_r73_igpu_runtime_verification_and_low_cpu_guards(self) -> None:
        gb_src = (self.root / "desktop" / "gpu_bootstrap.py").read_text(encoding="utf-8")
        self.assertIn("def record_runtime_renderer", gb_src)
        self.assertIn("runtime_hw_verified", gb_src)

        rc_src = (self.root / "desktop" / "widgets" / "report_canvas.py").read_text(encoding="utf-8")
        self.assertIn("Accelerated2dCanvasEnabled", rc_src)
        self.assertIn("def _probe_runtime_gpu_renderer", rc_src)
        self.assertIn("LifecycleState.Frozen", rc_src)
        self.assertIn("cur_digest != getattr(self, \"_last_html_digest\", \"\")", rc_src)

        ad_src = (self.root / "backend" / "assets" / "echarts" / "lytrize_adapter.js").read_text(encoding="utf-8")
        self.assertIn("animationThreshold: Number(display.animation_threshold || 1500)", ad_src)

        ee_src = (self.root / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("_lyRangeRaf=requestAnimationFrame", ee_src)


class TestSemanticDecimalsAndSliderSlicerR74(unittest.TestCase):
    """Patch r74: Fix int('auto') metric chart crash and unresponsive numeric slider slicer."""

    root = Path(__file__).resolve().parent.parent

    def test_r74_semantic_metric_auto_decimals_no_int_crash(self) -> None:
        pcs = (self.root / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        self.assertNotIn('lay["value_decimals"] = int(first_spec.decimals)', pcs)
        self.assertIn("isinstance(_m_dec, int)", pcs)

    def test_r74_numeric_slider_slicer_bounds_step_and_box_handler(self) -> None:
        dp = (self.root / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("def _find_model_frame_for_col", dp)

        re_src = (self.root / "backend" / "modules" / "report_editor.py").read_text(encoding="utf-8")
        self.assertIn("if (hiStep == null || hiStep === '' || !(Number(hiStep) > 0)) hiStep = loStep;", re_src)
        self.assertIn("function lyParseBoxVal(raw)", re_src)
        self.assertIn("loVal = Math.max(loMin, Math.min(loMax, Number(loVal)));", re_src)

        ee_src = (self.root / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("var isEpoch=low.getAttribute('data-ly-epoch')==='1'||box.type==='date';", ee_src)
        self.assertIn('<input type="number" class="ly-range-date"', ee_src)


class TestPostR74AuditHardeningR75(unittest.TestCase):
    """Patch r75: Disable ECharts useDirtyRect hover glitch, sync numeric slider boxes,
    multi-metric/multi-secondary Time Series & Line/Area parity, and sparse split-by intelligence."""

    root = Path(__file__).resolve().parent.parent

    def test_r75_1_no_use_dirty_rect_hover_white_column(self) -> None:
        ewv = (self.root / "desktop" / "widgets" / "echarts_web_view.py").read_text(encoding="utf-8")
        ee = (self.root / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertNotIn("useDirtyRect:true", ewv)
        self.assertNotIn("useDirtyRect: true", ewv)
        self.assertNotIn("useDirtyRect:wanted==='canvas'", ee)
        self.assertNotIn("useDirtyRect:renderer==='canvas'", ee)

    def test_r75_2_numeric_slider_end_boxes_sync_outside_epoch(self) -> None:
        ee = (self.root / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("var fmtVal=function(v){return epoch?fmt(v):String(v);};", ee)
        self.assertIn("if(loBox&&document.activeElement!==loBox) loBox.value=fmtVal(low.value);", ee)
        self.assertIn("if(hiBox&&document.activeElement!==hiBox) hiBox.value=fmtVal(high.value);", ee)
        self.assertIn("if(!low||!high)return;\n    lyClampRange(low);", ee)

    def test_r75_3_and_4_multi_select_time_series_and_line_area_config(self) -> None:
        ts_ui = (self.root / "desktop" / "widgets" / "analysis_settings" / "time_series.py").read_text(encoding="utf-8")
        self.assertIn("self._combo_y = multi_select_combo(nums)", ts_ui)
        self.assertIn("self._combo_dual = multi_select_combo(nums)", ts_ui)

        la_ui = (self.root / "desktop" / "widgets" / "analysis_settings" / "line_area.py").read_text(encoding="utf-8")
        self.assertIn("self._combo_dual = multi_select_combo(nums)", la_ui)
        self.assertIn("_lbl_split_hint", la_ui)

        pcs = (self.root / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        for key in ('"dual_y"', '"dual_y_col"', '"dual_y_cols"', '"dual_y_ts"'):
            self.assertIn(key, pcs)

        # Runtime check of analysis_service.build_analysis_config
        import sys
        b_dir = str(self.root / "backend")
        if b_dir not in sys.path:
            sys.path.insert(0, b_dir)
        from services.analysis_service import build_analysis_config

        class _StubDf:
            columns = ["date", "country", "city", "max_temp_c", "min_temp_c", "mean_temp_c", "cloud_pct", "radiation"]
        roles = {"datetime": ["date"], "categorical": ["country", "city"],
                 "numeric": ["max_temp_c", "min_temp_c", "mean_temp_c", "cloud_pct", "radiation"]}
        ts_cfg = build_analysis_config(
            "time_series",
            _StubDf(),
            {"x": "date", "y": ["max_temp_c", "min_temp_c"],
             "dual_y_ts": ["cloud_pct", "radiation", "max_temp_c"],
             "agg": "Avg", "dual_y_agg": "Sum", "date_part": "Month Name"},
            roles,
        )
        self.assertEqual(ts_cfg["y_cols"], ["max_temp_c", "min_temp_c"])
        self.assertEqual(ts_cfg["dual_y_cols"], ["cloud_pct", "radiation"])
        self.assertEqual(ts_cfg["dual_y_col"], "cloud_pct")

        la_cfg = build_analysis_config(
            "line_area",
            _StubDf(),
            {"x": "country", "y": ["max_temp_c", "min_temp_c"],
             "dual_y": ["cloud_pct", "radiation", "min_temp_c"],
             "agg": "Sum", "dual_y_agg": "Avg"},
            roles,
        )
        self.assertEqual(la_cfg["y_cols"], ["max_temp_c", "min_temp_c"])
        self.assertEqual(la_cfg["dual_y_cols"], ["cloud_pct", "radiation"])
        self.assertEqual(la_cfg["dual_y_col"], "cloud_pct")

    def test_r75_5_adapter_null_tooltip_filter_and_live_filter_multi_series_js(self) -> None:
        import json, shutil, subprocess
        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        adapter_path = str(self.root / "backend" / "assets" / "echarts" / "lytrize_adapter.js")
        lf_path = str(self.root / "backend" / "assets" / "echarts" / "lytrize_live_filter.js")
        script = f"""
        const fs = require('fs');
        global.window = global;
        global.document = {{ createElement: () => ({{ getContext: () => null }}), documentElement: {{}} }};
        eval(fs.readFileSync({json.dumps(adapter_path)}, 'utf8'));
        eval(fs.readFileSync({json.dumps(lf_path)}, 'utf8'));

        // 1. Adapter tooltip skips null/NaN rows on axis trigger & renders adv_notice on line_area
        const model = {{
          schema_version: 1,
          kind: 'chart',
          uid: 'r75-test',
          chart_type: 'line_area',
          title: 'Test',
          data: {{
            dimensions: ['country', 'city', 'temp'],
            series: [
              {{ id: 'temp__Paris', name: 'Paris', type: 'bar', values: [['France', 12.7], ['Germany', null]] }},
              {{ id: 'temp__Berlin', name: 'Berlin', type: 'bar', values: [['France', null], ['Germany', 10.5]] }},
              {{ id: 'rad-secondary', name: 'Mean rad', type: 'line', axis: 1, values: [['France', 13.5], ['Germany', 11.2]] }}
            ]
          }},
          display: {{ dual_axis: true, adv_notice: "Each 'city' maps to a single 'country' — shown as bars." }}
        }};
        const opt = window.LytrizeEChartsAdapter.buildOption(model, 800, 420, null);
        const tipHtml = opt.tooltip.formatter([
          {{ axisValueLabel: 'France', seriesName: 'Paris', seriesIndex: 0, value: 12.7, marker: 'o ' }},
          {{ axisValueLabel: 'France', seriesName: 'Berlin', seriesIndex: 1, value: null, marker: 'o ' }},
          {{ axisValueLabel: 'France', seriesName: 'Mean rad', seriesIndex: 2, value: 13.5, marker: 'o ' }}
        ]);
        if (!tipHtml.includes('Paris') || tipHtml.includes('Berlin') || !tipHtml.includes('Mean rad')) {{
          throw new Error('Unexpected tooltip HTML: ' + tipHtml);
        }}
        const hasNotice = (opt.graphic || []).some(g => g.id === 'lytrize-adv-notice');
        if (!hasNotice) throw new Error('Expected adv_notice graphic on line_area');
        if (opt.series[0].labelLayout && opt.series[0].labelLayout.moveOverlap) {{
          throw new Error('Dense >=3 series should not force shiftY overlap');
        }}

        // 2. Live filter multi-metric + multi-secondary time_series & sparse split-by line_area
        const payload = {{
          columns: ['date', 'country', 'city', 't_max', 't_min', 'cloud', 'rad'],
          rows: [
            ['2024-01-10', '2024-02-10'],
            ['France', 'Germany'],
            ['Paris', 'Berlin'],
            [10, 20],
            [2, 8],
            [50, 70],
            [12, 18]
          ]
        }};
        const tsModel = {{
          chart_type: 'time_series',
          data: {{ dimensions: ['date'], series: [] }},
          recipe: {{ config: {{ x: 'date', y: ['t_max', 't_min'], dual_y_cols: ['cloud', 'rad'], agg: 'Avg', dual_y_agg: 'Avg', date_part: 'Month Name' }} }}
        }};
        const tsOut = window.LytrizeLiveFilter.rebuildModel(tsModel, payload, [0, 1]);
        if (!tsOut || tsOut.data.series.length !== 4) {{
          throw new Error('Expected 4 time_series series (2 primary + 2 secondary), got ' + (tsOut && tsOut.data.series.length));
        }}
        const tsAxes = tsOut.data.series.map(s => Number(s.axis || 0));
        if (tsAxes.join(',') !== '0,0,1,1') throw new Error('Wrong ts axes: ' + tsAxes);

        const laModel = {{
          chart_type: 'line_area',
          data: {{ dimensions: ['country'], series: [] }},
          recipe: {{ config: {{ x: 'country', y: ['t_max'], color_col: 'city', dual_y_cols: ['cloud', 'rad'], agg: 'Sum', dual_y_agg: 'Avg' }} }}
        }};
        const laOut = window.LytrizeLiveFilter.rebuildModel(laModel, payload, [0, 1]);
        if (!laOut || laOut.data.series.length !== 4) {{
          throw new Error('Expected 4 line_area series (2 sparse bars + 2 secondary lines), got ' + (laOut && laOut.data.series.length));
        }}
        if (laOut.data.series[0].type !== 'bar' || laOut.data.series[1].type !== 'bar') {{
          throw new Error('Expected sparse split-by primary series to render as bars');
        }}
        if (laOut.data.series[2].axis !== 1 || laOut.data.series[3].axis !== 1) {{
          throw new Error('Expected 2 secondary series on axis 1');
        }}
        console.log('NODE_R75_OK');
        """
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Node r75 check failed: {proc.stderr}\n{proc.stdout}")
        self.assertIn("NODE_R75_OK", proc.stdout)


class TestReleaseHardeningR76(unittest.TestCase):
    """Release-hardening r76 (Tracks 2, 3, 5, 6): Slicers, KPI Polarity, Session Dirty-State, Atomic Backup."""

    def test_track2_slicer_dialog_and_editor_sync_hardening(self):
        dlg = (REPO_ROOT / "desktop" / "widgets" / "slicer_dialog.py").read_text(encoding="utf-8")
        # _on_column_changed must run BEFORE _load_existing so widget selection is not wiped
        idx_col = dlg.find("self._on_column_changed(")
        idx_load = dlg.find("self._load_existing()")
        self.assertGreater(idx_col, 0)
        self.assertGreater(idx_load, idx_col)
        # Inside _load_existing, _on_column_changed must run before cb_widget.setCurrentIndex
        load_body = dlg[dlg.find("def _load_existing"):]
        self.assertLess(
            load_body.find("self._on_column_changed("),
            load_body.find("self.cb_widget.setCurrentIndex"),
        )

        ed = (REPO_ROOT / "backend" / "modules" / "report_editor.py").read_text(encoding="utf-8")
        self.assertIn("existingBody.contains(document.activeElement)", ed)
        self.assertIn("dataset.lyStructSignature", ed)
        self.assertIn('input[type="range"]', ed)
        self.assertIn(".ly-range-date", ed)

        dash = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        edit_slicer_fn = dash[dash.find("def _on_edit_slicer"):dash.find("def _on_edit_slicer") + 2500]
        self.assertIn("base_table", edit_slicer_fn)

        ana = (REPO_ROOT / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        add_slicer_fn = ana[ana.find("def _on_add_chart_slicer"):ana.find("def _on_add_chart_slicer") + 2500]
        self.assertIn('slicer["table"]', add_slicer_fn)

    def test_track3_kpi_canonical_polarity_and_node_runtime(self):
        kpi_py = (REPO_ROOT / "backend" / "services" / "kpi_service.py").read_text(encoding="utf-8")
        self.assertIn("trend_polarity", kpi_py)
        self.assertIn("trend_direction", kpi_py)
        self.assertIn("trend_date_col", kpi_py)
        self.assertIn(r"\u25b2 New", kpi_py)
        self.assertIn(r"\u2014 0.0%", kpi_py)

        exp_py = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("trend_polarity", exp_py)
        self.assertIn("#94a3b8", exp_py)
        self.assertNotIn("delta_text.startswith('\u25bc')", exp_py)

        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        lf_path = str(REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_live_filter.js")
        script = f"""
        global.window = global;
        require({lf_path!r});
        const LF = window.LytrizeLiveFilter;
        const payload = {{
          columns: ['dt', 'cost', 'flat_v', 'zero_v', 'loss_v'],
          types: ['datetime', 'numeric', 'numeric', 'numeric', 'numeric'],
          rows: [
            ['2026-01-01', '2026-02-01', '2026-03-01', '2026-04-01'],
            [100, 90, 80, 60],
            [50, 50, 50, 50],
            [0, 0, 10, 25],
            [-100, -80, -60, -40]
          ]
        }};
        const idx = [0, 1, 2, 3];
        // 1. Inverted KPI falling (100 -> 60): good polarity + downward numeric glyph ▼ 40.0%
        const inv = LF.recomputeKpi({{ kpi_key: 'sum', col: 'cost', trend_date_col: 'dt', sparkline: {{ enabled: true, color_mode: 'invert' }} }}, payload, idx);
        if (!inv || inv.trend_polarity !== 'good' || inv.trend_direction !== 'up' || !String(inv.delta).startsWith('\u25bc')) {{
          throw new Error('Inverted falling KPI failed: ' + JSON.stringify(inv));
        }}
        // 2. Flat KPI (50 -> 50): neutral + flat + '— 0.0%'
        const flat = LF.recomputeKpi({{ kpi_key: 'sum', col: 'flat_v', trend_date_col: 'dt', sparkline: {{ enabled: true }} }}, payload, idx);
        if (!flat || flat.trend_polarity !== 'neutral' || flat.trend_direction !== 'flat' || flat.delta !== '\u2014 0.0%') {{
          throw new Error('Flat KPI failed: ' + JSON.stringify(flat));
        }}
        // 3. Zero-baseline growth (0 -> 25): good + up + '▲ New'
        const zb = LF.recomputeKpi({{ kpi_key: 'sum', col: 'zero_v', trend_date_col: 'dt', sparkline: {{ enabled: true }} }}, payload, idx);
        if (!zb || zb.trend_polarity !== 'good' || zb.trend_direction !== 'up' || zb.delta !== '\u25b2 New') {{
          throw new Error('Zero-baseline KPI failed: ' + JSON.stringify(zb));
        }}
        // 4. Negative-baseline recovery (-100 -> -40): good + up (not forced bad!)
        const rec = LF.recomputeKpi({{ kpi_key: 'sum', col: 'loss_v', trend_date_col: 'dt', sparkline: {{ enabled: true }} }}, payload, idx);
        if (!rec || rec.trend_polarity !== 'good' || rec.trend_direction !== 'up') {{
          throw new Error('Negative-baseline recovery KPI failed: ' + JSON.stringify(rec));
        }}
        console.log('NODE_R76_KPI_OK');
        """
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Node r76 KPI check failed: {proc.stderr}\n{proc.stdout}")
        self.assertIn("NODE_R76_KPI_OK", proc.stdout)

    def test_track5_saved_session_vs_resume_work_dirty_state(self):
        sb = (REPO_ROOT / "desktop" / "session_bridge.py").read_text(encoding="utf-8")
        self.assertIn("def compute_work_fingerprint", sb)
        self.assertIn("def is_dirty", sb)
        self.assertIn("def mark_saved", sb)
        self.assertIn("def mark_clean", sb)
        self.assertIn("if not force and not self.is_dirty:", sb)

        mw = (REPO_ROOT / "desktop" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn('if not getattr(self.bridge, "is_dirty", False):', mw)
        self.assertIn('if user_id and getattr(self.bridge, "is_dirty", False):', mw)

        hp = (REPO_ROOT / "desktop" / "pages" / "home_page.py").read_text(encoding="utf-8")
        dismiss_fn = hp[hp.find("def _dismiss_resume"):hp.find("def _dismiss_resume") + 900]
        self.assertIn("clear_draft", dismiss_fn)
        self.assertIn("mark_clean", dismiss_fn)

        dp = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn('if user_id and getattr(bridge, "is_dirty", False):', dp)
        self.assertIn("self.bridge.mark_saved(", dp)

    def test_track6_atomic_backup_and_fail_loud_db_import(self):
        db_src = (REPO_ROOT / "backend" / "modules" / "database.py").read_text(encoding="utf-8")
        self.assertIn('"source", "created_at", "updated_at"', db_src)
        imp_tail = db_src[db_src.find('log.error("import_sessions_from_dict failed'):]
        self.assertIn("raise", imp_tail[:120])

        pp_src = (REPO_ROOT / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        self.assertIn("_MAX_MANIFEST_BYTES", pp_src)
        self.assertIn("compress_type=zipfile.ZIP_STORED", pp_src)
        self.assertIn("tempfile.mkstemp(", pp_src)
        self.assertIn("def _rollback_committed_backup", pp_src)
        self.assertIn(r'or "\\" in uri', pp_src)
        self.assertIn("uri_remap", pp_src)
        self.assertIn("home_page", pp_src[pp_src.find("def _on_backup_restored"):pp_src.find("def _on_backup_restored") + 1400])


class TestReleaseHardeningR77(unittest.TestCase):
    """Release r77: Unified legend renaming, chart settings sync, board undo/redo,
    multi-page export reflow + hash routing, and relational modeling hardening."""

    def test_track1_unified_legend_rename_and_split_skip(self):
        import subprocess
        from chart_display import extract_tooltip_fields

        # 1. Python extract_tooltip_fields skips raw categorical split series (axis 0)
        #    while keeping secondary-axis aggregated series and unsplit aggregated series.
        split_model = {
            "chart_type": "categorical_bar",
            "recipe": {"config": {"color_col": "Region"}},
            "data": {
                "x": ["Q1", "Q2"],
                "series": [
                    {"name": "North", "axis": 0, "values": [10, 20]},
                    {"name": "South", "axis": 0, "values": [15, 25]},
                    {"name": "Avg Margin", "axis": 1, "values": [0.2, 0.3]},
                ],
            },
        }
        fields = extract_tooltip_fields(split_model)
        keys = [f["key"] for f in fields]
        self.assertNotIn("North", keys)
        self.assertNotIn("South", keys)
        self.assertIn("Avg Margin", keys)

        unsplit_model = {
            "chart_type": "line_area",
            "params": {},
            "data": {
                "x": ["Jan", "Feb"],
                "series": [
                    {"name": "Sum Sales", "axis": 0, "values": [100, 200]},
                    {"name": "Avg Profit", "axis": 1, "values": [12, 24]},
                ],
            },
        }
        u_fields = extract_tooltip_fields(unsplit_model)
        self.assertIn("Sum Sales", [f["key"] for f in u_fields])
        self.assertIn("Avg Profit", [f["key"] for f in u_fields])

        # 2. Node.js runtime verification of lytrize_adapter.js option.legend.formatter
        js_probe = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync('backend/assets/echarts/lytrize_adapter.js', 'utf8');
const sandbox = { window: {}, console };
sandbox.window = sandbox;
vm.runInNewContext(code, sandbox);
const adapter = sandbox.LytrizeEChartsAdapter;
const model = {
  schema_version: 1,
  kind: 'chart',
  chart_type: 'categorical',
  title: 'Sales & Profit',
  data: {
    dimensions: ['A', 'B'],
    series: [
      { name: 'Sum Sales', values: [10, 20], axis: 0 },
      { name: 'Avg Profit', values: [2, 4], axis: 1 },
    ],
  },
  recipe: {
    layout: { legend_labels: { 'Avg Profit': 'Mean Margin' } },
  },
  display: {
    legend: { show: true },
    typography: { tooltip_labels: { 'Sum Sales': 'Total Revenue' } },
  },
};
const opt = adapter.buildOption(model, 600, 320);
const fmt = opt && opt.legend && opt.legend.formatter;
if (typeof fmt !== 'function') throw new Error('legend.formatter missing');
const r1 = fmt('Sum Sales');
const r2 = fmt('Avg Profit');
if (r1 !== 'Total Revenue') throw new Error('Expected Total Revenue, got ' + r1);
if (r2 !== 'Mean Margin') throw new Error('Expected Mean Margin, got ' + r2);
console.log('OK:' + r1 + '|' + r2);
"""
        proc = subprocess.run(
            ["node", "-e", js_probe],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("OK:Total Revenue|Mean Margin", proc.stdout)

    def test_track4_categorical_prefill_layout_syncs_value_labels(self):
        cat_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "categorical.py").read_text(encoding="utf-8")
        prefill_fn = cat_src[cat_src.find("def prefill_layout"):cat_src.find("def prefill_layout") + 2200]
        self.assertIn("_ck_primary_values", prefill_fn)
        self.assertIn("_ck_secondary_values", prefill_fn)
        self.assertIn("primary_show_value_labels", prefill_fn)
        self.assertIn("secondary_show_value_labels", prefill_fn)

    def test_track7_board_history_runtime_and_ui_wiring(self):
        from services.board_history import BoardHistory, is_geometry_only_delta

        h = BoardHistory(max_steps=5, coalesce_ms=300.0)
        s0 = {"tile_geometry": {"c1": {"x": 0, "y": 0, "w": 400, "h": 300}}, "kpis": [], "slicers": [], "chart_notes": {}, "charts": [{"uid": "c1"}], "pages": {"active": "p1", "pages": ["p1"], "chart_pages": {"c1": "p1"}}}
        s1 = {"tile_geometry": {"c1": {"x": 20, "y": 0, "w": 400, "h": 300}}, "kpis": [], "slicers": [], "chart_notes": {}, "charts": [{"uid": "c1"}], "pages": {"active": "p1", "pages": ["p1"], "chart_pages": {"c1": "p1"}}}
        s2 = {"tile_geometry": {"c1": {"x": 80, "y": 0, "w": 400, "h": 300}}, "kpis": [], "slicers": [], "chart_notes": {}, "charts": [{"uid": "c1"}], "pages": {"active": "p1", "pages": ["p1"], "chart_pages": {"c1": "p1"}}}

        self.assertTrue(is_geometry_only_delta(s0, s1))
        # Rapid 100ms nudge on same coalesce_key coalesces into one undo step
        self.assertTrue(h.record(s0, label="Move card", coalesce_key="geom:c1", now=10.0))
        self.assertFalse(h.record(s1, label="Move card", coalesce_key="geom:c1", now=10.1))
        # Undo restores s0 in one step and pushes s2 onto redo
        undone = h.undo(s2)
        self.assertIsNotNone(undone)
        self.assertEqual(undone["tile_geometry"]["c1"]["x"], 0)
        self.assertTrue(h.can_redo)
        redone = h.redo(s0)
        self.assertIsNotNone(redone)
        self.assertEqual(redone["tile_geometry"]["c1"]["x"], 80)
        # run_applying suppresses recursive recording
        recorded_during_apply = h.run_applying(lambda: h.record(s0, label="noop", now=20.0))
        self.assertFalse(recorded_during_apply)

        # Structural wiring across editor, canvas, dashboard, main_window
        re_src = (REPO_ROOT / "backend" / "modules" / "report_editor.py").read_text(encoding="utf-8")
        self.assertIn("__lytrizeApplyGeometryMap", re_src)
        self.assertIn("'__history__'", re_src)
        rc_src = (REPO_ROOT / "desktop" / "widgets" / "report_canvas.py").read_text(encoding="utf-8")
        self.assertIn("history_requested = Signal(str)", rc_src)
        self.assertIn("BackButton", rc_src)
        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("def undo_board_step", dp_src)
        self.assertIn("def redo_board_step", dp_src)
        mw_src = (REPO_ROOT / "desktop" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn("def _active_page_key", mw_src)
        self.assertIn("undo_board_step", mw_src)
        self.assertIn("BackButton", mw_src)

    def test_track8_multipage_export_hash_routing_and_3d_maplibre_reflow(self):
        exp_src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        tabs_block = exp_src[exp_src.find("_PAGE_TABS_JS ="):exp_src.find("def _hex_luminance")]
        self.assertIn("#page=", tabs_block)
        self.assertIn("hashchange", tabs_block)
        self.assertNotIn("localStorage", tabs_block)
        self.assertIn("__lytrize3dModel", tabs_block)
        self.assertIn("__lytrizeMaplibre", tabs_block)
        self.assertIn("__lytrizeRefreshBanner", tabs_block)
        # Strictly no USERELATIONSHIP online-service bloat in exported HTML
        self.assertNotIn("USERELATIONSHIP", exp_src)

    def test_track9_relational_model_hardening_and_js_table_scoping(self):
        import subprocess
        from services.relationship_model import ModelTable, Relationship, RelationshipModel
        from services.semantic_model import MetricSpec

        model = RelationshipModel(default_table="orders")
        model.tables["orders"] = ModelTable(name="orders", role="fact", rows=100, cols=3, columns=["id", "cust_id", "amount"])
        model.tables["customers"] = ModelTable(name="customers", role="dim", rows=20, cols=2, columns=["id", "region"])
        model.relationships.append(
            Relationship(from_table="orders", from_col="cust_id", to_table="customers", to_col="id", cardinality="N:1", cross_filter="single")
        )
        model.semantic_catalog.add_metric(MetricSpec(name="Total Rev", formula="SUM(orders[amount])", table_hint="orders"))

        # 1. Lookup resolution (respect_cross_filter=False) works in both directions,
        #    while single-direction cross-filter propagation blocks N -> 1 (orders -> customers filtering customers)
        self.assertIsNotNone(model.shortest_path("orders", "customers", respect_cross_filter=True))
        self.assertIsNone(model.shortest_path("customers", "orders", respect_cross_filter=True))
        self.assertIsNotNone(model.shortest_path("customers", "orders", respect_cross_filter=False))

        # 2. structural_signature() changes deterministically on cross_filter edit
        sig1 = model.structural_signature()
        model.relationships[0].cross_filter = "both"
        sig2 = model.structural_signature()
        self.assertNotEqual(sig1, sig2)
        self.assertIsNotNone(model.shortest_path("customers", "orders", respect_cross_filter=True))

        # 3. rename_column_in_relationships propagates into semantic_catalog
        model.rename_column_in_relationships("orders", "amount", "net_amount")
        self.assertEqual(model.semantic_catalog.get_by_name("Total Rev").formula, "SUM(orders[net_amount])")

        # 4. Precision-safe string key coercion (no Float64 key cast) & dedup warnings
        rm_src = (REPO_ROOT / "backend" / "services" / "relationship_model.py").read_text(encoding="utf-8")
        self.assertNotIn("pl.col(left_col).cast(pl.Float64)", rm_src)
        self.assertNotIn("_f_cmp.cast(pl.Float64)", rm_src)
        self.assertIn("self.last_dedup_warnings", rm_src)
        ap_src = (REPO_ROOT / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertIn("structural_signature", ap_src)
        self.assertIn("last_dedup_warnings", ap_src)

        # 5. Node.js runtime test: lytrize_live_filter.js MUST NOT fall back to bare orders.id
        #    when slicer has explicit s.table='customers' and s.column='id'
        js_probe = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync('backend/assets/echarts/lytrize_live_filter.js', 'utf8');
const sandbox = { self: {}, window: {}, console };
sandbox.window = sandbox;
sandbox.self = sandbox;
vm.runInNewContext(code, sandbox);
const lf = sandbox.LytrizeLiveFilter;
const payload = {
  table: 'orders',
  columns: ['id', 'amount'],
  rows: [[1, 2, 3], [100, 200, 300]],
  dtypes: { id: 'int64', amount: 'int64' },
  total_rows: 3,
};
const slicers = [{ uid: 's1', table: 'customers', column: 'id', kind: 'in', values: ['1'] }];
const idx1 = lf.filterRowIndexes(payload, slicers, { s1: ['1'] }, '__any__');
if (idx1.length !== 3) throw new Error('Expected all 3 orders rows kept (unmatched table), got ' + idx1.length);
// Now test matching qualified column customers.id IS filtered
const payload2 = {
  table: 'orders',
  columns: ['id', 'customers.id', 'amount'],
  rows: [[1, 2, 3], [99, 1, 99], [100, 200, 300]],
  dtypes: { id: 'int64', 'customers.id': 'int64', amount: 'int64' },
  total_rows: 3,
};
const idx2 = lf.filterRowIndexes(payload2, slicers, { s1: ['1'] }, '__any__');
if (idx2.length !== 1 || idx2[0] !== 1) throw new Error('Expected only row 1 kept via customers.id, got ' + JSON.stringify(idx2));
console.log('OK:table_scoped_filter');
"""
        proc = subprocess.run(
            ["node", "-e", js_probe],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("OK:table_scoped_filter", proc.stdout)


class TestReleaseHardeningR78(unittest.TestCase):
    """Release r78: Prevent dangling QPushButton RuntimeError in AnalysisConfigPanel."""

    def test_config_panel_clears_and_guards_deleted_action_buttons(self):
        cp_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_config_panel.py").read_text(encoding="utf-8")
        self.assertIn("from shiboken6 import isValid as _qt_is_valid", cp_src)
        self.assertIn("def _alive_button", cp_src)
        clear_fn = cp_src[cp_src.find("def _clear_page"):cp_src.find("def _on_builder_values")]
        self.assertIn("self.btn_generate = None", clear_fn)
        self.assertIn("self.btn_regenerate = None", clear_fn)
        regen_fn = cp_src[cp_src.find("def set_regenerate_enabled"):cp_src.find("def set_actions_busy")]
        self.assertIn("self.regenerate_button()", regen_fn)
        self.assertIn("except RuntimeError:", regen_fn)
