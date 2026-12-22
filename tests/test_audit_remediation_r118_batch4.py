"""Regression tests for Post-R117 A-Z Audit Remediation — Batch 4 (R118).

Covers:
  - F-423: desktop/launcher.py cross-platform install/venv resolution
  - F-428: Runtime behavior tests for security/data contracts
  - F-429: UI polish (metrics_panel minimumSizeHint & dead _retired_workers, app.py dedup, report_canvas isWidgetType)
  - F-430: semantic_query_planner LHS literal comparison coercion
  - F-431: kpi_service _kpi_share empty-string filter guard
  - F-432: database.py docstring alignment
  - F-433: auth_store 0o600 atomic POSIX file creation & round-trip token encryption
  - F-434: packaging deb/rpm reinstall hints and postrm comment accuracy
  - F-435: requirements.txt, layout.js, TERMS_OF_SERVICE.md license/dependency alignment
  - F-436: app_credentials.template.py parity, gdrive_provider unused import, plugins/duckdb.py duplicate import
"""

from __future__ import annotations

import importlib.util
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


class TestBatch4RemediationR118(unittest.TestCase):
    """Runtime and contract verification for Batch 4 findings."""

    # ── F-423: launcher.py cross-platform resolution ─────────────────────

    def test_f423_launcher_resolves_local_checkout_and_python(self):
        """desktop/launcher.py resolves INSTALL_BASE relative to checkout when /opt/lytrize is absent."""
        import desktop.launcher as launcher

        if not Path("/opt/lytrize").exists():
            self.assertEqual(launcher.INSTALL_BASE, REPO_ROOT)
            self.assertEqual(launcher.APP, REPO_ROOT / "desktop" / "app.py")
        py = launcher._resolve_python()
        self.assertTrue(bool(py))

    # ── F-433 & F-428: auth_store 0o600 runtime round-trip ───────────────

    def test_f433_auth_store_owner_only_mode_and_roundtrip(self):
        """LocalTokenStore creates .key and tokens.enc with 0o600 on POSIX and round-trips tokens."""
        from services.cloud_connectors.auth_store import LocalTokenStore

        with tempfile.TemporaryDirectory() as tmp:
            store = LocalTokenStore(base_dir=Path(tmp))
            store.set_tokens("gdrive", {"access_token": "tok_secret_123", "expires_at": 9999999999})
            loaded = store.get_tokens("gdrive")
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["access_token"], "tok_secret_123")

            if os.name == "posix":
                key_mode = stat.S_IMODE((Path(tmp) / ".key").stat().st_mode)
                tok_mode = stat.S_IMODE((Path(tmp) / "tokens.enc").stat().st_mode)
                self.assertEqual(key_mode, 0o600)
                self.assertEqual(tok_mode, 0o600)

    # ── F-436: app_credentials.template.py runtime parity ────────────────

    def test_f436_app_credentials_template_google_configured_without_picker_key(self):
        """app_credentials.template.is_google_configured() matches _credentials_fallback.py."""
        tpl_path = BACKEND_DIR / "services" / "cloud_connectors" / "app_credentials.template.py"
        spec = importlib.util.spec_from_file_location("app_credentials_template_test", tpl_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with mock.patch.dict(
            os.environ,
            {"LYTRIZE_GOOGLE_CLIENT_ID": "12345-abc.apps.googleusercontent.com", "LYTRIZE_GOOGLE_PICKER_API_KEY": ""},
            clear=False,
        ):
            self.assertTrue(mod.is_google_configured())
            self.assertEqual(mod.get_google_app_id(), "12345")

        gdrive_src = (BACKEND_DIR / "services" / "cloud_connectors" / "gdrive_provider.py").read_text(encoding="utf-8")
        self.assertNotIn("run_google_picker_loopback", gdrive_src)

        duck_lines = (REPO_ROOT / "plugins" / "duckdb.py").read_text(encoding="utf-8").splitlines()[:25]
        self.assertEqual(sum(1 for ln in duck_lines if ln.strip() == "import re"), 1)

    # ── F-430: semantic_query_planner LHS literal coercion ───────────────

    def test_f430_semantic_query_planner_lhs_literal_coercion(self):
        """_condition_ast_to_polars coerces column dtype when literal is on LHS or RHS."""
        src = (BACKEND_DIR / "services" / "semantic_query_planner.py").read_text(encoding="utf-8")
        self.assertIn('elif left_node.get("op") == "lit":', src)
        self.assertIn("r_e = r_e.cast(pl.Float64, strict=False)", src)
        self.assertIn("r_e = r_e.cast(pl.String, strict=False)", src)

    # ── F-431: kpi_service _kpi_share empty-string guard ─────────────────

    def test_f431_kpi_share_handles_empty_string_explicitly(self):
        """_kpi_share filters empty string explicitly instead of returning unfiltered 100%."""
        src = (BACKEND_DIR / "services" / "kpi_service.py").read_text(encoding="utf-8")
        self.assertIn('if filter_val == "":', src)
        self.assertIn('sub = df.filter(pl.col(group_col).cast(pl.Utf8) == "")', src)

    # ── F-429: UI polish & dead-code cleanup ─────────────────────────────

    def test_f429_ui_polish_and_dead_code_cleanup(self):
        """metrics_panel drops dead _retired_workers; report_canvas guards isWidgetType()."""
        mp = (REPO_ROOT / "desktop" / "pages" / "metrics_panel.py").read_text(encoding="utf-8")
        self.assertNotIn("self._retired_workers", mp)
        self.assertIn("base = super().minimumSizeHint()", mp)

        rc = (REPO_ROOT / "desktop" / "widgets" / "report_canvas.py").read_text(encoding="utf-8")
        self.assertIn("if child is not None and child.isWidgetType():", rc)

        app = (REPO_ROOT / "desktop" / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("if idx == 0:", app)

    # ── F-432, F-434, F-435: Packaging, Docs & Docstring Alignment ───────

    def test_f434_f435_packaging_and_docs_alignment(self):
        """Packaging scripts, postrm comment, requirements.txt, and license copy are aligned."""
        deb = (REPO_ROOT / "packaging" / "deb" / "usr" / "local" / "bin" / "lytrize").read_text(encoding="utf-8")
        rpm = (REPO_ROOT / "packaging" / "rpm" / "usr" / "local" / "bin" / "lytrize").read_text(encoding="utf-8")
        postrm = (REPO_ROOT / "packaging" / "deb" / "DEBIAN" / "postrm").read_text(encoding="utf-8")
        self.assertIn("lytrize-desktop_*.deb", deb)
        self.assertIn("lytrize_desktop-*.rpm", rpm)
        self.assertIn("preserves per-user data", postrm)

        layout_js = (REPO_ROOT / "docs" / "website" / "assets" / "js" / "layout.js").read_text(encoding="utf-8")
        tos = (REPO_ROOT / "docs" / "TERMS_OF_SERVICE.md").read_text(encoding="utf-8")
        self.assertIn("Source-available, offline-first", layout_js)
        self.assertIn("Source-Available Software", tos)


if __name__ == "__main__":
    unittest.main()
