"""Pure-Python contract & hygiene tests for Lytrize Analytics Desktop.

Runs with stdlib unittest or pytest — zero Qt/Polars dependency required so it
can execute in lightweight CI runners as well as full desktop venvs.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(BACKEND_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


class TestPackagingAndDocsHygiene(unittest.TestCase):
    """Verify packaging manifests, PyInstaller spec, and docs stay in sync."""

    def test_requirements_and_pyproject_align_on_msal_and_polars(self) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        deps = [d.lower() for d in pyproject["project"]["dependencies"]]
        req_text = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()

        self.assertTrue(any(d.startswith("msal") for d in deps))
        self.assertIn("msal>=1.31.0,<2.0.0", req_text)
        self.assertIn("polars[rtcompat]==1.44.2", req_text)

    def test_pyinstaller_spec_collects_msal_and_polars_compat(self) -> None:
        spec = (REPO_ROOT / "Lytrize.spec").read_text(encoding="utf-8")
        self.assertIn("'msal'", spec)
        self.assertIn("polars_runtime_compat", spec)

    def test_ai_agent_context_references_real_metrics_panel(self) -> None:
        ctx_path = REPO_ROOT / "docs" / "AI_AGENT_CODEBASE_CONTEXT.md"
        if not ctx_path.is_file():
            ctx_path = REPO_ROOT / "docs" / "DEVELOPER_GUIDE.md"
        ctx = ctx_path.read_text(encoding="utf-8")
        self.assertNotIn("metrics_studio_panel.py", ctx)
        self.assertIn("metrics_panel.py", ctx)
        self.assertTrue((REPO_ROOT / "desktop" / "pages" / "metrics_panel.py").is_file())

    def test_print_css_preserves_colors_for_pdf_export(self) -> None:
        exp = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("-webkit-print-color-adjust:exact", exp)
        self.assertIn("print-color-adjust:exact", exp)

    def test_report_exporter_settle_helper(self) -> None:
        from desktop.widgets.report_exporter import SETTLE_OK_BASE, settle_required_oks

        self.assertEqual(settle_required_oks(0), SETTLE_OK_BASE)
        self.assertEqual(settle_required_oks(2), SETTLE_OK_BASE + 4)


class TestDormantCloudWarehouseHooks(unittest.TestCase):
    """Verify backward-compatible Phase C hooks stay dormant by default."""

    def test_connector_spec_auth_mode_capabilities_and_experimental_gating(self) -> None:
        from services.connector_plugins import ConnectorSpec, filter_visible_specs

        stable = ConnectorSpec(
            kind="demo_stable",
            display_name="Demo Stable",
            uri_template="demo://{auth}{host}:{port}/{database}",
            factory=lambda **kw: kw,
        )
        future_wh = ConnectorSpec(
            kind="demo_warehouse",
            display_name="Demo Warehouse",
            uri_template="wh://{auth}{host}:{port}/{database}",
            factory=lambda **kw: kw,
            auth_mode="oauth",
            capabilities=("schema_browse", "sql_pushdown", "direct_query"),
            experimental=True,
        )
        self.assertEqual(stable.auth_mode, "basic")
        self.assertFalse(stable.experimental)
        self.assertEqual(future_wh.auth_mode, "oauth")

        # Default hides experimental connectors
        prev = os.environ.pop("LYTRIZE_ENABLE_EXPERIMENTAL_CONNECTORS", None)
        try:
            visible = filter_visible_specs([stable, future_wh])
            self.assertEqual([s.kind for s in visible], ["demo_stable"])
            visible_all = filter_visible_specs([stable, future_wh], include_experimental=True)
            self.assertEqual([s.kind for s in visible_all], ["demo_stable", "demo_warehouse"])
        finally:
            if prev is not None:
                os.environ["LYTRIZE_ENABLE_EXPERIMENTAL_CONNECTORS"] = prev

        with self.assertRaises(ValueError):
            ConnectorSpec(
                kind="bad_auth",
                display_name="Bad Auth",
                uri_template="x://{host}",
                factory=lambda **kw: kw,
                auth_mode="invalid_mode",
            )

    def test_sqlite_readonly_schema_browse_and_direct_query_defaults(self) -> None:
        from services.data_source import SqlSource

        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "sample.db"
            con = sqlite3.connect(str(db_file))
            try:
                con.execute("CREATE TABLE orders (id INTEGER, amount REAL)")
                con.execute("CREATE VIEW v_orders AS SELECT * FROM orders")
                con.commit()
            finally:
                con.close()

            try:
                src = SqlSource(uri=f"sqlite:///{db_file}", table="orders")
            except Exception:
                # Allow running schema-browse unit test in minimal CI without polars
                src = SqlSource.__new__(SqlSource)
                src.uri = f"sqlite:///{db_file}"
                src.connection = None
                src.engine = ""
            self.assertTrue(src.supports_schema_browse())
            self.assertEqual(src.list_schemas(), ["main"])
            tables = src.list_tables()
            self.assertEqual(
                [(t["name"], t["type"]) for t in tables],
                [("orders", "table"), ("v_orders", "view")],
            )
            # DirectQuery remains dormant (False / None) by default
            self.assertFalse(src.supports_direct_query())
            self.assertIsNone(src.execute_pushdown_plan({"dimensions": []}))

    def test_semantic_query_planner_pushdown_seam_is_dormant_by_default(self) -> None:
        from services.semantic_query_planner import AnalyticalQuery, _try_source_pushdown

        q = AnalyticalQuery(dimensions=["Region"], metrics=[])
        self.assertFalse(q.allow_source_pushdown)

        class _NoPushdownSource:
            def supports_direct_query(self) -> bool:
                return False

            def execute_pushdown_plan(self, plan):
                raise AssertionError("Should not be called when supports_direct_query is False")

        self.assertIsNone(_try_source_pushdown(_NoPushdownSource(), q, [], [], []))



class TestRelationshipAndHtmlExportParity(unittest.TestCase):
    """Regression tests for Column Manager, Relationship Model & HTML export fixes."""

    def test_relationship_model_key_lookup_and_rename_propagation(self) -> None:
        from services.relationship_model import ModelTable, Relationship, RelationshipModel

        model = RelationshipModel(
            tables={
                "Sales": ModelTable(name="Sales", columns=["CustomerId", "Revenue"], role="fact"),
                "Customers": ModelTable(name="Customers", columns=["CustomerId", "Region"], role="dim"),
            },
            relationships=[
                Relationship(
                    id="r1",
                    from_table="Sales",
                    from_col="CustomerId",
                    to_table="Customers",
                    to_col="CustomerId",
                    cardinality="N:1",
                )
            ],
            default_table="Sales",
        )
        hits = model.relationships_using_column("Sales", "CustomerId")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].id, "r1")

        updated = model.rename_column_in_relationships("Sales", "CustomerId", "CustKey")
        self.assertEqual(updated, 1)
        self.assertEqual(model.relationships[0].from_col, "CustKey")
        self.assertEqual(model.relationships[0].to_col, "CustomerId")
        self.assertIn("CustKey", model.tables["Sales"].columns)
        self.assertNotIn("CustomerId", model.tables["Sales"].columns)

    def test_build_model_report_payload_has_no_undefined_model_var(self) -> None:
        rd_src = (REPO_ROOT / "backend" / "modules" / "report_data.py").read_text(encoding="utf-8")
        # Ensure the P0 NameError (getattr(model, ...)) is gone inside build_model_report_payload
        fn_body = rd_src.split("def build_model_report_payload(", 1)[1]
        self.assertNotIn("getattr(model,", fn_body)
        self.assertIn("getattr(data_model,", fn_body)

    def test_live_filter_js_currency_slicer_and_multi_grain_semantic_kpi(self) -> None:
        import json
        import shutil
        import subprocess

        if not shutil.which("node"):
            self.skipTest("node not available")

        js_path = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_live_filter.js").resolve()
        script = f"""
        global.self = global;
        const LF = require({json.dumps(str(js_path))});

        // 1. Currency & accounting negative parsing parity with Python
        const assertEq = (a, b, msg) => {{
          if (Math.abs(Number(a) - Number(b)) > 1e-6) throw new Error(msg + ': ' + a + ' != ' + b);
        }};
        assertEq(LF.numVal("€115,046.74"), 115046.74, "euro");
        assertEq(LF.numVal("$1,250.50"), 1250.5, "usd");
        assertEq(LF.numVal("₹45,000"), 45000, "inr");
        assertEq(LF.numVal("(€120.25)"), -120.25, "acct neg");

        // 2. Qualified vs unqualified slicer resolution
        const tblPay = {{
          _tableName: "Sales",
          total_rows: 3,
          columns: ["Customers.Region", "Revenue"],
          rows: [["North", "South", "North"], ["$100", "$200", "$300"]],
          dtypes: {{"Customers.Region": "str", "Revenue": "str"}}
        }};
        const slicers = [{{ uid: "s1", column: "Region", widget: "list", kind: "in", scope: "report", affect_kpis: true }}];
        const idx = LF.filterRowIndexes(tblPay, slicers, {{ s1: ["North"] }}, "c1", Object.create(null), null);
        if (JSON.stringify(idx) !== "[0,2]") throw new Error("Qualified slicer failed: " + JSON.stringify(idx));

        // 3. Multi-grain Semantic Metric KPI inside Web Worker (no window global)
        const rootPayload = {{
          default_table: "Sales",
          tables: {{
            Sales: tblPay,
            Targets: {{
              _tableName: "Targets",
              total_rows: 2,
              columns: ["Region", "TargetAmount"],
              rows: [["North", "South"], [800, 500]],
              dtypes: {{"Region": "str", "TargetAmount": "num"}}
            }}
          }},
          semantic_metrics: {{
            m_att: {{
              id: "m_att",
              name: "Target Attainment",
              number_format: "percent",
              decimals: 1,
              leaves: [
                {{ alias: "l0", func: "sum", table: "Sales", column: "Revenue", ignore_all: false, ignore_dims: [] }},
                {{ alias: "l1", func: "sum", table: "Targets", column: "TargetAmount", ignore_all: false, ignore_dims: [] }}
              ],
              post_ast: {{ op: "call", func: "DIVIDE", args: [{{ op: "leaf", alias: "l0" }}, {{ op: "leaf", alias: "l1" }}, {{ op: "lit", value: 0 }}] }}
            }}
          }}
        }};
        const idxByTbl = {{
          Sales: LF.filterRowIndexes(rootPayload.tables.Sales, slicers, {{ s1: ["North"] }}, "__kpi__", Object.create(null), null),
          Targets: LF.filterRowIndexes(rootPayload.tables.Targets, slicers, {{ s1: ["North"] }}, "__kpi__", Object.create(null), null)
        }};
        // Sales(North) = 100 + 300 = 400; Targets(North) = 800; ratio = 0.5 -> 50.0%
        const kpiRes = LF.recomputeKpi({{ kpi_type: "metric", metric_id: "m_att" }}, tblPay, idxByTbl.Sales, rootPayload, idxByTbl);
        if (!kpiRes || !(String(kpiRes.value) === "50%" || String(kpiRes.value) === "50.0%")) {{
          throw new Error("Multi-grain metric KPI failed: " + JSON.stringify(kpiRes));
        }}
        console.log("NODE_PARITY_OK", kpiRes.value);
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Node test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        self.assertIn("NODE_PARITY_OK", proc.stdout)



class TestPageTabsAndTitleCardR9(unittest.TestCase):
    """Verify r9: page tab customization (6 positions, typography, GIF/image, blank space)
    and per-page title card visibility, background image/opacity, and blank-space support."""

    def test_page_state_preserves_blank_space_names_and_per_page_show_title(self):
        from services import page_state

        raw = {
            "active": "p1",
            "pages": [
                {"id": "p1", "name": "Overview"},
                {"id": "p2", "name": " ", "show_title": False},
                {"id": "p3", "name": ""},
            ],
        }
        st = page_state.normalize_page_state(raw)
        pages = st["pages"]
        self.assertEqual(pages[0]["name"], "Overview")
        self.assertNotIn("show_title", pages[0])
        self.assertEqual(pages[1]["name"], " ")
        self.assertIs(pages[1].get("show_title"), False)
        self.assertEqual(pages[2]["name"], "Overview")

    def test_six_tab_positions_typography_gif_and_blank_tab_label(self):
        from modules.echarts_export import _tab_ui, _tabs_css, _paged_boards_html

        gif_uri = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
        board_style = {"accent": "#6163df", "text": "#f1f5f9", "border": "#334155", "card": "#1e293b"}

        for pos, expected_vpos, expected_justify in (
            ("top-left", "top", "flex-start"),
            ("top-center", "top", "center"),
            ("top-right", "top", "flex-end"),
            ("bottom-left", "bottom", "flex-start"),
            ("bottom-center", "bottom", "center"),
            ("bottom-right", "bottom", "flex-end"),
        ):
            raw_style = {
                "ex_tab_position": pos,
                "ex_tab_style": "pills",
                "ex_tab_font": "Lato",
                "ex_tab_font_style": "Bold Italic",
                "ex_tab_size": 15,
                "ex_tab_text": "#e2e8f0",
                "ex_tab_active_text": "#ffffff",
                "ex_tab_active_bg": "#4f46e5",
                "ex_tab_align": "right",
                "ex_tab_image": gif_uri,
                "ex_tab_image_opacity": 65,
            }
            ui = _tab_ui(raw_style, board_style, "#0f172a")
            self.assertEqual(ui["vpos"], expected_vpos)
            self.assertEqual(ui["justify"], expected_justify)
            self.assertEqual(ui["font_weight"], "700")
            self.assertEqual(ui["font_style"], "italic")
            self.assertEqual(ui["align"], "right")
            self.assertEqual(ui["image"], gif_uri)
            self.assertAlmostEqual(ui["image_opacity"], 0.65, places=2)

            css = _tabs_css(ui)
            self.assertIn(f"justify-content:{expected_justify}", css)
            self.assertIn("font-family:'Lato'", css)
            self.assertIn("font-style:italic", css)
            self.assertIn("text-align:right", css)
            self.assertIn(".ly-tab::before", css)
            self.assertIn(gif_uri, css)

            html = _paged_boards_html(
                [
                    {"id": "p1", "name": "Overview", "height": 600, "tiles": []},
                    {"id": "p2", "name": " ", "height": 600, "tiles": []},
                ],
                "",
                raw_style=raw_style,
                board_style=board_style,
                board_background="#0f172a",
            )
            self.assertIn('<span class="ly-tab-label">&nbsp;</span>', html)
            self.assertIn('aria-label="Page 2"', html)
            tab_idx = html.index('id="ly-tabs"')
            main_idx = html.index('<main id="board"')
            if expected_vpos == "top":
                self.assertLess(tab_idx, main_idx)
            else:
                self.assertGreater(tab_idx, main_idx)

    def test_per_page_show_title_and_blank_space_title_card_export(self):
        from modules.board_model import make_board
        from modules.echarts_export import board_to_html

        doc_p1 = make_board(
            objects=[{
                "id": "__title__",
                "kind": "text",
                "geometry": {"x": 0, "y": 0, "w": 1100, "h": 64},
                "properties": {"text": " ", "role": "title", "font_size": 28, "color": "#6163df", "visible": True},
            }],
            style={"bg": "#0f172a", "card": "#1e293b", "accent": "#6163df", "border": "#334155", "text": "#f1f5f9"},
            metadata={"width": 1100, "height": 600, "title": " ", "orientation": "portrait"},
        )
        doc_p2 = make_board(
            objects=[],
            style={"bg": "#0f172a", "card": "#1e293b", "accent": "#6163df", "border": "#334155", "text": "#f1f5f9"},
            metadata={"width": 1100, "height": 600, "title": " ", "orientation": "portrait"},
        )
        html = board_to_html(
            None,
            editor=False,
            report_style={"ex_tab_position": "bottom-center"},
            pages=[
                {"id": "p1", "name": "Overview", "document": doc_p1},
                {"id": "p2", "name": " ", "document": doc_p2},
            ],
        )
        p1_start = html.index('id="board"')
        p2_start = html.index('id="ly-page-p2"')
        p1_html = html[p1_start:p2_start]
        p2_end = html.index("</main>", p2_start)
        p2_html = html[p2_start:p2_end]
        self.assertIn("title-card", p1_html)
        self.assertIn(">&nbsp;</div>", p1_html)
        self.assertNotIn("title-card", p2_html)
        self.assertIn('data-ly-tab-pos="bottom-center"', html)

        # Verify export_service & dashboard_page wiring for per-page show_title, blank space & Page Tabs UI
        es_src = (REPO_ROOT / "backend" / "services" / "export_service.py").read_text(encoding="utf-8")
        self.assertIn('"ex_tab_position": "top-left"', es_src)
        self.assertIn('"ex_tab_image_opacity": 45', es_src)
        self.assertIn('show_title: bool = True', es_src)
        self.assertIn('elif raw_title.strip() == "":', es_src)

        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        for token in (
            "_build_page_tabs_section",
            "ex_page_show_title",
            "_on_toggle_page_show_title",
            "ex_title_img_opacity",
            "btn_title_image",
            "ex_tab_position",
            "ex_tab_image",
        ):
            self.assertIn(token, dp_src)




class TestPageTabsR10Refinements(unittest.TestCase):
    """Verify r10: resizable page tabs (width/height), vertical alignment (top/middle/bottom),
    active-fill vs background-image conflict fix, and live Preview tab-bar positioning."""

    def test_resizable_dimensions_valign_and_active_fill_image_conflict_fix(self):
        from modules.echarts_export import _tab_ui, _tabs_css

        board_style = {"accent": "#6163df", "text": "#f1f5f9", "border": "#334155", "card": "#1e293b"}
        gif_uri = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"

        for valign, expected_ai in (("top", "flex-start"), ("middle", "center"), ("bottom", "flex-end")):
            ui_img = _tab_ui({
                "ex_tab_width": 96,
                "ex_tab_height": 96,
                "ex_tab_align": "left",
                "ex_tab_valign": valign,
                "ex_tab_active_bg": "#777777",
                "ex_tab_image": gif_uri,
                "ex_tab_image_opacity": 60,
            }, board_style, "#0f172a")
            css_img = _tabs_css(ui_img)
            self.assertIn("width:96px;height:96px;", css_img)
            self.assertIn(f"align-items:{expected_ai};justify-content:flex-start;", css_img)
            # When image is set, active tab keeps background:transparent (no solid active_bg conflict!)
            self.assertIn(".ly-tab.on{background:transparent;border:2px solid #777777;", css_img)

        # Without image, active tab uses solid active_bg as usual
        ui_solid = _tab_ui({
            "ex_tab_width": 0,
            "ex_tab_height": 0,
            "ex_tab_active_bg": "#4f46e5",
            "ex_tab_image": "",
        }, board_style, "#0f172a")
        css_solid = _tabs_css(ui_solid)
        self.assertIn("width:auto;height:auto;", css_solid)
        self.assertIn(".ly-tab.on{background:#4f46e5;", css_solid)

    def test_dashboard_page_wires_resizable_tabs_and_preview_position(self):
        dp_src = (
            (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
            + "\n"
            + (REPO_ROOT / "desktop" / "widgets" / "page_tab_bar.py").read_text(encoding="utf-8")
        )
        for token in (
            "class _ResizableTabButton",
            "tab_resized = Signal(int, int)",
            "def _on_tab_resized(",
            "def _sync_tab_bar_placement(",
            "self._sync_tab_bar_placement(preview=preview)",
            "self.ex_tab_width",
            "self.ex_tab_height",
            "self.ex_tab_valign",
            '"Inactive text"',
            "QMovie(",
        ):
            self.assertIn(token, dp_src)




class TestColorPalettesR11(unittest.TestCase):
    """Verify r11: expanded curated color palettes (including high-contrast dual-axis pairs,
    colorblind-safe & executive palettes) and dropdown color-swatch wiring."""

    def test_palettes_include_dual_axis_colorblind_and_executive_presets(self):
        from modules.charts import PALETTES

        self.assertGreaterEqual(len(PALETTES), 33)
        # Preserve original default palette name for backward compatibility
        self.assertIn("🔵 Default Blue-Purple", PALETTES)
        for required in (
            "⚡ Blue & Amber",
            "🌿 Indigo & Emerald",
            "🪸 Teal & Coral",
            "🥇 Navy & Gold",
            "🔥 Crimson & Cyan",
            "♿ Okabe-Ito (Colorblind Safe)",
            "♿ Paul Tol Bright",
            "📊 Classic 10",
            "📈 Finance Growth & Risk",
            "🚦 Traffic Light (RAG)",
            "🔮 Midnight Jewel",
        ):
            self.assertIn(required, PALETTES)

        for name, cols in PALETTES.items():
            self.assertGreaterEqual(len(cols), 8, f"{name} should have at least 8 colors")
            for c in cols:
                self.assertRegex(c, r"^#[0-9a-fA-F]{6}$", f"Invalid hex {c} in {name}")
            # Slot 0 and Slot 1 (used for Dual-Axis Y1 vs Y2) must be distinct
            self.assertNotEqual(cols[0].lower(), cols[1].lower(), f"Duplicate Y1/Y2 color in {name}")

    def test_palette_swatch_helper_wired_across_chart_dropdowns(self):
        base_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "base.py").read_text(encoding="utf-8")
        self.assertIn("def apply_palette_swatches(", base_src)
        for rel in (
            "desktop/widgets/chart_style_panel.py",
            "desktop/widgets/analysis_settings/categorical.py",
            "desktop/widgets/analysis_settings/line_area.py",
            "desktop/widgets/analysis_settings/time_series.py",
            "desktop/widgets/analysis_settings/pie_chart.py",
            "desktop/widgets/analysis_settings/statistical.py",
            "desktop/widgets/analysis_settings/advanced.py",
        ):
            s = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("apply_palette_swatches", s, f"Missing swatch wiring in {rel}")
        dist_src = (REPO_ROOT / "desktop/widgets/analysis_settings/distribution.py").read_text(encoding="utf-8")
        self.assertIn("_build_palette_row", dist_src)




class TestVisualLabAndVaultIconsR12(unittest.TestCase):
    """Verify r12: Visual Lab 'Select Analysis Type' header removed and Vault & Sync
    Session Packages / Data Location icons replaced with dedicated PNG assets."""

    def test_select_analysis_type_header_removed(self):
        ana_src = (REPO_ROOT / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertNotIn("Select Analysis Type", ana_src)

    def test_vault_session_packages_and_data_location_icons_wired(self):
        icons_dir = REPO_ROOT / "backend" / "assets" / "Icons" / "Vault & Sync"
        self.assertTrue((icons_dir / "Session Packages.png").is_file())
        self.assertTrue((icons_dir / "Data Location.png").is_file())

        reg_src = (REPO_ROOT / "desktop" / "widgets" / "icon_registry.py").read_text(encoding="utf-8")
        self.assertIn('"vault.session_packages": "Vault & Sync/Session Packages.png"', reg_src)
        self.assertIn('"vault.data_location": "Vault & Sync/Data Location.png"', reg_src)

        prof_src = (REPO_ROOT / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        self.assertIn('"vault.session_packages", "Session Packages"', prof_src)
        self.assertIn('"vault.data_location", "Data Location"', prof_src)


if __name__ == "__main__":
    unittest.main()


class CalculatedColumnAndMetricRefinementTests(unittest.TestCase):
    """Tests for P0/P1/P2 calculated-column & semantic-metric refinements."""

    def test_format_scalar_unified_and_percent_no_double_scale(self) -> None:
        from services.semantic_model import MetricSpec, format_scalar

        # Standalone format_scalar and MetricSpec.format_scalar must agree 1-to-1
        self.assertEqual(format_scalar(0.25, fmt="percent", decimals=2), "25.00%")
        m = MetricSpec(name="Margin", formula="DIVIDE(SUM(Profit), SUM(Sales))", number_format="percent", decimals=2)
        self.assertEqual(m.format_scalar(0.25), "25.00%")

        # Integer and K/M/B/T unit aliases must normalize cleanly and not reset to auto
        m_int = MetricSpec(name="Orders", formula="COUNT_ROWS()", number_format="integer", unit="K", decimals="auto")
        self.assertEqual(m_int.normalized_format_type(), "integer")
        self.assertEqual(m_int.normalized_units(), "thousands")
        self.assertEqual(m_int.format_scalar(12500), "12K")
        self.assertEqual(m_int.to_dict()["format_type"], "integer")
        self.assertEqual(m_int.to_dict()["units"], "thousands")

    def test_metric_engine_sumx_calculate_related_and_aliases(self) -> None:
        from services.metric_engine import compile_metric

        schema = {
            "Sales": ["OrderId", "ProductId", "CustomerId", "Qty", "Discount"],
            "Products": ["ProductId", "UnitPrice", "Category"],
            "Customers": ["CustomerId", "Region"],
        }
        # Cross-table SUMX + RELATED + CALCULATE
        cm = compile_metric(
            "CALCULATE(SUMX(Sales, Sales.Qty * RELATED(Products.UnitPrice)), Customers.Region == 'North')",
            table_columns=schema,
            default_table="Sales",
        )
        self.assertEqual(len(cm.leaf_aggs), 1)
        leaf = cm.leaf_aggs[0]
        self.assertEqual(leaf.func, "sum")
        self.assertEqual(leaf.table, "Sales")
        self.assertIsNotNone(leaf.value_ast)
        self.assertIsNotNone(leaf.condition_ast)
        js_leaf = leaf.to_js_dict()
        self.assertIn("value_expr", js_leaf)

        # Inline row expression inside SUM() + Power BI aliases
        cm2 = compile_metric(
            "DIVIDE(SUM(Sales.Qty * Products.UnitPrice), DISTINCTCOUNT(Sales.OrderId))",
            table_columns=schema,
            default_table="Sales",
        )
        self.assertEqual(len(cm2.leaf_aggs), 2)
        self.assertIsNotNone(cm2.leaf_aggs[0].value_ast)
        self.assertEqual(cm2.leaf_aggs[1].func, "n_unique")

        # 2-arg COUNT_IF(Table, condition) + COUNTROWS
        cm3 = compile_metric(
            "DIVIDE(COUNT_IF(Sales, Customers.Region == 'North'), COUNTROWS(Sales))",
            table_columns=schema,
            default_table="Customers",
        )
        self.assertEqual(cm3.leaf_aggs[0].table, "Sales")
        self.assertEqual(cm3.leaf_aggs[1].table, "Sales")

    def test_serialize_semantic_metrics_handles_auto_decimals(self) -> None:
        from modules.report_data import serialize_semantic_metrics
        from services.semantic_model import MetricSpec, SemanticCatalog

        cat = SemanticCatalog([
            MetricSpec(
                id="m_auto",
                name="Margin",
                formula="DIVIDE(SUM(Profit), SUM(Sales))",
                format_type="percent",
                decimals="auto",
                units="K",
            )
        ])
        out = serialize_semantic_metrics(cat, table_columns={"": ["Profit", "Sales"]}, default_table="")
        self.assertIn("m_auto", out)
        self.assertEqual(out["m_auto"]["decimals"], "auto")
        self.assertEqual(out["m_auto"]["units"], "thousands")

    def test_js_sumx_chart_rebuild_and_format_parity(self) -> None:
        """Live Node.js test verifying SUMX, neg/not, formatSemanticScalar, and metric chart rebuild."""
        import json
        import subprocess
        from services.metric_engine import compile_metric

        schema = {"Sales": ["Region", "Qty", "Products.UnitPrice"]}
        cm = compile_metric(
            "SUMX(Sales, Sales.Qty * `Sales`.`Products.UnitPrice`)",
            table_columns=schema,
            default_table="Sales",
        )
        js_spec = cm.to_js_spec(metric_id="m_rev", format_type="currency")
        js_spec.update({"decimals": 2, "units": "none", "prefix": "$", "suffix": ""})

        js_script = f"""
global.self = global;
const LF = require({json.dumps(str(REPO_ROOT / "backend/assets/echarts/lytrize_live_filter.js"))});
const payload = {{
  default_table: "Sales",
  tables: {{
    Sales: {{
      columns: ["Region", "Qty", "Products.UnitPrice"],
      rows: [["North", "South", "North"], [2, 3, 5], [10, 20, 4]],
      total_rows: 3
    }}
  }},
  semantic_metrics: {{ m_rev: {json.dumps(js_spec)} }}
}};
const total = LF.evalSemanticMetric(payload.semantic_metrics.m_rev, payload, {{ Sales: [0, 1, 2] }}, null, []);
const northOnly = LF.evalSemanticMetric(payload.semantic_metrics.m_rev, payload, {{ Sales: [0, 2] }}, null, []);
const fmtCur = LF.formatSemanticScalar(total, payload.semantic_metrics.m_rev);
const fmtPct = LF.formatSemanticScalar(0.25, {{ format_type: "percent", decimals: 2 }});
const fmtAutoK = LF.formatSemanticScalar(12500, {{ format_type: "number", units: "thousands", decimals: 1 }});
const chartModel = {{
  uid: "c1",
  chart_type: "bar_chart",
  recipe: {{ chart_type: "bar_chart", config: {{ x: "Region", y: "metric:m_rev", sort: "value_desc" }} }},
  data: {{ dimensions: ["Region"], series: [{{ id: "s0", name: "Rev", type: "bar", values: [] }}] }}
}};
const rebuilt = LF.rebuildModel(chartModel, payload.tables.Sales, [0, 1, 2], payload, {{ Sales: [0, 1, 2] }});
console.log(JSON.stringify({{ total, northOnly, fmtCur, fmtPct, fmtAutoK, series: rebuilt.data.series[0].values }}));
"""
        proc = subprocess.run(["node", "-e", js_script], capture_output=True, text=True, check=True)
        res = json.loads(proc.stdout.strip())
        self.assertAlmostEqual(res["total"], 100.0)      # 2*10 + 3*20 + 5*4 = 100
        self.assertAlmostEqual(res["northOnly"], 40.0)   # 2*10 + 5*4 = 40
        self.assertEqual(res["fmtCur"], "$100.00")
        self.assertEqual(res["fmtPct"], "25.00%")
        self.assertEqual(res["fmtAutoK"], "12.5K")
        self.assertEqual(res["series"], [["South", 60], ["North", 40]])

    def test_expression_engine_related_unquoted_and_divide_ast(self) -> None:
        """Verify expression_engine.formula_to_node parses Table.Col, RELATED(), and DIVIDE()."""
        # Parse formula_to_node cleanly even in environments without polars by stubbing pl if absent
        import types
        need_stub = "polars" not in sys.modules
        if need_stub:
            try:
                import polars  # noqa: F401
                need_stub = False
            except ImportError:
                pl_stub = types.ModuleType("polars")
                pl_stub.DataType = object
                pl_stub.Expr = object
                pl_stub.DataFrame = object
                pl_stub.Float64 = object
                sys.modules["polars"] = pl_stub
        try:
            from services.expression_engine import formula_to_node

            cols = ["Qty", "Profit", "Sales", "Products.UnitPrice"]
            n1 = formula_to_node("Qty * Products.UnitPrice", cols)
            self.assertEqual(n1["op"], "arithmetic")
            self.assertEqual(n1["right"], {"op": "column", "name": "Products.UnitPrice"})

            n2 = formula_to_node("Qty * RELATED(Products.UnitPrice)", cols)
            self.assertEqual(n2["right"], {"op": "column", "name": "Products.UnitPrice"})

            n3 = formula_to_node("Qty * RELATED(Products[UnitPrice])", cols)
            self.assertEqual(n3["right"], {"op": "column", "name": "Products.UnitPrice"})

            n4 = formula_to_node("DIVIDE(Profit, Sales, 0)", cols)
            self.assertEqual(n4["op"], "math_func")
            self.assertEqual(n4["func"], "DIVIDE")
        finally:
            if need_stub:
                sys.modules.pop("polars", None)
                sys.modules.pop("services.expression_engine", None)


class TestCloudConnectorSecurityHardening(unittest.TestCase):
    """Regression tests for cloud OAuth/Picker loopback, DPAPI key wrapping,
    HTTPS-only redirects, streaming download caps, and offline-first Auto-Sync.
    """

    def test_loopback_oauth_host_validation_state_and_security_headers(self) -> None:
        import http.client
        import threading
        import urllib.parse
        from services.cloud_connectors.base import CloudAuthError
        from services.cloud_connectors.loopback_server import run_oauth_loopback

        captured: dict[str, str] = {}
        ready = threading.Event()
        out: dict[str, object] = {}

        def _build(redirect_uri: str) -> str:
            captured["redirect_uri"] = redirect_uri
            ready.set()
            return redirect_uri

        def _worker() -> None:
            try:
                out["res"] = run_oauth_loopback(
                    _build,
                    expected_state="expected-state-123",
                    timeout=5.0,
                    open_browser=False,
                )
            except Exception as exc:
                out["err"] = exc

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        self.assertTrue(ready.wait(timeout=3.0), "OAuth loopback did not start")
        parsed = urllib.parse.urlsplit(captured["redirect_uri"])
        port = parsed.port

        # 1. Spoofed Host header must be rejected with 403
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.putrequest("GET", "/oauth/callback?code=abc&state=expected-state-123", skip_host=True)
        conn.putheader("Host", f"evil.example:{port}")
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 403)
        conn.close()

        # 2. Valid Host + matching state must return 200 with full security headers
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/oauth/callback?code=good-code&state=expected-state-123")
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.getheader("Referrer-Policy"), "no-referrer")
        conn.close()

        t.join(timeout=3.0)
        self.assertNotIn("err", out)
        self.assertEqual(out["res"]["code"], "good-code")

        # 3. State mismatch must return 400 with security headers and raise CloudAuthError
        captured2: dict[str, str] = {}
        ready2 = threading.Event()
        out2: dict[str, object] = {}

        def _build2(redirect_uri: str) -> str:
            captured2["redirect_uri"] = redirect_uri
            ready2.set()
            return redirect_uri

        def _worker2() -> None:
            try:
                out2["res"] = run_oauth_loopback(
                    _build2,
                    expected_state="right-state",
                    timeout=5.0,
                    open_browser=False,
                )
            except Exception as exc:
                out2["err"] = exc

        t2 = threading.Thread(target=_worker2, daemon=True)
        t2.start()
        self.assertTrue(ready2.wait(timeout=3.0))
        port2 = urllib.parse.urlsplit(captured2["redirect_uri"]).port

        conn = http.client.HTTPConnection("127.0.0.1", port2, timeout=3)
        conn.request("GET", "/oauth/callback?code=abc&state=wrong-state")
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        conn.close()

        t2.join(timeout=3.0)
        self.assertIsInstance(out2.get("err"), CloudAuthError)

    def test_loopback_picker_allowed_hosts_and_safe_js_json(self) -> None:
        import http.client
        import json
        import re
        import threading
        import urllib.parse
        from unittest import mock
        from services.cloud_connectors import loopback_server

        # 1. _safe_js_json must emit literal unicode escapes, not raw HTML chars
        escaped = loopback_server._safe_js_json("</script><img src=x>&")
        self.assertNotIn("<", escaped)
        self.assertNotIn(">", escaped)
        self.assertNotIn("&", escaped)
        self.assertIn(r"\u003c/script\u003e", escaped)

        # 2. Live Picker loopback: allowed_hosts populated, bad Host rejected, nonce enforced
        opened: dict[str, str] = {}
        ready = threading.Event()
        out: dict[str, object] = {}

        def _fake_open(url: str, new: int = 2) -> bool:
            opened["url"] = url
            ready.set()
            return True

        def _worker() -> None:
            try:
                out["doc"] = loopback_server.run_google_picker_loopback(
                    access_token="tok</script>xyz",
                    api_key="key123",
                    app_id="app123",
                    timeout=5.0,
                    open_browser=True,
                )
            except Exception as exc:
                out["err"] = exc

        with mock.patch.object(loopback_server.webbrowser, "open", side_effect=_fake_open):
            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            self.assertTrue(ready.wait(timeout=3.0), "Picker loopback did not open")
            port = urllib.parse.urlsplit(opened["url"]).port

            # Bad Host -> 403
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.putrequest("GET", "/picker", skip_host=True)
            conn.putheader("Host", f"attacker.local:{port}")
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)
            conn.close()

            # Valid Host -> 200 with escaped token and security headers
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.putrequest("GET", "/picker", skip_host=True)
            conn.putheader("Host", f"localhost:{port}")
            conn.endheaders()
            resp = conn.getresponse()
            html_body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Cache-Control"), "no-store")
            self.assertNotIn("tok</script>xyz", html_body)
            self.assertIn(r"tok\u003c/script\u003exyz", html_body)
            conn.close()

            m = re.search(r'const NONCE = "([^"]+)";', html_body)
            self.assertIsNotNone(m)
            nonce = m.group(1)

            # POST with wrong nonce -> 403
            payload_bytes = json.dumps({"action": "picked", "doc": {"id": "f1", "name": "sales.csv"}}).encode("utf-8")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.putrequest("POST", "/picker/result", skip_host=True)
            conn.putheader("Host", f"localhost:{port}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(payload_bytes)))
            conn.putheader("X-Lytrize-Nonce", "wrong-nonce")
            conn.endheaders()
            conn.send(payload_bytes)
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)
            conn.close()

            # POST with valid nonce -> 200 and returns doc
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.putrequest("POST", "/picker/result", skip_host=True)
            conn.putheader("Host", f"localhost:{port}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(payload_bytes)))
            conn.putheader("X-Lytrize-Nonce", nonce)
            conn.endheaders()
            conn.send(payload_bytes)
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            conn.close()

            t.join(timeout=3.0)
            self.assertNotIn("err", out)
            self.assertEqual(out["doc"], {"id": "f1", "name": "sales.csv"})

    def test_auth_store_roundtrip_and_dpapi_prefix_handling(self) -> None:
        from unittest import mock
        from services.cloud_connectors import auth_store

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "cloud"
            store = auth_store.LocalTokenStore(base_dir=base)
            store.set_tokens("gdrive", {"access_token": "abc", "refresh_token": "xyz"})
            self.assertEqual(store.get_tokens("gdrive"), {"access_token": "abc", "refresh_token": "xyz"})
            self.assertEqual(store.list_providers(), ["gdrive"])
            store.delete_tokens("gdrive")
            self.assertIsNone(store.get_tokens("gdrive"))

        # Simulated Windows DPAPI protect/unprotect round-trip
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "cloud_win"
            with mock.patch.object(auth_store, "_dpapi_protect", side_effect=lambda b: b[::-1]), \
                 mock.patch.object(auth_store, "_dpapi_unprotect", side_effect=lambda b: b[::-1]):
                store = auth_store.LocalTokenStore(base_dir=base)
                store.set_tokens("msgraph", {"token": "secret-val"})
                raw_key = (base / ".key").read_bytes()
                self.assertTrue(raw_key.startswith(auth_store._DPAPI_PREFIX))
                self.assertEqual(store.get_tokens("msgraph"), {"token": "secret-val"})

    def test_cloud_redirect_https_only_and_download_size_cap(self) -> None:
        import urllib.request
        from services.cloud_connectors.base import CloudError
        from services.cloud_connectors import gdrive_provider, msgraph_provider

        for handler_cls in (
            gdrive_provider._HttpsOnlyRedirectHandler,
            msgraph_provider._StripAuthRedirectHandler,
        ):
            h = handler_cls()
            req = urllib.request.Request(
                "https://www.googleapis.com/drive/v3/files/abc?alt=media",
                headers={"Authorization": "Bearer secret-token"},
            )
            # Downgrade to http:// must be blocked
            with self.assertRaises(CloudError):
                h.redirect_request(req, None, 302, "Found", {}, "http://evil.example/file.csv")

            # Cross-host https:// redirect must strip Authorization
            r_cross = h.redirect_request(req, None, 302, "Found", {}, "https://storage.example.com/blob")
            self.assertNotIn("Authorization", r_cross.headers)
            self.assertNotIn("Authorization", r_cross.unredirected_hdrs)

            # Same-host https:// redirect keeps Authorization
            r_same = h.redirect_request(
                req, None, 302, "Found", {}, "https://www.googleapis.com/drive/v3/files/abc2"
            )
            self.assertIn("Authorization", r_same.headers)

        # Download size cap helper respects LYTRIZE_MAX_CLOUD_DOWNLOAD_MB
        prev = os.environ.get("LYTRIZE_MAX_CLOUD_DOWNLOAD_MB")
        try:
            os.environ["LYTRIZE_MAX_CLOUD_DOWNLOAD_MB"] = "12"
            self.assertEqual(gdrive_provider._max_download_bytes(), 12 * 1024 * 1024)
            self.assertEqual(msgraph_provider._max_download_bytes(), 12 * 1024 * 1024)
            os.environ["LYTRIZE_MAX_CLOUD_DOWNLOAD_MB"] = "not-a-number"
            self.assertEqual(gdrive_provider._max_download_bytes(), 500 * 1024 * 1024)
            self.assertEqual(msgraph_provider._max_download_bytes(), 500 * 1024 * 1024)
        finally:
            if prev is None:
                os.environ.pop("LYTRIZE_MAX_CLOUD_DOWNLOAD_MB", None)
            else:
                os.environ["LYTRIZE_MAX_CLOUD_DOWNLOAD_MB"] = prev

    def test_upload_page_does_not_auto_restore_polling(self) -> None:
        up_src = (REPO_ROOT / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        fn_body = up_src.split("def _update_cloud_sync_bar(", 1)[1].split("def _on_auto_sync_changed(", 1)[0]
        self.assertNotIn("_ensure_auto_sync_ctrl().configure(", fn_body)
        self.assertIn("_auto_sync_opted_in_key", fn_body)


class TestSemanticParityRefinementsR5(unittest.TestCase):
    """Tests for Time Intelligence, Auto Calendar Date Table, CALCULATE override,
    ALLSELECTED, USERELATIONSHIP, Sort-by-Column, and portable .lysemantic.json packs.
    """

    def test_calendar_table_sort_by_and_time_intel_compile(self) -> None:
        from services.metric_engine import compile_metric
        from services.relationship_model import ModelTable, RelationshipModel

        model = RelationshipModel(
            tables={
                "Sales": ModelTable(
                    name="Sales",
                    columns=["OrderDate", "ShipDate", "Revenue"],
                    dtypes={"OrderDate": "Date", "ShipDate": "Date", "Revenue": "Float64"},
                    role="fact",
                ),
            },
            default_table="Sales",
        )
        cal = model.generate_calendar_table(start_date="2025-01-01", end_date="2026-12-31", auto_link=True)
        self.assertTrue(cal.is_date_table)
        self.assertEqual(cal.date_column, "Date")
        self.assertEqual(model.get_date_table(), ("Calendar", "Date"))
        self.assertEqual(model.get_sort_by("Calendar", "Month"), "MonthNum")
        self.assertEqual(len(model.relationships), 1)
        self.assertEqual(model.relationships[0].from_col, "OrderDate")
        self.assertEqual(model.relationships[0].to_table, "Calendar")

        # Auto-resolves Calendar.Date when date_col is omitted
        cm_ytd = compile_metric("YTD(SUM(Sales.Revenue))", model)
        self.assertEqual(cm_ytd.leaf_aggs[0].time_intel, {"kind": "ytd", "date_table": "Calendar", "date_col": "Date"})
        self.assertIn("time_intel", cm_ytd.leaf_aggs[0].to_js_dict())

        # Explicit date_col & rolling window
        cm_roll = compile_metric("ROLLING_AVG(SUM(Sales.Revenue), Sales.OrderDate, 14)", model)
        self.assertEqual(
            cm_roll.leaf_aggs[0].time_intel,
            {"kind": "rolling_avg", "date_table": "Sales", "date_col": "OrderDate", "periods": 14},
        )
        cm_py = compile_metric("DIVIDE(SUM(Sales.Revenue) - SAMEPERIODLASTYEAR(SUM(Sales.Revenue)), SAMEPERIODLASTYEAR(SUM(Sales.Revenue)))", model)
        self.assertEqual(len(cm_py.leaf_aggs), 2)  # r16: duplicate PREV_YEAR leaf is deduplicated
        self.assertEqual(cm_py.leaf_aggs[1].time_intel["kind"], "prev_year")

        # Round-trip serialization preserves is_date_table, date_column, and sort_by
        d = model.to_dict()
        restored = RelationshipModel.from_dict(d)
        self.assertEqual(restored.get_date_table(), ("Calendar", "Date"))
        self.assertEqual(restored.get_sort_by("Calendar", "Month"), "MonthNum")

    def test_calculate_override_keepfilters_allselected_and_userelationship(self) -> None:
        from services.metric_engine import compile_metric
        from services.relationship_model import ModelTable, Relationship, RelationshipModel

        model = RelationshipModel(
            tables={
                "Sales": ModelTable(name="Sales", columns=["OrderDate", "ShipDate", "CustomerId", "Revenue"], role="fact"),
                "Customers": ModelTable(name="Customers", columns=["CustomerId", "Region"], role="dim"),
                "Calendar": ModelTable(name="Calendar", columns=["Date", "Year"], role="dim", is_date_table=True, date_column="Date"),
            },
            relationships=[
                Relationship(id="r_ord", from_table="Sales", from_col="OrderDate", to_table="Calendar", to_col="Date", active=True),
                Relationship(id="r_shp", from_table="Sales", from_col="ShipDate", to_table="Calendar", to_col="Date", active=False),
                Relationship(id="r_cust", from_table="Sales", from_col="CustomerId", to_table="Customers", to_col="CustomerId", active=True),
            ],
            default_table="Sales",
        )

        # CALCULATE overrides active slicer on Customers.Region
        cm_calc = compile_metric("CALCULATE(SUM(Sales.Revenue), Customers.Region == 'North')", model)
        self.assertEqual(cm_calc.leaf_aggs[0].override_dims, ("Customers.Region",))

        # FILTER & KEEPFILTERS stay additive intersection (no override_dims)
        cm_flt = compile_metric("FILTER(SUM(Sales.Revenue), Customers.Region == 'North')", model)
        self.assertEqual(cm_flt.leaf_aggs[0].override_dims, ())
        cm_keep = compile_metric("CALCULATE(SUM(Sales.Revenue), KEEPFILTERS(Customers.Region == 'North'))", model)
        self.assertEqual(cm_keep.leaf_aggs[0].override_dims, ())

        # ALLSELECTED sets ignore_grouping_only=True, ignore_all=False
        cm_sel = compile_metric("DIVIDE(SUM(Sales.Revenue), ALLSELECTED(SUM(Sales.Revenue)))", model)
        self.assertFalse(cm_sel.leaf_aggs[1].ignore_all)
        self.assertTrue(cm_sel.leaf_aggs[1].ignore_grouping_only)

        # USERELATIONSHIP activates inactive ShipDate link without mutating original model
        cm_ur = compile_metric(
            "CALCULATE(SUM(Sales.Revenue), USERELATIONSHIP(Sales.ShipDate, Calendar.Date))",
            model,
        )
        self.assertEqual(cm_ur.leaf_aggs[0].use_relationship, ("Sales.ShipDate", "Calendar.Date"))
        swapped = model.with_active_relationship("Sales.ShipDate", "Calendar.Date")
        rel_map = {r.id: r.active for r in swapped.relationships}
        self.assertFalse(rel_map["r_ord"])
        self.assertTrue(rel_map["r_shp"])
        self.assertTrue(rel_map["r_cust"])
        # Original model remains untouched
        orig_map = {r.id: r.active for r in model.relationships}
        self.assertTrue(orig_map["r_ord"])
        self.assertFalse(orig_map["r_shp"])

    def test_portable_semantic_pack_export_import(self) -> None:
        from services.semantic_model import MetricSpec, SemanticCatalog

        cat = SemanticCatalog([
            MetricSpec(name="Net Revenue", formula="SUM(Sales.Revenue)", format_type="currency", decimals=2),
            MetricSpec(name="YTD Revenue", formula="YTD(SUM(Sales.Revenue), OrderDate)", format_type="currency"),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            pack_path = Path(tmp) / "finance.lysemantic.json"
            cat.export_pack_file(pack_path, name="Finance KPIs")

            cat2 = SemanticCatalog()
            count, warnings = cat2.import_pack_file(pack_path, merge=True)
            self.assertEqual(count, 2)
            self.assertEqual(warnings, [])
            self.assertIsNotNone(cat2.get_by_name("Net Revenue"))
            self.assertIsNotNone(cat2.get_by_name("YTD Revenue"))

    def test_js_time_intel_allselected_and_calculate_override_parity(self) -> None:
        import json
        import shutil
        import subprocess
        from services.metric_engine import compile_metric

        if not shutil.which("node"):
            self.skipTest("node not available")

        schema = {"Sales": ["OrderDate", "Region", "Revenue"]}
        cm_ytd = compile_metric("YTD(SUM(Sales.Revenue), Sales.OrderDate)", table_columns=schema, default_table="Sales")
        cm_py = compile_metric("PREVIOUS_YEAR(SUM(Sales.Revenue), Sales.OrderDate)", table_columns=schema, default_table="Sales")
        cm_sel = compile_metric("DIVIDE(SUM(Sales.Revenue), ALLSELECTED(SUM(Sales.Revenue)))", table_columns=schema, default_table="Sales")
        cm_calc = compile_metric("CALCULATE(SUM(Sales.Revenue), Sales.Region == 'North')", table_columns=schema, default_table="Sales")

        js_script = f"""
global.self = global;
const LF = require({json.dumps(str(REPO_ROOT / "backend/assets/echarts/lytrize_live_filter.js"))});
const payload = {{
  default_table: "Sales",
  tables: {{
    Sales: {{
      columns: ["OrderDate", "Region", "Revenue"],
      rows: [
        ["2025-01-15", "2025-02-10", "2026-01-15", "2026-02-10"],
        ["North",      "South",      "North",      "South"],
        [100,          200,          300,          500]
      ],
      total_rows: 4
    }}
  }}
}};
const allIdx = {{ Sales: [0, 1, 2, 3] }};
// YTD over all rows: max date is 2026-02-10 -> sums 2026 rows (300 + 500 = 800)
const ytd = LF.evalSemanticMetric({json.dumps(cm_ytd.to_js_spec())}, payload, allIdx, allIdx, []);
// PREVIOUS_YEAR over 2026-01-15..2026-02-10 (indices 2,3): wait, pass allIdx where min=2025-01-15..2026-02-10 -> shifted [-12m] covers 2025-01-15 & 2025-02-10 (100+200=300)
const py = LF.evalSemanticMetric({json.dumps(cm_py.to_js_spec())}, payload, allIdx, allIdx, []);
// ALLSELECTED with active slicer keeping only 2026 rows [2, 3] (North=300, South=500, Filtered Total=800):
const sel = LF.evalSemanticMetric({json.dumps(cm_sel.to_js_spec())}, payload, {{ Sales: [2, 3] }}, allIdx, ["Region"]);
// CALCULATE overriding active slicer (South-only [1,3]) to compute North across all rows (100 + 300 = 400):
const calc = LF.evalSemanticMetric({json.dumps(cm_calc.to_js_spec())}, payload, {{ Sales: [1, 3] }}, allIdx, []);
console.log(JSON.stringify({{ ytd, py, sel, calc }}));
"""
        proc = subprocess.run(["node", "-e", js_script], capture_output=True, text=True, check=True)
        res = json.loads(proc.stdout.strip())
        self.assertAlmostEqual(res["ytd"], 800.0)
        self.assertAlmostEqual(res["py"], 300.0)
        # Share of filtered total (300/800 = 0.375, 500/800 = 0.625)
        grp_map = {g[0]: v for g, v in zip(res["sel"]["groups"], res["sel"]["values"])}
        self.assertAlmostEqual(grp_map["North"], 0.375)
        self.assertAlmostEqual(grp_map["South"], 0.625)
        self.assertAlmostEqual(res["calc"], 400.0)


class TestCanvasExpandAndSortByHygieneR6(unittest.TestCase):
    """Tests for expandable RelationshipCanvas cards, slicer Sort-by-Column,
    and rename/remove metadata propagation on ModelTable.
    """

    def test_rename_and_remove_propagate_to_sort_by_and_date_column(self) -> None:
        from services.relationship_model import ModelTable, RelationshipModel

        model = RelationshipModel(
            tables={
                "Calendar": ModelTable(
                    name="Calendar",
                    columns=["Date", "Month", "MonthNum"],
                    role="dim",
                    is_date_table=True,
                    date_column="Date",
                    sort_by={"Month": "MonthNum"},
                ),
            },
            default_table="Calendar",
        )
        # Rename date_column, sort_by key, and sort_by value
        self.assertGreater(model.rename_column_in_relationships("Calendar", "Date", "CalDate"), 0)
        self.assertEqual(model.get_date_table(), ("Calendar", "CalDate"))

        self.assertGreater(model.rename_column_in_relationships("Calendar", "Month", "MonthLabel"), 0)
        self.assertEqual(model.get_sort_by("Calendar", "MonthLabel"), "MonthNum")

        self.assertGreater(model.rename_column_in_relationships("Calendar", "MonthNum", "MonthOrder"), 0)
        self.assertEqual(model.get_sort_by("Calendar", "MonthLabel"), "MonthOrder")

        # Removing sort_by value or date_column cleans metadata cleanly
        self.assertEqual(model.remove_column_metadata("Calendar", ["MonthOrder", "CalDate"]), 2)
        self.assertIsNone(model.get_sort_by("Calendar", "MonthLabel"))
        self.assertIsNone(model.get_date_table())

    def test_relationship_canvas_has_expandable_column_toggle(self) -> None:
        rc_src = (REPO_ROOT / "desktop" / "widgets" / "relationship_canvas.py").read_text(encoding="utf-8")
        self.assertIn("def set_expanded(", rc_src)
        self.assertIn("def _recompute_layout(", rc_src)
        self.assertIn("def mousePressEvent(", rc_src)
        self.assertIn("def hoverMoveEvent(", rc_src)
        self.assertIn("Show fewer cols", rc_src)
        self.assertIn("more cols", rc_src)

    def test_slicer_values_uses_model_sort_by(self) -> None:
        rm_src = (REPO_ROOT / "backend" / "services" / "relationship_model.py").read_text(encoding="utf-8")
        fn_body = rm_src.split("def distinct_values_for_slicer(", 1)[1].split("def auto_detect_relationships(", 1)[0]
        self.assertIn("self.get_sort_by(tbl, raw_col)", fn_body)
        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("def _slicer_values(slicers: list, df, data_model=None)", dp_src)


class TestNumericSliderSlicerR7(unittest.TestCase):
    """Tests for slider slicer support across all numeric and currency-formatted columns."""

    def test_parse_numeric_text_scalar_currency_and_plain(self) -> None:
        import types
        need_stub = "polars" not in sys.modules
        if need_stub:
            try:
                import polars  # noqa: F401
                need_stub = False
            except ImportError:
                pl_stub = types.ModuleType("polars")
                pl_stub.DataFrame = object
                pl_stub.LazyFrame = object
                pl_stub.Series = object
                pl_stub.Expr = object
                pl_stub.Utf8 = object()
                pl_stub.String = object()
                pl_stub.Categorical = object()
                sys.modules["polars"] = pl_stub
        try:
            from services.filter_service import _parse_numeric_text_scalar

            self.assertAlmostEqual(_parse_numeric_text_scalar("€0.0"), 0.0)
            self.assertAlmostEqual(_parse_numeric_text_scalar("€130170.82"), 130170.82)
            self.assertAlmostEqual(_parse_numeric_text_scalar("$1,250.50"), 1250.50)
            self.assertAlmostEqual(_parse_numeric_text_scalar("₹45,000"), 45000.0)
            self.assertAlmostEqual(_parse_numeric_text_scalar("(€120.25)"), -120.25)
            self.assertAlmostEqual(_parse_numeric_text_scalar("-€50.5"), -50.5)
            self.assertAlmostEqual(_parse_numeric_text_scalar("42.5%"), 42.5)
            self.assertAlmostEqual(_parse_numeric_text_scalar("USD 99.95"), 99.95)
            self.assertIsNone(_parse_numeric_text_scalar("France"))
            self.assertIsNone(_parse_numeric_text_scalar("Order #102"))
            self.assertIsNone(_parse_numeric_text_scalar(""))
        finally:
            if need_stub:
                sys.modules.pop("polars", None)
                sys.modules.pop("services.filter_service", None)

    def test_slicer_service_and_filter_service_wire_numeric_sliders(self) -> None:
        fs_src = (REPO_ROOT / "backend" / "services" / "filter_service.py").read_text(encoding="utf-8")
        self.assertIn("def _numeric_text_expr(", fs_src)
        self.assertIn("if _series_is_numeric_text(s):", fs_src)
        mask_body = fs_src.split("def _mask_range(", 1)[1].split("def _mask_search(", 1)[0]
        self.assertIn("_numeric_text_expr(column)", mask_body)

        ss_src = (REPO_ROOT / "backend" / "services" / "slicer_service.py").read_text(encoding="utf-8")
        avail_body = ss_src.split("def available_widgets(", 1)[1].split("def _slicer_targets(", 1)[0]
        self.assertIn("is_raw_numeric", avail_body)
        self.assertIn("is_numeric_ranged", avail_body)


class TestBoardCanvasHeaderIconsR8(unittest.TestCase):
    """Verify the 5 Board Canvas header action PNG icons are registered and wired."""

    def test_board_canvas_header_icons_exist_and_wired(self) -> None:
        ir_src = (REPO_ROOT / "desktop" / "widgets" / "icon_registry.py").read_text(encoding="utf-8")
        dp_src = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")

        expected = {
            "canvas.tidy_layout": "Board Canvas/Tidy Layout.png",
            "canvas.preview": "Board Canvas/Preview.png",
            "canvas.export_html": "Board Canvas/Export HTML.png",
            "canvas.export_png": "Board Canvas/Export PNG.png",
            "canvas.export_pdf": "Board Canvas/Export PDF.png",
        }
        for key, rel in expected.items():
            self.assertIn(f'"{key}"', ir_src)
            self.assertIn(f'"{rel}"', ir_src)
            self.assertTrue((REPO_ROOT / "backend" / "assets" / "Icons" / rel).is_file(), f"Missing icon: {rel}")
            self.assertIn(f'get_icon("{key}")', dp_src)

        self.assertNotIn("⬇️ Export HTML", dp_src)
        self.assertNotIn("📷 Export PNG", dp_src)
        self.assertNotIn("📄 Export PDF", dp_src)


class TestRenamePreviewAndTooltipLabelR13(unittest.TestCase):
    """Tests for Column Manager Rename Preview button and clean/editable ECharts tooltips."""

    def test_rename_column_preview_button_and_handler_wired(self) -> None:
        cm_src = (REPO_ROOT / "desktop" / "pages" / "column_manager_panel.py").read_text(encoding="utf-8")
        self.assertIn("self.btn_preview_rename = QPushButton", cm_src)
        self.assertIn("self.btn_preview_rename.clicked.connect(self._on_preview_rename)", cm_src)
        self.assertIn("def _on_preview_rename(self) -> None:", cm_src)

    def test_tooltip_label_option_wired_in_display_and_typography(self) -> None:
        cd_src = (REPO_ROOT / "backend" / "chart_display.py").read_text(encoding="utf-8")
        self.assertIn('"tooltip_label": ""', cd_src)
        self.assertIn('"tooltip_labels": {}', cd_src)

        st_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "statistical.py").read_text(encoding="utf-8")
        self.assertIn("self._tooltip_field_edits = {}", st_src)
        self.assertIn("def refresh_tooltip_fields(", st_src)
        self.assertIn('opts["tooltip_labels"]', st_src)

    def test_js_tooltip_formatter_strips_table_prefix_and_applies_custom_label(self) -> None:
        import json
        import shutil
        import subprocess

        if not shutil.which("node"):
            self.skipTest("node not available")

        js_script = f"""
global.window = global;
require({json.dumps(str(REPO_ROOT / "backend/assets/echarts/lytrize_adapter.js"))});
const baseSpec = {{
  schema_version: 1,
  kind: "chart",
  chart_type: "bar",
  data: {{
    categories: ["Yes", "No"],
    series: [{{ name: "Bank_Churn_Messy_Account_Info.NumOfProducts", data: [7910, 7390] }}]
  }},
  recipe: {{ layout: {{}}, typography: {{}} }},
  display: {{}}
}};
const optAuto = global.LytrizeEChartsAdapter.buildOption(baseSpec, 640, 400);
const outAuto = optAuto.tooltip.formatter([
  {{ axisValueLabel: "Yes", seriesName: "Bank_Churn_Messy_Account_Info.NumOfProducts", seriesIndex: 0, value: 7910, marker: "• " }}
]);
const outPrefix = optAuto.tooltip.formatter([
  {{ axisValueLabel: "Yes", seriesName: "Mean Bank_Churn_Messy_Account_Info.NumOfProducts", seriesIndex: 0, value: 1.54, marker: "• " }}
]);

const customSpec = JSON.parse(JSON.stringify(baseSpec));
customSpec.recipe.typography.tooltip_label = "Products, Churn %";
const optCustom = global.LytrizeEChartsAdapter.buildOption(customSpec, 640, 400);
const outCustom0 = optCustom.tooltip.formatter([
  {{ axisValueLabel: "Yes", seriesName: "Bank_Churn_Messy_Account_Info.NumOfProducts", seriesIndex: 0, value: 7910, marker: "• " }},
  {{ axisValueLabel: "Yes", seriesName: "Bank_Churn.Exited", seriesIndex: 1, value: 20.4, marker: "• " }}
]);
console.log(JSON.stringify({{ outAuto, outPrefix, outCustom0 }}));
"""
        proc = subprocess.run(["node", "-e", js_script], capture_output=True, text=True, check=True)
        res = json.loads(proc.stdout.strip())
        self.assertNotIn("Bank_Churn_Messy_Account_Info.", res["outAuto"])
        self.assertIn("NumOfProducts", res["outAuto"])
        self.assertNotIn("Bank_Churn_Messy_Account_Info.", res["outPrefix"])
        self.assertIn("Mean NumOfProducts", res["outPrefix"])
        self.assertIn("Products", res["outCustom0"])
        self.assertIn("Churn %", res["outCustom0"])
        self.assertNotIn("Bank_Churn.", res["outCustom0"])


class TestDynamicTooltipFieldsR14(unittest.TestCase):
    """Tests for dynamic per-field Tooltip text inputs across chart types (r14)."""

    def test_extract_tooltip_fields_for_dual_axis_heatmap_map_and_config(self) -> None:
        from chart_display import extract_tooltip_fields

        # 1. Dual-axis Bar + Line
        dual_model = {
            "chart_type": "bar",
            "display": {"x_title": "IsActiveMember"},
            "data": {
                "categories": ["No", "Yes"],
                "series": [
                    {"name": "Bank_Churn_Messy_Account_Info.Exited", "data": [1300, 736]},
                    {"name": "Sum Bank_Churn_Messy_Account_Info.Tenure", "data": [24700, 25410]},
                ],
            },
        }
        dual_fields = extract_tooltip_fields(dual_model)
        self.assertEqual([f["key"] for f in dual_fields], [
            "__header__",
            "Bank_Churn_Messy_Account_Info.Exited",
            "Sum Bank_Churn_Messy_Account_Info.Tenure",
        ])
        self.assertEqual([f["default"] for f in dual_fields], [
            "IsActiveMember",
            "Exited",
            "Sum Tenure",
        ])

        # 2. Heatmap (X, Y, Value)
        hm_model = {
            "chart_type": "heatmap",
            "display": {"x_title": "T.Region", "y_title": "T.Segment", "value_title": "T.Revenue"},
            "data": {"x_categories": ["A"], "y_categories": ["B"], "values": [[0, 0, 10]]},
        }
        hm_fields = extract_tooltip_fields(hm_model)
        self.assertEqual([(f["key"], f["default"]) for f in hm_fields], [
            ("__x__", "Region"),
            ("__y__", "Segment"),
            ("__value__", "Revenue"),
        ])

        # 3. Map with extra hover details
        map_model = {
            "chart_type": "choropleth",
            "display": {"location_title": "T.Country", "map_value_title": "T.Balance"},
            "data": {
                "series": [
                    {"name": "Map", "data": [{"name": "France", "value": 100, "details": {"T.Customers": 50, "T.ChurnRate": 0.2}}]}
                ]
            },
        }
        map_fields = extract_tooltip_fields(map_model)
        self.assertEqual([(f["key"], f["default"]) for f in map_fields], [
            ("__header__", "Country"),
            ("T.Balance", "Balance"),
            ("T.Customers", "Customers"),
            ("T.ChurnRate", "ChurnRate"),
        ])

        # 4. Pre-generation config fallback
        cfg_fields = extract_tooltip_fields(None, {"x": "T.Month", "y": "T.Sales", "y2_col": "T.Margin"})
        self.assertEqual([f["default"] for f in cfg_fields], ["Month", "Sales", "Margin"])

    def test_js_dynamic_tooltip_labels_dual_axis_heatmap_and_map(self) -> None:
        import json
        import shutil
        import subprocess

        if not shutil.which("node"):
            self.skipTest("node not available")

        js_script = f"""
global.window = global;
require({json.dumps(str(REPO_ROOT / "backend/assets/echarts/lytrize_adapter.js"))});

// Dual-axis bar + line
const dualSpec = {{
  schema_version: 1,
  kind: "chart",
  chart_type: "bar",
  data: {{
    categories: ["No", "Yes"],
    series: [
      {{ name: "Bank_Churn_Messy_Account_Info.Exited", data: [1300, 736] }},
      {{ name: "Sum Bank_Churn_Messy_Account_Info.Tenure", data: [24700, 25410] }}
    ]
  }},
  recipe: {{
    layout: {{}},
    typography: {{
      tooltip_labels: {{
        "__header__": "Active Member",
        "Bank_Churn_Messy_Account_Info.Exited": "Churned",
        "Sum Bank_Churn_Messy_Account_Info.Tenure": "Total Tenure"
      }}
    }}
  }},
  display: {{}}
}};
const optDual = global.LytrizeEChartsAdapter.buildOption(dualSpec, 640, 400);
const outDual = optDual.tooltip.formatter([
  {{ axisValueLabel: "Yes", seriesName: "Bank_Churn_Messy_Account_Info.Exited", seriesIndex: 0, value: 736, marker: "• " }},
  {{ axisValueLabel: "Yes", seriesName: "Sum Bank_Churn_Messy_Account_Info.Tenure", seriesIndex: 1, value: 25410, marker: "• " }}
]);

// Heatmap
const hmSpec = {{
  schema_version: 1,
  kind: "chart",
  chart_type: "heatmap",
  data: {{
    x_categories: ["North"],
    y_categories: ["Enterprise"],
    values: [[0, 0, 420]]
  }},
  recipe: {{
    layout: {{}},
    typography: {{
      tooltip_labels: {{ "__x__": "Region", "__y__": "Tier", "__value__": "ARR" }}
    }}
  }},
  display: {{ x_title: "T.Region", y_title: "T.Tier", value_title: "T.ARR" }}
}};
const optHm = global.LytrizeEChartsAdapter.buildOption(hmSpec, 640, 400);
const outHm = optHm.tooltip.formatter({{ value: [0, 0, 420], name: "North" }});

// Map (ECharts Geo)
const mapSpec = {{
  schema_version: 1,
  kind: "chart",
  chart_type: "map_plot",
  data: {{
    map: {{ asset: "world", mode: "choropleth", items: [{{ name: "France", value: 1200, details: {{ "T.Customers": 88 }} }}] }},
    series: [{{ name: "Map", data: [{{ name: "France", value: 1200, details: {{ "T.Customers": 88 }} }}] }}]
  }},
  recipe: {{
    layout: {{}},
    typography: {{
      tooltip_labels: {{ "__header__": "Country", "T.Balance": "Total Balance", "T.Customers": "Active Accounts" }}
    }}
  }},
  display: {{ map_value_title: "T.Balance" }}
}};
const optMap = global.LytrizeEChartsAdapter.buildOption(mapSpec, 640, 400);
const outMap = optMap.tooltip.formatter({{
  name: "France",
  data: {{ displayName: "France", value: 1200, details: {{ "T.Customers": 88 }} }}
}});

console.log(JSON.stringify({{ outDual, outHm, outMap }}));
"""
        proc = subprocess.run(["node", "-e", js_script], capture_output=True, text=True, check=True)
        res = json.loads(proc.stdout.strip())
        self.assertIn("Active Member: Yes", res["outDual"])
        self.assertIn("Churned", res["outDual"])
        self.assertIn("Total Tenure", res["outDual"])
        self.assertIn("Region", res["outHm"])
        self.assertIn("Tier", res["outHm"])
        self.assertIn("ARR", res["outHm"])
        self.assertIn("Country: France", res["outMap"])
        self.assertIn("Total Balance", res["outMap"])
        self.assertIn("Active Accounts", res["outMap"])

    def test_config_panel_and_analysis_page_sync_tooltip_model(self) -> None:
        cp_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_config_panel.py").read_text(encoding="utf-8")
        self.assertIn("def set_tooltip_model(", cp_src)
        self.assertIn("refresh_tooltip_fields()", cp_src)

        ap_src = (REPO_ROOT / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertIn("def _chart_model_for_uid(", ap_src)
        self.assertIn("set_tooltip_model(", ap_src)

        mg_src = (REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_map_gl.js").read_text(encoding="utf-8")
        self.assertIn("_typ.tooltip_labels", mg_src)


class TestTooltipTypingFocusAndDebounceR15(unittest.TestCase):
    """Regression guard: dynamic Tooltip text boxes must preserve focus and debounce edits (r15)."""

    def test_refresh_reuses_widgets_and_debounces_edits(self) -> None:
        st_src = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "statistical.py").read_text(encoding="utf-8")
        self.assertIn("_tooltip_fields_sig", st_src)
        self.assertIn("ed.hasFocus()", st_src)
        self.assertIn("_tooltip_emit_timer", st_src)
        self.assertIn("def _flush_tooltip_label_edit(", st_src)
        self.assertIn("ed.editingFinished.connect(self._flush_tooltip_label_edit)", st_src)


class TestEndToEndAuditFixesR16(unittest.TestCase):
    """End-to-end audit regression tests covering Domains 1-5 fixes (r16)."""

    def test_js_numeric_slider_samebound_waterfall_funnel_and_grouped_prev_year(self):
        """Live Node.js test verifying sameBound numeric sliders, waterfall/funnel rebuild, and grouped PREV_YEAR."""
        import json, subprocess
        js_path = REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_live_filter.js"
        script = f"""
        global.self = global;
        const api = require({json.dumps(str(js_path))});

        // 1. Numeric slider sameBound must NOT use 86,400,000 tolerance (verified end-to-end via filterRowIndexes)
        const numPay = {{ columns: ['Amount', 'Price'], rows: [[50, 200, 800], ['$1,000', '$2,000', '$5,000']], total_rows: 3 }};
        const numFiltered = api.filterRowIndexes(
          numPay,
          [{{ uid: 's1', enabled: true, column: 'Amount', widget: 'slider', spec: {{ kind: 'range', column: 'Amount', bounds_kind: 'numeric', min: 0, max: 1000 }} }}],
          {{ s1: {{ low: 100, high: 500 }} }}
        );
        const numActive = (numFiltered.length === 1 && numFiltered[0] === 1);
        const numAtBoundsRes = api.filterRowIndexes(
          numPay,
          [{{ uid: 's1', enabled: true, column: 'Amount', widget: 'slider', spec: {{ kind: 'range', column: 'Amount', bounds_kind: 'numeric', min: 0, max: 1000 }} }}],
          {{ s1: {{ low: 0, high: 1000 }} }}
        );
        const numAtBounds = (numAtBoundsRes.length !== 3);
        const currFiltered = api.filterRowIndexes(
          numPay,
          [{{ uid: 's2', enabled: true, column: 'Price', widget: 'slider', spec: {{ kind: 'range', column: 'Price', bounds_kind: 'numeric', min: '$1,000', max: '$5,000' }} }}],
          {{ s2: {{ low: '$1,500', high: '$4,000' }} }}
        );
        const currActive = (currFiltered.length === 1 && currFiltered[0] === 1);

        // 2. Waterfall & Funnel charts must reach their dedicated rebuilders (not shadowed by categorical)
        const payload = {{
          columns: ['Stage', 'Amount'],
          rows: [['Leads', 'Qualified', 'Won'], [100, 60, 25]],
          total_rows: 3
        }};
        const wfModel = {{
          chart_type: 'waterfall',
          recipe: {{ chart_type: 'waterfall', config: {{ x: 'Stage', y: 'Amount', agg: 'sum' }} }},
          data: {{ dimensions: ['Stage'], series: [{{ id: 's0', name: 'Amount', type: 'waterfall', values: [] }}] }}
        }};
        const wfOut = api.rebuildModel(wfModel, payload, [0, 1, 2]);

        const fnModel = {{
          chart_type: 'funnel',
          recipe: {{ chart_type: 'funnel', config: {{ x: 'Stage', y: 'Amount', agg: 'sum' }} }},
          data: {{ dimensions: ['Stage'], series: [{{ id: 's0', name: 'Amount', type: 'funnel', values: [] }}] }}
        }};
        const fnOut = api.rebuildModel(fnModel, payload, [0, 1, 2]);

        // 3. Grouped PREV_YEAR semantic metric must find prior-year rows from allIdxByTable under a 2025 date filter
        const tiPayload = {{
          tables: {{
            Sales: {{
              columns: ['Region', 'OrderDate', 'Revenue'],
              rows: [
                ['North', 'North', 'South', 'South'],
                ['2024-03-10', '2025-03-10', '2024-03-15', '2025-03-15'],
                [100, 150, 200, 260]
              ]
            }}
          }}
        }};
        const pySpec = {{
          name: 'PY Rev',
          leaves: [{{
            alias: 'l0', agg: 'sum', table: 'Sales', column: 'Revenue',
            time_intel: {{ kind: 'prev_year', date_col: 'OrderDate', date_table: 'Sales' }}
          }}],
          post_ast: {{ op: 'leaf', alias: 'l0' }}
        }};
        // Date filter selects only 2025 rows: indices [1, 3]; all rows are [0, 1, 2, 3]
        const pyRes = api.evalSemanticMetric(pySpec, tiPayload, {{ Sales: [1, 3] }}, {{ Sales: [0, 1, 2, 3] }}, ['Region']);
        const pyMap = {{}};
        for (let i = 0; i < pyRes.groups.length; i++) pyMap[pyRes.groups[i][0]] = pyRes.values[i];

        console.log(JSON.stringify({{
          numActive, numAtBounds, currActive,
          wfStepsLen: wfOut && wfOut.data && Array.isArray(wfOut.data.waterfall_steps) ? wfOut.data.waterfall_steps.length : 0,
          fnStagesLen: fnOut && fnOut.data && Array.isArray(fnOut.data.funnel_stages) ? fnOut.data.funnel_stages.length : 0,
          pyMap
        }}));
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        res = json.loads(proc.stdout.strip())
        self.assertTrue(res["numActive"])
        self.assertFalse(res["numAtBounds"])
        self.assertTrue(res["currActive"])
        self.assertEqual(res["wfStepsLen"], 3)
        self.assertEqual(res["fnStagesLen"], 3)
        self.assertEqual(res["pyMap"].get("North"), 100)
        self.assertEqual(res["pyMap"].get("South"), 200)

    def test_sqlite_backup_import_handles_tz_aware_vs_naive_timestamps(self):
        """import_sessions_from_dict must not crash comparing Z/+00:00 ISO timestamps against SQLite naive timestamps."""
        import modules.database as db_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            orig_path = db_mod.DB_PATH
            try:
                db_mod.DB_PATH = str(Path(tmpdir) / "test_r16.db")
                db_mod.init_db()
                with db_mod._db() as conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO users (id, username, email, password_hash) VALUES (1, 'u1', 'u1@local', 'x')"
                    )
                    conn.execute(
                        "INSERT INTO sessions (user_id, session_uuid, session_name, file_name, rows_count, cols_count, analysis_types, charts_json, updated_at) "
                        "VALUES (1, '11111111-2222-3333-4444-555555555555', 'Old Name', 'a.csv', 10, 2, '[]', '[]', '2026-01-01 10:00:00')"
                    )
                backup = {
                    "version": 2,
                    "sessions": [
                        {
                            "session_uuid": "11111111-2222-3333-4444-555555555555",
                            "session_name": "Updated From Cloud",
                            "file_name": "a.csv",
                            "rows_count": 10,
                            "cols_count": 2,
                            "analysis_types": "[]",
                            "charts_json": "[]",
                            "updated_at": "2026-06-15T12:30:00Z",
                        }
                    ],
                }
                stats = db_mod.import_sessions_from_dict(1, backup["sessions"])
                self.assertEqual(stats[1], 1)  # (imported, updated, skipped)
                with db_mod._db() as conn:
                    row = conn.execute(
                        "SELECT session_name, updated_at FROM sessions WHERE session_uuid='11111111-2222-3333-4444-555555555555'"
                    ).fetchone()
                self.assertEqual(row[0], "Updated From Cloud")
                self.assertEqual(row[1], "2026-06-15 12:30:00")
            finally:
                db_mod.DB_PATH = orig_path

    def test_multitable_payload_bounds_and_distinct_values(self):
        """_payload_temporal_bounds and _payload_distinct_values must work on multi-table payloads with dicts."""
        from modules.echarts_export import _payload_temporal_bounds, _payload_distinct_values

        multi_payload = {
            "tables": {
                "Sales": {
                    "columns": ["OrderDate", "Region"],
                    "rows": [
                        ["2025-01-05", "2025-12-20", "2025-06-10"],
                        [0, 1, 0],
                    ],
                    "dicts": {"1": ["North", "South"]},
                }
            }
        }
        bounds = _payload_temporal_bounds(multi_payload)
        self.assertEqual(bounds.get("OrderDate"), ("2025-01-05", "2025-12-20"))
        self.assertEqual(bounds.get("Sales.OrderDate"), ("2025-01-05", "2025-12-20"))
        vals = _payload_distinct_values(multi_payload)
        self.assertEqual(vals.get("Region"), ["North", "South"])
        self.assertEqual(vals.get("Sales.Region"), ["North", "South"])

    def test_metric_engine_deduplicates_leaves_and_propagates_ctx_through_post_agg(self):
        """compile_metric must deduplicate identical leaves and forward CALCULATE/ALL ctx through ROUND/ABS/DIVIDE."""
        from services.metric_engine import compile_metric
        from services.semantic_model import MetricSpec

        schema = {"Sales": ["Revenue", "Cost", "Region"]}
        cm = compile_metric(
            "DIVIDE(SUM(Sales.Revenue) - SUM(Sales.Cost), SUM(Sales.Revenue)) + DIVIDE(SUM(Sales.Revenue), ALL(SUM(Sales.Revenue)))",
            table_columns=schema,
            default_table="Sales",
        )
        # Before r16: 5 leaves (SUM(Revenue) x3, SUM(Cost) x1, ALL(SUM(Revenue)) x1)
        # After r16: 3 unique leaves
        self.assertEqual(len(cm.leaf_aggs), 3)

        cm_calc = compile_metric(
            "CALCULATE(ROUND(SUM(Sales.Revenue), 2), Sales.Region == 'North')",
            table_columns=schema,
            default_table="Sales",
        )
        self.assertEqual(len(cm_calc.leaf_aggs), 1)
        self.assertIsNotNone(cm_calc.leaf_aggs[0].condition_ast)

        # MetricSpec.folder serialization
        ms = MetricSpec(id="m1", name="Margin", formula="SUM(Sales.Revenue)", folder="Finance")
        ms2 = MetricSpec.from_dict(ms.to_dict())
        self.assertEqual(ms2.folder, "Finance")

    def test_contracts_for_batch_a_b_c_audit_fixes(self):
        """Verify structural contracts for Batch A, B, and C fixes."""
        # 1. redact_source_spec preserves _semantic_catalog
        from services.session_refresh_service import redact_source_spec
        red = redact_source_spec({"kind": "file", "file_name": "a.csv", "_semantic_catalog": {"metrics": []}})
        self.assertIn("_semantic_catalog", red)

        # 2. session_refresh_service uses TransformationPipeline (not nonexistent PipelineService)
        srs = (REPO_ROOT / "backend" / "services" / "session_refresh_service.py").read_text(encoding="utf-8")
        self.assertNotIn("PipelineService", srs)
        self.assertIn("TransformationPipeline", srs)

        # 3. column_manager_panel fixes rename preview + backspace regex + date mode toggle
        cmp_src = (REPO_ROOT / "desktop" / "pages" / "column_manager_panel.py").read_text(encoding="utf-8")
        self.assertNotIn("r.left_table", cmp_src)
        self.assertIn("from_table", cmp_src)
        self.assertNotIn("\x08([A-Za-z_]", cmp_src)

        # 4. home_page never deletes sessions by session_name
        hp_src = (REPO_ROOT / "desktop" / "pages" / "home_page.py").read_text(encoding="utf-8")
        self.assertNotIn("DELETE FROM sessions WHERE session_name=?", hp_src)

        # 5. echarts_export closes date_range, supports w==='date_range', scopes localStorage, delegates table sort
        ee_src = (REPO_ROOT / "backend" / "modules" / "echarts_export.py").read_text(encoding="utf-8")
        self.assertIn("w==='slider'||w==='date_range'", ee_src)
        self.assertIn("#page=", ee_src)  # r77: replaced colliding localStorage key with URL hash routing
        self.assertIn('table.addEventListener("click"', ee_src)

        # 6. report_exporter SETTLE_JS checks active page first
        re_src = (REPO_ROOT / "desktop" / "widgets" / "report_exporter.py").read_text(encoding="utf-8")
        self.assertIn(".ly-page.on .chart", re_src)

        # 7. gdrive & msgraph support force_refresh=True on 401
        gd_src = (REPO_ROOT / "backend" / "services" / "cloud_connectors" / "gdrive_provider.py").read_text(encoding="utf-8")
        ms_src = (REPO_ROOT / "backend" / "services" / "cloud_connectors" / "msgraph_provider.py").read_text(encoding="utf-8")
        self.assertIn("force_refresh=True", gd_src)
        self.assertIn("force_refresh=True", ms_src)


class TestAppliedStepsPersistenceR17(unittest.TestCase):
    """Regression contracts for Applied Steps recording & multi-table persistence (r17)."""

    def test_pipeline_service_handles_metadata_steps(self) -> None:
        text = (REPO_ROOT / "backend" / "services" / "pipeline_service.py").read_text(encoding="utf-8")
        for st in ("column_classification", "excel_sheet", "excel_merge", "add_column_manual"):
            self.assertIn(f'"{st}"', text)

    def test_session_bridge_per_table_pipeline_and_metadata_flag(self) -> None:
        text = (REPO_ROOT / "desktop" / "session_bridge.py").read_text(encoding="utf-8")
        self.assertIn("self._table_pipelines", text)
        self.assertIn("def switch_table_pipeline(", text)
        self.assertIn("emit_df_changed: bool = True", text)

    def test_upload_page_no_pipeline_wipe_on_table_switch_or_rel_edit(self) -> None:
        text = (REPO_ROOT / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        self.assertIn("self.bridge.switch_table_pipeline(prev_table, str(table_name), frame)", text)
        self.assertIn("self.bridge.set_df(frame, reset_pipeline=False)", text)
        self.assertIn("self.bridge.set_df(df, reset_pipeline=not same_dataset)", text)
        self.assertIn('"column_classification"', text)

    def test_column_manager_add_never_resets_pipeline(self) -> None:
        text = (REPO_ROOT / "desktop" / "pages" / "column_manager_panel.py").read_text(encoding="utf-8")
        self.assertIn('"add_column_manual"', text)
        self.assertNotIn("else:\n            self.bridge.set_df(new_df)\n        self.operation_applied.emit", text)


class TestUnifiedRelationalAppliedStepsR18(unittest.TestCase):
    """Verify unified relational Applied Steps timeline and per-column classification steps (r18)."""

    def test_pipeline_step_table_field_and_scoped_replay(self) -> None:
        text = (REPO_ROOT / "backend" / "services" / "pipeline_service.py").read_text(encoding="utf-8")
        self.assertIn('table: str = ""', text)
        self.assertIn("self.base_dfs: Dict[str, pl.DataFrame] = {}", text)
        self.assertIn('target_table: str = ""', text)

    def test_session_bridge_keeps_single_unified_timeline_and_tags_table(self) -> None:
        text = (REPO_ROOT / "desktop" / "session_bridge.py").read_text(encoding="utf-8")
        self.assertIn("ONE unified Applied Steps timeline", text)
        self.assertIn('display_label = f"[{_act_tbl}] {display_label}"', text)
        self.assertIn("target_table=_tgt_tbl", text)

    def test_upload_page_records_individual_classification_steps(self) -> None:
        text = (REPO_ROOT / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        self.assertIn("Classify '{col_name}': {old_rlbl} → {new_rlbl}", text)
        self.assertIn('getattr(self._classifier_panel, "_auto_num"', text)

    def test_applied_steps_panel_shows_all_tables_header(self) -> None:
        text = (REPO_ROOT / "desktop" / "widgets" / "applied_steps_panel.py").read_text(encoding="utf-8")
        self.assertIn("Applied Steps (All Tables)", text)
        # R109: redundant repeated sub-tab header removed; icon lives in upload_page tab strip
        self.assertIn('self.lbl_count = QLabel("0 steps")', text)
        self.assertNotIn('"studio.applied_steps"', text)


class TestCascadeAndBlueprintR19(unittest.TestCase):
    """Patch r19: Applied Steps cascade propagation + Zero-Data Dashboard Blueprints."""

    def _load_pipeline_module(self):
        import importlib
        import sys
        import types
        from unittest.mock import patch

        if "polars" in sys.modules:
            import services.pipeline_service as ps
            return ps
        fake_pl = types.ModuleType("polars")
        fake_pl.DataFrame = object
        fake_pl.Series = object
        fake_pl.Expr = object
        fake_pl.String = str
        fake_pl.Float64 = float
        fake_pl.Boolean = bool
        fake_ts = types.ModuleType("services.transform_service")
        for fn_name in (
            "apply_column_update", "apply_dtype_conversion", "deduplicate_frame",
            "drop_rows_with_missing", "find_replace_preview", "numeric_clean",
            "remove_column", "rename_column", "split_column_all_parts",
            "standardize_missing_tokens", "text_clean_preview", "validate_column",
            "validate_flag_column", "validate_replace_failures_with_nan",
            "validate_semantic_column",
        ):
            setattr(fake_ts, fn_name, lambda df, *a, **kw: df)
        fake_tm = types.ModuleType("services.transformation_models")
        fake_tm.TransformationSpec = type("TransformationSpec", (), {})
        fake_tr = types.ModuleType("services.transformation_runner")
        fake_tr.apply_transformation = lambda df, spec: None
        mods = {
            "polars": fake_pl,
            "services.transform_service": fake_ts,
            "services.transformation_models": fake_tm,
            "services.transformation_runner": fake_tr,
        }
        with patch.dict(sys.modules, mods):
            sys.modules.pop("services.pipeline_service", None)
            mod = importlib.import_module("services.pipeline_service")
        return mod

    def test_pipeline_classification_replay_and_revert(self) -> None:
        ps = self._load_pipeline_module()
        pipe = ps.TransformationPipeline()
        pipe.base_classifications["sleepday_data"] = {
            "numeric": ["Id", "TotalMinutesAsleep"],
            "categorical": ["ActivityDay"],
            "datetime": [],
        }
        s1 = pipe.record_step(
            "column_classification",
            "[sleepday_data] Classify 'Id': Numeric -> Categorical",
            {"table": "sleepday_data", "column": "Id", "from_role": "Numeric", "to_role": "Categorical"},
            None,
            table="sleepday_data",
        )
        s2 = pipe.record_step(
            "column_classification",
            "[sleepday_data] Classify 'ActivityDay': Categorical -> Date/Time",
            {"table": "sleepday_data", "column": "ActivityDay", "from_role": "Categorical", "to_role": "Date/Time"},
            None,
            table="sleepday_data",
        )
        cls_both = pipe.replay_classification("sleepday_data")
        self.assertEqual(cls_both["numeric"], ["TotalMinutesAsleep"])
        self.assertEqual(cls_both["categorical"], ["Id"])
        self.assertEqual(cls_both["datetime"], ["ActivityDay"])

        # Toggling s1 off must revert Id back to Numeric while keeping ActivityDay as Date/Time
        pipe.toggle_step(s1.id)
        cls_reverted = pipe.replay_classification("sleepday_data")
        self.assertIn("Id", cls_reverted["numeric"])
        self.assertNotIn("Id", cls_reverted["categorical"])
        self.assertEqual(cls_reverted["datetime"], ["ActivityDay"])

        # Deleting s2 must revert ActivityDay back to Categorical
        pipe.delete_step(s2.id)
        cls_base = pipe.replay_classification("sleepday_data")
        self.assertEqual(cls_base["numeric"], ["Id", "TotalMinutesAsleep"])
        self.assertEqual(cls_base["categorical"], ["ActivityDay"])
        self.assertEqual(cls_base["datetime"], [])

    def test_session_bridge_cascade_and_upload_page_sync_contracts(self) -> None:
        sb = (REPO_ROOT / "desktop" / "session_bridge.py").read_text(encoding="utf-8")
        self.assertIn("def _sync_classification_after_replay(", sb)
        self.assertIn("def _propagate_table_replay(", sb)
        self.assertIn('self.state_changed.emit("model_table_updated", target_table)', sb)
        self.assertIn("self.data_model_changed.emit(_dm)", sb)

        up = (REPO_ROOT / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        self.assertIn("self.bridge.state_changed.connect(self._on_bridge_state_changed)", up)
        self.assertIn("self.bridge.pipeline.base_classifications[table_key]", up)

    def test_blueprint_export_and_apply_on_new_dataset(self) -> None:
        import sys
        import tempfile
        import types
        from unittest.mock import patch
        from services.blueprint_service import (
            BLUEPRINT_FORMAT,
            apply_blueprint_to_bridge,
            export_blueprint_from_bridge,
            read_blueprint_file,
            validate_blueprint_against_bridge,
            write_blueprint_file,
        )

        class _MiniDF:
            def __init__(self, data: dict):
                self._data = {k: list(v) for k, v in data.items()}
                self.columns = list(self._data.keys())
            def renamed(self, old_name: str, new_name: str):
                nd = {}
                for k, v in self._data.items():
                    nd[new_name if k == old_name else k] = list(v)
                return _MiniDF(nd)
            def col_sum(self, col: str) -> float:
                return float(sum(self._data.get(col, [])))

        class _FakeStep:
            def __init__(self, d: dict):
                self.id = d.get("id", "s1")
                self.step_type = d.get("step_type", "")
                self.label = d.get("label", "")
                self.params = dict(d.get("params") or {})
                self.enabled = bool(d.get("enabled", True))
                self.table = str(d.get("table") or "")
            def to_dict(self):
                return {
                    "id": self.id,
                    "step_type": self.step_type,
                    "label": self.label,
                    "params": self.params,
                    "enabled": self.enabled,
                    "table": self.table,
                }

        class _FakePipeline:
            def __init__(self):
                self.steps = []
                self.base_df = None
                self.base_dfs = {}
                self.base_classifications = {}
            def reset(self, df=None):
                self.steps = []
                self.base_df = df
                self.base_dfs.clear()
                self.base_classifications.clear()
            def load_json(self, raw, replace=True):
                import json as _j
                self.steps = [_FakeStep(x) for x in _j.loads(raw)]
                return self.steps
            def replay(self, df, **_kw):
                cur = df
                for s in self.steps:
                    if s.enabled and s.step_type == "rename_column":
                        cur = cur.renamed(s.params["old_name"], s.params["new_name"])
                return cur, []

        class _Sig:
            def __init__(self):
                self.emitted = []
            def emit(self, *args):
                self.emitted.append(args)

        class _Mgr:
            def __init__(self, df):
                self.df = df
                self.store = {}
            def set_df(self, df):
                self.df = df
            def get(self, k, default=None):
                return self.store.get(k, default)
            def set(self, k, v):
                self.store[k] = v

        class _StubBridge:
            def __init__(self, df):
                self._manager = _Mgr(df)
                self.pipeline = _FakePipeline()
                self.pipeline.reset(df)
                self.data_model = None
                self.semantic_catalog = None
                self.pipeline_changed = _Sig()
                self.charts_changed = _Sig()
                self.state_changed = _Sig()
                self.data_model_changed = _Sig()
            @property
            def df(self):
                return self._manager.df
            def get(self, k, default=None):
                return self._manager.get(k, default)
            def set(self, k, v):
                self._manager.set(k, v)
            def get_chart_meta(self, uid):
                return {}
            def get_note(self, uid):
                return ""

        fake_srs = types.ModuleType("services.session_refresh_service")
        fake_srs.build_chart_recipe = lambda uid, fig, ctype, cmeta: {"uid": uid, "chart_type": ctype}
        fake_srs._pipeline_column_effects = lambda steps: (set(), {s["params"]["new_name"] for s in steps if s.get("step_type") == "rename_column"}, set())
        fake_srs._refresh_slicers = lambda slicers, df: ([{**s, "values": df._data.get(s["col"], [])} for s in slicers], [])
        fake_kpi = types.ModuleType("services.kpi_service")
        fake_kpi.recompute_all = lambda kpis, df: [{**k, "value": df.col_sum(k["col"])} for k in kpis]
        fake_cs = types.ModuleType("services.chart_service")
        fake_cs.run_chart_recipe = lambda recipe, df: None

        mods = {
            "services.session_refresh_service": fake_srs,
            "services.kpi_service": fake_kpi,
            "services.chart_service": fake_cs,
        }

        with patch.dict(sys.modules, mods):
            df_src = _MiniDF({"region": ["SECRET_CLIENT_A", "SECRET_CLIENT_B"], "rev": [100.0, 250.0]})
            b_src = _StubBridge(df_src)
            b_src.pipeline.steps.append(
                _FakeStep({"step_type": "rename_column", "label": "Rename 'rev' -> 'revenue'", "params": {"old_name": "rev", "new_name": "revenue"}})
            )
            b_src._manager.set_df(df_src.renamed("rev", "revenue"))
            b_src.set("num_cols", ["revenue"])
            b_src.set("cat_cols", ["region"])
            b_src.set("dt_cols", [])
            b_src.set("table_classifications", {"default": {"numeric": ["revenue"], "categorical": ["region"], "datetime": []}})
            b_src.set("kpis", [{"label": "Total Revenue", "col": "revenue", "agg": "sum", "value": 350.0}])
            b_src.set("slicers", [{"col": "region", "type": "categorical", "values": ["SECRET_CLIENT_A"]}])

            bp = export_blueprint_from_bridge(b_src, name="Executive Sales Template")
            self.assertEqual(bp["format"], BLUEPRINT_FORMAT)
            self.assertFalse(bp["contains_data"])

            with tempfile.TemporaryDirectory() as td:
                out_file = write_blueprint_file(bp, Path(td) / "sales.lytrize-blueprint.json")
                raw_text = out_file.read_text(encoding="utf-8")
                self.assertNotIn("SECRET_CLIENT_B", raw_text)
                loaded_bp = read_blueprint_file(out_file)

            df_new = _MiniDF({"region": ["North", "South", "East"], "rev": [1000.0, 2000.0, 500.0]})
            b_new = _StubBridge(df_new)
            val = validate_blueprint_against_bridge(loaded_bp, b_new)
            self.assertTrue(val["has_data"])

            res = apply_blueprint_to_bridge(loaded_bp, b_new)
            self.assertTrue(res["ok"])
            self.assertEqual(res["steps_replayed"], 1)
            self.assertIn("revenue", b_new.df.columns)
            self.assertNotIn("rev", b_new.df.columns)
            self.assertEqual(b_new.get("num_cols"), ["revenue"])
            self.assertEqual(res["kpis_recomputed"], 1)
            self.assertAlmostEqual(float(b_new.get("kpis")[0]["value"]), 3500.0)
            self.assertEqual(res["slicers_refreshed"], 1)
            self.assertEqual(b_new.get("slicers")[0]["values"], ["North", "South", "East"])

    def test_vault_page_wires_blueprint_buttons(self) -> None:
        pp = (REPO_ROOT / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        self.assertIn("Dashboard Blueprints (No Data)", pp)
        self.assertIn("self.btn_export_blueprint.clicked.connect(self._on_export_blueprint)", pp)
        self.assertIn("self.btn_import_blueprint.clicked.connect(self._on_import_blueprint)", pp)


class TestBlueprintAndRestoreParityR20(unittest.TestCase):
    """Patch r20: Blueprint run_chart_recipe import, Vault tooltip cleanup, and Visual Lab chart_type restore."""

    def test_blueprint_service_imports_run_chart_recipe_from_chart_service(self) -> None:
        bp_src = (REPO_ROOT / "backend" / "services" / "blueprint_service.py").read_text(encoding="utf-8")
        self.assertIn("from services.chart_service import run_chart_recipe", bp_src)
        self.assertNotIn("from services.polars_chart_service import run_chart_recipe", bp_src)

    def test_vault_blueprint_card_merges_helper_text_into_tooltip(self) -> None:
        pp = (REPO_ROOT / "desktop" / "pages" / "profile_page.py").read_text(encoding="utf-8")
        self.assertNotIn("bp_desc = QLabel(", pp)
        self.assertIn("Share reusable ETL steps, model metadata, metrics, and dashboards with zero raw data rows.", pp)

    def test_chart_service_and_pages_preserve_and_recover_chart_type(self) -> None:
        cs = (REPO_ROOT / "backend" / "services" / "chart_service.py").read_text(encoding="utf-8")
        self.assertIn("type_map: Optional[dict] = None", cs)
        self.assertIn('elif isinstance(fig, dict) and fig.get("chart_type"):', cs)

        dp = (REPO_ROOT / "desktop" / "pages" / "dashboard_page.py").read_text(encoding="utf-8")
        self.assertIn("type_map=type_map", dp)
        self.assertIn("resolved_ctype = (", dp)
        # chart_type_<uid> must be set before charts in refresh()
        idx_type = dp.index('self.bridge.set(f"chart_type_{uid}", resolved_ctype)')
        idx_charts = dp.index('self.bridge.set("charts", charts)', idx_type - 400)
        self.assertLess(idx_type, idx_charts)

        ap = (REPO_ROOT / "desktop" / "pages" / "analysis_page.py").read_text(encoding="utf-8")
        self.assertIn('if not self.bridge.get(f"chart_type_{_uid}", "") and isinstance(_fig, dict) and _fig.get("chart_type"):', ap)


class TestModelTableAndStepSyncR21(unittest.TestCase):
    """Patch r21: Blueprint ModelTable.get_frame fix, multi-table refresh replay, and Applied Steps discrepancy sync."""

    def test_blueprint_uses_get_frame_not_model_table_df(self) -> None:
        bp_src = (REPO_ROOT / "backend" / "services" / "blueprint_service.py").read_text(encoding="utf-8")
        self.assertIn("dm.get_frame(", bp_src)
        self.assertNotIn("dm.tables[tkey].df", bp_src)
        self.assertNotIn("dm.tables[tname].df", bp_src)

    def test_blueprint_with_model_table_dict_uses_get_frame(self) -> None:
        from services.blueprint_service import export_blueprint_from_bridge, validate_blueprint_against_bridge

        class _ModelTable:
            def __init__(self, name, cols):
                self.name = name
                self.role = "fact"
                self.columns = list(cols)
                self.is_date_table = False
                self.date_column = ""
                self.sort_by = {}

        class _MiniDF:
            def __init__(self, cols):
                self.columns = list(cols)

        class _DM:
            def __init__(self):
                self.default_table = "sleepday_data"
                self.tables = {
                    "sleepday_data": _ModelTable("sleepday_data", ["Id", "ActivityDay"]),
                    "daily_data": _ModelTable("daily_data", ["Id", "ActivityDate"]),
                }
                self.relationships = []
                self._frames = {
                    "sleepday_data": _MiniDF(["Id", "ActivityDay"]),
                    "daily_data": _MiniDF(["Id", "ActivityDate"]),
                }
            def get_frame(self, name):
                return self._frames.get(name)

        class _Bridge:
            def __init__(self):
                self.data_model = _DM()
                self.df = self.data_model.get_frame("sleepday_data")
                self.pipeline = None
                self.semantic_catalog = None
            def get(self, k, default=None):
                return default
            def get_chart_meta(self, uid):
                return {}
            def get_note(self, uid):
                return ""

        b = _Bridge()
        bp = export_blueprint_from_bridge(b, name="Multi-table BP")
        self.assertTrue(bp["expected_schema"]["is_multi_table"])
        self.assertIn("sleepday_data", bp["expected_schema"]["tables"])
        val = validate_blueprint_against_bridge(bp, b)
        self.assertTrue(val["ok"])

    def test_refresh_model_table_replays_pipeline_steps(self) -> None:
        srs = (REPO_ROOT / "backend" / "services" / "session_refresh_service.py").read_text(encoding="utf-8")
        self.assertIn("replay_pipeline=replay_pipeline", srs)
        self.assertIn("target_table=target_table", srs)
        self.assertIn('"pipeline_errors": pipeline_errors', srs)

    def test_pipeline_verify_steps_against_state_detects_discrepancy(self) -> None:
        ps = TestCascadeAndBlueprintR19()._load_pipeline_module()
        pipe = ps.TransformationPipeline()
        pipe.record_step(
            "column_classification",
            "[sleepday_data] Classify 'Id': Numeric -> Categorical",
            {"table": "sleepday_data", "column": "Id", "from_role": "Numeric", "to_role": "Categorical"},
            None,
            table="sleepday_data",
        )
        pipe.record_step(
            "dtype_convert",
            "[sleepday_data] Type: ActivityDay -> date",
            {"table": "sleepday_data", "col": "ActivityDay", "target": "date"},
            None,
            table="sleepday_data",
        )

        class _MockDF:
            columns = ["Id", "ActivityDay"]
            schema = {"Id": "Int64", "ActivityDay": "String"}

        # Id is still numeric & ActivityDay is still String -> both steps must be flagged out-of-sync
        cls_map = {"sleepday_data": {"numeric": ["Id"], "categorical": [], "datetime": []}}
        disc = pipe.verify_steps_against_state(_MockDF(), cls_map, active_table="sleepday_data")
        self.assertEqual(len(disc), 2)

        # Once Id is categorical & ActivityDay is Date -> zero discrepancies
        class _SyncedDF:
            columns = ["Id", "ActivityDay"]
            schema = {"Id": "Int64", "ActivityDay": "Date"}

        cls_synced = {"sleepday_data": {"numeric": [], "categorical": ["Id"], "datetime": ["ActivityDay"]}}
        disc_ok = pipe.verify_steps_against_state(_SyncedDF(), cls_synced, active_table="sleepday_data")
        self.assertEqual(disc_ok, {})

    def test_applied_steps_panel_and_bridge_wire_apply_sync(self) -> None:
        sb = (REPO_ROOT / "desktop" / "session_bridge.py").read_text(encoding="utf-8")
        self.assertIn("def verify_pipeline_sync(", sb)
        self.assertIn("def apply_steps_to_current_data(", sb)

        asp = (REPO_ROOT / "desktop" / "widgets" / "applied_steps_panel.py").read_text(encoding="utf-8")
        self.assertIn("self.btn_apply_sync", asp)
        self.assertIn("verify_pipeline_sync()", asp)
        self.assertIn("def _on_apply_sync(", asp)


class TestRecipeMultiTableReplayR22(unittest.TestCase):
    """Patch r22: lytrize_recipe.json default name + per-table scoped replay_pipeline()."""

    def test_applied_steps_panel_uses_lytrize_recipe_filename(self) -> None:
        asp = (REPO_ROOT / "desktop" / "widgets" / "applied_steps_panel.py").read_text(encoding="utf-8")
        self.assertIn("lytrize_recipe.json", asp)
        self.assertNotIn("lytrize_pipeline.json", asp)

    def test_session_bridge_replay_pipeline_scopes_each_model_table(self) -> None:
        sb = (REPO_ROOT / "desktop" / "session_bridge.py").read_text(encoding="utf-8")
        self.assertIn("for tname in list(_dm.tables.keys()):", sb)
        self.assertIn("target_table=str(tname)", sb)
        self.assertIn("Also apply any imported column_classification steps across tables", sb)


class TestDtypeTimeTimedeltaAndSyncR23(unittest.TestCase):
    """Patch r23: Excel Datetime -> time/timedelta64[ns] conversion & false-positive sync fix."""

    def test_transform_service_handles_datetime_to_time_and_no_to_duration(self) -> None:
        ts = (REPO_ROOT / "backend" / "services" / "transform_service.py").read_text(encoding="utf-8")
        self.assertNotIn("str.to_duration(", ts)
        self.assertIn("if _is_polars_datetime(series.dtype):", ts)
        self.assertIn("return series.dt.time()", ts)
        self.assertIn('series.dt.time().cast(pl.Int64, strict=False).cast(pl.Duration("ns"))', ts)

    def test_verify_steps_handles_object_alias_and_superseded_steps(self) -> None:
        ps = TestCascadeAndBlueprintR19()._load_pipeline_module()
        pipe = ps.TransformationPipeline()
        # Step 1: store_id -> int64, then Step 2: store_id -> object (supersedes Step 1)
        pipe.record_step(
            "dtype_convert",
            "Type: store_id -> int64",
            {"col": "store_id", "target": "int64"},
            None,
        )
        pipe.record_step(
            "dtype_convert",
            "Type: store_id -> object",
            {"col": "store_id", "target": "object"},
            None,
        )
        pipe.record_step(
            "dtype_convert",
            "Type: transaction_date -> date",
            {"col": "transaction_date", "target": "date"},
            None,
        )

        class _MockDF:
            columns = ["store_id", "transaction_date"]
            schema = {"store_id": "String", "transaction_date": "Date"}

        # Neither Step 1 (superseded) nor Step 2 (object == String in Polars) should warn
        disc = pipe.verify_steps_against_state(_MockDF())
        self.assertEqual(disc, {})

        # If transaction_date actually reverted to Datetime, Step 3 MUST warn
        class _RevertedDF:
            columns = ["store_id", "transaction_date"]
            schema = {"store_id": "String", "transaction_date": "Datetime(time_unit='ms', time_zone=None)"}

        disc_rev = pipe.verify_steps_against_state(_RevertedDF())
        self.assertEqual(len(disc_rev), 1)


class TestDonutTotalTypographyR24(unittest.TestCase):
    """Patch r24: Independent Donut total font family & font style controls + ECharts rendering."""

    def test_pie_chart_settings_and_polars_service_wire_donut_total_font_and_style(self) -> None:
        pie = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "pie_chart.py").read_text(encoding="utf-8")
        self.assertIn('grid_row("Donut total font"', pie)
        self.assertIn('grid_row("Donut total style"', pie)
        self.assertIn("pie_center_total_family", pie)
        self.assertIn("pie_center_total_style", pie)
        self.assertIn("from .statistical import FSTYLES, _fonts", pie)
        self.assertNotIn("_font_families", pie)

        adv = (REPO_ROOT / "desktop" / "widgets" / "analysis_settings" / "advanced.py").read_text(encoding="utf-8")
        self.assertIn('"Donut total font"', adv)
        self.assertIn('"Donut total style"', adv)

        pcs = (REPO_ROOT / "backend" / "services" / "polars_chart_service.py").read_text(encoding="utf-8")
        self.assertIn('"center_total_family":', pcs)
        self.assertIn('"center_total_style":', pcs)

    def test_js_donut_total_uses_independent_font_family_and_style(self) -> None:
        import shutil
        import subprocess
        js_path = REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_adapter.js"
        js_src = js_path.read_text(encoding="utf-8")
        self.assertIn("center_total_style", js_src)
        self.assertIn("center_total_family", js_src)
        node = shutil.which("node")
        if node:
            script = """
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(%r, "utf8");
const ctx = { console, window: {}, globalThis: {} };
vm.createContext(ctx);
vm.runInContext(code, ctx);
const adapter = ctx.LytrizeEChartsAdapter || ctx.window.LytrizeEChartsAdapter;
const model = {
  schema_version: 1,
  kind: "chart",
  uid: "pie1",
  chart_type: "pie",
  title: "Donut",
  series: [{ name: "Qty", points: [{ label: "Coffee", value: 100 }, { label: "Tea", value: 50 }] }],
  display: { donut: true, donut_center_total: true, center_total_size: 18, center_total_family: "Merriweather", center_total_style: "Bold Italic" },
  typography: { family: "Sora", font_style: "Normal" }
};
const opt = adapter.buildOption(model, 600, 400);
const g = (opt.graphic || []).find(x => x.type === "text");
if (!g || !g.style || !g.style.font.includes('italic 700 18px "Merriweather"')) {
  throw new Error("Unexpected donut total font: " + JSON.stringify(g));
}
""" % str(js_path)
            proc = subprocess.run([node, "-e", script], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class TestNumberFormatConsistencyR26(unittest.TestCase):
    """Patch r26: Ensure Units & Decimals are consistently enabled across all analysis chart types."""

    def test_no_analysis_settings_class_masks_units_or_decimals(self) -> None:
        settings_dir = REPO_ROOT / "desktop" / "widgets" / "analysis_settings"
        for py_file in sorted(settings_dir.glob("*.py")):
            src = py_file.read_text(encoding="utf-8")
            self.assertNotIn(
                "_mask_number_format = True",
                src,
                f"{py_file.name} must not mask Units/Decimals",
            )

    def test_js_pie_donut_and_time_series_honor_number_format_units_and_decimals(self) -> None:
        import shutil
        import subprocess
        js_path = REPO_ROOT / "backend" / "assets" / "echarts" / "lytrize_adapter.js"
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = """
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(%r, "utf8");
const ctx = { console, window: {}, globalThis: {} };
vm.createContext(ctx);
vm.runInContext(code, ctx);
const adapter = ctx.LytrizeEChartsAdapter || ctx.window.LytrizeEChartsAdapter;

// 1. Pie/Donut with Units=thousands, Decimals=1
const pieModel = {
  schema_version: 1,
  kind: "chart",
  uid: "pie_nf",
  chart_type: "pie",
  title: "Donut NF",
  data: { series: [{ name: "Qty", values: [["Coffee", 150000], ["Tea", 64470]] }] },
  display: {
    donut: true,
    donut_center_total: true,
    number_format: { units: "thousands", decimals: 1 },
    labels: { show: true, formatter: "label+value" }
  },
  typography: { family: "Inter", font_style: "Normal" }
};
const pieOpt = adapter.buildOption(pieModel, 600, 400);
const g = (pieOpt.graphic || []).find(x => x.type === "text");
if (!g || !g.style || !String(g.style.text).includes("214.5K")) {
  throw new Error("Donut center total did not format with Units=thousands, Decimals=1: " + JSON.stringify(g));
}
const sliceFmt = pieOpt.series[0].label.formatter({ name: "Coffee", value: 150460, percent: 69.9 });
if (!String(sliceFmt).includes("150.5K")) {
  throw new Error("Pie slice label did not format with Units=thousands, Decimals=1: " + sliceFmt);
}

// 2. Time Series with Units=millions, Decimals=2
const tsModel = {
  schema_version: 1,
  kind: "chart",
  uid: "ts_nf",
  chart_type: "line",
  title: "Time Series NF",
  data: { categories: ["2024-01", "2024-02"], series: [{ name: "Revenue", values: [2500000, 3750000] }] },
  display: {
    number_format: { units: "millions", decimals: 2 }
  },
  typography: { family: "Inter", font_style: "Normal" }
};
const tsOpt = adapter.buildOption(tsModel, 600, 400);
const yAxis = Array.isArray(tsOpt.yAxis) ? tsOpt.yAxis[0] : tsOpt.yAxis;
const yTick = yAxis && yAxis.axisLabel && yAxis.axisLabel.formatter ? yAxis.axisLabel.formatter(2543000) : "";
if (yTick !== "2.54M") {
  throw new Error("Time series Y-axis did not format with Units=millions, Decimals=2: " + yTick);
}
""" % str(js_path)
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
