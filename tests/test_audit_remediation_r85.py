"""Behavioral regression tests for audit remediation batch r85 (P0/P1/P2)."""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BACKEND = REPO_ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestAuditRemediationR85(unittest.TestCase):
    """Focused runtime regression tests for P0/P1/P2 findings from audit #13."""

    def test_r85_01_cloud_providers_default_init_and_sign_out(self) -> None:
        from services.cloud_connectors.auth_store import LocalTokenStore
        from services.cloud_connectors.gdrive_provider import GoogleDriveProvider
        from services.cloud_connectors.msgraph_provider import MSGraphProvider

        with tempfile.TemporaryDirectory() as td:
            db_path = str(pathlib.Path(td) / "lytrize.db")
            with patch.dict(os.environ, {"LYTRIZE_DB_PATH": db_path}):
                for prov in (GoogleDriveProvider(), MSGraphProvider(provider_id="onedrive")):
                    self.assertIsInstance(prov._store, LocalTokenStore)
                    self.assertIsInstance(prov._auth_epoch, int)
                    self.assertFalse(prov.is_authenticated())
                    prov.sign_out()
                    self.assertEqual(prov._auth_epoch, 1)

    def test_r85_02_tests_not_gitignored(self) -> None:
        gi_lines = [
            ln.strip()
            for ln in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        self.assertNotIn("tests/", gi_lines)
        self.assertNotIn("tests", gi_lines)

    def test_r85_03_no_ms_fonts_and_system_font_resolution(self) -> None:
        import chart_display
        import font_bundle

        ms_left = [
            p.name
            for p in (BACKEND / "assets" / "fonts").rglob("*")
            if p.is_file() and p.stem.lower() in font_bundle._MS_FONT_FILES
        ]
        self.assertEqual(ms_left, [])

        chart_display._installed_families_cache = None
        fake_out = MagicMock(stdout=b"Noto Sans,Noto Sans Condensed SemiBold\nCalibri\nUbuntu\n")
        with patch("subprocess.run", return_value=fake_out), patch.object(sys, "platform", "linux"):
            fams = chart_display.installed_font_families()
        self.assertIn("Noto Sans", fams)
        self.assertIn("Noto Sans Condensed SemiBold", fams)
        self.assertTrue(chart_display.font_is_available("calibri"))

        with patch.object(chart_display, "_installed_families_cache", {"Calibri", "Ubuntu"}):
            self.assertEqual(font_bundle.resolve("Calibri"), "Calibri")
            self.assertEqual(font_bundle.resolve("Ubuntu"), "Ubuntu")
            self.assertEqual(font_bundle.resolve("Cambria"), "Caladea")
            self.assertEqual(font_bundle.resolve("Helvetica"), "Carlito")
        chart_display._installed_families_cache = None

    def test_r85_04_preview_dtype_conversion_currency_strings(self) -> None:
        import polars as pl
        from services import transform_service

        s = pl.Series("price", ["$1,234.56", "€500.00", "(250.25)", "100"])
        res_f = transform_service.preview_dtype_conversion(s, "float64")
        self.assertNotIn("error", res_f)
        self.assertEqual(res_f["new_nulls"], 0)
        res_i = transform_service.preview_dtype_conversion(s, "int64")
        self.assertNotIn("error", res_i)
        self.assertEqual(res_i["new_nulls"], 0)

    def test_r85_07_csv_mid_file_latin1_collects_cleanly(self) -> None:
        from services import polars_engine

        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "mid_latin1.csv"
            with open(p, "wb") as fh:
                fh.write(b"id,name\n")
                for i in range(180_000):
                    if i == 110_000:
                        fh.write(f"{i},caf\xe9\n".encode("latin1"))
                    else:
                        fh.write(f"{i},abcdefghij\n".encode("ascii"))
            df = polars_engine.scan_csv_resilient(p).collect()
            self.assertEqual(df.height, 180_000)

    def test_r85_08_and_15_packaging_hygiene(self) -> None:
        self.assertFalse((REPO_ROOT / "packaging" / "rpm" / "lytrize.spec").exists())
        ctl = (REPO_ROOT / "packaging" / "deb" / "DEBIAN" / "control").read_text(encoding="utf-8")
        postinst = (REPO_ROOT / "packaging" / "deb" / "DEBIAN" / "postinst").read_text(encoding="utf-8")
        postrm = (REPO_ROOT / "packaging" / "deb" / "DEBIAN" / "postrm").read_text(encoding="utf-8")
        spec = (REPO_ROOT / "rpm_packaging" / "lytrize.spec").read_text(encoding="utf-8")

        self.assertIn("Offline-first", ctl)
        self.assertNotIn("Fully offline", ctl)
        self.assertIn("Offline-first", spec)
        self.assertNotIn("Fully offline", spec)
        self.assertNotIn("ln -sfn", postinst)
        self.assertNotIn("ln -sfn", spec)
        self.assertNotIn("systemctl --user", postrm)
        self.assertNotIn("systemctl --user", spec)
        self.assertNotIn('pkill -f "/opt/lytrize"', postrm)

    def test_r85_09_pie_donut_exact_overall_mean_and_median(self) -> None:
        import polars as pl
        from services.polars_chart_service import apply_pie_display_options, build_pie_chart
        from services.polars_engine import PolarsDataset

        df = pl.DataFrame({
            "grp": ["A"] * 100 + ["B"],
            "val": [10.0] * 100 + [100.0],
        })
        ds = PolarsDataset.from_polars(df, source="test", revision="r1")
        model = build_pie_chart(ds, {"x": "grp", "y": "val", "agg": "Avg"}, layout={"donut": True, "donut_center_total": True})
        self.assertIsNotNone(model)
        expected_mean = (100 * 10.0 + 100.0) / 101.0
        self.assertAlmostEqual(model["display"]["center_total_value"], expected_mean, places=6)
        updated = apply_pie_display_options(model, {"donut": True, "donut_center_total": True}, {})
        self.assertAlmostEqual(updated["display"]["center_total_value"], expected_mean, places=6)

        model_med = build_pie_chart(ds, {"x": "grp", "y": "val", "agg": "Median"}, layout={"donut": True, "donut_center_total": True})
        self.assertAlmostEqual(model_med["display"]["center_total_value"], 10.0, places=6)

    def test_r85_10_grouped_qtd_and_ytd_non_iso_dates(self) -> None:
        import polars as pl
        from services import semantic_query_planner

        df = pl.DataFrame({"d": ["01/15/2025", "02/15/2025", "04/15/2025"], "m": [10.0, 20.0, 30.0]})
        ytd = semantic_query_planner._apply_grouped_time_intel(df, "d", "m", {"kind": "ytd"})["m"].to_list()
        qtd = semantic_query_planner._apply_grouped_time_intel(df, "d", "m", {"kind": "qtd"})["m"].to_list()
        self.assertEqual(ytd, [10.0, 30.0, 60.0])
        self.assertEqual(qtd, [10.0, 30.0, 30.0])

    def test_r85_11_transform_date_no_mixed_us_eu(self) -> None:
        import polars as pl
        from services import transform_service

        s = pl.Series("d", ["03/04/2026", "04/05/2026", "23/04/2026", "01/25/2026"])
        res = transform_service.preview_dtype_conversion(s, "datetime64[ns]")
        after = res["sample"].to_dict(as_series=False)["After"] if "sample" in res else res["sample_df"].to_dict(as_series=False)["After"]
        # Row 2 ("23/04/2026") must NOT parse as EU when column order is US (%m/%d/%Y)
        self.assertIn("null", str(after[2]).lower())

    def test_r85_12_live_filter_aggr_prototype_safe(self) -> None:
        js = (BACKEND / "assets" / "echarts" / "lytrize_live_filter.js").read_text(encoding="utf-8")
        self.assertIn("var ci = Object.create(null);", js)
        self.assertIn("var g = Object.create(null), order = [];", js)

    def test_r85_16_and_17_runtime_paths_and_crash_redaction(self) -> None:
        from modules import runtime_paths
        from desktop import app as desktop_app

        with tempfile.TemporaryDirectory() as td:
            db_path = str(pathlib.Path(td) / "sub" / "lytrize.db")
            with patch.dict(os.environ, {"LYTRIZE_DB_PATH": db_path}):
                d = runtime_paths.app_data_dir()
                self.assertEqual(d, pathlib.Path(db_path).parent.resolve())
                if os.name == "posix":
                    self.assertEqual(d.stat().st_mode & 0o777, 0o700)

        red = desktop_app._redact_crash_text(
            "access_token=abc123 client_secret='xyz789' password: secret!"
        )
        self.assertNotIn("abc123", red)
        self.assertNotIn("xyz789", red)
        self.assertNotIn("secret!", red)

        app_src = (REPO_ROOT / "desktop" / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("app.aboutToQuit.connect(mark_boot_healthy)", app_src)

    def test_r85_19_relationship_diagnostics_sampled_warning_and_id_dedup(self) -> None:
        import polars as pl
        from services.relationship_model import Relationship, RelationshipModel

        dim = pl.DataFrame({"k": [1, 1, 2], "store_code": [100, 200, 300], "sales": [10.0, 20.0, 30.0]})
        fact = pl.DataFrame({"k": [1, 2], "qty": [5, 6]})
        model = RelationshipModel()
        model.add_table("fact", df=fact, role="fact")
        model.add_table("dim", df=dim, role="dim")
        rel = Relationship(from_table="fact", from_col="k", to_table="dim", to_col="k", cardinality="N:1")
        model.add_relationship(rel)

        diag = model.diagnose_relationship(rel, sample_limit=2)
        self.assertIn("sampled first 2 rows", diag.message)

        resolved = model.resolve_query_frame("fact", required_columns={"fact": ["qty"], "dim": ["store_code"]}, qualify_linked_columns=True)
        self.assertEqual(resolved.height, 2)
        row1 = resolved.filter(pl.col("qty") == 5)["dim.store_code"].item()
        self.assertIn(row1, (100, 200))

    def test_r85_followup_fingerprint_normalizes_tile_geometry_mode(self) -> None:
        from desktop.session_bridge import SessionBridge

        bridge = SessionBridge()
        bridge.set("file_name", "sales.csv")
        bridge.set("tile_geometry", {"chart-1": {"x": 0, "y": 0, "w": 400, "h": 300}})
        bridge.mark_saved(clear_draft_row=False)
        self.assertFalse(bridge.is_dirty)
        # Simulating save_draft / renderer adding default "__mode__": "free"
        bridge.set("tile_geometry", {"chart-1": {"x": 0, "y": 0, "w": 400, "h": 300}, "__mode__": "free"})
        self.assertFalse(bridge.is_dirty)

    def test_r85_followup_legend_label_ui_and_slicer_cross_table_restore(self) -> None:
        stat_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "statistical.py").read_text(encoding="utf-8")
        self.assertIn("Legend & tooltip labels", stat_src)
        self.assertIn("both hover tooltips and aggregated series legends", stat_src)

        slicer_src = (REPO_ROOT / "desktop" / "widgets" / "slicer_dialog.py").read_text(encoding="utf-8")
        self.assertIn("bare = column.rsplit(\".\", 1)[-1]", slicer_src)
        self.assertIn("not in the currently active table view", slicer_src)

        lf_src = (BACKEND / "assets" / "echarts" / "lytrize_live_filter.js").read_text(encoding="utf-8")
        self.assertIn(r"dStr.match(/[+-]?\d+(?:\.\d+)?(?=%|\s*$)/)", lf_src)

    def test_r86_custom_tooltip_labels_pie_rose_sunburst_waterfall_sankey_funnel(self) -> None:
        import json
        import subprocess

        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("backend/assets/echarts/lytrize_adapter.js", "utf8");
const sandbox = { console, Math, Date, Number, String, Array, Object, RegExp, JSON, Intl, isNaN, isFinite, parseFloat, parseInt, document: { createElement: () => ({ getContext: () => null }) } };
sandbox.window = sandbox;
sandbox.self = sandbox;
vm.runInNewContext(code, sandbox);
const adapter = sandbox.LytrizeEChartsAdapter;
const tMap = { __header__: "dim", __value__: "metricBGF" };

function build(chartType, data) {
  return adapter.buildOption({
    schema_version: 1, kind: "chart", uid: "t_" + chartType, chart_type: chartType, title: "T",
    data, display: { tooltip_labels: tMap, typography: { tooltip_labels: tMap } }
  }, 600, 400, null);
}

const pieOpt = build("pie_chart", { series: [{ id: "s1", name: "shortwave_radiation_sum_mj_m2", type: "pie", values: [["Other (9)", 100.67]] }] });
const pieTip = pieOpt.tooltip.formatter({ seriesIndex: 0, seriesName: "shortwave_radiation_sum_mj_m2", name: "Other (9)", value: 100.67, percent: 50, marker: "" });

const roseOpt = build("nightingale_rose", { series: [{ id: "s1", name: "revenue", type: "pie", values: [["North", 42]] }] });
const roseTip = roseOpt.tooltip.formatter({ seriesIndex: 0, seriesName: "revenue", name: "North", value: 42, percent: 100, marker: "" });

const sbOpt = build("sunburst", { tree: [{ name: "Root", value: 10, children: [{ name: "A", value: 10 }] }] });
const sbTip = sbOpt.tooltip.formatter({ name: "A", value: 10, treePathInfo: [{ name: "Root", value: 10 }, { name: "A", value: 10 }] });

const wfOpt = build("waterfall", { series: [{ id: "s1", name: "Profit", values: [["Start", 100], ["Add", 20]] }] });
const wfTip = wfOpt.tooltip.formatter([{ data: { wfStep: { name: "Add", value: 20, start: 100, end: 120, step_type: "increase", is_total: false } } }]);

const skOpt = build("sankey", { flow: { nodes: [{ name: "A" }, { name: "B" }], links: [{ source: "A", target: "B", value: 50 }] } });
const skTip = skOpt.tooltip.formatter({ dataType: "edge", value: 50, data: { source: "A", target: "B" } });

const fnOpt = build("funnel", { stages: [{ name: "Leads", value: 200 }] });
const fnTip = fnOpt.tooltip.formatter({ data: { funnelStage: { name: "Leads", value: 200 } } });

console.log(JSON.stringify({ pieTip, roseTip, sbTip, wfTip, skTip, fnTip }));
"""
        proc = subprocess.run(["node", "-e", script], cwd=str(REPO_ROOT), capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        for key in ("pieTip", "roseTip", "sbTip", "wfTip", "skTip", "fnTip"):
            self.assertIn("dim: ", out[key], f"{key} missing custom header: {out[key]}")
            self.assertIn("metricBGF", out[key], f"{key} missing custom metric label: {out[key]}")
        self.assertNotIn("shortwave_radiation_sum_mj_m2", out["pieTip"])
        self.assertNotIn("revenue", out["roseTip"])

    def test_fin02_03_04_05_final_polish_hardening(self) -> None:
        import os
        import tomllib
        from unittest.mock import patch

        # FIN-02: pytest in optional dev deps, cryptography in runtime deps
        pyproj = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        rt_deps = [d.lower() for d in pyproj["project"]["dependencies"]]
        dev_deps = [d.lower() for d in pyproj["project"]["optional-dependencies"]["dev"]]
        self.assertTrue(any(d.startswith("cryptography") for d in rt_deps))
        self.assertFalse(any(d.startswith("pytest") for d in rt_deps))
        self.assertTrue(any(d.startswith("pytest") for d in dev_deps))
        req_txt = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
        self.assertIn("cryptography>=", req_txt)

        # FIN-03: software mode does not mix --disable-gpu with --use-gl=angle
        from desktop import gpu_bootstrap
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"LYTRIZE_GPU_STATE_DIR": td, "LYTRIZE_SOFTWARE_GL": "1", "QTWEBENGINE_CHROMIUM_FLAGS": ""}):
                diag = gpu_bootstrap.configure_gpu_environment()
                flags = diag["applied_env"]["QTWEBENGINE_CHROMIUM_FLAGS"]
                self.assertIn("--disable-gpu", flags)
                self.assertNotIn("--use-gl=angle", flags)
                self.assertNotIn("--use-angle=swiftshader", flags)

        # FIN-04: report_canvas uses unpredictable mkdtemp dir with 0o700 on POSIX
        from desktop.widgets import report_canvas
        rdir = report_canvas._REPORT_DIR
        self.assertTrue(rdir.name.startswith("lytrize_canvas_"))
        if os.name == "posix":
            self.assertEqual(rdir.stat().st_mode & 0o777, 0o700)

    def test_r88_undo_bridge_colorbar_clearance_and_header_rename(self) -> None:
        import json
        import shutil
        import subprocess
        from pathlib import Path
        from backend.modules import echarts_export
        from backend.services import page_state
        from desktop.widgets.native_table_view import _TableModel

        # 1. Board Canvas undo calls page_state.apply_to_bridge (not missing write_to_bridge)
        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertNotIn("page_state.write_to_bridge", dp_src)
        self.assertIn("page_state.apply_to_bridge", dp_src)
        self.assertTrue(callable(getattr(page_state, "apply_to_bridge", None)))

        # 2. structSigOf includes colorbar_position, colorbar_orientation, and colorbar_title
        ewv_src = (REPO_ROOT / "desktop" / "widgets" / "echarts_web_view.py").read_text(encoding="utf-8")
        exp_src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("colorbar_title", ewv_src)
        self.assertIn("d.colorbar_orientation||''", ewv_src)
        self.assertIn("disp.colorbar_title||''", exp_src)
        self.assertIn("disp.colorbar_position||''", exp_src)
        self.assertIn("disp.colorbar_orientation||''", exp_src)

        # 2b. MatrixTableSettings imports QLineEdit cleanly (no NameError on Pivot Table tab)
        mt_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "matrix_table.py").read_text(encoding="utf-8")
        self.assertIn("QLineEdit", mt_src.split("class MatrixTableSettings", 1)[0])
        from desktop.widgets.analysis_settings.matrix_table import MatrixTableSettings
        self.assertTrue(hasattr(MatrixTableSettings, "build_layout"))

        # 3. Table header rename works in both HTML export and native Qt table model
        tbl_model = {
            "kind": "table",
            "uid": "t_hdr",
            "chart_type": "matrix_table",
            "title": "Sales Matrix",
            "data": {
                "dimensions": ["product_id", "Astoria", "Overall Average"],
                "series": [{"values": [["1.0", 10.5, 10.5]]}],
            },
            "display": {
                "theme_mode": "light",
                "table_header_labels": {
                    "Astoria": "NYC East",
                    "Overall Average": "Total",
                },
            },
        }
        frag = echarts_export._table_model_fragment(tbl_model, key="t_hdr")
        self.assertIn("NYC East", frag)
        self.assertIn("Total", frag)
        self.assertNotIn(">Astoria<", frag)
        self.assertNotIn(">Overall Average<", frag)

        qt_model = _TableModel()
        qt_model.headers = ["product_id", "Astoria", "Overall Average"]
        qt_model.rows = [["1.0", 10.5, 10.5]]
        qt_model.display = tbl_model["display"]
        from PySide6.QtCore import Qt
        self.assertEqual(qt_model.headerData(1, Qt.Horizontal, Qt.DisplayRole), "NYC East")
        self.assertEqual(qt_model.headerData(2, Qt.Horizontal, Qt.DisplayRole), "Total")

        # 4. Node.js check: Matrix Heatmap vertical colorbar title sits strictly above top tick,
        #    and Calendar Heatmap honors __header__ and __value__ custom labels.
        self.assertIsNotNone(shutil.which("node"), "node is required for JS adapter tests")
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("backend/assets/echarts/lytrize_adapter.js", "utf8");
const sandbox = { console, Math, Date, Number, String, Array, Object, RegExp, JSON, Intl, isNaN, isFinite, parseFloat, parseInt, document: { createElement: () => ({ getContext: () => null }) } };
sandbox.window = sandbox;
sandbox.self = sandbox;
vm.runInNewContext(code, sandbox);
const adapter = sandbox.LytrizeEChartsAdapter;

const h = 400;
const w = 800;
function buildHm(pos, orient, title) {
  return adapter.buildOption({
    schema_version: 1, kind: "chart", uid: "hm1", chart_type: "matrix_heatmap", title: "Matrix",
    data: { series: [{ id: "hm", name: "Val", values: [[0, 0, -4.09], [1, 1, 26.62]] }] },
    display: { show_colorbar: true, colorbar_position: pos, colorbar_orientation: orient, colorbar_title: title, colorbar_tick_size: 10, colorbar_title_size: 14, heatmap_columns: ["C1", "C2"], heatmap_rows: ["R1", "R2"] }
  }, w, h, null);
}
const hmLeft = buildHm("left", "auto", "Temp");
const hmRight = buildHm("right", "auto", "Temp");
const hmTop = buildHm("top", "auto", "Temp");
const hmBottom = buildHm("bottom", "auto", "Temp");
const findCb = (o) => (o.graphic || []).find(g => g && g.id === "lytrize-cb-title");
const barLen = hmLeft.visualMap.itemHeight;
const barTop = Math.round((h - barLen) / 2);

const calOpt = adapter.buildOption({
  schema_version: 1, kind: "chart", uid: "cal1", chart_type: "calendar_heatmap", title: "Cal",
  data: { calendar: { range: "2025", values: [["2025-01-01", 10], ["2025-01-02", 20]] } },
  display: { tooltip_labels: { __header__: "Fiscal Year", __value__: "Orders" }, typography: { tooltip_labels: { __header__: "Fiscal Year", __value__: "Orders" } } }
}, w, h, null);
const yrFmt = calOpt.calendar.yearLabel.formatter;
const calHdr = typeof yrFmt === "function" ? yrFmt() : null;
const calMaxTxt = calOpt.visualMap.text[0];

const leftCb = findCb(hmLeft);
const rightCb = findCb(hmRight);
const topCb = findCb(hmTop);
const botCb = findCb(hmBottom);

console.log(JSON.stringify({
  cbTitleY: leftCb.style.y,
  cbTitleText: leftCb.style.text,
  leftAlign: leftCb.style.textAlign,
  leftGrid: hmLeft.grid.left,
  leftCbX: leftCb.style.x,
  rightGrid: hmRight.grid.right,
  rightCbX: rightCb.style.x,
  topOrient: hmTop.visualMap.orient,
  topIW: hmTop.visualMap.itemWidth,
  topIH: hmTop.visualMap.itemHeight,
  topCbY: topCb.style.y,
  topBarY: hmTop.visualMap.top,
  topGridTop: hmTop.grid.top,
  botOrient: hmBottom.visualMap.orient,
  botIW: hmBottom.visualMap.itemWidth,
  botIH: hmBottom.visualMap.itemHeight,
  botCbY: botCb.style.y,
  botGridBottom: hmBottom.grid.bottom,
  barTop,
  cbTickSz: 10,
  calHdr,
  calMaxTxt
}));
"""
        proc = subprocess.run(["node", "-e", script], cwd=str(REPO_ROOT), capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["cbTitleText"], "Temp")
        self.assertEqual(out["leftAlign"], "center")
        self.assertIsNotNone(out["cbTitleY"])
        self.assertLess(out["cbTitleY"], out["barTop"] - out["cbTickSz"])
        self.assertLess(out["leftCbX"], out["leftGrid"])
        self.assertGreater(out["rightCbX"], 800 - out["rightGrid"])
        # ECharts continuous visualMap requires itemWidth=thickness, itemHeight=length even when horizontal
        self.assertEqual(out["topOrient"], "horizontal")
        self.assertEqual(out["topIW"], 12)
        self.assertGreaterEqual(out["topIH"], 160)
        self.assertGreater(out["topCbY"], out["topBarY"] + out["topIW"])
        self.assertLess(out["topCbY"], out["topGridTop"])
        self.assertEqual(out["botOrient"], "horizontal")
        self.assertEqual(out["botIW"], 12)
        self.assertGreaterEqual(out["botIH"], 160)
        self.assertLess(out["botCbY"], 400 - 8 - out["botIW"])
        self.assertGreater(out["botCbY"], 400 - out["botGridBottom"])
        self.assertEqual(out["calHdr"], "Fiscal Year")
        self.assertIn("Orders", out["calMaxTxt"])

    def test_r90_map_colorbar_table_border_and_row_label_rename(self) -> None:
        import json
        import subprocess
        from PySide6.QtCore import Qt
        from backend.modules import echarts_export
        from desktop.widgets.native_table_view import _TableModel

        # 1. Table show_border toggles visible border in HTML export & row label follows tooltip.labels.__row__
        base_model = {
            "kind": "table",
            "uid": "t_r90",
            "chart_type": "matrix_table",
            "title": "Pivot",
            "data": {
                "dimensions": ["country / city", "65", "Overall Average"],
                "series": [{"values": [["Austria", 17.19, 6.88]]}],
            },
            "display": {
                "theme_mode": "light",
                "show_border": True,
                "tooltip": {"labels": {"__row__": "Nation"}},
            },
        }
        frag_on = echarts_export._table_model_fragment(base_model, key="t_r90")
        self.assertIn("border:2px solid", frag_on)
        self.assertIn(">Nation<", frag_on)
        self.assertNotIn(">country / city<", frag_on)

        off_model = {**base_model, "display": {**base_model["display"], "show_border": False}}
        frag_off = echarts_export._table_model_fragment(off_model, key="t_r90")
        self.assertIn("border:none", frag_off)

        # Native Qt _TableModel: __row__ renames column 0; explicit table_header_labels overrides it
        qt_model = _TableModel()
        qt_model.headers = ["country / city", "65", "Overall Average"]
        qt_model.rows = [["Austria", 17.19, 6.88]]
        qt_model.display = base_model["display"]
        self.assertEqual(qt_model.headerData(0, Qt.Horizontal, Qt.DisplayRole), "Nation")
        qt_model.display = {**base_model["display"], "table_header_labels": {"country / city": "Country"}}
        self.assertEqual(qt_model.headerData(0, Qt.Horizontal, Qt.DisplayRole), "Country")

        # 2. map_plot horizontal colorbar keeps itemWidth=thickness, itemHeight=length, padding=0
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("backend/assets/echarts/lytrize_adapter.js", "utf8");
const sandbox = { console, Math, Date, Number, String, Array, Object, RegExp, JSON, Intl, isNaN, isFinite, parseFloat, parseInt, document: { createElement: () => ({ getContext: () => null }) } };
sandbox.window = sandbox;
sandbox.self = sandbox;
vm.runInNewContext(code, sandbox);
const adapter = sandbox.LytrizeEChartsAdapter;

function buildMap(pos) {
  return adapter.buildOption({
    schema_version: 1, kind: "chart", uid: "m1", chart_type: "map_plot", title: "World",
    data: { map: { id: "lytrize_ne_countries_110m", asset: "countries-110m", mode: "choropleth" }, series: [{ id: "s1", type: "map", values: [{ name: "France", value: 10 }, { name: "Germany", value: 25 }] }] },
    display: { map_visualization: "choropleth", show_colorbar: true, colorbar_position: pos, colorbar_orientation: "auto", colorbar_title: "Score", colorbar_title_size: 11, heatmap_min: 10, heatmap_max: 25 }
  }, 800, 450, null);
}
const mTop = buildMap("top");
const mBot = buildMap("bottom");
const findCb = (o) => (o.graphic || []).find(g => g && g.id === "lytrize-cb-title");
console.log(JSON.stringify({
  topOrient: mTop.visualMap.orient,
  topIW: mTop.visualMap.itemWidth,
  topIH: mTop.visualMap.itemHeight,
  topPad: mTop.visualMap.padding,
  topBarY: mTop.visualMap.top,
  topCbY: findCb(mTop).style.y,
  botOrient: mBot.visualMap.orient,
  botIW: mBot.visualMap.itemWidth,
  botIH: mBot.visualMap.itemHeight,
  botPad: mBot.visualMap.padding,
  botCbY: findCb(mBot).style.y
}));
"""
        proc = subprocess.run(["node", "-e", script], cwd=str(REPO_ROOT), capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["topOrient"], "horizontal")
        self.assertEqual(out["topIW"], 10)
        self.assertGreaterEqual(out["topIH"], 160)
        self.assertEqual(out["topPad"], 0)
        self.assertGreater(out["topCbY"], out["topBarY"] + out["topIW"])
        self.assertEqual(out["botOrient"], "horizontal")
        self.assertEqual(out["botIW"], 10)
        self.assertGreaterEqual(out["botIH"], 160)
        self.assertEqual(out["botPad"], 0)
        self.assertLess(out["botCbY"], 450 - 6 - out["botIW"])

    def test_r91_quick_theme_full_sync_and_manual_override(self) -> None:
        import json
        import subprocess
        from backend.services.export_service import (
            EXPORT_PRESETS,
            EXPORT_PRESET_THEMES,
            apply_preset,
            apply_theme_to_chart_model,
            build_export_charts,
        )

        def _lum(hex_c: str) -> float:
            h = hex_c.strip().lstrip("#")
            rgb = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
            lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
            return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

        def _contrast(c1: str, c2: str) -> float:
            a, b = _lum(c1), _lum(c2)
            return (max(a, b) + 0.05) / (min(a, b) + 0.05)

        # 1. Every preset in EXPORT_PRESETS has a high-contrast theme profile
        self.assertEqual(set(EXPORT_PRESETS.keys()), set(EXPORT_PRESET_THEMES.keys()))
        dark_count = sum(1 for p in EXPORT_PRESET_THEMES.values() if p["theme_mode"] == "dark")
        light_count = sum(1 for p in EXPORT_PRESET_THEMES.values() if p["theme_mode"] == "light")
        self.assertEqual(dark_count, 12)
        self.assertEqual(light_count, 12)
        for name, preset in EXPORT_PRESETS.items():
            prof = EXPORT_PRESET_THEMES[name]
            self.assertGreaterEqual(len(prof["series_palette"]), 8, name)
            self.assertGreaterEqual(len(prof["heatmap_colors"]), 5, name)
            self.assertGreaterEqual(_contrast(prof["text"], preset["ex_card"]), 4.5, f"low card contrast for {name}")
            self.assertGreaterEqual(_contrast(prof["muted"], preset["ex_card"]), 4.0, f"low muted contrast for {name}")
            self.assertGreaterEqual(_contrast(prof["table_text"], prof["table_even_bg"]), 4.5, f"low table contrast for {name}")
            self.assertGreaterEqual(_contrast(prof["kpi_pos"], preset["ex_kpi"]), 3.0, f"low kpi_pos contrast for {name}")
            self.assertGreaterEqual(_contrast(prof["kpi_neg"], preset["ex_kpi"]), 3.0, f"low kpi_neg contrast for {name}")
            self.assertGreaterEqual(_contrast(prof["slicer_text"], prof["slicer_bg"]), 4.5, f"low slicer contrast for {name}")
            self.assertGreaterEqual(_contrast(prof["tab_active_text"], prof["accent"]), 4.5, f"low active tab contrast for {name}")

        # 2. apply_preset populates KPI/slicer & semantic +/- colors
        merged = apply_preset({}, "\u2600\ufe0f Solar Flare")
        self.assertEqual(merged["ex_kpi_val_color"], "#f97316")
        self.assertEqual(merged["ex_kpi_pos_color"], "#4ade80")
        self.assertEqual(merged["ex_kpi_neg_color"], "#fca5a5")
        self.assertEqual(merged["ex_slicer_bg"], "#2f180f")
        self.assertEqual(merged["ex_slicer_text"], "#fff7ed")

        # 3. Non-destructive chart theming & trend line preservation
        orig_model = {
            "schema_version": 1,
            "kind": "chart",
            "uid": "c1",
            "chart_type": "categorical",
            "title": "Sales",
            "data": {
                "series": [
                    {"id": "s1", "name": "Rev", "type": "bar", "style": {"color": "#111111"}, "values": [["A", 10]]},
                    {"id": "s1-trend", "name": "Trend", "role": "trend", "type": "line", "style": {"color": "#ef4444"}, "values": [[0, 10]]},
                ]
            },
            "display": {"theme_mode": "light", "text_color": "#111827", "palette": ["#111111"]},
            "recipe": {"typography": {"header_color": "#111827", "axis_tick_color": "#111827"}},
        }
        themed = apply_theme_to_chart_model(orig_model, "\u2600\ufe0f Solar Flare")
        # Original Visual Lab model is untouched
        self.assertEqual(orig_model["display"]["theme_mode"], "light")
        self.assertEqual(orig_model["display"]["text_color"], "#111827")
        self.assertEqual(orig_model["recipe"]["typography"]["header_color"], "#111827")
        self.assertEqual(orig_model["data"]["series"][0]["style"]["color"], "#111111")
        # Themed copy receives Solar Flare colors & skips trend overlay
        self.assertEqual(themed["display"]["theme_mode"], "dark")
        self.assertEqual(themed["display"]["text_color"], "#fff7ed")
        self.assertEqual(themed["recipe"]["typography"]["header_color"], "#fff7ed")
        self.assertEqual(themed["data"]["series"][0]["style"]["color"], "#f97316")
        self.assertEqual(themed["data"]["series"][1]["style"]["color"], "#ef4444")

        # 4. One-shot sync: stamped chart gets themed, newly added chart keeps manual colors
        manual_c2 = {
            "schema_version": 1, "kind": "chart", "uid": "c2", "chart_type": "categorical", "title": "New",
            "data": {"series": []}, "display": {"theme_mode": "light", "text_color": "#111827"},
        }
        exported = build_export_charts(
            [("c1", "Sales", orig_model), ("c2", "New", manual_c2)],
            chart_themes={"c1": "\u2600\ufe0f Solar Flare"},
        )
        self.assertEqual(exported[0][2]["display"]["theme_mode"], "dark")
        self.assertEqual(exported[1][2]["display"]["theme_mode"], "light")

        # 5. Live adapter check: themed radial gauge picks up Solar Flare light ink & orange accent
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("backend/assets/echarts/lytrize_adapter.js", "utf8");
const sandbox = { console, Math, Date, Number, String, Array, Object, RegExp, JSON, Intl, isNaN, isFinite, parseFloat, parseInt, document: { createElement: () => ({ getContext: () => null }) } };
sandbox.window = sandbox;
sandbox.self = sandbox;
vm.runInNewContext(code, sandbox);
const adapter = sandbox.LytrizeEChartsAdapter;
const m = JSON.parse(process.argv[1]);
const opt = adapter.buildOption(m, 500, 320, null);
console.log(JSON.stringify({
  detailColor: opt.series[0].detail.color,
  progColor: opt.series[0].progress.itemStyle.color,
  tickColor: opt.series[0].axisLabel.color,
}));
"""
        gauge_model = apply_theme_to_chart_model({
            "schema_version": 1, "kind": "chart", "uid": "g1", "chart_type": "radial_gauge", "title": "Sum",
            "data": {"gauge": {"value": 238570, "min": 0, "max": 300000, "metric_name": "Sum"}, "series": [{"id": "g", "name": "Sum", "values": [["Sum", 238570]]}]},
            "display": {"theme_mode": "light", "text_color": "#111827", "gauge_value_color": "auto"},
            "recipe": {"typography": {"value_label_color": "#111827", "axis_tick_color": "#111827"}},
        }, "\u2600\ufe0f Solar Flare")
        proc = subprocess.run(["node", "-e", script, json.dumps(gauge_model)], cwd=str(REPO_ROOT), capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["detailColor"], "#fff7ed")
        self.assertEqual(out["progColor"], "#f97316")
        self.assertEqual(out["tickColor"], "#fed7aa")

        # 6. Manual edit via SessionBridge.replace_chart clears only that chart's canvas theme override
        from desktop.session_bridge import SessionBridge
        class _FakeMgr:
            def __init__(self):
                self._d = {
                    "charts": [("c1", "A", orig_model), ("c3", "C", orig_model)],
                    "ex_chart_themes": {"c1": "\u2600\ufe0f Solar Flare", "c3": "\u2600\ufe0f Solar Flare"},
                }
            def get(self, k, d=None): return self._d.get(k, d)
            def set(self, k, v): self._d[k] = v
        bridge = SessionBridge.__new__(SessionBridge)
        bridge._manager = _FakeMgr()
        bridge.replace_chart("c1", orig_model, emit_signal=False)
        self.assertNotIn("c1", bridge.get("ex_chart_themes"))
        self.assertEqual(bridge.get("ex_chart_themes")["c3"], "\u2600\ufe0f Solar Flare")

        # 7. Live Board Canvas worker (ReportInputsWorker) forwards chart_themes to build_export_charts
        workers_src = (REPO_ROOT / "desktop" / "workers.py").read_text(encoding="utf-8")
        self.assertIn("chart_themes=chart_themes", workers_src)

    def test_r92_smooth_live_theme_switch_and_fast_chart_sync(self) -> None:
        ee_src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("transition:background-color 160ms ease", ee_src)
        self.assertIn("window.__lytrizeCommitModels", ee_src)
        self.assertIn("--ly-range-accent", ee_src)
        self.assertIn("s.__ly_force_theme", ee_src)

        re_src = (REPO_ROOT / "backend" / "modules" / "report_editor.py").read_text(encoding="utf-8")
        self.assertIn("window.__lytrizeRegisterModel(f.key, f.model, true)", re_src)
        self.assertIn("window.__lytrizeCommitModels()", re_src)

        ap_src = (REPO_ROOT / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertIn("QTimer.singleShot(0, self.bridge.save_draft)", ap_src)

        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("import re\n", dp_src)
        self.assertIn("def _apply_theme_live(self) -> bool:", dp_src)
        self.assertIn("__lytrizeApplyCanvasThemes", dp_src)
        self.assertIn("self._schedule_regen(immediate=True)", dp_src)
        self.assertIn("_themed_tuples", dp_src)
        self.assertIn("disp.theme_mode||''", ee_src)

    def test_r93_inbrowser_light_theme_seq_and_reset_ssr(self) -> None:
        import json
        import subprocess
        from modules.echarts_export import _CHART_RUNTIME_JS
        from services.export_service import EXPORT_PRESET_THEMES

        runtime_src = (
            _CHART_RUNTIME_JS
            .replace("__MAP_REGISTER__", "")
            .replace("<script>", "")
            .replace("</script>", "")
        )
        pie_model = {
            "schema_version": 1, "kind": "chart", "uid": "u_pie", "chart_type": "pie_chart",
            "title": "Cities",
            "data": {"series": [{"id": "s1", "name": "Cities", "type": "pie", "values": [["Lisbon", 22.8], ["Madrid", 18.4]]}]},
            "display": {"theme_mode": "light", "donut": True, "donut_ratio": 55, "donut_center_total": True, "center_total_agg": "mean", "renderer": "svg"},
            "recipe": {"typography": {"header_color": "#111827", "legend_color": "#111827", "donut_center_color": "#111827"}},
        }
        line_model = {
            "schema_version": 1, "kind": "chart", "uid": "u_line", "chart_type": "time_series",
            "title": "Monthly Temp",
            "data": {
                "categories": ["Jan", "Feb", "Mar"],
                "series": [{"id": "s1", "name": "max_temp_c", "type": "line", "values": [10, 15, 22], "style": {"color": "#3366cc"}}],
            },
            "display": {"theme_mode": "light", "palette": ["#3366cc"], "colors": ["#3366cc"], "renderer": "svg"},
            "recipe": {"typography": {"header_color": "#111827", "legend_color": "#111827", "axis_tick_color": "#475569"}},
        }
        themes_payload = {
            "arctic": EXPORT_PRESET_THEMES["\u2744\ufe0f Arctic Neon"],
            "ocean": EXPORT_PRESET_THEMES["\U0001f30a Ocean Breeze"],
            "sunset": EXPORT_PRESET_THEMES["\U0001f305 Sunset Bloom"],
            "models": {"k_pie": pie_model, "k_line": line_model},
        }
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const echartsReal = require("./backend/assets/echarts/echarts.min.js");
const adapterCode = fs.readFileSync("backend/assets/echarts/lytrize_adapter.js", "utf8");
const lfCode = fs.readFileSync("backend/assets/echarts/lytrize_live_filter.js", "utf8");
const runtimeCode = process.argv[1];
const data = JSON.parse(process.argv[2]);

const modelsHolder = { textContent: JSON.stringify(data.models) };
const roots = {
  "chart-k_pie": { id: "chart-k_pie", clientWidth: 560, clientHeight: 320, querySelector: () => null },
  "chart-k_line": { id: "chart-k_line", clientWidth: 560, clientHeight: 320, querySelector: () => null },
};
const cards = [
  { getAttribute: (a) => a === "data-uid" ? "u_pie" : null, querySelector: () => roots["chart-k_pie"] },
  { getAttribute: (a) => a === "data-uid" ? "u_line" : null, querySelector: () => roots["chart-k_line"] },
];
const liveCharts = [];
const echartsWrapped = {
  init: (_el, _t, opts) => {
    const inst = echartsReal.init(null, null, { renderer: "svg", ssr: true, width: 560, height: 320 });
    liveCharts.push(inst);
    return inst;
  },
  getMap: () => null,
  registerMap: () => {},
};
class FakeRO { observe() {} disconnect() {} }
global.window = global;
global.self = global;
global.requestAnimationFrame = (fn) => fn();
global.cancelAnimationFrame = () => {};
global.addEventListener = () => {};
global.ResizeObserver = FakeRO;
global.echarts = echartsWrapped;
global.document = {
  getElementById: (id) => id === "chart-models" ? modelsHolder : (roots[id] || null),
  querySelectorAll: (sel) => String(sel).indexOf("data-uid") >= 0 ? cards : [],
  createElement: () => ({ getContext: () => null }),
};
vm.runInThisContext(adapterCode);
vm.runInThisContext(lfCode);
vm.runInThisContext(runtimeCode);

// Paint initial
global.__lytrizeDrawChart("k_pie");
global.__lytrizeDrawChart("k_line");

// Inspect the live stateful ECharts instances updated directly by drawOne(..., true)
const applyAndRead = (profObj) => {
  const ok = global.__lytrizeApplyCanvasThemes(profObj, {});
  return {
    ok,
    k_pie: liveCharts[0].renderToSVGString(),
    k_line: liveCharts[1].renderToSVGString(),
  };
};

const sArctic = applyAndRead({ u_pie: data.arctic, u_line: data.arctic });
const sOcean = applyAndRead({ u_pie: data.ocean, u_line: data.ocean });
const sSunset = applyAndRead({ u_pie: data.sunset, u_line: data.sunset });
const sReset = applyAndRead({ u_pie: null, u_line: null });

console.log(JSON.stringify({
  arcticOk: sArctic.ok,
  arcticPieHasInk: sArctic.k_pie.includes("#eff6ff"),
  oceanOk: sOcean.ok,
  oceanPieHasInk: sOcean.k_pie.includes("#0c4a6e"),
  oceanLineHasInk: sOcean.k_line.includes("#0c4a6e"),
  oceanPieLeftoverArctic: sOcean.k_pie.includes("#eff6ff"),
  sunsetOk: sSunset.ok,
  sunsetPieHasInk: sSunset.k_pie.includes("#3f1634"),
  sunsetLineHasInk: sSunset.k_line.includes("#3f1634") && sSunset.k_line.includes("#db2777"),
  sunsetPieLeftoverOcean: sSunset.k_pie.includes("#0c4a6e"),
  sunsetLineLeftoverOcean: sSunset.k_line.includes("#0c4a6e"),
  resetOk: sReset.ok,
  resetLineRestored: sReset.k_line.includes("#3366cc"),
  resetLineLeftoverSunset: sReset.k_line.includes("#3f1634") || sReset.k_line.includes("#db2777"),
}));
liveCharts.forEach((c) => { try { c.dispose(); } catch (_) {} });
process.exit(0);
"""
        proc = subprocess.run(
            ["node", "-e", node_script, runtime_src, json.dumps(themes_payload)],
            cwd=str(REPO_ROOT), capture_output=True, text=True, check=True, timeout=20,
        )
        res = json.loads(proc.stdout.strip())
        self.assertTrue(res["arcticOk"])
        self.assertTrue(res["arcticPieHasInk"])
        self.assertTrue(res["oceanOk"])
        self.assertTrue(res["oceanPieHasInk"])
        self.assertTrue(res["oceanLineHasInk"])
        self.assertFalse(res["oceanPieLeftoverArctic"])
        self.assertTrue(res["sunsetOk"])
        self.assertTrue(res["sunsetPieHasInk"])
        self.assertTrue(res["sunsetLineHasInk"])
        self.assertFalse(res["sunsetPieLeftoverOcean"])
        self.assertFalse(res["sunsetLineLeftoverOcean"])
        self.assertTrue(res["resetOk"])
        self.assertTrue(res["resetLineRestored"])
        self.assertFalse(res["resetLineLeftoverSunset"])


if __name__ == "__main__":
    unittest.main()
