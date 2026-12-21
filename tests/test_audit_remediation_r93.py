"""Regression tests for Audit Remediation R93:
- Batch 1: Board Canvas Theme Sync (T1-T7)
- Batch 2: User-Installed Proprietary Fonts on Install & First Launch + CI (C1)
- Batch 3: User-Private Temp Dirs (S1), Non-Blocking Worker Retirement (U1), Visual Lab CSP (S2)
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))


class TestAuditRemediationR93(unittest.TestCase):
    # ── Batch 1: Board Canvas Theme Sync (T1–T7) ─────────────────────────────

    def test_r93_t1_map_theme_sync_python_and_js(self) -> None:
        es_src = (REPO_ROOT / "backend" / "services" / "export_service.py").read_text(encoding="utf-8")
        self.assertIn('"map_theme": mode', es_src)
        from backend.services.export_service import apply_theme_to_chart_model
        model = {
            "schema_version": 1,
            "kind": "chart",
            "chart_type": "map_plot",
            "display": {"theme_mode": "dark", "map_theme": "dark", "text_color": "#f8fafc"},
            "data": {"map": {"asset": "world", "map_name": "world", "mode": "choropleth"}, "series": []},
        }
        updated = apply_theme_to_chart_model(model, "\U0001f30a Ocean Breeze")
        self.assertEqual(updated["display"]["theme_mode"], "light")
        self.assertEqual(updated["display"]["map_theme"], "light")

        # Verify JS applyThemeProfile + buildOption render transparent light map_plot
        # even when getComputedStyle returns stale dark bg during 160ms CSS transition (T1 + T4 + T7)
        js = r"""
const fs = require('fs');
const vm = require('vm');
const docEl = { getAttribute: (k) => k === 'data-ly-theme-mode' ? 'light' : null, parentElement: null };
const ctx = {
  window: {},
  document: { documentElement: docEl },
  getComputedStyle: () => ({ backgroundColor: 'rgb(15, 23, 42)' }),
  console, Math, Date, Number, String, Array, Object, Set, Map, JSON, RegExp, isFinite, isNaN, parseFloat, parseInt,
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync('backend/assets/echarts/lytrize_adapter.js', 'utf8'), ctx);
vm.runInContext(fs.readFileSync('backend/assets/echarts/lytrize_live_filter.js', 'utf8'), ctx);

const tileEl = { getAttribute: (k) => k === 'data-ly-card-theme' ? 'light' : null, parentElement: docEl };
const rootEl = { getAttribute: () => null, parentElement: tileEl };

const mapModel = {
  schema_version: 1, kind: 'chart', chart_type: 'map_plot', title: 'World',
  display: { theme_mode: 'dark', map_theme: 'dark', text_color: '#f8fafc', title_color: '#f8fafc' },
  data: { map: { asset: 'world', map_name: 'world', mode: 'choropleth' }, series: [{ name: 'S', type: 'map', data: [{ name: 'India', value: 10 }] }] },
};
const themed = ctx.window.LytrizeLiveFilter.applyThemeProfile(mapModel, {
  theme_mode: 'light', text: '#111827', muted: '#475569', accent: '#2563eb', grid: '#e2e8f0', series_palette: ['#2563eb'],
});
const mapOpt = ctx.window.LytrizeEChartsAdapter.buildOption(themed, 600, 400, rootEl);

const barModel = {
  schema_version: 1, kind: 'chart', chart_type: 'bar', title: 'Sales',
  display: { theme_mode: 'dark', text_color: '#f8fafc', title_color: '#f8fafc',
             typography: { header_color: '#f8fafc', axis_tick_color: '#cbd5e1', axis_title_color: '#f8fafc' } },
  data: { categories: ['A', 'B'], series: [{ name: 'S', type: 'bar', data: [1, 2] }] },
};
const barOpt = ctx.window.LytrizeEChartsAdapter.buildOption(barModel, 600, 400, rootEl);

console.log(JSON.stringify({
  map_theme: themed.display.map_theme,
  map_bg: mapOpt.backgroundColor || 'transparent',
  bar_title_color: barOpt.title && barOpt.title.textStyle && barOpt.title.textStyle.color,
  bar_tick_color: barOpt.xAxis && barOpt.xAxis.axisLabel && barOpt.xAxis.axisLabel.color,
}));
"""
        proc = subprocess.run(["node", "-e", js], cwd=str(REPO_ROOT), capture_output=True, text=True, check=True)
        import json
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["map_theme"], "light")
        self.assertEqual(out["map_bg"], "transparent")
        self.assertEqual(out["bar_title_color"], "#111827")
        self.assertEqual(out["bar_tick_color"], "#475569")

    def test_r93_t2_t3_t5_t6_canvas_theme_contracts(self) -> None:
        es_src = (REPO_ROOT / "backend" / "services" / "export_service.py").read_text(encoding="utf-8")
        self.assertGreaterEqual(es_src.count('"tab_text":'), 12)
        self.assertGreaterEqual(es_src.count('"tab_active_text":'), 12)
        self.assertIn('out["ex_tab_text"]', es_src)
        self.assertIn('out["ex_tab_active_text"]', es_src)
        self.assertIn('out["ex_tab_active_bg"] = str(profile["accent"])', es_src)
        from backend.services.export_service import EXPORT_PRESET_THEMES, apply_preset
        self.assertGreaterEqual(len(EXPORT_PRESET_THEMES), 12)
        for name, preset in EXPORT_PRESET_THEMES.items():
            self.assertTrue(preset.get("tab_text"), f"{name} missing tab_text")
            self.assertTrue(preset.get("tab_active_text"), f"{name} missing tab_active_text")
        ocean_key = "\U0001f30a Ocean Breeze"
        state: dict = {"ex_tab_active_bg": "#123456"}
        out = apply_preset(state, ocean_key)
        self.assertEqual(out["ex_tab_text"], EXPORT_PRESET_THEMES[ocean_key]["tab_text"])
        self.assertEqual(out["ex_tab_active_text"], EXPORT_PRESET_THEMES[ocean_key]["tab_active_text"])
        self.assertEqual(out["ex_tab_active_bg"], EXPORT_PRESET_THEMES[ocean_key]["accent"])

        # T3: update_charts_js targets .table-model and re-executes scripts
        from backend.modules import report_editor
        upd_js = report_editor.update_charts_js([])
        self.assertIn('.table-model[id^="table-"]', upd_js)
        self.assertIn("nextCard.querySelectorAll('script')", upd_js)

        # T5: _LIVE_STYLE_JS updates colorScheme, data-ly-card-theme, text-object, slicers, and tabs
        ee_src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        for token in (
            "document.documentElement.style.colorScheme",
            "data-ly-theme-mode",
            "data-ly-card-theme",
            ".text-card .text-object",
            ".timestamp-card .ly-timestamp",
            "--ly-kpi-up",
            "#ly-tabs",
        ):
            self.assertIn(token, ee_src, f"echarts_export.py missing {token}")

        # T6: ReportCanvas.run_js supports callback and dashboard_page falls back on False
        rc_src = (REPO_ROOT / "desktop" / "widgets" / "report_canvas.py").read_text(encoding="utf-8")
        self.assertIn("def run_js(self, script: str, callback=None)", rc_src)
        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("_on_live_theme_done", dp_src)
        self.assertIn('"ex_tab_text"', dp_src)
        self.assertIn('"ex_tab_active_text"', dp_src)

    # ── Batch 2: User-Installed Proprietary Fonts & CI (C1) ──────────────────

    def test_r93_user_installed_proprietary_fonts_discovery_and_picker(self) -> None:
        from backend import chart_display, font_bundle

        with tempfile.TemporaryDirectory() as td:
            font_dir = Path(td) / "fonts"
            font_dir.mkdir(parents=True, exist_ok=True)
            prop_font = font_dir / "AcmeBrandSans-Regular.otf"
            prop_font.write_bytes(b"OTTO\x00\x00\x00\x00")

            with patch.dict(os.environ, {"XDG_DATA_HOME": td}):
                dirs = font_bundle.user_font_dirs()
                self.assertIn(font_dir.resolve(), dirs)
                files = font_bundle.user_font_files()
                self.assertIn(prop_font.resolve(), files)

            # Simulate startup registration of a user-installed proprietary font
            orig_reg = dict(font_bundle._user_registered)
            orig_files = dict(font_bundle._user_family_files)
            orig_css_cache = dict(font_bundle._CSS_CACHE)
            try:
                font_bundle._user_registered["Acme Brand Sans"] = 42
                font_bundle._user_family_files["acme brand sans"] = [prop_font.resolve()]
                font_bundle._CSS_CACHE.clear()
                chart_display.invalidate_font_cache()

                with patch.object(
                    chart_display,
                    "installed_font_families",
                    return_value={"Acme Brand Sans", "Segoe UI", "Webdings", "Noto Color Emoji"},
                ):
                    avail = [f["family"] for f in chart_display.available_fonts()]
                    self.assertIn("Acme Brand Sans", avail)
                    self.assertIn("Segoe UI", avail)
                    self.assertNotIn("Webdings", avail)
                    self.assertNotIn("Noto Color Emoji", avail)
                    # Installed proprietary font resolves natively without substitution
                    self.assertEqual(font_bundle.resolve("Acme Brand Sans"), "Acme Brand Sans")

                # Requested user-installed proprietary font emits @font-face with opentype format
                css = font_bundle.font_face_css(embed=False, families=["Acme Brand Sans"])
                self.assertIn("font-family:'Acme Brand Sans'", css)
                self.assertIn("format('opentype')", css)
            finally:
                font_bundle._user_registered.clear()
                font_bundle._user_registered.update(orig_reg)
                font_bundle._user_family_files.clear()
                font_bundle._user_family_files.update(orig_files)
                font_bundle._CSS_CACHE.clear()
                font_bundle._CSS_CACHE.update(orig_css_cache)
                chart_display.invalidate_font_cache()

    def test_r93_install_first_launch_font_hooks_and_ci(self) -> None:
        app_src = (REPO_ROOT / "desktop" / "app.py").read_text(encoding="utf-8")
        self.assertIn("register_user_installed_fonts", app_src)
        self.assertIn("invalidate_font_cache", app_src)

        postinst = (REPO_ROOT / "packaging" / "deb" / "DEBIAN" / "postinst").read_text(encoding="utf-8")
        self.assertIn("fc-cache -f", postinst)
        rpm_spec = (REPO_ROOT / "rpm_packaging" / "lytrize.spec").read_text(encoding="utf-8")
        self.assertIn("fc-cache -f", rpm_spec)

        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertTrue("PySide6" in ci_yml or "requirements.txt" in ci_yml)
        self.assertIn("QT_QPA_PLATFORM: offscreen", ci_yml)

    # ── Batch 3: Temp Dir Isolation (S1), Worker Retirement (U1), CSP (S2) ──

    def test_r93_s1_u1_s2_hardening(self) -> None:
        # S1: No shared world-writable /tmp/lytrize_work_parquet or /tmp/lytrize_pdf_export
        de_src = (REPO_ROOT / "backend" / "services" / "data_engine.py").read_text(encoding="utf-8")
        pe_src = (REPO_ROOT / "backend" / "services" / "polars_engine.py").read_text(encoding="utf-8")
        re_src = (REPO_ROOT / "desktop" / "widgets" / "report_exporter.py").read_text(encoding="utf-8")
        self.assertNotIn('Path(tempfile.gettempdir()) / "lytrize_work_parquet"', de_src)
        self.assertNotIn('Path(tempfile.gettempdir()) / "lytrize_work_parquet"', pe_src)
        self.assertNotIn('Path(tempfile.gettempdir()) / "lytrize_pdf_export"', re_src)
        self.assertNotIn('Path(tempfile.gettempdir()) / "lytrize_png_export"', re_src)
        self.assertIn("app_cache_dir", de_src)
        self.assertIn("app_cache_dir", pe_src)
        self.assertIn("app_cache_dir", re_src)

        # U1: Blocking UI-thread waits removed from worker cancellation/retirement paths
        for rel in (
            "desktop/pages/upload_page.py",
            "desktop/pages/profile_page.py",
            "desktop/pages/data_cleaner_panel.py",
            "desktop/widgets/cloud_import_dialog.py",
            "desktop/widgets/gdrive_browser_dialog.py",
            "backend/services/cloud_connectors/sync_engine.py",
        ):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn(" w.wait(3000)", txt, f"{rel} still has blocking w.wait(3000)")
            self.assertNotIn(" w.wait(2000)", txt, f"{rel} still has blocking w.wait(2000)")
            self.assertNotIn(" w.wait(5000)", txt, f"{rel} still has blocking w.wait(5000)")
            self.assertNotIn("prev.wait(1000)", txt, f"{rel} still has blocking prev.wait(1000)")

        # Teardown drains retiring workers so Qt never destroys running QThreads
        mw_src = (REPO_ROOT / "desktop" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn('("_retiring_workers", "_retired_workers")', mw_src)
        for rel_dlg in ("desktop/widgets/cloud_import_dialog.py", "desktop/widgets/gdrive_browser_dialog.py"):
            self.assertIn("_wait_retiring_workers", (REPO_ROOT / rel_dlg).read_text(encoding="utf-8"))

        # S2: Visual Lab CSP excludes arcgisonline by default and gates it behind allow_satellite
        ewv_src = (REPO_ROOT / "desktop" / "widgets" / "echarts_web_view.py").read_text(encoding="utf-8")
        host_block = ewv_src.split("_HOST_HTML = r\"\"\"")[1].split("\"\"\"")[0]
        self.assertNotIn("services.arcgisonline.com", host_block)
        self.assertIn("<!--LYTRIZE_SAT_SRC-->", host_block)
        self.assertIn("def _build_host_html(self, allow_satellite: bool = False)", ewv_src)



    def test_r95_close_event_guards_deleted_qthread_objects(self):
        mw = (REPO_ROOT / "desktop" / "main_window.py").read_text(encoding="utf-8")
        self.assertIn("shiboken6", mw)
        self.assertIn("except RuntimeError:", mw)
        # Ensure save_draft is not bypassed when a worker is already deleted.
        self.assertIn("self.bridge.save_draft(flush_df=True)", mw)


if __name__ == "__main__":
    unittest.main()
