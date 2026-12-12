"""Batch 5 automated regression & 555,719-row fraudTest performance suite.

Covers all feedback items from the 4 venv test screenshots:
  1. 1_KPI.png            — Per-KPI style/geometry isolation, slot-shift delete,
                            recipe-scoped sparklines, Smart Auto + Lower-is-Better
                            polarity, custom sparkline types/markers, merged KpiDialog,
                            simplified KPI sidebar.
  2. 2_slicer.png         — Simplified Slicer sidebar, SlicerDialog conditional row
                            visibility + Card Appearance tab, search slicer (substring,
                            regex, numeric ops/ranges + <datalist> autocomplete),
                            compact slicer height (56px) preservation, cascading slicers.
  3. 3_canvas_card_lag.png &
     4_canvas_lag.png     — Instant (<50ms) live chart add/edit/delete reconciliation
                            on DashboardPage without spawning full 555k-row report
                            workers, plus fast incremental column payload streaming.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
for p in (str(ROOT), str(BACKEND)):
    if p not in sys.path:
        sys.path.insert(0, p)

import numpy as np
import pandas as pd
import polars as pl
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QWidget

PASS: list[str] = []
FAIL: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    if cond:
        PASS.append(label)
        print(f"  PASS  {label}" + (f" ({detail})" if detail else ""))
    else:
        FAIL.append(label + (f" -- {detail}" if detail else ""))
        print(f"  FAIL  {label}" + (f" -- {detail}" if detail else ""))


class _StubBridge(QObject):
    charts_changed = Signal(object)
    df_changed = Signal()
    theme_changed = Signal(str)
    state_changed = Signal(str, object)

    def __init__(self, initial: dict | None = None):
        super().__init__()
        self._state = dict(initial or {})
        self.theme = "dark"
        self.df = self._state.get("df")
        self.dataset = self._state.get("dataset")

    def get(self, key: str, default=None):
        return self._state.get(key, default)

    def set(self, key: str, value) -> None:
        self._state[key] = value
        self.state_changed.emit(key, value)
        if key == "charts":
            self.charts_changed.emit(value)

    def polars_dataset(self, create_if_missing: bool = False):
        return self.dataset

    def get_note(self, uid: str) -> str:
        return str((self._state.get("notes") or {}).get(uid, ""))

    def get_chart_meta(self, uid: str) -> dict:
        return dict((self._state.get("chart_recipes") or {}).get(uid, {}))

    def snapshot_for_report(self) -> dict:
        charts = list(self._state.get("charts", []))
        return {
            "df": self.df,
            "dataset": self.dataset,
            "charts": charts,
            "all_charts": charts,
            "kpis": list(self._state.get("kpis", [])),
            "slicers": list(self._state.get("slicers", [])),
            "theme": self.theme,
            "active_page": "Overview",
            "page_list": ["Overview"],
            "chart_pages": {},
            "pages": {},
            "style": {k: v for k, v in self._state.items() if k.startswith("ex_")},
        }


def _make_ready_dashboard(bridge: _StubBridge):
    import desktop.pages.dashboard_page as dp

    class _ReadyStubCanvas(QWidget):
        geometry_changed = Signal(str)
        title_changed = Signal(str, str)
        notes_changed = Signal(str, str)
        action_requested = Signal(str, object)
        slicer_changed = Signal(str, str)

        def __init__(self, parent=None):
            super().__init__(parent)
            self._ready = True
            self.js_calls: list[str] = []
            self.set_report_calls: int = 0

        def is_ready(self) -> bool:
            return self._ready

        def run_js(self, code: str, callback=None) -> None:
            self.js_calls.append(code)
            if callback is not None:
                callback(True)

        def set_report(self, html: str, base_dir=None) -> None:
            self.set_report_calls += 1

        def set_empty(self, *a, **k) -> None:
            pass

    orig_canvas = dp.ReportCanvas
    dp.ReportCanvas = _ReadyStubCanvas  # type: ignore[assignment]
    try:
        page = dp.DashboardPage(bridge)
    finally:
        dp.ReportCanvas = orig_canvas  # type: ignore[assignment]
    return page


# ---------------------------------------------------------------------------
# 1. KPI Isolation, Scoped Sparklines, Smart Auto Polarity, KpiDialog & Sidebar
# ---------------------------------------------------------------------------
def test_kpi_fixes() -> None:
    print("\n[1] 1_KPI.png: KPI isolation, scoped sparklines, polarity, dialog & sidebar")
    from modules import echarts_export
    from services import kpi_service
    from services.polars_engine import PolarsDataset
    from desktop.widgets.kpi_dialog import KpiDialog

    # Dataset where 'grocery_net' average (15) is BELOW overall average (145) -> negative % vs Column Average,
    # even though grocery_net itself grew slightly from Jan (14) to Feb (16)!
    df = pd.DataFrame({
        "trans_date": [
            "2025-01-05", "2025-01-15", "2025-02-05", "2025-02-18",
            "2025-03-04", "2025-03-20",
        ],
        "category": [
            "grocery_net", "luxury", "grocery_net", "luxury",
            "grocery_net", "travel",
        ],
        "amt": [14.0, 260.0, 15.0, 280.0, 16.0, 285.0],
        "is_fraud": [0, 0, 0, 1, 1, 1],
    })
    ds = PolarsDataset.from_pandas(df)

    # 1a. Unique UIDs per KPI
    k1 = kpi_service.calc_kpi(
        ds, "% vs Column Average",
        name="Grocery vs Avg", col="amt", group_col="category", filter_val="grocery_net",
    )
    k2 = kpi_service.calc_kpi(
        ds, "Total (Sum)",
        name="Fraud Cases", col="is_fraud", invert_polarity=True,
        sparkline={
            "enabled": True, "type": "area", "smooth": True,
            "invert_polarity": True, "marker_high": True, "marker_low": True,
        },
    )
    check("each KPI receives a distinct uid",
          bool(k1.get("uid")) and bool(k2.get("uid")) and k1["uid"] != k2["uid"])

    # 1b. Smart Auto rule on negative % vs Column Average:
    # grocery_net mean = 15.0 vs overall mean = 145.0 => -89.7% => MUST be 'down' (red), NEVER 'up' (green)
    check("vs_mean value is negative", str(k1["value"]).startswith("-"), f"got {k1['value']}")
    check("Smart Auto colors negative vs_mean as 'down' (red)",
          k1.get("trend_direction") == "down", f"got {k1.get('trend_direction')}")
    check("vs_mean sparkline points are scoped to category % vs mean (all negative)",
          bool(k1.get("trend")) and all(pt[1] < 0 for pt in k1["trend"]),
          f"trend={k1.get('trend')}")

    # 1c. Invert polarity ("Lower is Better (Fraud/Cost)") on rising fraud count:
    # Fraud rises from 0 (Jan) -> 1 (Feb) -> 2 (Mar), so with invert_polarity=True it MUST be 'down' (red)!
    check("Fraud KPI rising total with invert_polarity=True is 'down' (red)",
          k2.get("trend_direction") == "down", f"got {k2.get('trend_direction')}")

    # 1d. Recompute preserves sparkline config and style
    k2["style"] = {"card_bg": "#1e1b2e", "value_color": "#ff5577", "border_radius": 18}
    recomputed = kpi_service.recompute_all([k1, k2], ds)
    check("recompute_all preserves sparkline dict",
          recomputed[1].get("sparkline", {}).get("type") == "area"
          and recomputed[1].get("sparkline", {}).get("invert_polarity") is True)
    check("recompute_all preserves per-KPI style dict",
          recomputed[1].get("style", {}).get("border_radius") == 18)

    # 1e. Sparkline SVG rendering: column bars, smooth area, markers, hidden toggle
    svg_neg, _, _, _ = echarts_export._kpi_trend_fragment(k1["trend"], k1["trend_direction"], k1)
    check("negative vs_mean sparkline renders red stroke (#ef4444)", "#ef4444" in svg_neg)
    svg_area, _, _, _ = echarts_export._kpi_trend_fragment(k2["trend"], k2["trend_direction"], k2)
    check("area sparkline with High/Low markers renders <circle> markers", "<circle " in svg_area)
    svg_col, _, _, _ = echarts_export._kpi_trend_fragment(
        k2["trend"], "up", {"value": "10", "sparkline": {"enabled": True, "type": "column", "line_color": "#38bdf8", "color_mode": "custom"}}
    )
    check("column sparkline renders <rect> bars with custom color", "<rect " in svg_col and "#38bdf8" in svg_col)
    svg_off, _, _, _ = echarts_export._kpi_trend_fragment(
        k2["trend"], "up", {"value": "10", "sparkline": {"enabled": False}}
    )
    check("disabled sparkline renders empty string", svg_off == "")

    # 1f. KpiDialog 3-tab structure + merged KPI Text controls + clean style reset
    dlg = KpiDialog(df, existing=None, calculation_data=ds)
    check("KpiDialog has 3 tabs (Data & Metric, Trend & Sparkline, Card Appearance)",
          dlg.tabs.count() == 3)
    res_untouched = dlg.result_kpi()
    check("Untouched KpiDialog omits 'style' override", "style" not in res_untouched)
    dlg.sp_val_size.setValue(40)
    dlg.cb_label_upper.setCurrentIndex(1)
    dlg.chk_spark_invert.setChecked(True)
    dlg.cb_spark_type.setCurrentIndex(2)  # Column Bars
    res_styled = dlg.result_kpi()
    check("Touched KpiDialog captures merged KPI Text controls (val_size, label_upper)",
          res_styled.get("style", {}).get("val_size") == 40
          and res_styled.get("style", {}).get("label_upper") is True)
    check("KpiDialog captures sparkline invert_polarity + column type",
          res_styled.get("sparkline", {}).get("invert_polarity") is True
          and res_styled.get("sparkline", {}).get("type") == "column")
    dlg._reset_style_override()
    check("KpiDialog Reset clears per-KPI style override", "style" not in dlg.result_kpi())

    # 1g. DashboardPage KPI sidebar simplification & slot-shift geometry on delete
    bridge = _StubBridge({
        "df": df,
        "dataset": ds,
        "charts": [],
        "kpis": [k1, k2],
        "slicers": [{"uid": "s0", "column": "category", "widget_kind": "dropdown", "scope": "report"}],
        "grid_cols_n": 2,
        "tile_geometry": {
            "0": {"x": 0.0, "y": 40.0, "w": 0.8, "h": 140.0},
            "1": {"x": 1.0, "y": 40.0, "w": 1.2, "h": 190.0},
            "slicer:0": {"x": 0.0, "y": 240.0, "w": 0.6, "h": 64.0},
        },
    })
    page = _make_ready_dashboard(bridge)
    check("Sidebar keeps + Add KPI and + Add Slicer buttons",
          hasattr(page, "btn_add_kpi") and hasattr(page, "btn_add_slicer"))
    check("Sidebar removed Selected KPI selector & KPI Text section",
          not hasattr(page, "cb_kpi_select") and not hasattr(page, "sp_kpi_val_size")
          and "ex_kpi_text_color" not in page._color_swatches)
    page._on_remove_kpi(0)
    geom_after = bridge.get("tile_geometry", {})
    check("Deleting KPI 0 shifts KPI 1 geometry into slot '0' (w=1.2, h=190) and drops tail '1'",
          geom_after.get("0", {}).get("h") == 190.0 and "1" not in geom_after,
          f"geom_after={geom_after}")
    check("Deleting KPI 0 leaves slicer:0 untouched at h=64",
          geom_after.get("slicer:0", {}).get("h") == 64.0)


# ---------------------------------------------------------------------------
# 2. Slicer Dialog, Search Slicer, Compact 56px Geometry & Cascading Slicers
# ---------------------------------------------------------------------------
def test_slicer_and_search_fixes() -> None:
    print("\n[2] 2_slicer.png: SlicerDialog visibility, search slicer, compact height & cascading")
    from modules import canvas_geometry
    from services import export_service, filter_service
    from services.polars_engine import PolarsDataset
    from desktop.widgets.slicer_dialog import SlicerDialog
    from desktop.workers import ReportInputsWorker

    df = pd.DataFrame({
        "state": ["NY", "NY", "NY", "TX", "TX", "CA"],
        "city": ["NYC", "Albany", "NYC", "Austin", "Dallas", "LA"],
        "category": ["grocery_pos", "grocery_net", "travel", "gas_transport", "grocery_pos", "luxury"],
        "amt": [10.0, 20.0, 300.0, 15.0, 25.0, 500.0],
    })
    ds = PolarsDataset.from_pandas(df)

    # 2a. SlicerDialog conditional row visibility + Card Appearance tab
    dlg = SlicerDialog(df, charts=[("c1", "Sales Chart", {})], existing={
        "uid": "s_cat", "column": "category", "widget_kind": "list", "scope": "report",
    })
    check("SlicerDialog has 2 tabs (Filter Setup, Card Appearance)", dlg.tabs.count() == 2)
    check("SlicerDialog hides Chart row when scope is 'Whole report'", dlg._row_target.isHidden())
    check("SlicerDialog hides Top N & Keep rows when widget is 'list'",
          dlg._row_topn.isHidden() and dlg._row_least.isHidden())
    dlg.cb_scope.setCurrentText("One chart")
    dlg.cb_target.setCurrentIndex(1)
    check("SlicerDialog shows Chart row when scope switches to 'One chart'",
          not dlg._row_target.isHidden())
    dlg.cb_column.setCurrentText("amt")
    dlg.cb_widget.setCurrentText("top_n")
    check("SlicerDialog shows Top N & Keep rows when widget switches to 'top_n'",
          not dlg._row_topn.isHidden() and not dlg._row_least.isHidden())
    dlg.sp_radius.setValue(16)
    dlg.sp_label_size.setValue(15)
    dlg.sp_value_size.setValue(14)
    res_slicer = dlg.result_slicer()
    check("SlicerDialog captures border_radius, label_size, value_size in slicer['style']",
          res_slicer.get("style") == {"border_radius": 16, "label_size": 15, "value_size": 14},
          f"got {res_slicer.get('style')}")

    # 2b. Polars filter_service search slicer: substring, regex, numeric >, numeric a..b
    pl_small = pl.from_pandas(df)
    sub_df = filter_service.apply_specs(pl_small, [{"kind": "search", "column": "category", "value": "groc"}])
    check("Polars search slicer substring 'groc' matches 3 rows", len(sub_df) == 3)
    rx_df = filter_service.apply_specs(pl_small, [{"kind": "search", "column": "category", "value": "/^(travel|luxury)$/i"}])
    check("Polars search slicer regex '/^(travel|luxury)$/i' matches 2 rows", len(rx_df) == 2)
    gt_df = filter_service.apply_specs(pl_small, [{"kind": "search", "column": "amt", "value": ">100"}])
    check("Polars search slicer numeric '>100' matches 2 rows", len(gt_df) == 2)
    rng_df = filter_service.apply_specs(pl_small, [{"kind": "search", "column": "amt", "value": "12..28"}])
    check("Polars search slicer range '12..28' matches 3 rows", len(rng_df) == 3)

    # 2c. ReportInputsWorker populates distinct autocomplete options for 'search' slicers + <datalist>
    from services import slicer_service
    search_slicer = slicer_service.make_slicer(
        column="category", widget_kind="search", scope="report", label="Category Search",
    )
    search_slicer["uid"] = "s_search_cat"
    snap = {
        "df": df, "dataset": ds, "charts": [], "all_charts": [],
        "kpis": [], "slicers": [search_slicer], "theme": "dark", "style": {},
    }
    worker = ReportInputsWorker(1, snap)
    captured = {}
    worker.ready.connect(lambda _tok, payload: captured.update(payload))
    worker.run()
    slicer_vals = captured.get("slicer_values") or {}
    check("ReportInputsWorker populates distinct values for 'search' slicer",
          len(slicer_vals.get("0", [])) == 5, f"got {slicer_vals}")
    slicer_html, _ = export_service.build_export_report(
        [], "Test", export_service.export_defaults_for("dark"),
        slicers=[search_slicer], slicer_values=slicer_vals, editor=True,
    )
    check("Rendered search slicer HTML includes <datalist> wired via list= and data-ly-uid=",
          '<datalist id="ly-dl-s_search_cat" data-ly-uid="s_search_cat">' in slicer_html
          and 'list="ly-dl-s_search_cat"' in slicer_html)

    # 2d. Slicer compact geometry (56px min height) & preserving card sizes on slicer add/remove
    check("SLICER_MIN_H is 56.0", canvas_geometry.SLICER_MIN_H == 56.0)
    bridge = _StubBridge({
        "df": df, "dataset": ds,
        "charts": [("c1", "Chart 1", {"spec": {"kind": "bar", "x": "state", "y": "amt"}})],
        "kpis": [{"uid": "k0", "name": "Total", "value": "870"}],
        "slicers": [
            {"uid": "s0", "column": "state", "widget_kind": "dropdown", "scope": "report"},
            {"uid": "s1", "column": "city", "widget_kind": "search", "scope": "report"},
        ],
        "grid_cols_n": 2,
        "tile_geometry": {
            "__title__": {"x": 0.0, "y": 0.0, "w": 2.0, "h": 36.0},
            "slicer:0": {"x": 0.0, "y": 50.0, "w": 0.8, "h": 62.0},
            "slicer:1": {"x": 1.0, "y": 50.0, "w": 0.8, "h": 68.0},
            "0": {"x": 0.0, "y": 130.0, "w": 0.7, "h": 135.0},
            "c1": {"x": 0.8, "y": 130.0, "w": 1.2, "h": 410.0},
        },
    })
    page = _make_ready_dashboard(bridge)
    c_map, k_map = page._current_geometry(bridge.get("charts"), bridge.get("kpis"), 2)
    check("Compact 62px dropdown slicer height is NOT inflated to 120px",
          page._slicer_geom.get("0", {}).get("h") == 62.0,
          f"got {page._slicer_geom.get('0')}")
    check("Compact 36px title card height is NOT inflated to 120px",
          c_map.get("__title__", {}).get("h") == 36.0,
          f"got {c_map.get('__title__')}")
    page._on_remove_slicer(0)
    g_after = bridge.get("tile_geometry", {})
    check("Removing slicer 0 shifts slicer 1 (h=68) to slicer:0 and preserves chart c1 (h=410) & KPI 0 (h=135)",
          g_after.get("slicer:0", {}).get("h") == 68.0
          and "slicer:1" not in g_after
          and g_after.get("c1", {}).get("h") == 410.0
          and g_after.get("0", {}).get("h") == 135.0,
          f"g_after={g_after}")


# ---------------------------------------------------------------------------
# 3. 555,719-Row fraudTest Live Chart Sync, Delete & Column Streaming Benchmark
# ---------------------------------------------------------------------------
def test_555k_canvas_lag_benchmark() -> None:
    print("\n[3] 3_canvas_card_lag.png & 4_canvas_lag.png: 555,719-row fraudTest live sync benchmark")
    from modules import report_data
    from services.polars_engine import PolarsDataset

    n_rows = 555_719
    rng = np.random.default_rng(42)
    categories = np.array([
        "gas_transport", "grocery_pos", "home", "shopping_pos", "kids_pets",
        "shopping_net", "entertainment", "personal_care", "food_dining",
        "health_fitness", "misc_pos", "misc_net", "grocery_net", "travel",
    ])
    states = np.array(["TX", "NY", "PA", "CA", "OH", "MI", "IL", "FL", "AL", "MO"])
    cities = np.array(["Houston", "NYC", "Philly", "LA", "Columbus", "Detroit", "Chicago", "Miami", "Mobile", "StLouis"])
    genders = np.array(["F", "M"])

    t_gen0 = time.perf_counter()
    pl_df = pl.DataFrame({
        "unnamed_0": np.arange(n_rows, dtype=np.int64),
        "trans_date_trans_time": np.where(
            rng.integers(0, 2, size=n_rows) == 0,
            "2020-06-21 12:14:25",
            "2020-11-15 08:45:10",
        ),
        "cc_num": rng.integers(10**15, 9 * 10**15, size=n_rows, dtype=np.int64),
        "category": categories[rng.integers(0, len(categories), size=n_rows)],
        "amt": np.round(rng.exponential(scale=68.0, size=n_rows), 2),
        "gender": genders[rng.integers(0, 2, size=n_rows)],
        "city": cities[rng.integers(0, len(cities), size=n_rows)],
        "state": states[rng.integers(0, len(states), size=n_rows)],
        "zip": rng.integers(10000, 99999, size=n_rows, dtype=np.int32),
        "lat": rng.uniform(25.0, 48.0, size=n_rows),
        "long": rng.uniform(-122.0, -71.0, size=n_rows),
        "city_pop": rng.integers(500, 2_500_000, size=n_rows, dtype=np.int32),
        "unix_time": rng.integers(1_592_700_000, 1_609_459_000, size=n_rows, dtype=np.int64),
        "is_fraud": (rng.random(n_rows) < 0.004).astype(np.int8),
    })
    ds = PolarsDataset.from_polars(pl_df, source="fraudTest.csv")
    df_pd = pl_df.to_pandas()
    gen_ms = (time.perf_counter() - t_gen0) * 1000.0
    print(f"  INFO  Synthesized {n_rows:,}-row fraudTest dataset in {gen_ms:.1f} ms")

    from modules.chart_model import make_chart_model
    r1 = {"uid": "chart_cat", "chart_type": "bar", "config": {"x": "category", "y": "amt", "agg": "sum"}}
    r2 = {"uid": "chart_fraud", "chart_type": "bar", "config": {"x": "state", "y": "is_fraud", "agg": "sum"}}
    c1_entry = make_chart_model(
        uid="chart_cat", chart_type="bar", title="Spend by Category",
        data={
            "dimensions": [{"id": "x", "values": ["gas_transport", "grocery_pos", "travel"]}],
            "series": [{"id": "s0", "name": "amt", "values": [12000.0, 18500.0, 4200.0]}],
        },
        recipe=r1,
    )
    c2_entry = make_chart_model(
        uid="chart_fraud", chart_type="bar", title="Fraud by State",
        data={
            "dimensions": [{"id": "x", "values": ["TX", "NY", "CA"]}],
            "series": [{"id": "s0", "name": "is_fraud", "values": [240.0, 190.0, 210.0]}],
        },
        recipe=r2,
    )

    # 3a. Vectorized initial payload build on 555,719 rows
    t0 = time.perf_counter()
    init_payload = report_data.build_report_payload_polars(ds, {"chart_cat": r1}, [], [])
    init_ms = (time.perf_counter() - t0) * 1000.0
    check("Vectorized 555,719-row build_report_payload preserves exact row count & columns",
          init_payload is not None
          and init_payload["total_rows"] == n_rows
          and set(init_payload["columns"]) == {"category", "amt"},
          f"{init_ms:.1f} ms")
    check("Vectorized 555,719-row 2-column payload builds under 1,000 ms", init_ms < 1000.0, f"{init_ms:.1f} ms")

    # 3b. Incremental column payload build for newly referenced columns ('state', 'is_fraud')
    t1 = time.perf_counter()
    inc_payload = report_data.build_columns_payload(df_pd, ds, ["state", "is_fraud"])
    inc_ms = (time.perf_counter() - t1) * 1000.0
    check("Incremental build_columns_payload returns canonical schema for 555,719 rows",
          inc_payload is not None
          and inc_payload["columns"] == ["state", "is_fraud"]
          and len(inc_payload["rows"]) == 2
          and len(inc_payload["rows"][0]) == n_rows
          and inc_payload["total_rows"] == n_rows,
          f"{inc_ms:.1f} ms")
    check("Incremental 2-column payload on 555,719 rows builds under 600 ms", inc_ms < 600.0, f"{inc_ms:.1f} ms")

    # 3c. Live DashboardPage chart ADD / EDIT / DELETE without full-canvas worker lag!
    c1_tuple = ("chart_cat", "Spend by Category", c1_entry)
    bridge = _StubBridge({
        "df": df_pd,
        "dataset": ds,
        "charts": [c1_tuple],
        "chart_recipes": {"chart_cat": r1},
        "kpis": [],
        "slicers": [],
        "grid_cols_n": 2,
        "tile_geometry": {"chart_cat": {"x": 0.0, "y": 40.0, "w": 1.0, "h": 340.0}},
    })
    page = _make_ready_dashboard(bridge)
    page.show()  # make page visible so _on_charts_changed runs live path immediately
    page._rendered_uids = ["chart_cat"]
    page._last_board_context = page._board_shell_context()
    state_d = page._export_style_dict()
    page._rendered_fig_sigs = {"chart_cat": page._chart_sig(c1_tuple, state_d)}
    page._rendered_payload_cols = {"category", "amt"}
    page.report_canvas.js_calls.clear()

    # Prevent background QThread from outliving test while still verifying column request
    streamed_cols: list[str] = []
    page._ensure_payload_columns_async = lambda cols: streamed_cols.extend(cols)  # type: ignore[method-assign]

    # ADD second chart referencing NEW columns ('state', 'is_fraud')
    bridge._state["chart_recipes"] = {"chart_cat": r1, "chart_fraud": r2}
    t_add0 = time.perf_counter()
    bridge.set("charts", [
        c1_tuple,
        ("chart_fraud", "Fraud by State", c2_entry),
    ])
    add_ms = (time.perf_counter() - t_add0) * 1000.0
    check("Live chart ADD on 555k dataset completes in < 50 ms without spawning full report workers",
          add_ms < 50.0
          and getattr(page, "_inputs_worker", None) is None
          and getattr(page, "_preview_worker", None) is None
          and page.report_canvas.set_report_calls == 0,
          f"{add_ms:.2f} ms")
    check("Live chart ADD injects chart_fraud into DOM immediately and queues missing columns asynchronously",
          any("chart_fraud" in js for js in page.report_canvas.js_calls)
          and set(streamed_cols) == {"state", "is_fraud"},
          f"streamed_cols={streamed_cols}")

    # EDIT existing chart title/model in Analysis -> syncs in-place via update_charts_js
    page.report_canvas.js_calls.clear()
    c2_edited = make_chart_model(
        uid="chart_fraud", chart_type="bar", title="Fraud by State (Top 3)",
        data={
            "dimensions": [{"id": "x", "values": ["TX", "NY", "CA"]}],
            "series": [{"id": "s0", "name": "is_fraud", "values": [280.0, 200.0, 215.0]}],
        },
        recipe=r2,
    )
    t_edit0 = time.perf_counter()
    bridge.set("charts", [
        c1_tuple,
        ("chart_fraud", "Fraud by State (Top 3)", c2_edited),
    ])
    edit_ms = (time.perf_counter() - t_edit0) * 1000.0
    check("Live chart EDIT on 555k dataset updates in-place in < 50 ms without full reload",
          edit_ms < 50.0 and getattr(page, "_inputs_worker", None) is None and page.report_canvas.set_report_calls == 0
          and any("Fraud by State (Top 3)" in js for js in page.report_canvas.js_calls),
          f"{edit_ms:.2f} ms")

    # DELETE chart -> removes tile in-place via __lytrizeRemoveChart in < 25 ms
    page.report_canvas.js_calls.clear()
    t_del0 = time.perf_counter()
    bridge.set("charts", [c1_tuple])
    del_ms = (time.perf_counter() - t_del0) * 1000.0
    check("Live chart DELETE on 555k dataset removes card in < 25 ms without full canvas reload",
          del_ms < 25.0 and getattr(page, "_inputs_worker", None) is None and page.report_canvas.set_report_calls == 0
          and any("__lytrizeRemoveChart" in js and "chart_fraud" in js for js in page.report_canvas.js_calls),
          f"{del_ms:.2f} ms")
    check("Live chart DELETE cleans up deleted chart's tile_geometry while keeping remaining chart_cat",
          "chart_fraud" not in bridge.get("tile_geometry", {})
          and "chart_cat" in bridge.get("tile_geometry", {}))


def main() -> None:
    app = QApplication.instance() or QApplication([])
    test_kpi_fixes()
    test_slicer_and_search_fixes()
    test_555k_canvas_lag_benchmark()

    print("\n" + "=" * 72)
    print(f"Batch 5 Suite: {len(PASS)} PASSED | {len(FAIL)} FAILED")
    if FAIL:
        for f in FAIL:
            print(f"  FAIL: {f}")
        sys.exit(1)
    print("ALL BATCH 5 TESTS & 555K BENCHMARKS PASSED!")


if __name__ == "__main__":
    main()
