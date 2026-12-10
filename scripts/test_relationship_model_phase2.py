"""Headless verification suite for Relationship Model (Star Schema) — Phase 2.

Tests multi-table grain analysis frames, cross-fact slicer pushdown across
conformed dimensions, multi-fact KPI recomputation, and cascading slicer
options without requiring a Qt display.

Run locally with:
    uv run python scripts/test_relationship_model_phase2.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import polars as pl  # noqa: E402

from services.relationship_model import (  # noqa: E402
    ModelTable,
    Relationship,
    RelationshipModel,
)
from services.slicer_service import make_slicer  # noqa: E402
from services.chart_service import run_chart_recipe  # noqa: E402
from services import kpi_service as kpi_svc  # noqa: E402


def _build_star_schema_model() -> RelationshipModel:
    """Two fact tables (Sales, Targets) sharing conformed dims (Products, Regions)."""
    sales = pl.DataFrame({
        "sale_id": [1, 2, 3, 4, 5, 6],
        "product_id": ["P1", "P2", "P1", "P3", "P2", "P3"],
        "region_id": ["R1", "R1", "R2", "R2", "R1", "R2"],
        "revenue": [100.0, 200.0, 150.0, 300.0, 250.0, 200.0],
    })
    targets = pl.DataFrame({
        "target_id": [1, 2, 3, 4],
        "region_id": ["R1", "R2", "R1", "R2"],
        "quarter": ["Q1", "Q1", "Q2", "Q2"],
        "target_rev": [400.0, 350.0, 450.0, 300.0],
    })
    products = pl.DataFrame({
        "product_id": ["P1", "P2", "P3"],
        "category": ["Hardware", "Software", "Services"],
    })
    regions = pl.DataFrame({
        "region_id": ["R1", "R2"],
        "region_name": ["North", "South"],
    })

    tables = {}
    frames = {"Sales": sales, "Targets": targets, "Products": products, "Regions": regions}
    roles = {"Sales": "fact", "Targets": "fact", "Products": "dim", "Regions": "dim"}
    for name, df in frames.items():
        tables[name] = ModelTable(
            name=name,
            role=roles[name],
            rows=df.height,
            cols=df.width,
            columns=list(df.columns),
            dtypes={c: str(dt) for c, dt in df.schema.items()},
        )

    rels = [
        Relationship(from_table="Sales", from_col="product_id", to_table="Products", to_col="product_id", cardinality="N:1"),
        Relationship(from_table="Sales", from_col="region_id", to_table="Regions", to_col="region_id", cardinality="N:1"),
        Relationship(from_table="Targets", from_col="region_id", to_table="Regions", to_col="region_id", cardinality="N:1"),
    ]
    return RelationshipModel(
        tables=tables,
        relationships=rels,
        default_table="Sales",
        frames=frames,
    )


def test_build_analysis_frame_zero_fanout() -> None:
    model = _build_star_schema_model()

    sales_af = model.build_analysis_frame("Sales", include_lookup_dims=True)
    assert sales_af.height == 6, f"Expected 6 Sales rows, got {sales_af.height}"
    assert "category" in sales_af.columns and "region_name" in sales_af.columns
    assert abs(float(sales_af["revenue"].sum()) - 1200.0) < 1e-6

    targets_af = model.build_analysis_frame("Targets", include_lookup_dims=True)
    assert targets_af.height == 4, f"Expected 4 Targets rows, got {targets_af.height}"
    assert "region_name" in targets_af.columns
    assert "category" not in targets_af.columns  # Products is not linked to Targets
    assert abs(float(targets_af["target_rev"].sum()) - 1500.0) < 1e-6
    print("[PASS] test_build_analysis_frame_zero_fanout")


def test_cross_fact_slicer_propagation_and_charts() -> None:
    model = _build_star_schema_model()

    meta_map = {
        "c_sales": {
            "base_table": "Sales",
            "include_lookup_dims": True,
            "analysis": "categorical",
            "config": {"x_col": "category", "y_col": "revenue", "agg": "sum"},
        },
        "c_targets": {
            "base_table": "Targets",
            "include_lookup_dims": True,
            "analysis": "categorical",
            "config": {"x_col": "quarter", "y_col": "target_rev", "agg": "sum"},
        },
    }

    slicer_north = make_slicer(
        "region_name",
        widget_kind="list",
        scope="report",
        values=["North"],
    )
    slicer_north["table"] = "Regions"

    frames = model.filter_frames_for_charts(
        meta_map, [slicer_north], ["c_sales", "c_targets"]
    )

    # North Sales: sale_id 1 (100), 2 (200), 5 (250) -> 3 rows, sum = 550
    assert frames["c_sales"].height == 3
    assert abs(float(frames["c_sales"]["revenue"].sum()) - 550.0) < 1e-6

    # North Targets: target_id 1 (400), 3 (450) -> 2 rows, sum = 850
    assert frames["c_targets"].height == 2
    assert abs(float(frames["c_targets"]["target_rev"].sum()) - 850.0) < 1e-6

    # Verify real chart recipes rebuild cleanly on both filtered frames
    rebuilt_sales = run_chart_recipe(meta_map["c_sales"], frames["c_sales"])
    rebuilt_targets = run_chart_recipe(meta_map["c_targets"], frames["c_targets"])
    assert rebuilt_sales is not None, "Sales chart recipe failed under star-schema slicer"
    assert rebuilt_targets is not None, "Targets chart recipe failed under star-schema slicer"
    print("[PASS] test_cross_fact_slicer_propagation_and_charts")


def test_chart_scoped_slicer_isolation() -> None:
    model = _build_star_schema_model()
    meta_map = {
        "c_sales": {"base_table": "Sales", "include_lookup_dims": True},
        "c_targets": {"base_table": "Targets", "include_lookup_dims": True},
    }
    chart_slicer = make_slicer(
        "region_name",
        widget_kind="list",
        scope="chart",
        target="c_sales",
        values=["South"],
    )
    frames = model.filter_frames_for_charts(
        meta_map, [chart_slicer], ["c_sales", "c_targets"]
    )
    # Only c_sales should be filtered to South (3 rows, sum = 650)
    assert frames["c_sales"].height == 3
    assert abs(float(frames["c_sales"]["revenue"].sum()) - 650.0) < 1e-6
    # c_targets must remain unfiltered (all 4 rows, sum = 1500)
    assert frames["c_targets"].height == 4
    assert abs(float(frames["c_targets"]["target_rev"].sum()) - 1500.0) < 1e-6
    print("[PASS] test_chart_scoped_slicer_isolation")


def test_multi_fact_kpi_recomputation() -> None:
    model = _build_star_schema_model()

    sales_kpi = kpi_svc.build_kpi(
        model.build_analysis_frame("Sales"),
        kind="aggregate",
        column="revenue",
        agg="sum",
        label="Total Revenue",
    )
    sales_kpi.setdefault("_recipe", {})["base_table"] = "Sales"

    target_kpi = kpi_svc.build_kpi(
        model.build_analysis_frame("Targets"),
        kind="aggregate",
        column="target_rev",
        agg="sum",
        label="Total Target",
    )
    target_kpi.setdefault("_recipe", {})["base_table"] = "Targets"

    slicer_north = make_slicer(
        "region_name", widget_kind="list", scope="report", values=["North"]
    )
    updated = model.recompute_kpis_for_model([sales_kpi, target_kpi], [slicer_north])
    assert len(updated) == 2
    assert "550" in str(updated[0].get("value")), f"Expected 550 in Sales KPI, got {updated[0].get('value')}"
    assert "850" in str(updated[1].get("value")), f"Expected 850 in Target KPI, got {updated[1].get('value')}"
    print("[PASS] test_multi_fact_kpi_recomputation")


def test_distinct_values_for_slicer() -> None:
    model = _build_star_schema_model()
    s_reg = make_slicer("region_name", widget_kind="list", scope="report")
    vals = model.distinct_values_for_slicer(s_reg)
    assert set(vals) == {"North", "South"}, f"Unexpected region options: {vals}"
    print("[PASS] test_distinct_values_for_slicer")


def test_direct_fact_to_fact_analysis_frame() -> None:
    """Directly linked FACT <-> FACT tables (like Fitbit daily/sleep/hourly) expose all linked columns with zero fan-out."""
    daily = pl.DataFrame({
        "Id": [1, 1, 2, 2],
        "ActivityDate": ["2016-04-12", "2016-04-13", "2016-04-12", "2016-04-13"],
        "TotalSteps": [10000, 12000, 5000, 6000],
        "Calories": [2000, 2200, 1500, 1600],
    })
    sleep = pl.DataFrame({
        "Id": [1, 1, 2],
        "ActivityDay": ["2016-04-12", "2016-04-13", "2016-04-12"],
        "TotalMinutesAsleep": [400.0, 440.0, 360.0],
    })
    hourly = pl.DataFrame({
        "Id": [1, 1, 2, 2],
        "ActivityHour": ["08:00", "09:00", "08:00", "09:00"],
        "Calories": [80.0, 120.0, 60.0, 100.0],
    })
    frames = {"daily_data": daily, "sleepday_data": sleep, "hourly_data": hourly}
    tables = {
        n: ModelTable(
            name=n, role="fact", rows=df.height, cols=df.width,
            columns=list(df.columns), dtypes={c: str(dt) for c, dt in df.schema.items()},
        )
        for n, df in frames.items()
    }
    rels = [
        Relationship(from_table="daily_data", from_col="Id", to_table="sleepday_data", to_col="Id", cardinality="M:N"),
        Relationship(from_table="daily_data", from_col="Id", to_table="hourly_data", to_col="Id", cardinality="M:N"),
    ]
    model = RelationshipModel(tables=tables, relationships=rels, default_table="daily_data", frames=frames)
    af = model.build_analysis_frame("daily_data", include_lookup_dims=True)
    assert af.height == 4, f"Expected zero fan-out (4 rows), got {af.height}"
    assert "TotalMinutesAsleep" in af.columns, f"Missing sleep column: {af.columns}"
    assert "hourly_data.Calories" in af.columns, f"Missing qualified hourly column: {af.columns}"
    # Verify per-Id mean aggregation for Id=1: mean(400, 440) = 420.0
    id1_sleep = af.filter(pl.col("Id") == 1)["TotalMinutesAsleep"].to_list()
    assert all(abs(v - 420.0) < 1e-6 for v in id1_sleep), f"Unexpected aggregated sleep: {id1_sleep}"
    print("[PASS] test_direct_fact_to_fact_analysis_frame")


if __name__ == "__main__":
    test_build_analysis_frame_zero_fanout()
    test_cross_fact_slicer_propagation_and_charts()
    test_chart_scoped_slicer_isolation()
    test_multi_fact_kpi_recomputation()
    test_distinct_values_for_slicer()
    test_direct_fact_to_fact_analysis_frame()
    print("\nALL PHASE 2 RELATIONSHIP MODEL TESTS PASSED.")
