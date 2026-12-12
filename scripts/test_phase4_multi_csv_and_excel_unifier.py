#!/usr/bin/env python3
"""Phase 4 verification & benchmark: multi-CSV union/join Composer (Polars + DuckDB),
CombineDatasetsDialog + DatasetComposeWorker + UploadPage wide-column cap, and
large multi-sheet XLSX ExcelLoaderPanel (Rust fastexcel + header-only join UI + async worker).
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "backend")):
    if p not in sys.path:
        sys.path.insert(0, p)

import pandas as pd
import polars as pl
from PySide6.QtWidgets import QApplication, QMessageBox

APP = QApplication.instance() or QApplication([])


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _wait_until(pred, timeout_ms: int = 15000) -> bool:
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        APP.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    APP.processEvents()
    return bool(pred())


def test_multi_csv_union_and_duckdb() -> None:
    from services.dataset_composer import compose_union, compose_union_duckdb

    with tempfile.TemporaryDirectory(prefix="ly_p4_union_") as td:
        tmp = Path(td)
        n = 20_000
        f_north = tmp / "sales_north.csv"
        f_south = tmp / "sales_south.csv"
        f_west = tmp / "sales_west.csv"

        pl.DataFrame({
            "order_id": list(range(n)),
            "revenue": [float(10 + (i % 50)) for i in range(n)],
            "dept": ["Ops"] * n,
        }).write_csv(f_north)

        # Reordered columns
        pl.DataFrame({
            "dept": ["Retail"] * n,
            "order_id": list(range(n, 2 * n)),
            "revenue": [float(20 + (i % 50)) for i in range(n)],
        }).write_csv(f_south)

        # Extra schema column unique to West
        pl.DataFrame({
            "order_id": list(range(2 * n, 3 * n)),
            "revenue": [float(30 + (i % 50)) for i in range(n)],
            "dept": ["Enterprise"] * n,
            "discount_code": ["VIP10"] * n,
        }).write_csv(f_west)

        t0 = time.perf_counter()
        res_pl = compose_union([f_north, f_south, f_west], source_column="source_dept")
        pl_ms = (time.perf_counter() - t0) * 1000.0
        assert_true(res_pl.df.height == 3 * n, f"Expected {3 * n} union rows, got {res_pl.df.height}")
        assert_true("discount_code" in res_pl.df.columns and "source_dept" in res_pl.df.columns,
                    f"Missing expected columns: {res_pl.df.columns}")
        assert_true(res_pl.df["discount_code"].null_count() == 2 * n,
                    "Extra column should be null-filled for non-west files")

        # Out-of-core DuckDB UNION ALL BY NAME streaming straight to Parquet
        pq_out = tmp / "combined.parquet"
        t1 = time.perf_counter()
        res_ddb = compose_union_duckdb(
            [f_north, f_south, f_west],
            source_column="source_dept",
            out_parquet=pq_out,
        )
        ddb_ms = (time.perf_counter() - t1) * 1000.0
        assert_true(pq_out.is_file() and res_ddb.df.height == 3 * n,
                    f"DuckDB union mismatch: {res_ddb.df.shape}")
        print(f"[PASS] multi-CSV union (60k rows): Polars={pl_ms:.1f}ms, DuckDB->Parquet={ddb_ms:.1f}ms")


def test_multi_csv_relational_join() -> None:
    from services.dataset_composer import compose_join, suggest_join_keys

    fk, dk = suggest_join_keys(["id", "customer_id", "amount"], ["region", "customer_id", "tier"])
    assert_true((fk, dk) == ("customer_id", "customer_id"), f"Bad key suggestion: {(fk, dk)}")

    with tempfile.TemporaryDirectory(prefix="ly_p4_join_") as td:
        tmp = Path(td)
        orders_csv = tmp / "orders.csv"
        cust_csv = tmp / "customers.csv"
        tier_csv = tmp / "tiers.csv"

        pl.DataFrame({
            "order_id": [1, 2, 3, 4],
            "cust_id": [101, 102, 103, 999],
            "tier": ["Gold", "Silver", "Gold", "Bronze"],
            "amount": [100.0, 50.0, 250.0, 10.0],
        }).write_csv(orders_csv)

        # Mismatched string key with spaces + duplicate cust_id 101 row
        pl.DataFrame({
            "cust_id": [" 101 ", "101", "102", "103"],
            "tier": ["Override", "Dup", "Silver", "Gold"],  # overlaps fact column "tier"
            "city": ["NYC", "NYC-Dup", "LA", "CHI"],
        }).write_csv(cust_csv)

        pl.DataFrame({
            "tier": ["Gold", "Silver"],
            "discount": [0.15, 0.05],
        }).write_csv(tier_csv)

        # Left join with dedupe + overlapping suffix
        res_left = compose_join(orders_csv, [
            {
                "dim_source": cust_csv,
                "dim_name": "cust",
                "fact_key": "cust_id",
                "dim_key": "cust_id",
                "join_type": "left",
                "cols_to_bring": ["city", "tier"],
                "dedupe_dim": True,
            },
            {
                "dim_source": tier_csv,
                "dim_name": "tiers",
                "fact_key": "tier",
                "dim_key": "tier",
                "join_type": "left",
                "cols_to_bring": ["discount"],
            },
        ])
        assert_true(res_left.df.height == 4, f"Expected 4 rows without fan-out, got {res_left.df.height}")
        assert_true("tier_cust" in res_left.df.columns and "discount" in res_left.df.columns,
                    f"Missing suffixed/joined cols: {res_left.df.columns}")

        # Anti join to find unmatched orders
        res_anti = compose_join(orders_csv, [{
            "dim_source": cust_csv,
            "dim_name": "cust",
            "fact_key": "cust_id",
            "dim_key": "cust_id",
            "join_type": "anti",
        }])
        assert_true(res_anti.df.height == 1 and int(res_anti.df["order_id"][0]) == 4,
                    f"Expected order_id=4 from anti join, got {res_anti.df.to_dicts()}")
        print("[PASS] relational joins (type coercion, dedupe, suffixing, anti-join) OK")


def test_large_xlsx_unifier_and_key_fix() -> None:
    from desktop.pages.excel_loader_panel import ExcelLoaderPanel
    from desktop.session_bridge import SessionBridge

    n_fact = 30_000
    with tempfile.TemporaryDirectory(prefix="ly_p4_xlsx_") as td:
        xlsx_path = Path(td) / "big_erp.xlsx"
        fact_df = pd.DataFrame({
            "order_id": range(n_fact),
            "cust_id": [i % 1000 for i in range(n_fact)],
            "prod_id": [i % 200 for i in range(n_fact)],
            "amount": [float((i % 90) + 1) for i in range(n_fact)],
        })
        cust_df = pd.DataFrame({
            "cust_id": range(1000),
            "segment": ["SMB", "Enterprise", "Consumer", "Gov"] * 250,
        })
        # Deliberately put join key `prod_id` at column index 1 (NOT 0!) to
        # verify the old `dim_df.columns[0]` exclusion bug is fixed.
        prod_df = pd.DataFrame({
            "sku": [f"SKU-{i:04d}" for i in range(200)],
            "prod_id": range(200),
            "category": ["Hardware", "Software", "Services", "Cloud"] * 50,
        })
        with pd.ExcelWriter(xlsx_path, engine="openpyxl") as wr:
            fact_df.to_excel(wr, sheet_name="FactOrders", index=False)
            cust_df.to_excel(wr, sheet_name="Customers", index=False)
            prod_df.to_excel(wr, sheet_name="Products", index=False)

        bridge = SessionBridge()
        panel = ExcelLoaderPanel(bridge)
        orig_info = QMessageBox.information
        orig_crit = QMessageBox.critical
        errors = []
        QMessageBox.information = lambda *a, **k: None
        QMessageBox.critical = lambda *a, **k: errors.append(str(a))
        try:
            t0 = time.perf_counter()
            panel.load_file(str(xlsx_path))
            load_ms = (time.perf_counter() - t0) * 1000.0
            assert_true(panel._sheets.loaded() == [],
                        f"load_file must NOT eagerly parse sheets: {panel._sheets.loaded()}")

            panel.rb_unified.setChecked(True)
            panel._on_mode_changed(True)
            panel.cmb_fact.setCurrentText("FactOrders")
            for idx in range(panel.list_dims.count()):
                it = panel.list_dims.item(idx)
                it.setSelected(it.text() in ("Customers", "Products"))
            panel._on_dims_changed()

            # Header-only dim inspection must STILL leave sheets unparsed
            assert_true(panel._sheets.loaded() == [],
                        f"_on_dims_changed must use header probes only: {panel._sheets.loaded()}")
            assert_true(panel.join_configs_layout.count() == 2,
                        f"Expected 2 join groups, got {panel.join_configs_layout.count()}")

            # Verify Products group selected `prod_id` as dim_key AND kept `sku` in import cols
            from PySide6.QtWidgets import QFormLayout
            prod_group = panel.join_configs_layout.itemAt(1).widget()
            prod_form = prod_group.layout()
            dim_key_cmb = prod_form.itemAt(1, QFormLayout.FieldRole).widget()
            cols_lw = prod_form.itemAt(3, QFormLayout.FieldRole).widget()
            col_names = [cols_lw.item(j).text() for j in range(cols_lw.count())]
            assert_true(dim_key_cmb.currentText() == "prod_id",
                        f"Expected auto-suggested dim_key='prod_id', got {dim_key_cmb.currentText()!r}")
            assert_true("sku" in col_names and "category" in col_names and "prod_id" not in col_names,
                        f"Expected sku+category (excluding active dim_key prod_id), got {col_names}")

            emitted = []
            panel.merged_table_ready.connect(lambda df, msg: emitted.append((df, msg)))
            t1 = time.perf_counter()
            panel._on_build_merged(async_mode=True)
            assert_true(_wait_until(lambda: len(emitted) == 1 or len(errors) > 0, timeout_ms=20000),
                        "Async ExcelMergeWorker did not emit merged_table_ready")
            assert_true(not errors, f"ExcelMergeWorker errors: {errors}")
            merge_ms = (time.perf_counter() - t1) * 1000.0

            merged_df, summary = emitted[0]
            assert_true(isinstance(merged_df, pl.DataFrame) and merged_df.height == n_fact,
                        f"Merged height mismatch: {merged_df.shape}")
            assert_true("sku" in merged_df.columns and "segment" in merged_df.columns and "category" in merged_df.columns,
                        f"Missing joined cols: {merged_df.columns}")
            print(f"[PASS] Excel Unifier (30k rows x 3 sheets): load_file={load_ms:.1f}ms, async fastexcel+Polars merge={merge_ms:.1f}ms")
        finally:
            QMessageBox.information = orig_info
            QMessageBox.critical = orig_crit
            panel.deleteLater()
            bridge.deleteLater()
            assert_true(not errors, f"Unexpected QMessageBox.critical errors: {errors}")


def test_combine_dialog_worker_and_wide_filter_cap() -> None:
    from desktop.widgets.combine_dialog import CombineDatasetsDialog
    from desktop.workers import DatasetComposeWorker
    from desktop.pages.upload_page import UploadPage
    from desktop.session_bridge import SessionBridge
    from services.polars_engine import PolarsDataset

    with tempfile.TemporaryDirectory(prefix="ly_p4_dlg_") as td:
        tmp = Path(td)
        f1 = tmp / "jan.csv"
        f2 = tmp / "feb.csv"
        pl.DataFrame({"id": [1, 2], "val": [10.0, 20.0]}).write_csv(f1)
        pl.DataFrame({"id": [3, 4], "val": [30.0, 40.0], "note": ["a", "b"]}).write_csv(f2)

        dlg = CombineDatasetsDialog()
        dlg.add_source_path(f1)
        dlg.add_source_path(f2)
        dlg._on_preview()
        assert_true("Preview OK" in dlg.lbl_preview.text(),
                    f"Unexpected preview label: {dlg.lbl_preview.text()}")
        spec = dlg.compose_spec()
        dlg.deleteLater()

        worker = DatasetComposeWorker(spec)
        out = {}
        worker.polars_ready.connect(lambda ds: out.update({"ds": ds}))
        worker.finished_ok.connect(lambda df, s, l: out.update({"df": df, "summary": s, "label": l}))
        worker.run()
        assert_true(isinstance(out.get("ds"), PolarsDataset) and out["df"].height == 4,
                    f"DatasetComposeWorker failed: {out}")

    # Wide 80-column merged filter dropdown check on UploadPage
    bridge = SessionBridge()
    up = UploadPage(bridge)
    wide = pl.DataFrame({f"c{i}": [i] for i in range(80)})
    up._build_filter_row(wide)
    assert_true(up.cmb_filter_col.count() == 81 and up.cmb_filter_col.itemText(0) == "All columns",
                f"Expected merged filter combo count 81, got {up.cmb_filter_col.count()}")
    up.deleteLater()
    bridge.deleteLater()
    print("[PASS] CombineDatasetsDialog + DatasetComposeWorker + merged column filter OK")


if __name__ == "__main__":
    test_multi_csv_union_and_duckdb()
    test_multi_csv_relational_join()
    test_large_xlsx_unifier_and_key_fix()
    test_combine_dialog_worker_and_wide_filter_cap()
    print("ALL PHASE 4 TESTS PASSED")
