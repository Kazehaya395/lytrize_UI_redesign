"""Regression tests for Round 136 Chart Notes border & background opacity fixes."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))


class TestChartNotesStyleR136(unittest.TestCase):
    def test_defaults_and_page_state_keys(self):
        from backend.services.page_state import PAGE_THEME_KEYS
        es_src = (ROOT / "backend" / "services" / "export_service.py").read_text(encoding="utf-8")
        self.assertIn('"ex_not_bg_opacity": 100', es_src)
        self.assertIn('"notes_bg_opacity": g("ex_not_bg_opacity")', es_src)
        self.assertIn("ex_not_bg_opacity", PAGE_THEME_KEYS)

    def test_dashboard_page_wires_bg_opacity_control(self):
        dp_src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn('"ex_not_bg", "ex_not_bg_opacity", "ex_not_bd"', dp_src)
        self.assertIn('"ex_notes_font", "ex_notes_style", "ex_notes_size", "ex_not_bg_opacity"', dp_src)
        self.assertIn('self.ex_not_bg_opacity = QSpinBox()', dp_src)
        self.assertIn('"Bg opacity", self.ex_not_bg_opacity', dp_src)
        self.assertIn('w_not_op = getattr(self, "ex_not_bg_opacity", None)', dp_src)

    def test_board_to_html_static_notes_border_and_opacity(self):
        from backend.modules.echarts_export import board_to_html

        doc = {
            "version": 1,
            "board": {"width": 1600, "height": 900, "background": "#ffffff"},
            "objects": [],
        }

        # 1. Border color + 0% opacity -> transparent background + 1px solid border
        html_trans = board_to_html(
            doc,
            report_style={"ex_not_bg": "#22c55e", "ex_not_bg_opacity": 0, "ex_not_bd": "#000000"},
        )
        self.assertIn("border:1px solid #000000;border-radius:6px;background:transparent;", html_trans)

        # 2. Translucent 50% opacity -> rgba(...)
        html_half = board_to_html(
            doc,
            report_style={"ex_not_bg": "#22c55e", "ex_not_bg_opacity": 50, "ex_not_bd": "#112233"},
        )
        self.assertIn("border:1px solid #112233;border-radius:6px;background:rgba(34,197,94,0.500);", html_half)

        # 3. Solid 100% opacity
        html_solid = board_to_html(
            doc,
            report_style={"ex_not_bg": "#22c55e", "ex_not_bg_opacity": 100, "ex_not_bd": "#000000"},
        )
        self.assertIn("border:1px solid #000000;border-radius:6px;background:#22c55e;", html_solid)

    @unittest.skipUnless(shutil.which("node"), "Node.js required for JS runtime verification")
    def test_live_style_js_notes_border_and_opacity_runtime(self):
        from backend.modules.echarts_export import _LIVE_STYLE_JS

        harness = r"""
        const window = globalThis;
        function makeStyle() {
          const store = {};
          return new Proxy(store, {
            get(t, p) {
              if (p === 'setProperty') return (k, v) => { t[k] = v; };
              if (p === 'removeProperty') return (k) => { delete t[k]; };
              return t[p];
            },
            set(t, p, v) { t[p] = v; return true; }
          });
        }
        function makeEl(attrs) {
          return {
            style: makeStyle(),
            classList: { contains: () => false },
            getAttribute: (k) => (attrs && attrs[k]) || null,
            hasAttribute: (k) => !!(attrs && k in attrs),
            setAttribute: () => {},
            removeAttribute: () => {},
          };
        }
        const noteA = makeEl({ 'data-note-uid': 'chart_a' });
        const noteB = makeEl({ 'data-note-uid': 'chart_b' });
        const noteC = makeEl({ 'data-note-uid': 'chart_c' });
        const document = {
          documentElement: makeEl(),
          body: makeEl(),
          getElementById: () => null,
          querySelectorAll: (sel) => (sel === '.notes' ? [noteA, noteB, noteC] : []),
        };
        globalThis.document = document;
        """ + _LIVE_STYLE_JS + r"""
        window.__lytrizeApplyDashboardStyle({
          ex_not_bg: '#22c55e',
          ex_not_bg_opacity: 40,
          ex_not_bd: '#000000',
          ex_notes_color: '#111111',
          ex_notes_size: 14,
          ex_notes_font: 'Inter',
          ex_notes_style: 'Bold',
          chart_note_styles: {
            chart_b: { background_mode: 'custom', bg: '#fef08a', border: '#dc2626' },
            chart_c: { background_mode: 'transparent' }
          }
        }, ['ex_not_bg', 'ex_not_bg_opacity', 'ex_not_bd']);
        const out1 = {
          a: { bg: noteA.style.backgroundColor, bs: noteA.style.borderStyle, bw: noteA.style.borderWidth, bc: noteA.style.borderColor },
          b: { bg: noteB.style.backgroundColor, bs: noteB.style.borderStyle, bw: noteB.style.borderWidth, bc: noteB.style.borderColor },
          c: { bg: noteC.style.backgroundColor, bw: noteC.style.borderWidth, bc: noteC.style.borderColor },
        };
        window.__lytrizeApplyDashboardStyle({
          ex_not_bg: '#22c55e',
          ex_not_bg_opacity: 0,
          ex_not_bd: '#000000',
        }, ['ex_not_bg_opacity']);
        const out2 = { a_bg: noteA.style.backgroundColor, a_bc: noteA.style.borderColor };
        console.log(JSON.stringify({ out1, out2 }));
        """
        proc = subprocess.run(
            ["node", "-e", harness],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(proc.stdout.strip())
        self.assertEqual(data["out1"]["a"]["bg"], "rgba(34,197,94,0.400)")
        self.assertEqual(data["out1"]["a"]["bs"], "solid")
        self.assertEqual(data["out1"]["a"]["bw"], "1px")
        self.assertEqual(data["out1"]["a"]["bc"], "#000000")

        self.assertEqual(data["out1"]["b"]["bg"], "#fef08a")
        self.assertEqual(data["out1"]["b"]["bs"], "solid")
        self.assertEqual(data["out1"]["b"]["bw"], "1px")
        self.assertEqual(data["out1"]["b"]["bc"], "#dc2626")

        self.assertEqual(data["out1"]["c"]["bg"], "transparent")
        self.assertEqual(data["out1"]["c"]["bw"], "0")
        self.assertEqual(data["out1"]["c"]["bc"], "transparent")

        self.assertEqual(data["out2"]["a_bg"], "transparent")
        self.assertEqual(data["out2"]["a_bc"], "#000000")


if __name__ == "__main__":
    unittest.main()
