"""Behavioral regression tests for Independent Production-Readiness Audit remediation (r79)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))


class TestAuditRemediationR79(unittest.TestCase):
    """Verify behavioral fixes for AUD-01 through AUD-34."""

    def test_aud01_ci_workflow_valid_paths_and_matrix(self) -> None:
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("docs/website/assets/js/", ci)
        self.assertIn("windows-latest", ci)
        self.assertIn("ubuntu-latest", ci)
        if "requirements.txt" in ci:
            req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
            self.assertIn("polars", req)
            self.assertIn("duckdb", req)
            self.assertIn("msal", req)
        else:
            self.assertIn("polars", ci)
            self.assertIn("duckdb", ci)
            self.assertIn("msal", ci)

    def test_aud02_report_canvas_declares_history_requested(self) -> None:
        rc = (ROOT / "desktop" / "widgets" / "report_canvas.py").read_text(encoding="utf-8")
        canvas_section = rc.split("class ReportCanvas(QWidget):")[1]
        self.assertIn("history_requested = Signal(str)", canvas_section)
        self.assertIn("self._bridge.history_requested.connect(self.history_requested)", canvas_section)
        self.assertIn("_js_string(str(pending))", canvas_section)

    def test_aud03_echarts_export_sanitizes_tooltip_color(self) -> None:
        from backend.modules.echarts_export import _table_model_fragment

        model = {
            "uid": "t1",
            "chart_type": "table",
            "title": "Sales",
            "data": {"headers": ["Region", "Rev"], "rows": [["North", 100]]},
            "display": {
                "tooltip": {
                    "color": "red;}</style><script>alert(1)</script><style>",
                }
            },
        }
        html = _table_model_fragment(model)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("red;}</style>", html)
        self.assertRegex(html, r"color:#(?:0f172a|f8fafc)")

    def test_aud04_dpapi_declares_explicit_argtypes_and_restype(self) -> None:
        src = (ROOT / "backend" / "services" / "cloud_connectors" / "auth_store.py").read_text(encoding="utf-8")
        self.assertIn("crypt32.CryptProtectData.argtypes", src)
        self.assertIn("crypt32.CryptProtectData.restype", src)
        self.assertIn("crypt32.CryptUnprotectData.argtypes", src)
        self.assertIn("crypt32.CryptUnprotectData.restype", src)
        self.assertIn("kernel32.LocalFree.argtypes", src)
        self.assertIn("kernel32.LocalFree.restype", src)

    def test_aud05_aud06_aud20_aud21_live_filter_js_runtime_parity(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("backend/assets/echarts/lytrize_live_filter.js", "utf8");
const sandbox = { console, Math, Date, Number, String, Array, Object, RegExp, JSON, isNaN, isFinite, parseFloat, parseInt, Uint8Array };
sandbox.window = sandbox;
sandbox.self = sandbox;
vm.runInNewContext(code, sandbox);
const api = sandbox.LytrizeLiveFilter;

// AUD-05: Object.prototype property names must NOT falsely match 'in' slicer
const p5 = { _tableName: "T", columns: ["cat"], rows: [["alpha", "toString", "constructor", "valueOf", "beta"]], total_rows: 5 };
const s5 = [{ uid: "s1", kind: "in", column: "cat", scope: "report" }];
const r5 = api.filterRowIndexes(p5, s5, { s1: ["alpha"] }, "c1", null, "p1");

// AUD-06: top_n with table-qualified column on bare payload
const p6 = { table: "Sales", columns: ["rev"], rows: [[10, 30, 20]], total_rows: 3 };
const s6 = [{ uid: "t1", kind: "top_n", table: "Sales", column: "Sales.rev", n: 2, mode: "largest", scope: "report" }];
const r6 = api.filterRowIndexes(p6, s6, { t1: { n: 2, mode: "largest" } }, "c1", null, "p1");

// AUD-20: sortPairs puts null LAST in both asc and desc when negative numbers exist
const pairs = [["neg", -50], ["null_item", null], ["pos", 50]];
const desc = api.sortPairs(pairs, "value_desc");
const asc = api.sortPairs(pairs, "value_asc");

// AUD-21: European decimal format "1.234,56" -> 1234.56, US "$1,234.56" -> 1234.56
const p21 = { _tableName: "M", columns: ["k", "eu", "us"], rows: [["a", "b"], ["1.234,56", "(12,50)"], ["$1,234.56", "₹1,25,000.50"]], total_rows: 2 };
const aggEu = api.aggregate(p21, [0, 1], "k", "eu", "sum");
const aggUs = api.aggregate(p21, [0, 1], "k", "us", "sum");

console.log(JSON.stringify({ r5, r6, desc, asc, aggEu, aggUs }));
"""
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["r5"], [0], "AUD-05 failed: prototype collision in 'in' slicer")
        self.assertEqual(out["r6"], [1, 2], "AUD-06 failed: qualified top_n dropped rows")
        self.assertEqual(out["desc"][-1][0], "null_item", "AUD-20 failed: null not last in value_desc")
        self.assertEqual(out["asc"][-1][0], "null_item", "AUD-20 failed: null not last in value_asc")
        self.assertAlmostEqual(out["aggEu"][0][1], 1234.56, places=2)
        self.assertAlmostEqual(out["aggEu"][1][1], -12.50, places=2)
        self.assertAlmostEqual(out["aggUs"][0][1], 1234.56, places=2)
        self.assertAlmostEqual(out["aggUs"][1][1], 125000.50, places=2)

    def test_aud17_retry_after_parses_numeric_and_http_date(self) -> None:
        from backend.services.cloud_connectors.gdrive_provider import _parse_retry_after_seconds

        self.assertEqual(_parse_retry_after_seconds("15"), 15.0)
        # RFC 7231 HTTP-date in the past clamps safely to >= 1.0 instead of raising ValueError
        val = _parse_retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT")
        self.assertGreaterEqual(val, 1.0)
        self.assertLessEqual(val, 300.0)

    def test_aud18_gdrive_folder_id_validation(self) -> None:
        src = (ROOT / "backend" / "services" / "cloud_connectors" / "gdrive_provider.py").read_text(encoding="utf-8")
        self.assertIn('Invalid Google Drive folder_id format.', src)

    def test_aud24_derived_table_dag_ignores_sql_comments(self) -> None:
        from types import SimpleNamespace
        from backend.services.derived_table_service import topological_derived_order

        tables = {
            "A": SimpleNamespace(
                is_derived=True,
                derivation_recipe={"mode": "sql", "sql": "SELECT 1 AS x -- later consumed by B"},
            ),
            "B": SimpleNamespace(
                is_derived=True,
                derivation_recipe={"mode": "sql", "sql": "SELECT * FROM A"},
            ),
        }
        order = topological_derived_order(SimpleNamespace(tables=tables))
        self.assertEqual(order, ["A", "B"])

    def test_aud28_chart_model_to_json_skip_validate_fast_path(self) -> None:
        from backend.modules.chart_model import make_chart_model, chart_model_to_json

        m = make_chart_model(
            uid="fast1",
            chart_type="scatter",
            title="Fast",
            data={"series": [{"id": "s1", "name": "S1", "type": "scatter", "values": [[1, 2], [3, 4]]}]},
        )
        s_default = chart_model_to_json(m)
        s_fast = chart_model_to_json(m, skip_validate=True)
        self.assertEqual(s_default, s_fast)

    def test_aud13_aud14_aud31_packaging_and_licensing_hygiene(self) -> None:
        fb = (ROOT / "backend" / "font_bundle.py").read_text(encoding="utf-8")
        self.assertIn('"arialbd":', fb)
        ps1 = (ROOT / "build_exe.ps1").read_text(encoding="utf-8")
        self.assertIn("'msal'", ps1)
        self.assertNotIn("Select-String -Path $pyproject -Pattern '^\\s*name", ps1)
        ctl = (ROOT / "packaging" / "deb" / "DEBIAN" / "control").read_text(encoding="utf-8")
        self.assertIn("Offline-first", ctl)
        self.assertNotIn("Fully offline — no internet connection, no cloud account", ctl)



    def test_dashboard_session_autoload_worker_defined(self) -> None:
        src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("class _SessionAutoLoadWorker(QThread):", src)
        self.assertIn("finished_result = Signal(int, dict)", src)
        self.assertIn("auto_load_session_dataset(", src)


    def test_r81_donut_center_total_toggle_removes_graphic(self) -> None:
        script = r"""
const echarts = require("./backend/assets/echarts/echarts.min.js");
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("backend/assets/echarts/lytrize_adapter.js", "utf8");
const sandbox = { console, Math, Date, Number, String, Array, Object, RegExp, JSON, Intl, isNaN, isFinite, parseFloat, parseInt, document: { createElement: () => ({ getContext: () => null }) } };
sandbox.window = sandbox;
sandbox.self = sandbox;
vm.runInNewContext(code, sandbox);
const adapter = sandbox.LytrizeEChartsAdapter;

function build(donutOn, centerOn) {
  return adapter.buildOption({
    schema_version: 1,
    kind: "chart",
    uid: "p1",
    chart_type: "pie_chart",
    title: "Temp",
    data: {
      series: [{ id: "s1", name: "Temp", type: "pie", values: [["Athens", 18.96], ["Lisbon", 18.13]] }]
    },
    display: { donut: donutOn, donut_ratio: donutOn ? 57 : 0, donut_center_total: centerOn, center_total_agg: "mean", center_total_value: 18.545 }
  }, 600, 400, null);
}

// 1. Fresh render with donut=false, center=false must NOT crash ECharts 6
const c1 = echarts.init(null, null, { renderer: "svg", ssr: true, width: 600, height: 400 });
c1.setOption(build(false, false), { notMerge: true });
const initOffHasAvg = c1.renderToSVGString().includes("Average");
c1.dispose();

// 2. Render ON -> toggle OFF -> toggle ON with replaceMerge:['series','graphic']
const c2 = echarts.init(null, null, { renderer: "svg", ssr: true, width: 600, height: 400 });
c2.setOption(build(true, true), { notMerge: true });
const onHasAvg = c2.renderToSVGString().includes("Average");
c2.setOption(build(true, false), { notMerge: false, replaceMerge: ["series", "graphic"] });
const offHasAvg = c2.renderToSVGString().includes("Average");
c2.setOption(build(true, true), { notMerge: false, replaceMerge: ["series", "graphic"] });
const reOnHasAvg = c2.renderToSVGString().includes("Average");
c2.dispose();

const optOff = build(false, false);
const hasRemoveAction = (optOff.graphic || []).some(g => g && g.$action === "remove");

console.log(JSON.stringify({ initOffHasAvg, onHasAvg, offHasAvg, reOnHasAvg, hasRemoveAction }));
process.exit(0);
"""
        proc = subprocess.run(["node", "-e", script], cwd=str(ROOT), capture_output=True, text=True, check=True, timeout=15)
        out = json.loads(proc.stdout.strip())
        self.assertFalse(out["initOffHasAvg"])
        self.assertTrue(out["onHasAvg"])
        self.assertFalse(out["offHasAvg"])
        self.assertTrue(out["reOnHasAvg"])
        self.assertFalse(out["hasRemoveAction"])

    def test_r82_donut_center_follows_metric_aggregation(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("backend/assets/echarts/lytrize_adapter.js", "utf8");
const sandbox = { console, Math, Date, Number, String, Array, Object, RegExp, JSON, Intl, isNaN, isFinite, parseFloat, parseInt, document: { createElement: () => ({ getContext: () => null }) } };
sandbox.window = sandbox;
sandbox.self = sandbox;
vm.runInNewContext(code, sandbox);
const adapter = sandbox.LytrizeEChartsAdapter;

function centerText(values, displayExtra, recipeExtra) {
  const model = {
    schema_version: 1,
    kind: "chart",
    uid: "p_agg",
    chart_type: "pie_chart",
    title: "Temp",
    data: {
      categories: values.map((_, i) => "C" + i),
      series: [{ id: "s1", name: "Temp", type: "pie", values: values.map((v, i) => ["C" + i, v]) }]
    },
    display: Object.assign({ donut: true, donut_ratio: 57, donut_center_total: true }, displayExtra || {})
  };
  if (recipeExtra) model.recipe = recipeExtra;
  const opt = adapter.buildOption(model, 600, 400, null);
  const g = (opt.graphic || []).find(x => x.id === "ly-donut-center-total");
  return g && g.style ? g.style.text : null;
}

console.log(JSON.stringify({
  meanExact: centerText([10, 20, 30, 40], { center_total_agg: "mean", center_total_value: 25 }),
  meanUnweightedSuppressed: centerText([10, 20, 30, 40], { center_total_agg: "mean" }),
  avgRecipeSuppressed: centerText([10, 20, 30, 40], {}, { config: { y: "temp", agg: "Avg" } }),
  medianExactEven: centerText([5, 10, 20, 100], { center_total_agg: "median", center_total_value: 15 }),
  medianUnweightedSuppressed: centerText([5, 10, 20, 100], { center_total_agg: "median" }),
  medianExactOdd: centerText([5, 10, 100], { center_total_agg: "median", center_total_value: 10 }),
  minVal: centerText([12, 4, 25], { center_total_agg: "min" }),
  maxVal: centerText([12, 4, 25], { center_total_agg: "max" }),
  sumVal: centerText([12, 4, 25], { center_total_agg: "sum" }),
  countDisplay: centerText([12, 4, 25], { center_total_agg: "count" }),
  countNoMetricRecipe: centerText([12, 4, 25], {}, { config: { y: null, agg: "Avg" } }),
  legacyDefault: centerText([12, 4, 25], {})
}));
"""
        proc = subprocess.run(["node", "-e", script], cwd=str(ROOT), capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["meanExact"], "Average\n25")
        self.assertIsNone(out["meanUnweightedSuppressed"])
        self.assertIsNone(out["avgRecipeSuppressed"])
        self.assertEqual(out["medianExactEven"], "Median\n15")
        self.assertIsNone(out["medianUnweightedSuppressed"])
        self.assertEqual(out["medianExactOdd"], "Median\n10")
        self.assertEqual(out["minVal"], "Min\n4")
        self.assertEqual(out["maxVal"], "Max\n25")
        self.assertEqual(out["sumVal"], "Total\n41")
        self.assertEqual(out["countDisplay"], "Count\n41")
        self.assertEqual(out["countNoMetricRecipe"], "Count\n41")
        self.assertEqual(out["legacyDefault"], "Total\n41")

        # Verify backend preserves & attaches center_total_agg
        svc_src = (ROOT / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn('result["display"]["center_total_agg"] = operation', svc_src)
        self.assertIn('prev_display.get("center_total_agg")', svc_src)

    def test_r84_struct_sig_tracks_donut_center_toggle_and_agg(self) -> None:
        wv = (ROOT / "desktop" / "widgets" / "echarts_web_view.py").read_text(encoding="utf-8")
        exp = (ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("d.donut_center_total?1:0,d.center_total_agg||''", wv)
        self.assertIn("{notMerge:true,lazyUpdate:false}", wv)
        self.assertIn("disp.donut_center_total?1:0,disp.center_total_agg||''", exp)
        self.assertIn("{notMerge:true,lazyUpdate:false}", exp)

if __name__ == "__main__":
    unittest.main()
