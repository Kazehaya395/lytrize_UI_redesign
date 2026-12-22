"""Regression tests for R118 Batch 2 (F-407, F-408, F-409, F-410, F-411, F-424, F-425)."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _extract_fn(rel_path: str, fn_name: str, extra_ns: dict | None = None):
    src = (ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=rel_path)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == fn_name:
            seg = ast.get_source_segment(src, node) or ""
            ns: dict = dict(extra_ns or {})
            exec(seg, ns)
            return ns[fn_name]
    raise AssertionError(f"{fn_name} not found in {rel_path}")


class TestAuditRemediationR118Batch2(unittest.TestCase):
    """Runtime & contract verification for Batch 2 data, parity, security & packaging fixes."""

    def test_f407_eu_currency_and_decimal_parsing_parity(self) -> None:
        import re
        from typing import Any, Optional

        parse_filter = _extract_fn(
            "backend/services/filter_service.py",
            "_parse_numeric_text_scalar",
            {"re": re, "Any": Any, "Optional": Optional},
        )
        parse_expr = _extract_fn(
            "backend/services/expression_engine.py",
            "_try_parse_float",
            {"re": re, "Any": Any, "Optional": Optional},
        )

        # filter_service._parse_numeric_text_scalar
        self.assertAlmostEqual(parse_filter("€1.234,56"), 1234.56)
        self.assertAlmostEqual(parse_filter("12,50"), 12.5)
        self.assertAlmostEqual(parse_filter("(€1.234,56)"), -1234.56)
        self.assertAlmostEqual(parse_filter("$1,234.56"), 1234.56)

        # expression_engine._try_parse_float
        self.assertAlmostEqual(parse_expr("1.234,56"), 1234.56)
        self.assertAlmostEqual(parse_expr("12,50"), 12.5)
        self.assertAlmostEqual(parse_expr("-1.234,56"), -1234.56)
        self.assertAlmostEqual(parse_expr("1,234.56"), 1234.56)

        # Verify echarts_export.py inline pivot _toNum executes identically in Node
        export_src = (ROOT / "backend/modules/echarts_export.py").read_text(encoding="utf-8")
        marker = "function _toNum(v){"
        idx = export_src.index(marker)
        end = export_src.index("'", idx)
        js_fn = export_src[idx:end]
        node_script = (
            js_fn
            + "\nconsole.log(JSON.stringify(["
            + '_toNum("€1.234,56"), _toNum("12,50"), _toNum("(€1.234,56)"), _toNum("$1,234.56")'
            + "]));"
        )
        proc = subprocess.run(
            ["node", "-e", node_script],
            capture_output=True,
            text=True,
            check=True,
        )
        vals = json.loads(proc.stdout.strip())
        self.assertEqual(vals, [1234.56, 12.5, -1234.56, 1234.56])

    def test_f408_kpi_service_detects_dayfirst_and_never_mixes_slash_orders(self) -> None:
        import re
        from typing import Any

        class _FakeSeries:
            def __init__(self, vals):
                self._vals = vals
            def drop_nulls(self):
                return _FakeSeries([v for v in self._vals if v is not None])
            def head(self, n):
                return _FakeSeries(self._vals[:n])
            def to_list(self):
                return list(self._vals)

        class _FakeDF:
            def __init__(self, data):
                self._data = data
            def __getitem__(self, col):
                return _FakeSeries(self._data[col])

        fake_pl = types.SimpleNamespace(LazyFrame=type("_LF", (), {}))
        detect_df = _extract_fn(
            "backend/services/kpi_service.py",
            "_detect_column_dayfirst",
            {"re": re, "Any": Any, "pl": fake_pl},
        )
        self.assertTrue(detect_df(_FakeDF({"d": ["01/03/2026", "15/03/2026", "02/04/2026"]}), "d"))
        self.assertFalse(detect_df(_FakeDF({"d": ["03/01/2026", "03/15/2026", "04/02/2026"]}), "d"))

        src = (ROOT / "backend/services/kpi_service.py").read_text(encoding="utf-8")
        # Confirm _date_expr and _date_col_expr_for_schema no longer coalesce both %m/%d/%Y and %d/%m/%Y
        self.assertNotIn('to_datetime("%m/%d/%Y", strict=False),\n            pl.col(column)', src)
        self.assertIn('slash_fmt = "%d/%m/%Y" if dayfirst else "%m/%d/%Y"', src)
        self.assertIn('slash_fmt = "%d/%m/%Y" if is_df else "%m/%d/%Y"', src)

    def test_f409_js_live_filter_count_excludes_nulls_when_metric_present(self) -> None:
        js_src = (ROOT / "backend/assets/echarts/lytrize_live_filter.js").read_text(encoding="utf-8")
        # Run aggr() directly inside Node using the real shipped JS file
        # Extract inner body before closing IIFE so we can invoke aggr() directly in Node
        harness = "var self = {};\n" + js_src.replace(
            "})(typeof self !== \"undefined\" ? self : window);",
            "global.__aggr = aggr; })(self);"
        ) + """
const payload = {
  columns: ["cat", "val", "txt"],
  rows: [
    ["A", "A", "A", "B", "B"],
    [10, null, "", 5, null],
    ["x", null, "", "y", "z"]
  ]
};
const idx = [0, 1, 2, 3, 4];
const resNumCount = self.__aggr(payload, idx, "cat", "val", "count");
const resStrCount = self.__aggr(payload, idx, "cat", "txt", "count");
const resRowCount = self.__aggr(payload, idx, "cat", null, "count");
console.log(JSON.stringify({resNumCount, resStrCount, resRowCount}));
"""
        proc = subprocess.run(
            ["node", "-"],
            input=harness,
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        # Metric present: only non-null/non-empty values counted
        self.assertEqual(out["resNumCount"], [["A", 1], ["B", 1]])
        self.assertEqual(out["resStrCount"], [["A", 1], ["B", 2]])
        # Metric absent: total row count preserved
        self.assertEqual(out["resRowCount"], [["A", 3], ["B", 2]])

    def test_f410_metric_engine_validates_post_agg_arity_and_round_decimals(self) -> None:
        from services.metric_engine import MetricSyntaxError, compile_metric

        cols = {"Sales": ["Amount", "Cost"]}
        for bad in (
            "ABS()",
            "ABS(SUM(Amount), SUM(Cost))",
            "DIVIDE(SUM(Amount))",
            "IF(SUM(Amount) > 0)",
            "POWER(SUM(Amount))",
            'ROUND(SUM(Amount), "abc")',
            "ROUND(SUM(Amount), -2)",
            "NOT()",
        ):
            with self.subTest(formula=bad):
                with self.assertRaises(MetricSyntaxError):
                    compile_metric(bad, cols, default_table="Sales")

        # Valid calls still compile cleanly
        for good in (
            "ABS(SUM(Amount))",
            "DIVIDE(SUM(Amount), SUM(Cost), 0)",
            "IF(SUM(Amount) > 0, SUM(Amount), 0)",
            "ROUND(SUM(Amount), 2)",
            "ROUND(SUM(Amount))",
            "POWER(SUM(Amount), 2)",
        ):
            with self.subTest(formula=good):
                plan = compile_metric(good, cols, default_table="Sales")
                self.assertIsNotNone(plan)

    def test_f411_cryptography_in_pyinstaller_collect_all(self) -> None:
        spec_src = (ROOT / "Lytrize.spec").read_text(encoding="utf-8")
        ps1_src = (ROOT / "build_exe.ps1").read_text(encoding="utf-8")
        self.assertIn("'cryptography'", spec_src)
        self.assertIn("'--collect-all', 'cryptography'", ps1_src)

    def test_f424_gdrive_exchange_code_guarded_against_concurrent_sign_out(self) -> None:
        from services.cloud_connectors.auth_store import LocalTokenStore
        from services.cloud_connectors.base import CloudAuthError
        from services.cloud_connectors.gdrive_provider import GoogleDriveProvider

        with tempfile.TemporaryDirectory() as td:
            store = LocalTokenStore(base_dir=Path(td))
            prov = GoogleDriveProvider(
                client_id="cid-test",
                client_secret="csec-test",
                token_store=store,
            )

            started = threading.Event()
            release = threading.Event()

            def fake_post(form):
                started.set()
                release.wait(timeout=5)
                return {
                    "access_token": "tok_new",
                    "refresh_token": "ref_new",
                    "expires_in": 3600,
                }

            prov._post_token_form = fake_post
            prov._fetch_user_email = lambda _tok: "user@example.com"

            exc_holder: list[Exception] = []

            def worker():
                try:
                    prov._exchange_code("code123", "http://127.0.0.1:1234/cb", "verifier")
                except Exception as exc:
                    exc_holder.append(exc)

            t = threading.Thread(target=worker)
            t.start()
            self.assertTrue(started.wait(timeout=5))
            prov.sign_out()
            release.set()
            t.join(timeout=5)

            self.assertEqual(len(exc_holder), 1)
            self.assertIsInstance(exc_holder[0], CloudAuthError)
            self.assertIsNone(store.get_tokens(prov.provider_id))

    def test_f425_duckdb_plugin_propagates_datasource_error_on_lockdown_failure(self) -> None:
        from services.data_source import DataSourceError
        import plugins.duckdb as ddb_mod

        class _FakeCon:
            def execute(self, sql, *args, **kwargs):
                if "enable_external_access" in str(sql):
                    raise RuntimeError("lockdown unsupported")
                raise AssertionError(f"should not execute query after lockdown failure: {sql}")
            def close(self):
                pass
            def interrupt(self):
                pass

        fake_duckdb = types.ModuleType("duckdb")
        fake_duckdb.connect = lambda *a, **kw: _FakeCon()

        with tempfile.NamedTemporaryFile(suffix=".duckdb") as tf:
            with mock.patch("services.data_source._require_polars", lambda: None), \
                 mock.patch.dict(sys.modules, {"duckdb": fake_duckdb}):
                src = ddb_mod.DuckDBSource(uri=f"duckdb:///{tf.name}", table="sales")
                with self.assertRaises(DataSourceError):
                    src.aggregate_frame(group_col="region", agg="sum", metric_col="amount")
                with self.assertRaises(DataSourceError):
                    src.list_schemas()
                with self.assertRaises(DataSourceError):
                    src.list_tables()


if __name__ == "__main__":
    unittest.main()
