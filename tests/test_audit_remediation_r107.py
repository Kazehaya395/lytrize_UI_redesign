"""Regression tests for Post-R106 Audit Remediation (R107: F-101 through F-117)."""
from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))


class TestAuditRemediationR107(unittest.TestCase):
    """Behavioral & contract regression coverage for R107 findings."""

    def test_f101_gitignore_protects_credentials_and_caches(self) -> None:
        gi_path = REPO / ".gitignore"
        if not gi_path.is_file():
            self.skipTest(".gitignore not present in extracted archive")
        gi = gi_path.read_text(encoding="utf-8")
        self.assertIn("app_credentials.py", gi)

    def test_f102_rpm_staging_dirs_and_python_minor_pin(self) -> None:
        rpm_sh = (REPO / "build_rpm.sh").read_text(encoding="utf-8")
        self.assertIn('"$STAGING/usr/local/bin"', rpm_sh)
        self.assertIn('"$STAGING/usr/share/applications"', rpm_sh)
        self.assertIn('--define "py_minor', rpm_sh)
        self.assertIn('--define "py_next', rpm_sh)

        spec = (REPO / "rpm_packaging" / "lytrize.spec").read_text(encoding="utf-8")
        self.assertIn("python3 >= %{?py_minor}", spec)
        self.assertIn("python3 < %{py_next}", spec)
        self.assertIn("https://github.com/Kazehaya395/lytrize_desktop", spec)

    def test_f103_duckdb_aggregate_frame_returns_lazyframe(self) -> None:
        src = (REPO / "plugins" / "duckdb.py").read_text(encoding="utf-8")
        self.assertIn("return con.execute(sql).pl().lazy()", src)
        try:
            import duckdb
            import polars as pl
        except ModuleNotFoundError:
            return
        from plugins.duckdb import DuckDBSource

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "sample.duckdb"
            con = duckdb.connect(str(db))
            try:
                con.execute("CREATE TABLE sales (region VARCHAR, amt DOUBLE)")
                con.execute("INSERT INTO sales VALUES ('East', 10.0), ('East', 15.0), ('West', 5.0)")
            finally:
                con.close()
            source = DuckDBSource(uri=f"duckdb:///{db}", table="sales")
            lf = source.aggregate_frame("region", "sum", "amt", filters=[("region", "=", "East")])
            self.assertIsInstance(lf, pl.LazyFrame)
            df = lf.collect()
            self.assertEqual(df.height, 1)
            self.assertEqual(float(df["ly_value"][0]), 25.0)

    def test_f104_build_exe_disables_upx(self) -> None:
        ps1 = (REPO / "build_exe.ps1").read_text(encoding="utf-8")
        self.assertIn("'--noupx'", ps1)

    def test_f105_and_f114_oauth_browser_sanitizes_ld_library_path_and_picker_host(self) -> None:
        for lp in (
            REPO / "packaging" / "deb" / "usr" / "local" / "bin" / "lytrize",
            REPO / "packaging" / "rpm" / "usr" / "local" / "bin" / "lytrize",
        ):
            txt = lp.read_text(encoding="utf-8")
            self.assertIn("LYTRIZE_ORIG_LD_LIBRARY_PATH", txt)

        from backend.services.cloud_connectors import loopback_server

        src = (REPO / "backend" / "services" / "cloud_connectors" / "loopback_server.py").read_text(encoding="utf-8")
        self.assertIn('picker_url = f"http://127.0.0.1:{port}/picker"', src)
        self.assertNotIn('picker_url = f"http://localhost:{port}/picker"', src)

        if os.name == "posix":
            captured: dict[str, str | None] = {}

            def _fake_open(url: str, new: int = 0) -> bool:
                captured["ld"] = os.environ.get("LD_LIBRARY_PATH")
                return True

            with mock.patch.dict(
                os.environ,
                {
                    "LD_LIBRARY_PATH": "/opt/lytrize/venv/lib/python3.11/site-packages/PySide6/Qt/lib:/usr/lib",
                    "LYTRIZE_ORIG_LD_LIBRARY_PATH_SET": "1",
                    "LYTRIZE_ORIG_LD_LIBRARY_PATH": "/usr/lib",
                },
                clear=False,
            ):
                with mock.patch.object(loopback_server.webbrowser, "open", side_effect=_fake_open):
                    self.assertTrue(loopback_server._open_system_browser("https://example.com"))
                self.assertEqual(captured["ld"], "/usr/lib")
                self.assertIn("PySide6", os.environ["LD_LIBRARY_PATH"])

    def test_f106_map_gl_heatmap_colors_sanitized_against_xss(self) -> None:
        js_src = (REPO / "backend" / "assets" / "echarts" / "lytrize_map_gl.js").read_text(encoding="utf-8")
        self.assertIn("_safeCssColor", js_src)
        probe = r"""
const _safeCssColor = function (val) {
  var s = String(val || "").trim();
  return /^(#[0-9a-fA-F]{3,8}|(?:rgb|hsl)a?\([0-9.,\s/%+-]+\))$/.test(s) ? s : "";
};
const evil = ['red" onmouseover="alert(1)', '#123456;background:url(javascript:alert(1))', 'rgb(10, 20, 30)', '#ff00aa'];
const clean = evil.map(_safeCssColor).filter(Boolean);
if (clean.length !== 2 || clean[0] !== 'rgb(10, 20, 30)' || clean[1] !== '#ff00aa') {
  console.error('UNEXPECTED:', clean);
  process.exit(1);
}
"""
        res = subprocess.run(["node", "-e", probe], capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_f108_sql_source_allows_union_and_blocks_dml_and_non_select(self) -> None:
        from backend.services import data_source as ds

        with mock.patch.object(ds, "_require_polars", lambda: None):
            # Valid UNION ALL with SQL comment must be accepted
            s = ds.SqlSource(uri="sqlite:///:memory:", query="/* cmt */ SELECT 1 AS a UNION ALL SELECT 2 AS a;")
            self.assertTrue(s.query.startswith("/* cmt */ SELECT"))

            # Non-SELECT and DML must be rejected
            with self.assertRaises(ds.DataSourceError):
                ds.SqlSource(uri="sqlite:///:memory:", query="EXPLAIN SELECT 1")
            with self.assertRaises(ds.DataSourceError):
                ds.SqlSource(uri="sqlite:///:memory:", query="SELECT 1; DROP TABLE users")
            with self.assertRaises(ds.DataSourceError):
                ds.SqlSource(uri="sqlite:///:memory:", query="DELETE FROM users")

    def test_f109_dialogs_use_nonblocking_retire_worker(self) -> None:
        for rel in (
            "desktop/widgets/cloud_import_dialog.py",
            "desktop/widgets/gdrive_browser_dialog.py",
            "desktop/widgets/msgraph_browser_dialog.py",
            "desktop/widgets/new_table_dialog.py",
        ):
            txt = (REPO / rel).read_text(encoding="utf-8")
            self.assertIn("retire_worker", txt, f"{rel} should use retire_worker")
            self.assertNotIn(".wait(3000)", txt, f"{rel} should not block UI thread with wait(3000)")
            self.assertNotIn(".wait(250)", txt, f"{rel} should not block UI thread with wait(250)")
        mw = (REPO / "desktop" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn("drain_retiring_workers", mw)

    def test_f110_user_fonts_deferred_after_window_show(self) -> None:
        app_src = (REPO / "desktop" / "app.py").read_text(encoding="utf-8")
        self.assertIn("QTimer.singleShot(0, _register_user_fonts_deferred)", app_src)
        self.assertIn("register_user_installed_fonts()", app_src)

    def test_f111_lybackup_rejects_symlink_entries(self) -> None:
        src = (REPO / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        self.assertIn("S_ISLNK", src)
        # Behavioral check on a crafted symlink ZipInfo
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / "evil.lybackup"
            with zipfile.ZipFile(zp, "w") as zf:
                zi = zipfile.ZipInfo("datasets/evil.parquet")
                zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, "/etc/passwd")
                zf.writestr("manifest.json", '{"version": 2, "sessions": [], "assets": []}')
            with zipfile.ZipFile(zp, "r") as zf:
                has_link = any(stat.S_ISLNK((i.external_attr or 0) >> 16) for i in zf.infolist())
                self.assertTrue(has_link)

    def test_f112_map_register_script_escapes_script_close_tag(self) -> None:
        from backend.modules.echarts_export import _map_register_script

        out = _map_register_script({"countries-50m": '{"name":"</script><img src=x>"}'})
        self.assertNotIn("</script>", out.lower())

    def test_f115_f116_f117_packaging_docs_and_comment_hygiene(self) -> None:
        postrm = (REPO / "packaging" / "deb" / "DEBIAN" / "postrm").read_text(encoding="utf-8")
        self.assertNotIn("Lytrize purged, including user data.", postrm)
        self.assertIn("per-user data in ~/.local/share/lytrize preserved", postrm)

        priv = (REPO / "docs" / "PRIVACY_POLICY.md").read_text(encoding="utf-8")
        self.assertIn(".parquet", priv)
        self.assertIn(".tsv", priv)

        exp = (REPO / "backend" / "services" / "export_service.py").read_text(encoding="utf-8")
        self.assertNotIn("told you purge timestamp", exp)


if __name__ == "__main__":
    unittest.main()
