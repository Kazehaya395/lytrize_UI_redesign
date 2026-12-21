"""Regression tests for R94 multi-page freedom & screenshot fixes.

Covers:
1. lbl_empty hidden at init and updated on page switch.
2. Brand-new '+' pages opt out of legacy global slicers (exclude_globals=True)
   without wiping globals when switching back to legacy pages.
3. Independent per-page themes (page_themes) round-tripping through
   assemble_from_bridge / apply_to_bridge / page_state_json.
4. Per-page tab button theme wiring in page_tab_bar.py and echarts_export.py.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from services import page_state  # noqa: E402


class _FakeBridge:
    def __init__(self, initial: dict | None = None):
        self.data = dict(initial or {})

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


class TestMultiPageFreedomR94(unittest.TestCase):
    def test_lbl_empty_hidden_at_init_and_updated_on_switch(self):
        src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        init_idx = src.index('self.lbl_empty = QLabel("No charts yet. Go to Analysis to generate some!")')
        init_chunk = src[init_idx:init_idx + 400]
        self.assertIn("self.lbl_empty.setVisible(False)", init_chunk)

        switch_idx = src.index("def _switch_page(self, pid: str) -> None:")
        switch_chunk = src[switch_idx:switch_idx + 2200]
        self.assertIn("self.lbl_empty.setVisible(len(charts) == 0)", switch_chunk)
        self.assertIn("self._sync_style_widgets_from_bridge()", switch_chunk)
        self.assertIn("self._sync_tab_accent()", switch_chunk)

    def test_new_page_add_is_blank_and_inherits_theme(self):
        src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        add_idx = src.index("def _page_action_add(self) -> None:")
        add_chunk = src[add_idx:add_idx + 2200]
        self.assertIn('"exclude_globals": True', add_chunk)
        self.assertIn("page_themes[pid] = copy.deepcopy(prev_theme)", add_chunk)
        self.assertIn("page_slicers[pid] = []", add_chunk)
        self.assertIn("page_kpis[pid] = []", add_chunk)

    def test_add_slicer_scopes_to_active_page_by_default(self):
        src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        slicer_idx = src.index("def _on_add_slicer(self) -> None:")
        slicer_chunk = src[slicer_idx:slicer_idx + 2600]
        self.assertIn('if isinstance(slicer, dict) and not slicer.get("page"):', slicer_chunk)
        self.assertIn('slicer["page"] = str(self.bridge.get("active_page")', slicer_chunk)

    def test_blank_page_excludes_legacy_global_slicers_without_wiping_them(self):
        legacy_global = {"uid": "s-global", "column": "city", "page": page_state.GLOBAL_SLICER_KEY}
        local_p1 = {"uid": "s-p1", "column": "ff", "page": "p1"}

        state = {
            "version": 1,
            "active": "p2",
            "pages": [
                {"id": "p1", "name": "Overview"},
                {"id": "p2", "name": "Page 2", "exclude_globals": True},
            ],
            "chart_pages": {},
            "page_geometry": {"p1": {}, "p2": {}},
            "page_kpis": {"p1": [{"metric": "x"}], "p2": []},
            "page_slicers": {
                page_state.GLOBAL_SLICER_KEY: [legacy_global],
                "p1": [local_p1],
                "p2": [],
            },
            "page_cards": {"p1": [], "p2": []},
            "page_themes": {"p1": {"ex_accent": "#f59e0b"}, "p2": {"ex_accent": "#f59e0b"}},
        }

        br = _FakeBridge()
        page_state.apply_to_bridge(br.set, state)
        # Blank page p2 must show ZERO slicers (no legacy globals leaked).
        self.assertEqual(br.get("slicers"), [])
        self.assertEqual(br.get("kpis"), [])

        # Saving while on p2 must NOT wipe the stored global slicer!
        assembled = page_state.assemble_from_bridge(br.get)
        self.assertEqual(len(assembled["page_slicers"][page_state.GLOBAL_SLICER_KEY]), 1)
        self.assertEqual(assembled["page_slicers"][page_state.GLOBAL_SLICER_KEY][0]["column"], "city")

        # Switching back to p1 restores both global + local slicers and p1 KPIs.
        assembled["active"] = "p1"
        page_state.apply_to_bridge(br.set, assembled)
        self.assertEqual([s["column"] for s in br.get("slicers")], ["city", "ff"])
        self.assertEqual(len(br.get("kpis")), 1)

    def test_independent_per_page_themes_switch_and_roundtrip(self):
        br = _FakeBridge({
            "pages": [
                {"id": "p1", "name": "Overview"},
                {"id": "p2", "name": "Page 2", "exclude_globals": True},
            ],
            "active_page": "p1",
            "ex_bg": "#fffbeb",
            "ex_accent": "#f59e0b",
            "ex_preset": "Citrus Glow",
            "ex_chart_themes": {"c1": "Citrus Glow"},
            "page_themes": {
                "p1": {"ex_bg": "#fffbeb", "ex_accent": "#f59e0b", "ex_preset": "Citrus Glow"},
                "p2": {"ex_bg": "#0b1120", "ex_accent": "#38bdf8", "ex_preset": "Midnight Pulse"},
            },
        })

        # Switch p1 -> p2: p1's live theme is saved, p2's theme is applied to bridge.
        out = page_state.assemble_from_bridge(br.get)
        out["active"] = "p2"
        page_state.apply_to_bridge(br.set, out)
        self.assertEqual(br.get("ex_bg"), "#0b1120")
        self.assertEqual(br.get("ex_accent"), "#38bdf8")
        self.assertEqual(br.get("ex_preset"), "Midnight Pulse")

        # Customize p2 theme independently.
        br.set("ex_accent", "#ec4899")
        br.set("ex_preset", "Prism Pop")

        # Serialize & reload JSON, switch back to p1.
        blob = page_state.page_state_json(page_state.assemble_from_bridge(br.get))
        reloaded = page_state.normalize_page_state(blob)
        self.assertEqual(reloaded["page_themes"]["p1"]["ex_accent"], "#f59e0b")
        self.assertEqual(reloaded["page_themes"]["p2"]["ex_accent"], "#ec4899")
        self.assertEqual(reloaded["page_themes"]["p1"]["ex_chart_themes"], {"c1": "Citrus Glow"})

        reloaded["active"] = "p1"
        br2 = _FakeBridge()
        page_state.apply_to_bridge(br2.set, reloaded)
        self.assertEqual(br2.get("ex_bg"), "#fffbeb")
        self.assertEqual(br2.get("ex_accent"), "#f59e0b")
        self.assertEqual(br2.get("ex_preset"), "Citrus Glow")

    def test_informationless_detects_page_themes_and_exclude_globals(self):
        st_theme = page_state.normalize_page_state({
            "pages": [{"id": "overview", "name": "Overview"}],
            "active": "overview",
            "page_themes": {"overview": {"ex_accent": "#123456"}},
        })
        self.assertFalse(page_state._informationless(st_theme))

        st_excl = page_state.normalize_page_state({
            "pages": [{"id": "overview", "name": "Overview", "exclude_globals": True}],
            "active": "overview",
        })
        self.assertFalse(page_state._informationless(st_excl))

    def test_tab_bar_and_export_per_page_theme_support(self):
        tab_src = (ROOT / "desktop" / "widgets" / "page_tab_bar.py").read_text(encoding="utf-8")
        self.assertIn("def set_page_themes(", tab_src)
        self.assertIn("def _button_config_for(", tab_src)
        self.assertIn("page_themes: dict | None = None", tab_src)

        from modules.echarts_export import board_to_html
        from modules.board_model import make_board
        doc1 = make_board([], style={"ex_accent": "#f59e0b"})
        doc2 = make_board([], style={"ex_accent": "#38bdf8"})
        html = board_to_html(
            None,
            editor=False,
            pages=[
                {"id": "p1", "name": "Overview", "document": doc1,
                 "theme": {"ex_accent": "#f59e0b", "ex_tab_active_bg": "#f59e0b"}},
                {"id": "p2", "name": "Page 2", "document": doc2,
                 "theme": {"ex_accent": "#38bdf8", "ex_tab_active_bg": "#38bdf8"}},
            ],
        )
        self.assertIn('#ly-tabs .ly-tab[data-ly-page="p1"]', html)
        self.assertIn('#ly-tabs .ly-tab[data-ly-page="p2"]', html)
        self.assertIn("#f59e0b", html)
        self.assertIn("#38bdf8", html)



    def test_r95_all_tab_keys_persisted_per_page_and_preset_sets_active_bg(self):
        per_page_tab_color_keys = (
            "ex_tab_text", "ex_tab_active_text", "ex_tab_active_bg",
            "ex_tab_image", "ex_tab_image_name", "ex_tab_image_opacity",
        )
        universal_tab_layout_keys = (
            "ex_tab_position", "ex_tab_style", "ex_tab_font", "ex_tab_font_style",
            "ex_tab_size", "ex_tab_width", "ex_tab_height", "ex_tab_align",
            "ex_tab_valign",
        )
        for k in per_page_tab_color_keys:
            self.assertIn(k, page_state.PAGE_THEME_KEYS)
        for k in universal_tab_layout_keys:
            self.assertNotIn(k, page_state.PAGE_THEME_KEYS)

        es_src = (ROOT / "backend" / "services" / "export_service.py").read_text(encoding="utf-8")
        self.assertIn('out["ex_tab_active_bg"] = str(profile["accent"])', es_src)
        self.assertNotIn('out["ex_tab_active_bg"] = ""', es_src)

    def test_r95_tab_bar_underline_contrast_and_active_page_only_tint(self):
        tab_src = (ROOT / "desktop" / "widgets" / "page_tab_bar.py").read_text(encoding="utf-8")
        self.assertIn("bar_is_light = self.palette().window().color().lightness() > 140", tab_src)
        self.assertIn('for k in ("ex_tab_text", "ex_tab_active_text", "ex_tab_active_bg", "ex_tab_image_opacity"):', tab_src)

        dash_src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        tint_idx = dash_src.index("def _sync_items_to_theme(self, name: str) -> None:")
        tint_chunk = dash_src[tint_idx:tint_idx + 2200]
        self.assertIn("self._write_slicers(tinted_slicers)", tint_chunk)
        self.assertIn("pk[active_pid]", tint_chunk)
        self.assertIn("ps[active_pid]", tint_chunk)
        self.assertNotIn("for pid, items in pk.items()", tint_chunk)
        self.assertNotIn("for pid, items in ps.items()", tint_chunk)

    def test_r95_multi_slicer_dom_sig_dedupe_and_debounce(self):
        esrc = (ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("data-ly-opt-sig", esrc)
        self.assertIn("createDocumentFragment()", esrc)
        self.assertIn("if(listsChanged&&window.__lytrizeWireSlicers)", esrc)
        self.assertIn("syncSlicerWidgets(el);update(80);", esrc)

        rsrc = (ROOT / "backend" / "modules" / "report_editor.py").read_text(encoding="utf-8")
        self.assertIn("__lyLastSlicerPayload", rsrc)
        self.assertIn("timer = setTimeout(send, 60);", rsrc)

        dash_src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        on_idx = dash_src.index("def _on_canvas_slicer(self, index: str, payload: str) -> None:")
        on_chunk = dash_src[on_idx:on_idx + 1600]
        self.assertIn("if updated == slicers[idx]:", on_chunk)


    def test_r96_fix1_universal_tab_position_and_switch_sync(self):
        universal_keys = (
            "ex_tab_position", "ex_tab_style", "ex_tab_font", "ex_tab_font_style",
            "ex_tab_size", "ex_tab_width", "ex_tab_height", "ex_tab_align",
            "ex_tab_valign",
        )
        for k in universal_keys:
            self.assertNotIn(k, page_state.PAGE_THEME_KEYS)
        dash_src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        sw_idx = dash_src.index("def _switch_page(self, pid: str) -> None:")
        sw_chunk = dash_src[sw_idx:sw_idx + 2200]
        self.assertIn("self._sync_tab_bar_placement()", sw_chunk)

    def test_r96_fix2_tab_base_fill_and_contrast_over_translucent_images(self):
        tab_src = (ROOT / "desktop" / "widgets" / "page_tab_bar.py").read_text(encoding="utf-8")
        self.assertNotIn("if not has_img:", tab_src)
        self.assertIn("base_col = QColor(255, 255, 255, 170) if bar_is_light", tab_src)
        self.assertIn("if tc.isValid() and bar_is_light and tc.lightness() > 195:", tab_src)
        self.assertIn('elif is_light_surface and tc.lightness() > 195:', tab_src)

    def test_r96_fix3_sidebar_no_clipping_controls(self):
        fp_src = (ROOT / "desktop" / "widgets" / "formatting_pane.py").read_text(encoding="utf-8")
        self.assertIn("self.setMinimumWidth(0)", fp_src)
        self.assertIn("QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed", fp_src)
        dash_src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("splitter.setSizes([340, 1020])", dash_src)
        self.assertGreaterEqual(
            dash_src.count("setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)"),
            2,
        )

    def test_r96_fix4_true_segmented_tab_style(self):
        tab_src = (ROOT / "desktop" / "widgets" / "page_tab_bar.py").read_text(encoding="utf-8")
        self.assertIn('is_segmented = (style_kind == "segmented")', tab_src)
        self.assertIn('self._row.setSpacing(0 if style_kind == "segmented" else 6)', tab_src)
        self.assertIn("def _segmented_path(", tab_src)
        self.assertIn('seg_pos = "single" if n_pages <= 1', tab_src)

    def test_r96_fix5_tidy_dashboard_best_fit_sizes(self):
        from backend.modules import canvas_geometry as cg
        res = cg.tidy_dashboard(
            title_map={"__title__": {"x": 0.1, "y": 0.0, "w": 0.5, "h": 140.0}},
            kpi_map={"kpi:0": {"x": 0.0, "y": 150.0, "w": 0.6, "h": 200.0},
                     "kpi:1": {"x": 0.6, "y": 150.0, "w": 0.4, "h": 180.0}},
            slicer_map={"slicer:0": {"x": 0.0, "y": 360.0, "w": 0.5, "h": 220.0},
                        "slicer:1": {"x": 0.5, "y": 360.0, "w": 0.5, "h": 90.0}},
            chart_map={"c1": {"x": 0.0, "y": 600.0, "w": 0.5, "h": 340.0}},
            fit_sizes=True,
            title_h=64.0,
            slicer_widgets={"slicer:0": "dropdown", "slicer:1": "checkbox"},
        )
        self.assertEqual(res["__title__"]["w"], 1.0)
        self.assertEqual(res["__title__"]["h"], 64.0)
        self.assertLessEqual(res["kpi:0"]["h"], 130.0)
        self.assertLessEqual(res["kpi:0"]["w"], 0.25)
        self.assertEqual(res["slicer:0"]["h"], 78.0)
        self.assertLessEqual(res["slicer:0"]["w"], 0.20)
        self.assertGreaterEqual(res["slicer:1"]["h"], 120.0)
        self.assertLessEqual(res["slicer:1"]["w"], 0.22)
        self.assertEqual(res["c1"]["h"], 340.0)
        self.assertEqual(res["c1"]["w"], 0.5)

    def test_r96_fix6_left_bar_edits_do_not_clobber_user_geometry(self):
        from backend.modules import canvas_geometry as cg
        geom = {
            "__title__": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 58.0},
            "kpi:0": {"x": 0.0, "y": 72.0, "w": 0.18, "h": 68.0},
            "slicer:0": {"x": 0.2, "y": 72.0, "w": 0.22, "h": 94.0},
            "card_1": {"x": 0.5, "y": 72.0, "w": 0.45, "h": 110.0},
            "c1": {"x": 0.0, "y": 190.0, "w": 0.62, "h": 310.0},
        }
        after, title = cg.ensure_title_band(geom, height=96.0, gap_px=12.0)
        self.assertEqual(title["h"], 58.0)
        for uid, orig in geom.items():
            self.assertEqual(after[uid], orig)
        dash_src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        fc_idx = dash_src.index("def _on_field_changed(")
        fc_chunk = dash_src[fc_idx:fc_idx + 1200]
        self.assertNotIn('set("tile_geometry"', fc_chunk)


    def test_r97_proportional_splitter_and_flush_filter_toolbar(self):
        dash_src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertNotIn("scroll.setMaximumWidth(440)", dash_src)
        self.assertIn("container.setMinimumWidth(320)", dash_src)
        self.assertIn("splitter.setChildrenCollapsible(False)", dash_src)
        self.assertIn("splitter.setStretchFactor(0, 1)", dash_src)
        self.assertIn("splitter.setStretchFactor(1, 3)", dash_src)

    def test_r97_per_page_tab_background_image_all_layers(self):
        for k in ("ex_tab_image", "ex_tab_image_name", "ex_tab_image_opacity"):
            self.assertIn(k, page_state.PAGE_THEME_KEYS)
        tab_src = (ROOT / "desktop" / "widgets" / "page_tab_bar.py").read_text(encoding="utf-8")
        self.assertIn("self._media_cache: dict[str, dict] = {}", tab_src)
        self.assertIn("def _pixmap_provider_for(self, uri: str):", tab_src)
        self.assertNotIn("self._current_bg_pixmap", tab_src)
        esrc = (ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn('if "ex_tab_image" in ptheme:', esrc)
        self.assertIn("background-image:none !important;opacity:0;", esrc)

    def test_r97_tidy_layout_content_fit_title_and_tight_slicers(self):
        from backend.modules import canvas_geometry as cg
        self.assertGreaterEqual(cg.title_band_height(28.0, False), 54.0)
        res = cg.tidy_dashboard(
            title_map={"__title__": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 40.0}},
            slicer_map={
                "slicer:0": {"x": 0.0, "y": 60.0, "w": 0.4, "h": 200.0},
                "slicer:1": {"x": 0.4, "y": 60.0, "w": 0.4, "h": 140.0},
                "slicer:2": {"x": 0.0, "y": 270.0, "w": 0.4, "h": 140.0},
            },
            fit_sizes=True,
            title_h=cg.title_band_height(28.0, False),
            title_text="Coffee Shop Sales.xlsx",
            title_size=28.0,
            slicer_widgets={"slicer:0": "checkbox", "slicer:1": "dropdown", "slicer:2": "date_range"},
        )
        self.assertLess(res["__title__"]["w"], 0.6)
        self.assertGreater(res["__title__"]["w"], 0.25)
        self.assertLessEqual(res["slicer:0"]["w"], 0.22)
        self.assertGreaterEqual(res["slicer:0"]["h"], 120.0)
        self.assertLessEqual(res["slicer:1"]["w"], 0.20)
        self.assertEqual(res["slicer:1"]["h"], 78.0)
        self.assertGreaterEqual(res["slicer:2"]["w"], 0.27)
        self.assertEqual(res["slicer:2"]["h"], 84.0)


    def test_r98_unified_best_fit_helpers_and_default_placement(self):
        from backend.modules import canvas_geometry as cg
        # Title fits heading text
        tw, th = cg.best_fit_title_size("Coffee Shop Sales.xlsx", 28.0)
        self.assertGreater(tw, 0.25)
        self.assertLess(tw, 0.55)
        self.assertGreaterEqual(th, 54.0)
        # Plain vs sparkline KPIs
        kw_plain, kh_plain = cg.best_fit_kpi_size(label="BS", value_text="01 Jan 23 -> 30 Jun 23", has_sparkline=False)
        kw_short, kh_short = cg.best_fit_kpi_size(label="REV", value_text="$1.2M", has_sparkline=False)
        kw_spark, kh_spark = cg.best_fit_kpi_size(label="VB", value_text="Coffee: 89,250", has_sparkline=True)
        self.assertLess(kw_short, kw_plain)
        self.assertLessEqual(kw_plain, 0.34)
        self.assertEqual(kh_plain, 72.0)
        self.assertEqual(kh_spark, 108.0)
        # Slicers: 3-item list hugs content; date_range never wraps/clips
        lw, lh = cg.best_fit_slicer_size("list", "xx", ["Lower Manhattan", "Hell's Kitchen", "Astoria"])
        dw, dh = cg.best_fit_slicer_size("dropdown", "store_location", ["All"])
        drw, drh = cg.best_fit_slicer_size("date_range", "b", [])
        slw, slh = cg.best_fit_slicer_size("slider", "b", [])
        self.assertEqual(lh, 122.0)
        self.assertLess(lw, 0.22)
        self.assertEqual(dh, 78.0)
        self.assertLess(dw, 0.20)
        self.assertGreaterEqual(drw, 0.27)
        self.assertEqual(drh, 84.0)
        self.assertEqual(slh, 98.0)
        # DashboardPage reads real Qt inputs (never missing bridge.get('dash_title'))
        dash_src = (ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertNotIn('self.bridge.get("dash_title"', dash_src)
        self.assertNotIn('self.bridge.get("session_name"', dash_src)
        self.assertIn("def _effective_title_text(self) -> str:", dash_src)
        self.assertIn("tile_geometry.best_fit_kpi_size(", dash_src)
        self.assertIn("tile_geometry.best_fit_slicer_size(", dash_src)


    def test_r99_tile_geometry_shim_exports_and_default_title_width(self):
        from desktop.widgets import tile_geometry as tg
        self.assertTrue(callable(tg.best_fit_title_size))
        self.assertTrue(callable(tg.best_fit_kpi_size))
        self.assertTrue(callable(tg.best_fit_slicer_size))
        tw, th = tg.best_fit_title_size("Coffee Shop Sales.xlsx", 28.0)
        geom, title = tg.ensure_title_band({}, height=th, width=tw)
        self.assertEqual(title["w"], round(tw, 4))
        self.assertLess(title["w"], 0.6)
        self.assertEqual(geom["__title__"]["w"], round(tw, 4))
        # Existing user-sized title is preserved untouched
        kept, kept_title = tg.ensure_title_band(
            {"__title__": {"x": 0.0, "y": 0.0, "w": 0.72, "h": 60.0}},
            height=th, width=0.25,
        )
        self.assertEqual(kept_title["w"], 0.72)

    def test_r99_kpi_date_range_european_format_and_excludes_time_only_cols(self):
        kpi_src = (ROOT / "backend" / "services" / "kpi_service.py").read_text(encoding="utf-8")
        self.assertIn("def _fmt_eu_date(", kpi_src)
        self.assertIn('strftime("%d %b %Y")', kpi_src)
        self.assertIn("def _is_time_only_column(", kpi_src)
        self.assertIn("min_yr <= 1900 and max_yr <= 1900", kpi_src)
        self.assertIn("_fmt_eu_date(low)", kpi_src)
        self.assertIn("_fmt_eu_date(high)", kpi_src)
        pe_src = (ROOT / "backend" / "services" / "polars_engine.py").read_text(encoding="utf-8")
        self.assertIn("strftime('%d %b %Y')", pe_src)
        # AST-verified signature & zero raw ISO dumps in date_range branches
        import ast
        tree = ast.parse(kpi_src)
        fn_names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertIn("_fmt_eu_date", fn_names)
        self.assertIn("_is_time_only_column", fn_names)
        self.assertNotIn('return f"{min_v} to {max_v}"', kpi_src)
        self.assertNotIn('return (f"{low} \\u2192 {high}"', kpi_src)


    def test_r100_kpi_label_retention_and_date_range_sparkline_granularity(self):
        dlg_src = (ROOT / "desktop" / "widgets" / "kpi_dialog.py").read_text(encoding="utf-8")
        # _on_label_changed updates _recipe["label"]
        lc_idx = dlg_src.index("def _on_label_changed(")
        lc_chunk = dlg_src[lc_idx:lc_idx + 1200]
        self.assertIn('rec["label"] = typed or None', lc_chunk)
        # result_kpi always syncs typed_label into out and _recipe
        rk_idx = dlg_src.index("def result_kpi(")
        rk_chunk = dlg_src[rk_idx:rk_idx + 900]
        self.assertIn("typed_label = self.le_label.text().strip()", rk_chunk)
        self.assertIn('rec["label"] = typed_label or None', rk_chunk)
        # _restore_recipe falls back to self._existing["label"] when _recipe has no label key
        rr_idx = dlg_src.index("def _restore_recipe(")
        rr_chunk = dlg_src[rr_idx:rr_idx + 2000]
        self.assertIn('self._existing.get("label")', rr_chunk)

        # kpi_service computes bucketed sparkline trend for date_range KPIs
        kpi_src = (ROOT / "backend" / "services" / "kpi_service.py").read_text(encoding="utf-8")
        self.assertNotIn('if spark_cfg.get("enabled") is False or key == "date_range":', kpi_src)
        self.assertIn('if key in ("count", "date_range"):', kpi_src)
        self.assertIn('kwargs.get("trend_granularity")', kpi_src)
        self.assertIn('recipe_ref["trend_granularity"]', kpi_src)

    def test_r103_chart_slicer_scoped_to_owning_page(self) -> None:
        for rel in (
            "desktop/pages/dashboard_page.py",
            "desktop/pages/analysis_page.py",
        ):
            src = (ROOT / rel).read_text(encoding="utf-8")
            idx = src.index("def _on_add_chart_slicer(")
            chunk = src[idx:idx + 3600]
            self.assertIn('slicer["page"] =', chunk, f"{rel} missing slicer['page'] scoping")
            self.assertIn('chart_pages.get(str(uid))', chunk, f"{rel} missing chart_pages owner lookup")
            self.assertIn('self.bridge.get("active_page")', chunk, f"{rel} missing active_page fallback")

    def test_r106_page_scoped_report_slicer_runs_on_inapp_canvas(self) -> None:
        import json, subprocess
        js = r"""
const fs = require("fs"), vm = require("vm");
global.window = global; global.self = global;
vm.runInThisContext(fs.readFileSync("backend/assets/echarts/lytrize_live_filter.js", "utf8"));
const slicers = [{
  uid: "s_year", column: "Year", kind: "range", scope: "report",
  page: "page2", widget: "slider", low: 1980, high: 2004,
  spec: { kind: "range", column: "Year", low: 1980, high: 2004, bounds_min: 1980, bounds_max: 2020 },
}];
const sel = { s_year: { low: 1980, high: 2004 } };
const singlePageHit = global.LytrizeLiveFilter.activeSlicersForChart(slicers, sel, "c_genre", null);
const samePageHit = global.LytrizeLiveFilter.activeSlicersForChart(slicers, sel, "c_genre", "page2");
const otherPageHit = global.LytrizeLiveFilter.activeSlicersForChart(slicers, sel, "c_other", "page1");
console.log(JSON.stringify({
  single: singlePageHit.length,
  same: samePageHit.length,
  other: otherPageHit.length,
}));
"""
        proc = subprocess.run(["node", "-e", js], cwd=str(ROOT), capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["single"], 1)
        self.assertEqual(out["same"], 1)
        self.assertEqual(out["other"], 0)


if __name__ == "__main__":
    unittest.main()
