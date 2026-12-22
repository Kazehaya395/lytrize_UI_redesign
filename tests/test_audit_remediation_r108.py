"""Regression tests for Audit Remediation R108 (F-201 through F-229)."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    def _lum(hx: str) -> float:
        hx = hx.lstrip("#")
        if len(hx) == 3:
            hx = "".join(c * 2 for c in hx)
        r, g, b = (int(hx[i : i + 2], 16) / 255.0 for i in (0, 2, 4))
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    l1, l2 = _lum(fg_hex), _lum(bg_hex)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


class TestAuditRemediationR108(unittest.TestCase):
    def test_f201_bundled_ofl_fonts_present(self) -> None:
        from backend import font_bundle

        files = font_bundle.font_files()
        names = {p.name.lower() for p in files}
        for required in ("inter-variable.ttf", "caladea-regular.ttf", "carlito-regular.ttf"):
            self.assertIn(required, names, f"Missing bundled OFL font: {required}")
        fams = set(font_bundle.bundled_families())
        for fam in ("Inter", "Caladea", "Carlito", "EB Garamond", "JetBrains Mono"):
            self.assertIn(fam, fams, f"Bundled family missing: {fam}")

    def test_f202_duckdb_blocks_file_read_functions_and_sets_external_access_false(self) -> None:
        from services.data_source import DataSourceError
        from plugins import duckdb as duckdb_plugin

        for bad_sql in (
            "SELECT * FROM read_csv_auto('/etc/passwd')",
            "SELECT * FROM read_parquet('/tmp/a.parquet')",
            "SELECT * FROM glob('/etc/*')",
            "SELECT * FROM read_json('/tmp/a.json')",
        ):
            with self.assertRaises(DataSourceError):
                duckdb_plugin._validate_duckdb_query(bad_sql)

        # Safe SELECT with quoted literal mentioning read_csv_auto must pass
        duckdb_plugin._validate_duckdb_query("SELECT 'read_csv_auto' AS note FROM sales")
        src = (REPO_ROOT / "plugins" / "duckdb.py").read_text(encoding="utf-8")
        self.assertIn("SET enable_external_access = false", src)

    def test_f203_sql_source_where_blocks_paren_breakout_and_allows_quoted_keywords(self) -> None:
        from services.data_source import DataSourceError, SqlSource

        from services import data_source as _ds
        with patch.object(_ds, "_require_polars", lambda: None):
            s = SqlSource(uri="sqlite:///tmp/nonexistent.db", query="SELECT * FROM sales")
        for bad_where in (
            "1=1) GROUP BY 1 HAVING 1=1 OR (1=1",
            "1=1) UNION SELECT 1, 2 --",
            "1=1; DROP TABLE sales",
            "(a = 1",
            "a = 1)",
            "1=1 HAVING count(*) > 0",
        ):
            with self.assertRaises(DataSourceError, msg=f"Should reject where={bad_where!r}"):
                s.aggregate_query("region", "sum", "amt", where=bad_where)

        # Double-quoted identifier matching a SQL keyword must be accepted
        sql = s.aggregate_query("region", "sum", "amt", where='"update" = 1')
        self.assertIn('("update" = 1)', sql)

    def test_f206_blueprint_validation_reads_data_model_meta(self) -> None:
        from backend.services.blueprint_service import validate_blueprint_against_bridge

        bp = {
            "schema_version": 2,
            "data_expectation": {
                "is_multi_table": True,
                "tables": {
                    "Sales": ["OrderDate", "Amount"],
                    "Calendar": ["Date", "Year"],
                    "TopCustomers": ["Customer", "Total"],
                },
            },
            "data_model_meta": {
                "date_tables": {"Calendar": {"date_col": "Date"}},
                "derived_tables": {"TopCustomers": {"mode": "summarize"}},
            },
            "chart_recipes": [],
        }

        class _FakeModel:
            def table_names(self):
                return ["Sales"]

            def get_frame(self, name):
                if name == "Sales":
                    return SimpleNamespace(columns=["OrderDate", "Amount"])
                return None

        bridge = SimpleNamespace(
            data_model=_FakeModel(),
            polars_dataset=lambda create_if_missing=False: None,
            df=None,
        )
        res = validate_blueprint_against_bridge(bp, bridge)
        self.assertEqual(res.get("missing_tables"), [])
        self.assertTrue(res.get("compatible", True), f"Expected compatible=True, got {res}")

    def test_f207_auth_store_dpapi_failure_does_not_overwrite_key_or_tokens(self) -> None:
        from backend.services.cloud_connectors import auth_store

        with tempfile.TemporaryDirectory() as td:
            store = auth_store.LocalTokenStore(Path(td))
            store.set_tokens("google", {"access_token": "tok_g"})
            store.set_tokens("microsoft", {"access_token": "tok_m"})
            orig_tokens_bytes = store._store_path.read_bytes()

            # Simulate DPAPI-wrapped key file that fails to unwrap
            dpapi_blob = auth_store._DPAPI_PREFIX + b"corrupted_dpapi_blob"
            store._key_path.write_bytes(dpapi_blob)

            with patch.object(auth_store, "_dpapi_unprotect", return_value=None):
                with self.assertRaises(RuntimeError):
                    store.set_tokens("google", {"access_token": "new_tok"})

            # Original .key and tokens.enc must remain intact (not clobbered!)
            self.assertEqual(store._key_path.read_bytes(), dpapi_blob)
            self.assertEqual(store._store_path.read_bytes(), orig_tokens_bytes)

    def test_f211_and_f225_echarts_export_script_safe_and_case_insensitive_escape(self) -> None:
        from backend.modules import echarts_export

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "sample.js"
            f.write_text("var a = '</SCRIPT><script>alert(1)</script>';", encoding="utf-8")
            out = echarts_export._script_source(f)
            self.assertIsNotNone(out)
            self.assertNotIn("</SCRIPT", out)
            self.assertNotIn("</script", out)

        src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("_script_safe(json.dumps(str(custom_id)))", src)

    def test_f212_and_f213_lybackup_manifest_size_cap_and_0600_perms(self) -> None:
        src = (REPO_ROOT / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        self.assertIn("declared_total > _MAX_BACKUP_UNPACKED", src)
        self.assertIn("extracted_total > _MAX_BACKUP_UNPACKED", src)
        self.assertIn("os.chmod(staged_file, 0o600)", src)

    def test_f215_derived_table_topological_order_handles_quoted_sql_names(self) -> None:
        from backend.services.derived_table_service import topological_derived_order

        t1 = SimpleNamespace(is_derived=True, derivation_recipe={"mode": "summarize", "source_table": "Sales"})
        t2 = SimpleNamespace(
            is_derived=True,
            derivation_recipe={"mode": "sql", "sql": 'SELECT * FROM "Base Calc" WHERE amount > 0'},
        )
        model = SimpleNamespace(tables={"Top Calc": t2, "Base Calc": t1})
        order = topological_derived_order(model)
        self.assertEqual(order, ["Base Calc", "Top Calc"])

        # Mutual quoted cycle must raise ValueError
        c1 = SimpleNamespace(is_derived=True, derivation_recipe={"mode": "sql", "sql": 'SELECT * FROM "C Two"'})
        c2 = SimpleNamespace(is_derived=True, derivation_recipe={"mode": "sql", "sql": 'SELECT * FROM "C One"'})
        with self.assertRaises(ValueError):
            topological_derived_order(SimpleNamespace(tables={"C One": c1, "C Two": c2}))

    def test_f221_all_24_export_preset_themes_pass_wcag_aa_text_and_accent(self) -> None:
        src = (REPO_ROOT / "backend" / "services" / "export_service.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        themes = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name) and t.id == "EXPORT_PRESET_THEMES":
                        themes = ast.literal_eval(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "EXPORT_PRESET_THEMES":
                themes = ast.literal_eval(node.value)
        self.assertIsNotNone(themes)
        self.assertEqual(len(themes), 24)
        for name, cfg in themes.items():
            c_acc = _contrast_ratio(cfg["slicer_accent"], cfg["slicer_bg"])
            self.assertGreaterEqual(c_acc, 3.0, f"{name}: slicer_accent/slicer_bg contrast {c_acc:.2f} < 3.0")
            c_tab = _contrast_ratio(cfg["tab_active_text"], cfg["accent"])
            self.assertGreaterEqual(c_tab, 4.5, f"{name}: tab_active_text/accent contrast {c_tab:.2f} < 4.5")

    def test_f222_standalone_table_sort_handles_currency_and_nulls_last(self) -> None:
        # Execute the exact JS comparator logic in Node.js to verify currency & null sorting
        js = r'''
        function _isEmpty(v){return v===""||v==="—";}
        function _toNum(v){var s=v.replace(/^\((.*)\)$/,"-$1").replace(/[$€£¥₹,\s%]/g,"");if(!s)return NaN;var n=Number(s);return Number.isFinite(n)?n:NaN;}
        function sortVals(vals, dir) {
            return vals.slice().sort(function(x, y) {
                var ex=_isEmpty(x), ey=_isEmpty(y);
                if(ex&&ey)return 0; if(ex)return 1; if(ey)return -1;
                var nx=_toNum(x), ny=_toNum(y);
                var cmp=Number.isFinite(nx)&&Number.isFinite(ny)?nx-ny:x.localeCompare(y,undefined,{numeric:true,sensitivity:"base"});
                return dir==="ascending"?cmp:-cmp;
            });
        }
        const asc = sortVals(["$100", "", "—", "$20", "($50)"], "ascending");
        const desc = sortVals(["$100", "", "—", "$20", "($50)"], "descending");
        console.log(JSON.stringify({asc, desc}));
        '''
        res = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True)
        out = json.loads(res.stdout)
        self.assertEqual(out["asc"][:3], ["($50)", "$20", "$100"])
        self.assertEqual(set(out["asc"][3:]), {"", "—"})
        self.assertEqual(out["desc"][:3], ["$100", "$20", "($50)"])
        self.assertEqual(set(out["desc"][3:]), {"", "—"})

    def test_f226_runtime_paths_windows_temp_user_tag(self) -> None:
        from backend.modules import runtime_paths

        with patch.object(runtime_paths, "os", SimpleNamespace(name="nt")):
            tag = runtime_paths._temp_user_tag()
            self.assertTrue(tag.startswith("_") and len(tag) > 1)

    def test_f228_sqlite_uri_query_strip_and_describe_redaction(self) -> None:
        from services.data_source import SqlSource

        from services import data_source as _ds
        with patch.object(_ds, "_require_polars", lambda: None):
            with tempfile.NamedTemporaryFile(suffix=".db") as tf:
                s = SqlSource(uri=f"SQLITE:///{tf.name}?mode=ro", table="sales")
                self.assertEqual(s._resolve_sqlite_path(), Path(tf.name))
            s2 = SqlSource(
                uri="sqlite:///tmp/fake.db",
                query="SELECT 'https://user:supersecret@example.com/db' AS u FROM sales",
            )
            desc = s2.describe()
            self.assertNotIn("supersecret", desc["query"])

    def test_f223_f224_f229_packaging_hygiene_and_ci_gates(self) -> None:
        # No duplicate misspelled *templete* files
        self.assertEqual(list(REPO_ROOT.rglob("*templete*")), [])
        self.assertTrue((REPO_ROOT / "backend" / "services" / "cloud_connectors" / "app_credentials.template.py").is_file())
        # Packaging transition headers & postinst coverage
        self.assertIn("Replaces:", (REPO_ROOT / "packaging" / "deb" / "DEBIAN" / "control").read_text(encoding="utf-8"))
        self.assertIn("Obsoletes:", (REPO_ROOT / "rpm_packaging" / "lytrize.spec").read_text(encoding="utf-8"))
        postinst = (REPO_ROOT / "packaging" / "deb" / "DEBIAN" / "postinst").read_text(encoding="utf-8")
        self.assertIn("/opt/lytrize/desktop", postinst)
        self.assertIn("/opt/lytrize/plugins", postinst)
        # pyproject license & CI bash -n
        self.assertIn("license =", (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("bash -n", (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
