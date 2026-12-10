"""Headless verification suite for Relationship Model (Star Schema) — Phase 3.

Tests:
1. Persisting all model tables to content-addressed Parquets (`persist_all_tables`).
2. Portable `.lybackup` export & restore bundling ALL model table Parquets with
   SHA-256 verification and full round-trip recovery after wiping `datasets/`.
3. Per-table replacement validation (blocking missing relationship join keys).
4. In-place per-table dashboard refresh (`refresh_session_with_dataset(..., target_table=...)`)
   updating charts, multi-fact KPIs, and `model_json` while preserving sibling tables.

Run locally with:
    uv run python scripts/test_relationship_model_phase3.py
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import polars as pl  # noqa: E402

import modules.database as db_mod  # noqa: E402
from services.chart_service import charts_to_json, run_chart_recipe  # noqa: E402
from services import kpi_service as kpi_svc  # noqa: E402
from services.relationship_model import (  # noqa: E402
    ModelTable,
    Relationship,
    RelationshipModel,
)
from services.session_bundle import _bundle_dir, save_dataset  # noqa: E402
from services.session_refresh_service import (  # noqa: E402
    parse_session_model_tables,
    refresh_session_with_dataset,
    validate_model_table_replacement,
)
from desktop.pages.profile_page import _package_backup, _read_backup  # noqa: E402


def _make_model() -> RelationshipModel:
    sales = pl.DataFrame({
        "sale_id": [1, 2, 3, 4],
        "product_id": ["P1", "P2", "P1", "P2"],
        "region_id": ["R1", "R1", "R2", "R2"],
        "revenue": [100.0, 200.0, 150.0, 250.0],
    })
    targets = pl.DataFrame({
        "target_id": [1, 2],
        "region_id": ["R1", "R2"],
        "quarter": ["Q1", "Q1"],
        "target_rev": [400.0, 500.0],
    })
    products = pl.DataFrame({
        "product_id": ["P1", "P2"],
        "category": ["Hardware", "Software"],
    })
    regions = pl.DataFrame({
        "region_id": ["R1", "R2"],
        "region_name": ["North", "South"],
    })
    frames = {"Sales": sales, "Targets": targets, "Products": products, "Regions": regions}
    roles = {"Sales": "fact", "Targets": "fact", "Products": "dim", "Regions": "dim"}
    tables = {
        n: ModelTable(
            name=n,
            role=roles[n],
            rows=df.height,
            cols=df.width,
            columns=list(df.columns),
            dtypes={c: str(dt) for c, dt in df.schema.items()},
        )
        for n, df in frames.items()
    }
    rels = [
        Relationship(from_table="Sales", from_col="product_id", to_table="Products", to_col="product_id", cardinality="N:1"),
        Relationship(from_table="Sales", from_col="region_id", to_table="Regions", to_col="region_id", cardinality="N:1"),
        Relationship(from_table="Targets", from_col="region_id", to_table="Regions", to_col="region_id", cardinality="N:1"),
    ]
    return RelationshipModel(tables=tables, relationships=rels, default_table="Sales", frames=frames)


def run_all() -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="lytrize_phase3_test_"))
    orig_db_path = db_mod.DB_PATH
    try:
        db_mod.DB_PATH = str(tmp_dir / "lytrize_test.db")
        db_mod.init_db()
        user_id = db_mod.get_or_create_guest_user()

        # 1. Persist all model tables & save a multi-table session
        model = _make_model()
        saved_uris = model.persist_all_tables()
        assert len(saved_uris) == 4, f"Expected 4 persisted tables, got {saved_uris}"
        model_json = model.to_json()

        sales_af = model.build_analysis_frame("Sales")
        targets_af = model.build_analysis_frame("Targets")
        d_hash, d_uri = save_dataset(sales_af)

        c_sales_meta = {
            "base_table": "Sales",
            "include_lookup_dims": True,
            "analysis": "categorical",
            "config": {"x_col": "category", "y_col": "revenue", "agg": "sum"},
        }
        c_targets_meta = {
            "base_table": "Targets",
            "include_lookup_dims": True,
            "analysis": "categorical",
            "config": {"x_col": "region_name", "y_col": "target_rev", "agg": "sum"},
        }
        rebuilt_s = run_chart_recipe(c_sales_meta, sales_af)
        rebuilt_t = run_chart_recipe(c_targets_meta, targets_af)
        assert rebuilt_s and rebuilt_t

        charts = [
            ("c_sales", "Revenue by Category", rebuilt_s[2], "", "categorical", c_sales_meta),
            ("c_targets", "Target by Region", rebuilt_t[2], "", "categorical", c_targets_meta),
        ]
        k_sales = kpi_svc.build_kpi(sales_af, kind="aggregate", column="revenue", agg="sum", label="Total Sales")
        k_sales.setdefault("_recipe", {})["base_table"] = "Sales"
        k_targets = kpi_svc.build_kpi(targets_af, kind="aggregate", column="target_rev", agg="sum", label="Total Target")
        k_targets.setdefault("_recipe", {})["base_table"] = "Targets"

        sid = db_mod.save_session_db(
            user_id=user_id,
            session_name="Star Schema Sales & Targets",
            file_name="Sales_model.parquet",
            rows=sales_af.height,
            cols=sales_af.width,
            analysis_types=["categorical"],
            charts_json=charts_to_json(charts),
            kpis_json=json.dumps([k_sales, k_targets]),
            dataset_uri=d_uri,
            dataset_hash=d_hash,
            model_json=model_json,
        )
        assert sid > 0

        # 2. Export to .lybackup, wipe datasets/, and restore
        sessions = db_mod.export_sessions_to_dict(user_id, "guest")
        backup_path = tmp_dir / "star_schema_backup.lybackup"
        missing = _package_backup(backup_path, sessions)
        assert not missing, f"Unexpected missing datasets in backup: {missing}"

        with zipfile.ZipFile(backup_path, "r") as zf:
            members = [n for n in zf.namelist() if n.startswith("datasets/")]
            assert len(members) >= 4, f"Expected all 4 model table parquets in zip, got {members}"

        # Wipe local datasets/ dir completely and restore from .lybackup
        bdir = _bundle_dir()
        shutil.rmtree(bdir)
        bdir.mkdir(parents=True, exist_ok=True)

        restored_sessions, warnings = _read_backup(backup_path)
        assert not warnings, f"Unexpected restore warnings: {warnings}"
        assert len(restored_sessions) == 1
        restored_model = RelationshipModel.from_json(restored_sessions[0]["model_json"])
        for tname in ("Sales", "Targets", "Products", "Regions"):
            df_loaded = restored_model.get_frame(tname)
            assert df_loaded is not None and df_loaded.height > 0, f"Failed to restore table {tname}"
        print("[PASS] test_lybackup_multi_table_roundtrip")

        # 3. Validate broken replacement missing a join key
        meta = db_mod.get_session_meta(sid, user_id)
        tbl_list = parse_session_model_tables(meta)
        assert len(tbl_list) == 4
        broken_sales = pl.DataFrame({"sale_id": [1], "product_id": ["P1"], "revenue": [500.0]})
        bad_val = validate_model_table_replacement(broken_sales, meta, "Sales")
        assert not bad_val["ok"], "Expected missing join key 'region_id' to fail validation"
        assert any("region_id" in e for e in bad_val["blocking_errors"])
        print("[PASS] test_model_table_validation_blocks_missing_key")

        # 4. Per-table refresh on Sales (new rows, sum = 1,000.0; Targets stays 900.0)
        sales_v2 = pl.DataFrame({
            "sale_id": [1, 2, 3, 4, 5],
            "product_id": ["P1", "P2", "P1", "P2", "P1"],
            "region_id": ["R1", "R1", "R2", "R2", "R1"],
            "revenue": [200.0, 200.0, 200.0, 200.0, 200.0],
        })
        res = refresh_session_with_dataset(
            user_id=user_id,
            session_id=sid,
            new_df=sales_v2,
            new_file_name="Sales_v2.csv",
            target_table="Sales",
        )
        assert res["ok"] is True
        assert res["target_table"] == "Sales"
        assert res["new_rows"] == 5
        assert res["charts_refreshed"] == 2
        assert res["kpis_refreshed"] == 2

        updated_meta = db_mod.get_session_meta(sid, user_id)
        updated_kpis = json.loads(updated_meta["kpis_json"])
        assert "1,000" in str(updated_kpis[0]["value"]) or "1000" in str(updated_kpis[0]["value"]), (
            f"Expected updated Sales KPI = 1,000, got {updated_kpis[0]['value']}"
        )
        assert "900" in str(updated_kpis[1]["value"]), (
            f"Expected Targets KPI unchanged at 900, got {updated_kpis[1]['value']}"
        )
        updated_model = RelationshipModel.from_json(updated_meta["model_json"])
        assert updated_model.tables["Sales"].rows == 5
        assert updated_model.tables["Targets"].rows == 2
        print("[PASS] test_per_table_model_refresh_preserves_siblings")

        print("\nALL PHASE 3 RELATIONSHIP MODEL TESTS PASSED.")
    finally:
        db_mod.DB_PATH = orig_db_path
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    run_all()
