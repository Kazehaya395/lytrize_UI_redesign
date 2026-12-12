"""scripts/test_relationship_model.py -- Headless tests for Phase 1 Relationship Model.

Run locally with:
    uv run python scripts/test_relationship_model.py

Verifies:
  1. Multi-fact Star Schema (Sales + Targets sharing conformed Products & Regions)
  2. Cross-table filter pushdown via semi-join & inner-join (zero double-counting)
  3. Mixed-grain fan-out protection (Orders header + Order_Items line items)
  4. Auto-detection of Fact/Dim roles, join keys, cardinality, and M:N fan-out warning
  5. build_model_from_sources (CSV + Parquet), model_json persistence, SQLite & backup round-trip
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

import polars as pl  # noqa: E402


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="lytrize_relmodel_test_") as tmp:
        tmp_dir = Path(tmp)
        db_file = tmp_dir / "lytrize_rel_test.db"
        os.environ["LYTRIZE_DB_PATH"] = str(db_file)
        from modules import database as db_mod
        db_mod.DB_PATH = str(db_file)

        from services.database_service import (
            export_sessions_to_dict,
            get_or_create_guest_user,
            get_session_meta,
            import_sessions_from_dict,
            init_db,
            save_session_db,
        )
        from services.relationship_model import (
            Relationship,
            RelationshipModel,
            auto_detect_relationships,
            build_model_from_sources,
        )

        init_db()
        user_id = get_or_create_guest_user()["id"]

        # ------------------------------------------------------------------
        # Test 1: Multi-Fact Star Schema (Sales + Targets sharing Products & Regions)
        # ------------------------------------------------------------------
        products = pl.DataFrame({
            "product_id": [1, 2, 3],
            "category": ["Laptops", "Phones", "Audio"],
            "brand": ["Apex", "Nova", "Apex"],
        })
        regions = pl.DataFrame({
            "region_id": [10, 20],
            "region_name": ["North", "South"],
        })
        sales = pl.DataFrame({
            "sale_id": [101, 102, 103, 104, 105],
            "product_id": [1, 2, 1, 3, 2],
            "region_id": [10, 10, 20, 10, 20],
            "revenue": [1000.0, 500.0, 1200.0, 300.0, 600.0],
        })
        targets = pl.DataFrame({
            "target_id": [1, 2, 3, 4],
            "product_id": [1, 2, 1, 3],
            "region_id": [10, 10, 20, 20],
            "target_rev": [900.0, 700.0, 1100.0, 400.0],
        })

        model = RelationshipModel(default_table="Sales")
        model.add_table("Sales", sales, role="fact")
        model.add_table("Targets", targets, role="fact")
        model.add_table("Products", products, role="dim")
        model.add_table("Regions", regions, role="dim")
        model.add_relationship(Relationship("Sales", "product_id", "Products", "product_id", "N:1"))
        model.add_relationship(Relationship("Sales", "region_id", "Regions", "region_id", "N:1"))
        model.add_relationship(Relationship("Targets", "product_id", "Products", "product_id", "N:1"))
        model.add_relationship(Relationship("Targets", "region_id", "Regions", "region_id", "N:1"))

        val = model.validate_model()
        assert val["ok"], f"Validation failed: {val}"
        assert not val["warnings"], f"Unexpected warnings: {val['warnings']}"

        # Filter Regions.region_name == "North" and pull Products.category onto BOTH fact tables!
        north_filter = {"Regions": [{"kind": "in", "column": "region_name", "values": ["North"]}]}

        sales_q = model.resolve_query_frame(
            "Sales",
            required_columns={"Sales": ["revenue"], "Products": ["category"]},
            filters=north_filter,
        )
        assert sales_q.height == 3, f"Expected 3 North sales rows, got {sales_q.height}"
        assert abs(sales_q["revenue"].sum() - 1800.0) < 1e-6
        assert set(sales_q["category"].to_list()) == {"Laptops", "Phones", "Audio"}

        targets_q = model.resolve_query_frame(
            "Targets",
            required_columns={"Targets": ["target_rev"], "Products": ["category"]},
            filters=north_filter,
        )
        assert targets_q.height == 2, f"Expected 2 North target rows, got {targets_q.height}"
        assert abs(targets_q["target_rev"].sum() - 1600.0) < 1e-6
        print("[PASS] Test 1: Multi-fact Star Schema + cross-table semi-join filter pushdown")

        # ------------------------------------------------------------------
        # Test 2: Mixed-Grain Fan-Out Protection (Orders header + Order_Items)
        # ------------------------------------------------------------------
        orders = pl.DataFrame({
            "order_id": [1, 2],
            "shipping_cost": [25.0, 40.0],
        })
        order_items = pl.DataFrame({
            "item_id": [1, 2, 3, 4, 5, 6],
            "order_id": [1, 1, 1, 1, 1, 2],   # Order 1 has 5 line items!
            "sku": ["A", "B", "C", "D", "E", "A"],
        })
        m_grain = RelationshipModel(default_table="Orders")
        m_grain.add_table("Orders", orders, role="fact")
        m_grain.add_table("Order_Items", order_items, role="fact")
        m_grain.add_relationship(Relationship("Orders", "order_id", "Order_Items", "order_id", "1:N"))

        # Filter Orders to those containing sku == "A" (both order 1 and 2 match)
        # Shipping cost MUST stay 25 + 40 = 65 (NOT 5*25 + 40 = 165!)
        orders_q = m_grain.resolve_query_frame(
            "Orders",
            required_columns={"Orders": ["order_id", "shipping_cost"]},
            filters={"Order_Items": [{"kind": "in", "column": "sku", "values": ["A"]}]},
        )
        assert orders_q.height == 2, f"Fan-out detected! Got {orders_q.height} rows"
        assert abs(orders_q["shipping_cost"].sum() - 65.0) < 1e-6
        print("[PASS] Test 2: Mixed-grain fan-out prevented (shipping_cost exact at 65.0)")

        # ------------------------------------------------------------------
        # Test 3: Auto-detection of roles, keys, cardinality & M:N warning
        # ------------------------------------------------------------------
        auto_rels, auto_roles = auto_detect_relationships(
            {"Sales": sales, "Products": products, "Regions": regions, "Targets": targets},
            default_table="Sales",
        )
        assert auto_roles["Products"] == "dim" and auto_roles["Regions"] == "dim"
        assert auto_roles["Sales"] == "fact"
        assert len(auto_rels) >= 3, f"Expected >=3 detected links, got {len(auto_rels)}"
        diag_grain = m_grain.diagnose_relationship(m_grain.relationships[0])
        assert diag_grain.detected_cardinality == "1:N" and diag_grain.fanout_risk is True
        print("[PASS] Test 3: Auto-detect roles, keys, cardinality & fan-out risk diagnostics")

        # ------------------------------------------------------------------
        # Test 4: build_model_from_sources (CSV + Parquet) + SQLite & Backup round-trip
        # ------------------------------------------------------------------
        p_sales = tmp_dir / "Sales.csv"
        p_prods = tmp_dir / "Products.parquet"
        sales.write_csv(p_sales)
        products.write_parquet(p_prods)

        built_model, logs = build_model_from_sources(
            [p_sales, p_prods],
            [{"from_table": "Sales", "from_col": "product_id",
              "to_table": "Products", "to_col": "product_id", "cardinality": "N:1"}],
            default_table="Sales",
            roles={"Sales": "fact", "Products": "dim"},
            positions={"Sales": (20.0, 20.0), "Products": (320.0, 20.0)},
            persist=True,
        )
        assert built_model.tables["Sales"].dataset_uri
        assert built_model.tables["Products"].dataset_uri

        sid = save_session_db(
            user_id=user_id,
            session_name="Star Schema Session",
            file_name="Sales_model.parquet",
            rows=sales.height,
            cols=sales.width,
            analysis_types=[],
            charts_json="[]",
            dataset_uri=built_model.tables["Sales"].dataset_uri,
            dataset_hash=built_model.tables["Sales"].dataset_hash,
            model_json=built_model.to_json(),
        )
        meta = get_session_meta(sid, user_id)
        reloaded = RelationshipModel.from_json(meta["model_json"])
        assert reloaded is not None
        assert reloaded.default_table == "Sales"
        assert len(reloaded.relationships) == 1
        assert reloaded.tables["Products"].position == (320.0, 20.0)

        # Lazy load from disk Parquet URIs and query across tables!
        reloaded_q = reloaded.resolve_query_frame(
            "Sales",
            required_columns={"Sales": ["revenue"], "Products": ["brand"]},
            filters={"Products": [{"kind": "in", "column": "brand", "values": ["Apex"]}]},
        )
        assert abs(reloaded_q["revenue"].sum() - 2500.0) < 1e-6

        # Backup export/import round-trip preserves model_json
        exported = export_sessions_to_dict(user_id)
        assert exported and "Products" in (exported[0].get("model_json") or "")
        clone = dict(exported[0])
        clone["session_uuid"] = "rel-model-backup-uuid-01"
        clone["session_name"] = "Restored Star Schema"
        imp, upd, skip = import_sessions_from_dict(user_id, [clone])
        assert imp == 1 and not skip
        print("[PASS] Test 4: CSV+Parquet model build, SQLite persistence, lazy disk reload & backup round-trip")

        print("\nALL 4 PHASE-1 RELATIONSHIP MODEL TESTS PASSED.")


if __name__ == "__main__":
    main()
