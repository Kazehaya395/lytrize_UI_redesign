"""Regression tests for Round 141: Option 1 Add-as-New-Table vs Replace on Import & Database."""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))


class _FakeFrame:
    """Minimal Polars-like DataFrame stub for headless sandbox verification."""

    def __init__(self, columns: list[str], rows: int = 3):
        self.columns = list(columns)
        self.height = rows
        self.width = len(columns)
        self.shape = (rows, len(columns))
        self.schema = {c: "Utf8" for c in columns}

    def __len__(self) -> int:
        return self.height


class TestImportAddTableR141(unittest.TestCase):
    """Validate backend session-model append helper and UploadPage UI/wiring."""

    def test_unique_table_name_handles_collisions_and_sanitization(self) -> None:
        from services.derived_table_service import unique_table_name

        self.assertEqual(unique_table_name([], "sales-2026.csv"), "sales_2026_csv")
        self.assertEqual(unique_table_name(["sales"], "sales"), "sales_2")
        self.assertEqual(unique_table_name(["Sales", "sales_2"], "sales"), "sales_3")
        self.assertEqual(unique_table_name(["  "], "   "), "Table")

    def test_append_promotes_single_table_and_preserves_metrics_and_metadata(self) -> None:
        from services.derived_table_service import append_table_to_session_model
        from services.semantic_model import MetricSpec, SemanticCatalog

        df_sales = _FakeFrame(["order_id", "amount"], rows=10)
        df_targets = _FakeFrame(["region", "target"], rows=4)

        cat = SemanticCatalog()
        cat.add_metric(MetricSpec(name="Total Sales", formula="SUM(amount)"))

        model, added_name, promoted = append_table_to_session_model(
            existing_model=None,
            existing_df=df_sales,
            existing_table_name="sales",
            existing_source_path="/tmp/sales.csv",
            existing_cloud_ref={"provider": "gdrive", "file_id": "abc123"},
            existing_semantic_catalog=cat,
            new_df=df_targets,
            new_table_name="targets",
            new_source_path="/tmp/targets.csv",
        )

        self.assertTrue(promoted)
        self.assertEqual(added_name, "targets")
        self.assertEqual(list(model.tables.keys()), ["sales", "targets"])
        self.assertEqual(model.default_table, "sales")
        self.assertEqual(model.tables["sales"].source_path, "/tmp/sales.csv")
        self.assertEqual(model.tables["sales"].cloud_ref, {"provider": "gdrive", "file_id": "abc123"})
        self.assertEqual(model.tables["targets"].source_path, "/tmp/targets.csv")
        self.assertIs(model.get_frame("sales"), df_sales)
        self.assertIs(model.get_frame("targets"), df_targets)
        # Single-table metrics carried over into promoted model catalog
        metric_names = [m.name for m in model.semantic_catalog.list_metrics()]
        self.assertIn("Total Sales", metric_names)

    def test_append_to_existing_model_preserves_tables_and_disambiguates_name(self) -> None:
        from services.derived_table_service import append_table_to_session_model
        from services.relationship_model import Relationship, RelationshipModel

        model = RelationshipModel()
        df_a = _FakeFrame(["id", "val"], rows=5)
        df_b = _FakeFrame(["id", "label"], rows=3)
        df_c = _FakeFrame(["id", "extra"], rows=7)
        model.add_table("orders", df_a, role="fact")
        model.add_table("customers", df_b, role="dim")
        model.add_relationship(
            Relationship(
                from_table="orders",
                from_col="id",
                to_table="customers",
                to_col="id",
            )
        )

        updated, added_name, promoted = append_table_to_session_model(
            existing_model=model,
            existing_df=df_a,
            new_df=df_c,
            new_table_name="orders",
            new_source_path="/tmp/orders_extra.csv",
        )

        self.assertFalse(promoted)
        self.assertIs(updated, model)
        self.assertEqual(added_name, "orders_2")
        self.assertEqual(list(updated.tables.keys()), ["orders", "customers", "orders_2"])
        self.assertEqual(len(updated.relationships), 1)
        self.assertIs(updated.get_frame("orders_2"), df_c)

    def test_append_rejects_empty_session(self) -> None:
        from services.derived_table_service import append_table_to_session_model

        with self.assertRaises(ValueError):
            append_table_to_session_model(
                existing_model=None,
                existing_df=None,
                new_df=_FakeFrame(["a"]),
                new_table_name="new_tbl",
            )

    def test_upload_page_import_and_db_wire_add_or_replace_safely(self) -> None:
        src = (ROOT / "desktop" / "pages" / "upload_page.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        methods = {
            node.name: ast.get_source_segment(src, node) or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
        }

        for required in (
            "_has_loaded_data",
            "_choose_import_mode",
            "_append_loaded_table",
            "_on_import",
            "_start_file_import",
            "_on_import_finished",
            "_on_import_failed",
            "_on_db_import",
            "_on_db_loaded",
            "_on_db_failed",
        ):
            self.assertIn(required, methods, f"Missing method {required} in upload_page.py")

        choose_src = methods["_choose_import_mode"]
        self.assertIn("Add as New Table", choose_src)
        self.assertIn("Replace Current Data", choose_src)
        self.assertIn("QMessageBox.Cancel", choose_src)
        self.assertIn('return "append"', choose_src)
        self.assertIn('return "replace"', choose_src)

        self.assertIn("_choose_import_mode(", methods["_on_import"])
        self.assertIn("_choose_import_mode(", methods["_on_db_import"])

        # polars_ready must only clobber bridge._polars_dataset in replace mode
        self.assertIn('if self._pending_import_mode == "replace":', methods["_start_file_import"])
        self.assertIn('if mode == "replace":', methods["_on_db_import"])

        # Finished handlers must route append to _append_loaded_table before set_data_model(None)
        imp_fin = methods["_on_import_finished"]
        self.assertLess(imp_fin.index("_append_loaded_table("), imp_fin.index("set_data_model(None)"))
        db_fin = methods["_on_db_loaded"]
        self.assertLess(db_fin.index("_append_loaded_table("), db_fin.index("set_data_model(None)"))

        # Failure handlers must reset _pending_import_mode
        self.assertIn('self._pending_import_mode = "replace"', methods["_on_import_failed"])
        self.assertIn('self._pending_import_mode = "replace"', methods["_on_db_failed"])

        # Append handler must sync model bar and never clear charts
        app_src = methods["_append_loaded_table"]
        self.assertIn("append_table_to_session_model(", app_src)
        self.assertIn("self._sync_model_bar(model)", app_src)
        self.assertIn("switch_table_pipeline(", app_src)
        self.assertNotIn("clear_charts(", app_src)


if __name__ == "__main__":
    unittest.main()
