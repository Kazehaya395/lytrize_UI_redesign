#!/usr/bin/env python3
"""Comprehensive regression & integration suite for Phases 0-6 of Transformation & Cleaning."""
from __future__ import annotations

import json
import math
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

import polars as pl
from PySide6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication([])

from services.expression_engine import compile_formula, compile_node, formula_to_node
from services.transform_service import (
    add_derived_column,
    apply_dtype_conversion,
    evaluate_formula_with_diagnostics,
    moving_average_column,
    numeric_clean,
    numeric_clean_with_report,
    safe_formula_eval,
)
from services.transformation_models import (
    OutputSpec,
    TransformationSpec,
    sample_frame_deterministic,
    series_quality_counts,
    validate_output_column_name,
)
from services.transformation_runner import apply_transformation, preview_transformation


class _DummyBridge:
    def __init__(self, df: pl.DataFrame) -> None:
        self.df = df

    def set_df(self, new_df: pl.DataFrame) -> None:
        self.df = new_df


class TransformationEngineTests(unittest.TestCase):
    def test_01_nan_null_inf_separation_and_edge_cases(self) -> None:
        s = pl.Series("v", [1.0, float("nan"), None, float("inf"), float("-inf"), 5.0])
        q = series_quality_counts(s)
        self.assertEqual(q["null_count"], 1)
        self.assertEqual(q["nan_count"], 1)
        self.assertEqual(q["pos_inf_count"], 1)
        self.assertEqual(q["neg_inf_count"], 1)
        self.assertEqual(q["finite_count"], 2)

        # Fill ONLY IEEE NaN
        r_nan = numeric_clean(s, "fill_nan_value", value=99.0)
        self.assertEqual(r_nan[1], 99.0)
        self.assertIsNone(r_nan[2])
        self.assertTrue(math.isinf(r_nan[3]))

        # Fill ONLY Polars Null
        r_null = numeric_clean(s, "fill_null_value", value=77.0)
        self.assertTrue(math.isnan(r_null[1]))
        self.assertEqual(r_null[2], 77.0)

        # Fill BOTH Null and NaN using finite-only median (3.0)
        r_med = numeric_clean(s, "fillna_median")
        self.assertEqual(r_med[1], 3.0)
        self.assertEqual(r_med[2], 3.0)

        # Inf to cap & inf to null
        self.assertEqual(numeric_clean(s, "inf_to_cap")[3], 5.0)
        self.assertEqual(numeric_clean(s, "inf_to_cap")[4], 1.0)
        self.assertIsNone(numeric_clean(s, "inf_to_null")[3])

        # Constant column & reversed clamp bounds
        const_s = pl.Series("c", [5.0, 5.0, 5.0])
        res_c, w_c, _, _ = numeric_clean_with_report(const_s, "zscore", constant_policy="null")
        self.assertTrue(all(v is None for v in res_c.to_list()))
        self.assertTrue(any("Zero-variance" in w for w in w_c))
        with self.assertRaises(ValueError):
            numeric_clean(s, "clamp", min=10.0, max=2.0)

    def test_02_output_collision_int_precision_and_formula_security(self) -> None:
        df = pl.DataFrame({"big_a": [9007199254740993, 10], "big_b": [2, 0], "flag": ["ok", "bad"]})
        with self.assertRaises(ValueError):
            add_derived_column(df, "big_a", pl.Series([1, 2]))
        with self.assertRaises(ValueError):
            validate_output_column_name("  bad_space  ", df.columns, mode="new_column")
        with self.assertRaises(ValueError):
            validate_output_column_name("__ly_internal", df.columns, mode="new_column")

        # Integer addition keeps exact Int64 above 2^53
        s_int, w_int = evaluate_formula_with_diagnostics(df, "`big_a` + `big_b`")
        self.assertEqual(s_int.dtype, pl.Int64)
        self.assertEqual(s_int[0], 9007199254740995)

        # Division by zero triggers warning and nulls divisor row
        s_div, w_div = evaluate_formula_with_diagnostics(df, "`big_a` / `big_b`")
        self.assertIsNone(s_div[1])
        self.assertTrue(any("Division by zero" in w for w in w_div))

        # Partitioned & explicitly ordered Moving Average
        ma_df = pl.DataFrame({
            "grp": ["A", "A", "B", "B"],
            "day": [2, 1, 2, 1],
            "val": [20.0, 10.0, 200.0, 100.0],
        })
        ma = moving_average_column(ma_df, "val", 2, partition_by=["grp"], order_by="day")
        self.assertEqual(ma.to_list(), [15.0, 10.0, 150.0, 100.0])

        # Disallowed unsafe formulas
        for bad in ('__import__("os")', "`flag`.upper()", "lambda x: x", "a = 1"):
            with self.assertRaises(ValueError):
                formula_to_node(bad, df.columns)

    def test_03_scenarios_a_to_e_on_real_weather_dataset(self) -> None:
        weather_path = ROOT / "extra(Do Not Delete)" / "historical_weather_data.csv"
        df = pl.read_csv(weather_path)

        # Scenario A: Multi-part concat (city + literal + zero-padded numeric weather_code)
        spec_a = TransformationSpec(
            operation="concat",
            output=OutputSpec(mode="new_column", name="city_wcode"),
            params={
                "parts": [
                    {"kind": "column", "name": "city"},
                    {"kind": "literal", "value": "WC"},
                    {"kind": "column", "name": "weather_code", "format": {"mode": "zero_pad", "width": 2}},
                ],
                "separator": "-",
                "null_policy": "ignore",
            },
        )
        pa = preview_transformation(df, spec_a)
        aa = apply_transformation(df, spec_a)
        self.assertTrue(pa.ok and aa.ok)
        self.assertEqual(pa.output_dtype, aa.output_dtype)
        self.assertEqual(aa.output_dtype, "String")
        self.assertEqual(aa.df.height, df.height)

        # Scenario B: Ordered IF / ELSE IF / ELSE
        spec_b = TransformationSpec(
            operation="conditional",
            output=OutputSpec(mode="new_column", name="heat_tier"),
            params={
                "branches": [
                    {
                        "when": {"op": "comparison", "func": "gte", "left": {"op": "column", "name": "max_temp_c"}, "right": {"op": "literal", "value": 32}},
                        "then": {"op": "literal", "value": "Hot"},
                    },
                    {
                        "when": {"op": "comparison", "func": "lte", "left": {"op": "column", "name": "max_temp_c"}, "right": {"op": "literal", "value": 5}},
                        "then": {"op": "literal", "value": "Cold"},
                    },
                ],
                "otherwise": {"op": "literal", "value": "Mild"},
            },
        )
        ab = apply_transformation(df, spec_b)
        self.assertTrue(ab.ok)
        self.assertEqual(set(ab.df["heat_tier"].unique().to_list()), {"Hot", "Cold", "Mild"})

        # Scenario C: Format numeric to text without losing source column
        spec_c = TransformationSpec(
            operation="format_text",
            output=OutputSpec(mode="new_column", name="temp_fmt"),
            params={"source": "max_temp_c", "mode": "thousands", "decimals": 1, "suffix": " C"},
        )
        ac = apply_transformation(df, spec_c)
        self.assertTrue(ac.ok and ac.output_dtype == "String")
        self.assertTrue(str(ac.df["temp_fmt"][0]).endswith(" C"))
        self.assertTrue(ac.df["max_temp_c"].dtype.is_numeric())

        # Scenario D: Exact MapValues recoding on weather_code
        spec_d = TransformationSpec(
            operation="map_values",
            output=OutputSpec(mode="new_column", name="sky_group"),
            params={
                "source": "weather_code",
                "groups": [
                    {"label": "Clear", "values": [0, 1, 2, 3]},
                    {"label": "Rain", "values": [51, 53, 55, 61, 63, 65]},
                ],
                "unmapped_mode": "other",
                "other_label": "Other",
            },
        )
        ad = apply_transformation(df, spec_d)
        self.assertTrue(ad.ok)
        self.assertIn("Clear", ad.df["sky_group"].unique().to_list())

        # Scenario E: Continuous numeric quantile binning + ordered Enum + custom thresholds
        spec_e = TransformationSpec(
            operation="bucketize",
            output=OutputSpec(mode="new_column", name="temp_qbin"),
            params={"source": "max_temp_c", "method": "quantile", "bins": 4, "ordered_categorical": True},
        )
        ae = apply_transformation(df, spec_e)
        self.assertTrue(ae.ok)
        self.assertIsInstance(ae.df["temp_qbin"].dtype, pl.Enum)
        self.assertEqual(sum(b["count"] for b in ae.metadata["bin_stats"]), df.filter(pl.col("max_temp_c").is_finite()).height)

    def test_04_ui_panels_preview_apply_and_collision_guards(self) -> None:
        from desktop.pages.column_manager_panel import ColumnManagerPanel
        from desktop.pages.data_cleaner_panel import DataCleanerPanel
        from desktop.pages.dtype_transformer_panel import DtypeTransformerPanel

        df = pl.DataFrame({
            "city": ["Berlin", "Paris", "Rome", "Innsbruck"],
            "code": [3, 61, 0, 73],
            "temp": [28.5, 19.2, float("nan"), 12.0],
        })
        bridge = _DummyBridge(df)

        # Suppress interactive QMessageBox prompts in headless tests
        orig_q = QMessageBox.question
        orig_w = QMessageBox.warning
        warnings_seen: list[str] = []
        QMessageBox.warning = lambda *a, **k: warnings_seen.append(str(a[2] if len(a) > 2 else ""))
        QMessageBox.question = lambda *a, **k: QMessageBox.No
        try:
            cm = ColumnManagerPanel(bridge)
            cm.set_dataframe(df)

            # 1. Concat builder end-to-end through _collect_transformation_spec & preview
            cm.cmb_calc_type.setCurrentText("Combine Columns (Concatenate)")
            cm.txt_new_col.setText("city_code")
            cm._on_preview_add()
            self.assertIn("String", cm.lbl_preview_status.text())
            self.assertFalse(cm.lbl_expr_summary.isHidden())
            self.assertTrue(cm.lbl_expr_summary.text().startswith("Expression:"))
            spec = cm._collect_transformation_spec()
            out_df = cm._compute_add_column(cm.cmb_calc_type.currentText(), "city_code", spec.to_dict(), df)
            self.assertEqual(out_df["city_code"][0], "Berlin 3")

            # 2. Collision guard prevents adding an existing name in New Column mode
            cm.txt_new_col.setText("city")
            cm._on_apply_add()
            self.assertTrue(any("already exists" in w for w in warnings_seen))

            # 3. Quantile binning from Guided UI
            cm.cmb_calc_type.setCurrentText("Numeric Binning (Equal-Width / Quantile / Custom)")
            cm.txt_new_col.setText("temp_bins")
            cm.cmb_bin_col.setCurrentText("temp")
            cm._on_preview_add()
            self.assertIn("Bins:", cm.lbl_preview_status.text())

            # 4. DataCleanerPanel distinguishes NaN and Null in preview output
            dc = DataCleanerPanel(bridge)
            dc.set_dataframe(df)
            dc.cmb_num_col.setCurrentText("temp")
            dc.cmb_num_op.setCurrentText("Fill IEEE NaN only with median")
            dc._on_num_preview()
            self.assertIn("1 NaN", dc.lbl_num_preview.text())

            # 5. DtypeTransformerPanel supports creating new converted column
            dt = DtypeTransformerPanel(bridge)
            dt.set_dataframe(df)
            dt.cmb_col.setCurrentText("code")
            dt.cmb_target_dtype.setCurrentText("string")
            dt.rb_new_col.setChecked(True)
            dt.txt_new_col.setText("code_str")
            dt._on_preview()
            self.assertTrue(dt.btn_apply.isEnabled())
            dt_out = apply_dtype_conversion(df, "code", "string", output_col="code_str", allow_replace=False)
            self.assertEqual(dt_out["code"].dtype, pl.Int64)
            self.assertEqual(dt_out["code_str"].dtype, pl.String)
        finally:
            QMessageBox.question = orig_q
            QMessageBox.warning = orig_w
            for w in (locals().get("cm"), locals().get("dc"), locals().get("dt")):
                if w is not None:
                    try:
                        w.close()
                        w.deleteLater()
                    except Exception:
                        pass
            _APP.processEvents()

    def test_05_scale_benchmark_100k_rows(self) -> None:
        n = 100_000
        big = pl.DataFrame({
            "city": ["Berlin", "Paris", "London", "Vienna"] * (n // 4),
            "code": [1, 2, 3, 51] * (n // 4),
            "val": [float(i % 100) for i in range(n)],
        })
        t0 = time.perf_counter()
        sampled, is_s, tot = sample_frame_deterministic(big, 20_000)
        self.assertTrue(is_s and tot == n and sampled.height <= 20_000)
        res = apply_transformation(
            big,
            TransformationSpec(
                operation="conditional",
                output=OutputSpec(mode="new_column", name="tier"),
                params={
                    "branches": [
                        {"when": {"op": "comparison", "func": "gte", "left": {"op": "column", "name": "val"}, "right": {"op": "literal", "value": 80}},
                         "then": {"op": "literal", "value": "High"}},
                    ],
                    "otherwise": {"op": "literal", "value": "Standard"},
                },
            ),
        )
        ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(res.ok and res.df.height == n)
        print(f"\n  [BENCH] 100k-row sample+conditional apply finished in {ms:.1f}ms")
        self.assertLess(ms, 2000.0)

    def test_06_phase4_profiler_validation_duplicates_outliers(self) -> None:
        from services.data_profiler import profile_column, profile_dataset_overview
        from services.transform_service import (
            deduplicate_frame,
            detect_duplicates,
            drop_rows_with_missing,
            numeric_clean,
            split_column_all_parts,
            standardize_missing_tokens,
            validate_semantic_column,
        )

        df = pl.DataFrame({
            "city": ["Berlin", "N/A", "", "  ", "Berlin", "Paris"],
            "dt": ["2025-01-15", "2025-02-30", "2025-03-10", "bad-date", "2025-01-15", "2025-04-01"],
            "tag": ["A-1-X", "B-2", "C-3-Y", None, "A-1-X", "D-4-Z"],
            "score": [10.0, 12.0, 11.0, 1000.0, 10.0, 13.0],
        })

        prof = profile_column(df, "city")
        self.assertEqual(prof["quality"]["empty_string"], 1)
        self.assertEqual(prof["quality"]["whitespace_only"], 1)
        self.assertGreater(len(prof["distribution"]["top_values"]), 0)

        ov = profile_dataset_overview(df)
        self.assertEqual(ov["rows"], 6)
        self.assertEqual(ov["cols"], 4)
        self.assertEqual(len(ov["columns"]), 4)

        std_df = standardize_missing_tokens(df, "city")
        self.assertEqual(std_df["city"].null_count(), 3)

        dup_rep = detect_duplicates(df, subset=["city", "dt"])
        self.assertEqual(dup_rep["extra_rows"], 1)
        deduped, dinfo = deduplicate_frame(df, subset=["city", "dt"], keep="first", action="remove")
        self.assertEqual(dinfo["extra_rows"], 1)
        self.assertEqual(deduped.height, 5)
        flagged, finfo = deduplicate_frame(df, subset=["city"], action="flag")
        self.assertIn("_is_duplicate", flagged.columns)
        self.assertEqual(finfo["flagged_rows"], 2)

        dropped, n_drop = drop_rows_with_missing(df, cols=["tag"], how="any")
        self.assertEqual(n_drop, 1)
        self.assertEqual(dropped.height, 5)

        split_df, created = split_column_all_parts(df, "tag", "-", prefix="seg", max_parts=3)
        self.assertEqual(created, ["seg_1", "seg_2", "seg_3"])
        self.assertEqual(split_df["seg_1"][0], "A")
        self.assertIsNone(split_df["seg_3"][1])

        v_date = validate_semantic_column(df, "dt", "Valid Calendar Date")
        self.assertEqual(v_date["n_pass"], 4)
        self.assertEqual(v_date["n_fail"], 2)  # 2025-02-30 and bad-date

        v_range = validate_semantic_column(df, "score", "Numeric Range", min_val=0.0, max_val=50.0)
        self.assertEqual(v_range["n_fail"], 1)

        v_len = validate_semantic_column(df, "city", "String Length", min_val=3, max_val=6)
        self.assertEqual(v_len["n_fail"], 2)  # "" and "  "

        v_allowed = validate_semantic_column(df, "city", "Allowed Values (Domain)", allowed=["Berlin", "Paris"])
        self.assertEqual(v_allowed["n_pass"], 3)

        v_uniq = validate_semantic_column(df, "city", "Unique / Key Candidate")
        self.assertEqual(v_uniq["n_fail"], 2)  # both "Berlin" duplicates

        # Outlier capping & nulling (IQR, Z-score, MAD, Percentile)
        s = df["score"]
        for op_key, kw in (
            ("iqr_cap", {"iqr_multiplier": 1.5}),
            ("iqr_null", {"iqr_multiplier": 1.5}),
            ("zscore_cap", {"z_threshold": 1.5}),
            ("zscore_null", {"z_threshold": 1.5}),
            ("mad_cap", {"mad_threshold": 3.5}),
            ("mad_null", {"mad_threshold": 3.5}),
            ("pct_cap", {"lower_pct": 5.0, "upper_pct": 90.0}),
        ):
            out_s = numeric_clean(s, op_key, **kw)
            self.assertEqual(len(out_s), len(s))
            if op_key.endswith("_cap"):
                self.assertLess(float(out_s.max()), 1000.0)
            else:
                self.assertGreater(out_s.null_count(), 0)

    def test_07_phase5_pipeline_undo_redo_and_db_persistence(self) -> None:
        from services.pipeline_service import MAX_CHECKPOINTS, TransformationPipeline
        from modules import database as db

        base = pl.DataFrame({"city": [" berlin ", "PARIS"], "val": [10.0, 20.0]})
        pipe = TransformationPipeline(max_checkpoints=MAX_CHECKPOINTS)
        pipe.reset(base)

        # Apply step 1: Text Clean
        from services.transform_service import apply_column_update, text_clean_preview
        df1 = apply_column_update(base, "city", text_clean_preview(base["city"], {"strip": True, "upper": True}))
        pipe.record_step("text_clean", "Text Clean: city", {"col": "city", "ops": {"strip": True, "upper": True}}, base)

        # Apply step 2: Derived column
        spec2 = TransformationSpec(
            operation="arithmetic",
            output=OutputSpec(mode="new_column", name="val2"),
            expr={"op": "arithmetic", "func": "mul", "left": {"op": "column", "name": "val"}, "right": {"op": "literal", "value": 2}},
        )
        res2 = apply_transformation(df1, spec2)
        self.assertTrue(res2.ok, res2.error)
        df2 = res2.df
        pipe.record_step("transformation_spec", "Mul val*2", spec2.to_dict(), df1)
        self.assertEqual(len(pipe.steps), 2)

        # Undo & Redo
        u1 = pipe.undo(df2)
        self.assertIsNotNone(u1)
        self.assertNotIn("val2", u1.columns)
        self.assertEqual(len(pipe.steps), 1)
        r1 = pipe.redo(u1)
        self.assertIn("val2", r1.columns)
        self.assertEqual(len(pipe.steps), 2)

        # Bounded undo capacity
        cur = r1
        for idx in range(MAX_CHECKPOINTS + 3):
            nxt = cur.rename({"val": "val"})
            pipe.record_step("rename_column", f"Noop {idx}", {"old_name": "val", "new_name": "val"}, cur)
            cur = nxt
        self.assertLessEqual(len(pipe._undo_stack), MAX_CHECKPOINTS)

        # Toggle & Replay
        pipe2 = TransformationPipeline()
        pipe2.reset(base)
        pipe2.load_json(pipe.to_json()[:], replace=True)
        # Keep only first 2 steps for replay test
        pipe2.steps = pipe2.steps[:2]
        replayed, errs = pipe2.replay(base)
        self.assertEqual(errs, [])
        self.assertEqual(replayed["city"].to_list(), ["BERLIN", "PARIS"])
        self.assertEqual(replayed["val2"].to_list(), [20.0, 40.0])

        pipe2.toggle_step(pipe2.steps[1].id)
        replayed2, errs2 = pipe2.replay(base)
        self.assertEqual(errs2, [])
        self.assertNotIn("val2", replayed2.columns)

        # SQLite persistence check in isolated temporary DB
        orig_db_path = db.DB_PATH
        with tempfile.TemporaryDirectory() as tmpdir:
            db.DB_PATH = str(Path(tmpdir) / "test_pipe.db")
            try:
                db.init_db()
                db.save_draft(999991, "upload", "[]", pipeline_json=pipe2.to_json())
                d = db.get_draft(999991)
                self.assertIsNotNone(d)
                self.assertEqual(json.loads(d["pipeline_json"])[0]["step_type"], "text_clean")
                db.clear_draft(999991)

                sid = db.save_session_db(
                    999991,
                    "pipe_test_sess",
                    "t.csv",
                    2,
                    2,
                    [],
                    "[]",
                    pipeline_json=pipe2.to_json(),
                )
                meta = db.get_session_meta(sid, 999991)
                self.assertEqual(len(json.loads(meta["pipeline_json"])), 2)
                db.delete_session_db(sid, 999991)
            finally:
                db.DB_PATH = orig_db_path

    def test_08_phase6_window_functions(self) -> None:
        df = pl.DataFrame({
            "grp": ["A", "A", "A", "B", "B"],
            "ord": [1, 2, 3, 1, 2],
            "amt": [10.0, 20.0, 30.0, 5.0, 15.0],
        })
        specs = [
            ("run_sum", "cumsum", ["grp"], "ord", False, [10.0, 30.0, 60.0, 5.0, 20.0]),
            ("grp_sum", "sum", ["grp"], None, False, [60.0, 60.0, 60.0, 20.0, 20.0]),
            ("pct_tot", "pct_of_total", ["grp"], None, False, None),
            ("rnk", "dense_rank", ["grp"], "amt", True, [3, 2, 1, 2, 1]),
            ("prev_amt", "lag", ["grp"], "ord", False, [None, 10.0, 20.0, None, 5.0]),
            ("delta_prev", "diff_prev", ["grp"], "ord", False, [None, 10.0, 10.0, None, 10.0]),
        ]
        cur = df
        for col_name, fn, part, order, desc, expected in specs:
            res = apply_transformation(
                cur,
                TransformationSpec(
                    operation="expression",
                    output=OutputSpec(mode="new_column", name=col_name),
                    params={"node": {
                        "op": "window",
                        "func": fn,
                        "source": "amt",
                        "partition_by": part,
                        "order_by": order,
                        "descending": desc,
                        "offset": 1,
                    }},
                ),
            )
            self.assertTrue(res.ok, res.error)
            cur = res.df
            if expected is not None:
                self.assertEqual(cur[col_name].to_list(), expected)
        self.assertAlmostEqual(sum(cur["pct_tot"].to_list()[:3]), 100.0, places=4)

    def test_09_qt_phase4_5_ui_widgets(self) -> None:
        from desktop.session_bridge import SessionBridge
        from desktop.pages.data_cleaner_panel import DataCleanerPanel
        from desktop.widgets.applied_steps_panel import AppliedStepsPanel

        bridge = SessionBridge()
        df = pl.DataFrame({
            "grp": ["A", "A", "B", "N/A"],
            "num": [1.0, 100.0, 2.0, 3.0],
        })
        bridge.set_df(df)
        orig_c = QMessageBox.critical
        orig_w = QMessageBox.warning
        errs: list[str] = []
        QMessageBox.critical = lambda *a, **kw: errs.append(str(a[-1]))
        QMessageBox.warning = lambda *a, **kw: errs.append(str(a[-1]))
        dc = DataCleanerPanel(bridge)
        asp = AppliedStepsPanel(bridge)
        try:
            dc.set_dataframe(df)
            self.assertEqual(dc.tabs.count(), 7)
            self.assertIn("Profile", dc.tabs.tabText(5))
            self.assertIn("Duplicates", dc.tabs.tabText(6))
            dc._on_dup_scan()
            dc.cmb_num_op.setCurrentText("Cap outliers (MAD robust) to bounds")
            dc._on_num_preview()
            self.assertIn("will change", dc.lbl_num_preview.text())

            bridge.record_pipeline_step("rename_column", "Rename grp -> g", {"old_name": "grp", "new_name": "g"}, df.rename({"grp": "g"}))
            self.assertEqual(asp.list_steps.count(), 1)
            self.assertTrue(asp.btn_undo.isEnabled())
            asp._on_undo()
            self.assertEqual(bridge.df.columns, ["grp", "num"])
            self.assertTrue(asp.btn_redo.isEnabled())
            asp._on_redo()
            self.assertEqual(bridge.df.columns, ["g", "num"])
            self.assertEqual(errs, [])
        finally:
            QMessageBox.critical = orig_c
            QMessageBox.warning = orig_w
            for w in (dc, asp):
                w.close()
                w.deleteLater()
            _APP.processEvents()

    def test_10_qt_resizable_splitters_and_scrollbars(self) -> None:
        from PySide6.QtCore import Qt
        from desktop.session_bridge import SessionBridge
        from desktop.pages.upload_page import UploadPage

        bridge = SessionBridge()
        up = UploadPage(bridge)
        try:
            bridge.set_df(pl.DataFrame({"city": ["Berlin", "Paris"], "val": [1.0, 2.0]}))
            up.resize(1200, 720)
            up.show()
            _APP.processEvents()

            cm = up._column_manager_panel
            dc = up._data_cleaner_panel
            dt = up._dtype_transformer_panel

            # Column Manager left settings pane is uncapped, hugged close to inputs by default,
            # and hides both the label & widget for 'Target to replace' in Create mode
            cm_left = cm.body_splitter.widget(0)
            self.assertGreater(cm_left.maximumWidth(), 1000)
            self.assertGreaterEqual(cm.body_splitter.handleWidth(), 6)
            sizes = cm.body_splitter.sizes()
            self.assertGreaterEqual(sizes[0], 420)
            self.assertLessEqual(sizes[0], 660)
            self.assertGreaterEqual(sizes[1], 300)
            lbl_replace = cm._add_form.labelForField(cm.cmb_replace_col)
            self.assertIsNotNone(lbl_replace)
            self.assertFalse(lbl_replace.isVisible())

            # Preview & Impact has both H and V scrollbars enabled
            self.assertEqual(cm.preview_scroll.horizontalScrollBarPolicy(), Qt.ScrollBarAsNeeded)
            self.assertEqual(cm.preview_scroll.verticalScrollBarPolicy(), Qt.ScrollBarAsNeeded)
            self.assertEqual(cm.table_preview.horizontalScrollBarPolicy(), Qt.ScrollBarAsNeeded)
            self.assertEqual(cm.table_preview.verticalScrollBarPolicy(), Qt.ScrollBarAsNeeded)

            # Data Cleaner & Dtype Transformer expose horizontal splitters too
            self.assertEqual(len(dc._tab_splitters), 7)
            self.assertEqual(dt._body_splitter.orientation(), Qt.Horizontal)

            # Synchronized resize propagates across Column Manager, Data Cleaner & Dtype Transformer
            up._sync_transform_settings_width(cm, 620)
            up._transform_tabs.setCurrentWidget(dc)
            _APP.processEvents()
            self.assertGreaterEqual(dc._tab_splitters[0].sizes()[1], 400)
            up._transform_tabs.setCurrentWidget(dt)
            _APP.processEvents()
            self.assertGreaterEqual(dt._body_splitter.sizes()[1], 400)

            # Merged column-filter dropdown + universal search
            self.assertEqual(up.cmb_filter_col.itemText(0), "All columns")
            self.assertEqual(up.cmb_filter_col.itemText(1), "city")
            up.cmb_filter_col.setCurrentText("city")
            up._pending_search_text = "Berlin"
            self.assertEqual(up._current_view_df().height, 1)

            # Switch editor row height avoids clipping while editing
            cm.cmb_calc_type.setCurrentText("Map Values (SWITCH / Exact Lookup)")
            self.assertGreaterEqual(cm.tbl_switch.verticalHeader().defaultSectionSize(), 34)

            # Real dataset weather_code complete unique list (all 13 distinct codes, no 10-row cutoff)
            weather_csv = ROOT / "extra(Do Not Delete)" / "historical_weather_data.csv"
            if weather_csv.exists():
                from services.data_profiler import profile_column
                wdf = pl.read_csv(str(weather_csv))
                prof = profile_column(wdf, "weather_code", sample_max=None)
                top = prof["distribution"]["top_values"]
                self.assertEqual(len(top), 13)
                self.assertTrue(prof["distribution"]["is_complete_unique"])
                self.assertEqual(sum(r["count"] for r in top), 14_868)
                counts = {r["value"]: r["count"] for r in top}
                self.assertEqual(counts["3"], 5147)
                self.assertEqual(counts["71"], 382)
                self.assertEqual(counts["75"], 169)
                self.assertEqual(counts["65"], 74)
        finally:
            up.close()
            up.deleteLater()
            _APP.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
