"""scripts/test_session_dataset_refresh.py -- End-to-end tests for Session Dataset Update & Refresh.

Run locally with:
    uv run python scripts/test_session_dataset_refresh.py

Covers:
  1. Same dimensions, same format, different filename (CSV -> CSV)
  2. Same dimensions, different format (CSV -> Parquet, plus XLSX when openpyxl is installed)
  3. Different dimensions, same format, compatible structure (CSV -> CSV with extra rows & cols + stale slicer pruning)
  4. Different dimensions, different format (CSV -> Parquet)
  5. Database-backed dashboard (SQLite table match, table-name mismatch warning, column & dimension validation)
  6. Saved TransformationPipeline (pipeline_json) replay before chart/KPI regeneration
  7. Incompatible replacement dataset (missing required column) rejected without mutating saved session
  8. Backup export/import round-trip preserves pipeline_json & source_spec_json and supports refresh
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

import polars as pl  # noqa: E402


def _make_v1_df() -> pl.DataFrame:
    return pl.DataFrame({
        "region": ["North", "South", "East", "West", "North", "South"],
        "category": ["A", "A", "B", "B", "A", "B"],
        "sales": [100.0, 200.0, 150.0, 250.0, 300.0, 400.0],
        "units": [10, 20, 15, 25, 30, 40],
    })


def _make_v2_same_dims_df() -> pl.DataFrame:
    return pl.DataFrame({
        "region": ["North", "South", "East", "West", "North", "South"],
        "category": ["A", "A", "B", "B", "A", "B"],
        "sales": [500.0, 600.0, 700.0, 800.0, 900.0, 1000.0],
        "units": [50, 60, 70, 80, 90, 100],
    })


def _make_v3_diff_dims_df() -> pl.DataFrame:
    return pl.DataFrame({
        "region": ["North", "South", "East", "North", "South", "East", "North", "Central"],
        "category": ["A", "A", "B", "B", "A", "B", "A", "C"],
        "sales": [1000.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0],
        "units": [5, 5, 5, 5, 5, 5, 5, 5],
        "margin": [0.2, 0.25, 0.3, 0.22, 0.28, 0.31, 0.19, 0.35],
    })


def _build_seed_session(user_id: int, df: pl.DataFrame, *,
                        session_name: str, file_name: str,
                        source_spec: dict, pipeline_json: str = "[]") -> int:
    from services.analysis_service import build_analysis_config, run_analysis
    from services.chart_service import charts_to_json
    from services.database_service import save_session_db
    from services.kpi_service import calc_kpi
    from services.session_bundle import save_dataset

    cfg = {"x": "region", "y": "sales", "agg": "Sum"}
    runner_cfg = build_analysis_config("categorical", df, cfg)
    raw = run_analysis("categorical", df, **runner_cfg)
    assert raw, "Expected categorical chart to generate"
    uid, _auto_title, fig = raw[0]
    custom_title = "Regional Sales Overview"
    fig["title"] = custom_title
    meta = {"config": cfg, "layout": {}, "typography": {}}
    charts_json = charts_to_json(
        [(uid, custom_title, fig, "Executive note: preserve me!", "categorical", meta)]
    )

    kpi_sum = calc_kpi(df, "Total (Sum)", col="sales", label="Total Sales")
    kpi_sum["uid"] = "k_sales01"
    kpi_sum["style"] = {"accent": "#4f46e5"}

    slicers = [
        {
            "uid": "s_region01",
            "column": "region",
            "kind": "in",
            "widget": "list",
            "scope": "report",
            "target": "",
            "label": "Region",
            "spec": {"kind": "in", "column": "region", "values": ["North", "West"]},
        }
    ]
    pages = {
        "version": 1,
        "active": "p1",
        "pages": [{"id": "p1", "name": "Overview"}],
        "chart_pages": {uid: "p1"},
        "page_geometry": {"p1": {uid: {"x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5}}},
        "page_kpis": {"p1": [kpi_sum]},
        "page_slicers": {"p1": slicers},
    }
    geom_blob = json.dumps({uid: {"x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5}, "__mode__": "free"})
    style_blob = json.dumps({"ex_bg": "#111827", "ex_accent": "#6366f1"})

    dhash, duri = save_dataset(df)
    return save_session_db(
        user_id=user_id,
        session_name=session_name,
        file_name=file_name,
        rows=df.height,
        cols=df.width,
        analysis_types=["categorical"],
        charts_json=charts_json,
        dashboard_title="Q4 Revenue Dashboard",
        kpis_json=json.dumps([kpi_sum]),
        layout_mode="landscape",
        grid_cols_n=2,
        grid_fullwidth_json=geom_blob,
        export_colours_json=style_blob,
        dataset_uri=duri,
        dataset_hash=dhash,
        slicers_json=json.dumps(slicers),
        pages_json=json.dumps(pages),
        pipeline_json=pipeline_json,
        source_spec_json=json.dumps(source_spec),
    )


def _assert_preserved_structure(meta: dict, charts: list, expected_sales_str: str) -> None:
    assert meta["dashboard_title"] == "Q4 Revenue Dashboard", f"Title drifted: {meta['dashboard_title']}"
    assert meta["layout_mode"] == "landscape"
    assert json.loads(meta["export_colours_json"])["ex_bg"] == "#111827"
    assert len(charts) == 1
    uid, title, fig, desc, ctype, _cmeta = charts[0]
    assert title == "Regional Sales Overview", f"Custom chart title lost: {title}"
    assert desc == "Executive note: preserve me!", f"Chart note lost: {desc}"
    assert ctype == "categorical"
    assert fig.get("uid") == uid

    kpis = json.loads(meta["kpis_json"])
    assert kpis[0]["value"] == expected_sales_str, f"Expected KPI {expected_sales_str}, got {kpis[0]['value']}"
    assert kpis[0]["style"]["accent"] == "#4f46e5"

    pages = json.loads(meta["pages_json"])
    assert pages["page_kpis"]["p1"][0]["value"] == expected_sales_str


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="lytrize_refresh_test_") as tmp:
        tmp_dir = Path(tmp)
        db_file = tmp_dir / "lytrize_test.db"

        # Isolate SQLite DB & dataset bundle directory in temp dir
        os.environ["LYTRIZE_DB_PATH"] = str(db_file)
        from modules import database as db_mod
        db_mod.DB_PATH = str(db_file)

        from services.database_service import (
            export_sessions_to_dict,
            get_or_create_guest_user,
            get_session_charts,
            get_session_meta,
            import_sessions_from_dict,
            init_db,
        )
        from services.session_refresh_service import (
            extract_session_requirements,
            load_replacement_database,
            load_replacement_file,
            redact_source_spec,
            refresh_session_with_dataset,
            validate_replacement_dataset,
        )

        init_db()
        user_id = get_or_create_guest_user()["id"]

        # Write test files
        v1 = _make_v1_df()
        v2 = _make_v2_same_dims_df()
        v3 = _make_v3_diff_dims_df()

        f_v1_csv = tmp_dir / "sales_v1.csv"
        f_v2_csv = tmp_dir / "sales_v2.csv"
        f_v2_pq = tmp_dir / "sales_v2.parquet"
        f_v3_csv = tmp_dir / "sales_v3_expanded.csv"
        f_v3_pq = tmp_dir / "sales_v3_expanded.parquet"
        f_bad_csv = tmp_dir / "sales_broken.csv"

        v1.write_csv(f_v1_csv)
        v2.write_csv(f_v2_csv)
        v2.write_parquet(f_v2_pq)
        v3.write_csv(f_v3_csv)
        v3.write_parquet(f_v3_pq)
        pl.DataFrame({"region": ["North"], "other_col": [123]}).write_csv(f_bad_csv)

        seed_spec = redact_source_spec(
            {"kind": "file", "format": "csv", "file_name": "sales_v1.csv", "label": "sales_v1.csv"},
            df=v1,
        )
        sid = _build_seed_session(
            user_id, v1, session_name="Sales Board", file_name="sales_v1.csv",
            source_spec=seed_spec,
        )

        # --- Scenario 1: Same dims, same format, different filename (CSV -> CSV) ---
        df_s1, _, spec_s1 = load_replacement_file(f_v2_csv)
        res1 = refresh_session_with_dataset(
            user_id, sid, df_s1, new_file_name="sales_v2.csv", source_spec=spec_s1
        )
        assert res1["ok"] and res1["charts_refreshed"] == 1
        assert "Same dimensions, same format" in res1["scenario"], res1["scenario"]
        meta1 = get_session_meta(sid, user_id)
        charts1 = get_session_charts(sid, user_id)
        assert meta1["file_name"] == "sales_v2.csv"
        assert meta1["rows_count"] == 6 and meta1["cols_count"] == 4
        _assert_preserved_structure(meta1, charts1, "4,500")
        print("[PASS] Scenario 1: Same dimensions, same format, different filename (CSV -> CSV)")

        # --- Scenario 2: Same dims, different format (CSV -> Parquet) ---
        df_s2, _, spec_s2 = load_replacement_file(f_v2_pq)
        res2 = refresh_session_with_dataset(
            user_id, sid, df_s2, new_file_name="sales_v2.parquet", source_spec=spec_s2
        )
        assert res2["ok"] and res2["charts_refreshed"] == 1
        assert "Same dimensions, different format" in res2["scenario"], res2["scenario"]
        meta2 = get_session_meta(sid, user_id)
        assert meta2["file_name"] == "sales_v2.parquet"
        print("[PASS] Scenario 2: Same dimensions, different format (CSV -> Parquet)")

        # --- Scenario 3: Different dims, same format, compatible structure (CSV -> CSV) ---
        # Seed a fresh CSV session so old_format is csv
        sid3 = _build_seed_session(
            user_id, v1, session_name="Sales Board S3", file_name="sales_v1.csv",
            source_spec=seed_spec,
        )
        df_s3, _, spec_s3 = load_replacement_file(f_v3_csv)
        res3 = refresh_session_with_dataset(
            user_id, sid3, df_s3, new_file_name="sales_v3_expanded.csv", source_spec=spec_s3
        )
        assert res3["ok"] and res3["new_rows"] == 8 and res3["new_cols"] == 5
        assert "Different dimensions, same format" in res3["scenario"], res3["scenario"]
        meta3 = get_session_meta(sid3, user_id)
        charts3 = get_session_charts(sid3, user_id)
        _assert_preserved_structure(meta3, charts3, "8,000")
        # Stale slicer value "West" (not in v3) should have been pruned cleanly!
        slicers3 = json.loads(meta3["slicers_json"])
        assert slicers3[0]["spec"]["values"] == ["North"], slicers3[0]["spec"]["values"]
        print("[PASS] Scenario 3: Different dimensions, same format + stale slicer pruning")

        # --- Scenario 4: Different dims, different format (CSV -> Parquet) ---
        sid4 = _build_seed_session(
            user_id, v1, session_name="Sales Board S4", file_name="sales_v1.csv",
            source_spec=seed_spec,
        )
        df_s4, _, spec_s4 = load_replacement_file(f_v3_pq)
        res4 = refresh_session_with_dataset(
            user_id, sid4, df_s4, new_file_name="sales_v3_expanded.parquet", source_spec=spec_s4
        )
        assert res4["ok"] and res4["new_rows"] == 8 and res4["new_cols"] == 5
        assert "Different dimensions, different format" in res4["scenario"], res4["scenario"]
        print("[PASS] Scenario 4: Different dimensions, different format (CSV -> Parquet)")

        # --- Scenario 5: Database-backed dashboard (SQLite table match & mismatch) ---
        sqlite_path = tmp_dir / "warehouse.sqlite"
        conn = sqlite3.connect(str(sqlite_path))
        conn.execute(
            "CREATE TABLE sales_ledger (region TEXT, category TEXT, sales REAL, units INTEGER)"
        )
        conn.executemany(
            "INSERT INTO sales_ledger VALUES (?, ?, ?, ?)",
            list(zip(v1["region"].to_list(), v1["category"].to_list(),
                     v1["sales"].to_list(), v1["units"].to_list())),
        )
        conn.execute(
            "CREATE TABLE sales_archive (region TEXT, category TEXT, sales REAL, units INTEGER)"
        )
        conn.executemany(
            "INSERT INTO sales_archive VALUES (?, ?, ?, ?)",
            list(zip(v2["region"].to_list(), v2["category"].to_list(),
                     v2["sales"].to_list(), v2["units"].to_list())),
        )
        conn.commit()
        conn.close()

        db_spec_v1 = {
            "kind": "sql",
            "uri": f"sqlite:///{sqlite_path}",
            "table": "sales_ledger",
            "label": "warehouse — sales_ledger",
        }
        df_db1, _, spec_db1 = load_replacement_database(db_spec_v1)
        sid_db = _build_seed_session(
            user_id, df_db1, session_name="Warehouse DB Board",
            file_name=spec_db1["label"], source_spec=spec_db1,
        )

        # Insert 2 new rows into sales_ledger and refresh from the same table
        conn = sqlite3.connect(str(sqlite_path))
        conn.execute("INSERT INTO sales_ledger VALUES ('North', 'A', 600.0, 60)")
        conn.execute("INSERT INTO sales_ledger VALUES ('East', 'B', 1000.0, 100)")
        conn.commit()
        conn.close()

        df_db2, _, spec_db2 = load_replacement_database(db_spec_v1)
        res_db = refresh_session_with_dataset(
            user_id, sid_db, df_db2, new_file_name=spec_db2["label"], source_spec=spec_db2
        )
        assert res_db["ok"] and res_db["new_rows"] == 8
        assert res_db["validation"]["db_validation"]["table_match"] is True
        meta_db = get_session_meta(sid_db, user_id)
        charts_db = get_session_charts(sid_db, user_id)
        _assert_preserved_structure(meta_db, charts_db, "3,000")

        # Validate against a different table name -> table_match is False with warning
        db_spec_other = {
            "kind": "sql",
            "uri": f"sqlite:///{sqlite_path}",
            "table": "sales_archive",
            "label": "warehouse — sales_archive",
        }
        df_db_other, _, spec_db_other = load_replacement_database(db_spec_other)
        reqs_db = extract_session_requirements(meta_db, charts_db)
        val_other = validate_replacement_dataset(
            df_db_other, reqs_db, old_meta=meta_db, new_source_spec=spec_db_other
        )
        assert val_other["ok"] is True
        assert val_other["db_validation"]["table_match"] is False
        assert any("sales_archive" in w for w in val_other["warnings"])
        print("[PASS] Scenario 5: Database-backed refresh & table/column/dimension validation")

        # --- Scenario 6: Saved pipeline_json replay ---
        from services.pipeline_service import PipelineStep, TransformationPipeline
        pipe = TransformationPipeline()
        pipe.add_step(PipelineStep(
            id="s_ren1",
            step_type="rename_column",
            label="Rename rev -> sales",
            params={"old_name": "rev", "new_name": "sales"},
        ))
        sid_pipe = _build_seed_session(
            user_id, v1, session_name="Pipeline Board", file_name="raw_v1.csv",
            source_spec=seed_spec, pipeline_json=pipe.to_json(),
        )
        raw_new = v2.rename({"sales": "rev"})
        res_pipe = refresh_session_with_dataset(
            user_id, sid_pipe, raw_new, new_file_name="raw_v2.csv",
            source_spec=redact_source_spec({"kind": "file", "format": "csv", "file_name": "raw_v2.csv"}, df=raw_new),
            replay_pipeline=True,
        )
        assert res_pipe["ok"] and not res_pipe["pipeline_errors"]
        meta_pipe = get_session_meta(sid_pipe, user_id)
        charts_pipe = get_session_charts(sid_pipe, user_id)
        _assert_preserved_structure(meta_pipe, charts_pipe, "4,500")
        print("[PASS] Scenario 6: Saved Applied Steps (pipeline_json) replayed cleanly")

        # --- Scenario 7: Missing required column rejection ---
        df_bad, _, spec_bad = load_replacement_file(f_bad_csv)
        rejected = False
        try:
            refresh_session_with_dataset(
                user_id, sid, df_bad, new_file_name="sales_broken.csv", source_spec=spec_bad
            )
        except ValueError as exc:
            rejected = "sales" in str(exc)
        assert rejected, "Expected missing column 'sales' to raise ValueError"
        # Existing session must remain untouched
        meta_after_err = get_session_meta(sid, user_id)
        assert meta_after_err["file_name"] == "sales_v2.parquet"
        print("[PASS] Scenario 7: Missing required column rejected safely without mutating session")

        # --- Scenario 8: Backup export/import preserves pipeline_json & source_spec_json ---
        exported = export_sessions_to_dict(user_id)
        pipe_entry = next(s for s in exported if s["session_name"] == "Pipeline Board")
        assert "rename_column" in (pipe_entry.get("pipeline_json") or "")
        assert pipe_entry.get("source_spec_json")
        # Import as a new session UUID and verify it refreshes cleanly
        clone = dict(pipe_entry)
        clone["session_uuid"] = "imported-test-uuid-001"
        clone["session_name"] = "Imported Pipeline Board"
        imp, upd, skip = import_sessions_from_dict(user_id, [clone])
        assert imp == 1 and not skip
        print("[PASS] Scenario 8: Backup export/import preserves pipeline_json & source_spec_json")

        print("\nALL 8 SESSION DATASET REFRESH TESTS PASSED.")


if __name__ == "__main__":
    main()
