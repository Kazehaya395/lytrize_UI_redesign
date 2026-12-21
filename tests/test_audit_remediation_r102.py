"""Regression tests for P1 & P2 Production Audit Remediation (R102)."""
from __future__ import annotations

import inspect
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))


class TestAuditRemediationR102(unittest.TestCase):
    def test_f07_f10_sql_source_safety_and_uri(self) -> None:
        from backend.services.data_source import DataSourceError, SqlSource, _sql_literal

        with self.assertRaises(DataSourceError):
            _sql_literal(float("nan"))
        with self.assertRaises(DataSourceError):
            _sql_literal(float("inf"))
        with self.assertRaises(DataSourceError):
            SqlSource(uri="sqlite:///tmp/test.db", query="SELECT 1; DROP TABLE users")
        with self.assertRaises(DataSourceError):
            SqlSource(uri="sqlite:///tmp/test.db", query="DELETE FROM users")

        ds_src = (REPO_ROOT / "backend" / "services" / "data_source.py").read_text(encoding="utf-8")
        self.assertNotIn('_url_quote(str(sqlite_path.resolve()))', ds_src)
        self.assertGreaterEqual(ds_src.count("sqlite_path.resolve().as_uri()"), 3)

    def test_f09_duckdb_aggregate_frame_accepts_filters(self) -> None:
        from plugins.duckdb import DuckDBSource

        sig = inspect.signature(DuckDBSource.aggregate_frame)
        self.assertIn("filters", sig.parameters)

    def test_f11_f12_app_crash_fh_and_single_instance(self) -> None:
        app_src = (REPO_ROOT / "desktop" / "app.py").read_text(encoding="utf-8")
        self.assertIn("_FAULT_LOG_FH", app_src)
        self.assertIn("UserAccessOption", app_src)
        self.assertIn("fault.log", app_src)
        gpu_src = (REPO_ROOT / "desktop" / "gpu_bootstrap.py").read_text(encoding="utf-8")
        self.assertIn("getpass.getuser()", gpu_src)

    def test_f13_font_dedupe_and_embed_guard(self) -> None:
        from backend import font_bundle

        files = font_bundle.font_files()
        names = [p.name.lower() for p in files]
        self.assertEqual(len(names), len(set(names)), "font_files() returned duplicate filenames")
        inter_files = [str(p) for p in files if p.name.lower() == "inter-variable.ttf"]
        self.assertEqual(len(inter_files), 1)
        self.assertTrue(
            inter_files[0].endswith("assets/fonts/fonts/Inter-Variable.ttf"),
            f"Expected assets/fonts/fonts/Inter-Variable.ttf (family 'Inter'), got {inter_files[0]}",
        )

        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "CorpBrand-Regular.ttf"
            fake.write_bytes(b"\x00\x01\x00\x00")
            orig_reg = dict(font_bundle._user_registered)
            orig_files = dict(font_bundle._user_family_files)
            orig_cache = dict(font_bundle._CSS_CACHE)
            try:
                font_bundle._user_registered["Corp}Brand;X"] = 99
                font_bundle._user_family_files["corp}brand;x"] = [fake]
                font_bundle._CSS_CACHE.clear()
                embedded = font_bundle.font_face_css(embed=True, families=["Corp}Brand;X"])
                self.assertNotIn("Corp}Brand;X", embedded)
                self.assertNotIn("data:font/", embedded)
                local_css = font_bundle.font_face_css(embed=False, families=["Corp}Brand;X"])
                self.assertIn("CorpBrandX", local_css)
                self.assertNotIn("}", local_css.split("{")[0])
            finally:
                font_bundle._user_registered.clear()
                font_bundle._user_registered.update(orig_reg)
                font_bundle._user_family_files.clear()
                font_bundle._user_family_files.update(orig_files)
                font_bundle._CSS_CACHE.clear()
                font_bundle._CSS_CACHE.update(orig_cache)

    def test_f14_sync_engine_teardown(self) -> None:
        sync_src = (
            REPO_ROOT / "backend" / "services" / "cloud_connectors" / "sync_engine.py"
        ).read_text(encoding="utf-8")
        self.assertIn("def request_cancel(self)", sync_src)
        self.assertIn("def wait_retiring_workers(self", sync_src)
        up_src = (REPO_ROOT / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        self.assertIn("wait_retiring_workers", up_src)

    def test_f15_session_bundle_perms_and_sha256(self) -> None:
        sb_src = (REPO_ROOT / "backend" / "services" / "session_bundle.py").read_text(encoding="utf-8")
        self.assertNotIn("_frame_hash(df)", sb_src)
        self.assertIn("0o700", sb_src)
        self.assertIn("0o600", sb_src)
        self.assertNotIn('path.with_suffix(".parquet.tmp")', sb_src)

    def test_f05_f06_f16_packaging_hardening(self) -> None:
        spec = (REPO_ROOT / "Lytrize.spec").read_text(encoding="utf-8")
        self.assertNotIn("upx=True", spec)
        postrm = (REPO_ROOT / "packaging" / "deb" / "DEBIAN" / "postrm").read_text(encoding="utf-8")
        self.assertNotIn('rm -rf "$homedir', postrm)
        postinst = (REPO_ROOT / "packaging" / "deb" / "DEBIAN" / "postinst").read_text(encoding="utf-8")
        self.assertIn('! -L "$USER_HOME/.local/share/lytrize"', postinst)
        rpm_spec = (REPO_ROOT / "rpm_packaging" / "lytrize.spec").read_text(encoding="utf-8")
        self.assertNotIn('rm -rf "$homedir', rpm_spec)
        build_deb = (REPO_ROOT / "build_deb.sh").read_text(encoding="utf-8")
        self.assertIn("DEB_PKG_NAME", build_deb)
        self.assertIn("python3 (<< ${PY_NEXT})", build_deb)


if __name__ == "__main__":
    unittest.main()
