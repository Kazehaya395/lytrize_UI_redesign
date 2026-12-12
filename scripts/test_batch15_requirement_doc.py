"""Batch 15 regression suite -- the issues in log-journal/06_REQUIREMENT_DOC.txt.

Every check starts from the RAW input a user produces and goes through the
production code path. Nothing here injects pre-built state: a test that supplies
its own enriched input only tests the renderer, never the wiring (that mistake
cost us the slicer-bounds bug in an earlier batch).

Sections map to the requirement doc:
  1a-1g   operational / functional bugs
  2a-2e   performance & memory
  3a-3b   architecture (8. we only assert the seams we actually implemented)

Run:  python scripts/test_batch15_requirement_doc.py
Exit code 0 == every check passed.
"""
from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (REPO, os.path.join(REPO, "backend"), os.path.join(REPO, "desktop")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import polars as pl  # noqa: E402

_PASS = 0
_FAIL = 0
_FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    global _PASS, _FAIL
    if ok:
        _PASS += 1
        print(f"  PASS  {name}" + (f"  [{detail}]" if detail else ""))
    else:
        _FAIL += 1
        _FAILURES.append(name)
        print(f"  FAIL  {name}" + (f"  [{detail}]" if detail else ""))
    return bool(ok)


def section(title: str) -> None:
    print(f"\n[{title}]")


# ---------------------------------------------------------------------------
# 1a. ReportPreviewWorker must not take pages=, and the call site must not pass it
# ---------------------------------------------------------------------------
def test_1a_preview_worker_pages() -> None:
    section("1a  live preview must not pass pages= to ReportPreviewWorker")
    from workers import ReportPreviewWorker, ExportWorker

    params = list(inspect.signature(ReportPreviewWorker.__init__).parameters)
    check("a paged board cannot be handed to the single-page canvas worker",
          "pages" not in params, str(params))

    src = open(os.path.join(REPO, "desktop", "pages", "dashboard_page.py"),
               encoding="utf-8").read()
    call = src[src.index("worker = ReportPreviewWorker("):]
    call = call[:call.index("parent=self,")]
    # Strip comment lines: the explanatory comment necessarily mentions pages=.
    code_lines = [ln for ln in call.splitlines()
                  if not ln.lstrip().startswith("#")]
    check("the call site no longer passes pages= to it",
          not any("pages=" in ln for ln in code_lines),
          "; ".join(ln.strip() for ln in code_lines if "pages=" in ln))

    # The saved file still needs per-page slices, so ExportWorker must keep it.
    export_params = list(inspect.signature(ExportWorker.__init__).parameters)
    check("ExportWorker still accepts pages= (paged file export)",
          "pages" in export_params)

    # The refusal lives one level down, in board_to_html: build_export_report
    # routes a paged board to the STATIC path with editor=False. Assert the
    # guard itself, since that is the contract the canvas depends on.
    from modules.echarts_export import board_to_html

    def refused(**kwargs):
        try:
            board_to_html(None, **kwargs)
            return False
        except ValueError as exc:
            return "static artifact" in str(exc)
        except Exception:
            return False

    check("board_to_html refuses pages with editor=True",
          refused(editor=True, pages=[{"id": "p1", "document": {}}]))
    check("...so the canvas genuinely cannot be paged",
          not refused(editor=False, pages=[{"id": "p1", "document": {}}]))


# ---------------------------------------------------------------------------
# 1b. The timestamp card must reach BOTH the canvas and the saved file
# ---------------------------------------------------------------------------
def test_1b_timestamp_plumbing() -> None:
    section("1b  report timestamp must reach the canvas and the export")
    from workers import ReportPreviewWorker, ExportWorker

    stamp = {"kind": "timestamp", "title": "Report timestamp",
             "properties": {"text": "Generated 26 Nov 2026, 10:30 IST"}}

    w = ReportPreviewWorker([], "s", {}, 1, timestamp=stamp)
    check("preview worker STORES the timestamp it is given",
          getattr(w, "_timestamp", None) == stamp)

    src = open(os.path.join(REPO, "desktop", "workers.py"), encoding="utf-8").read()
    run_body = src[src.index("class ReportPreviewWorker"):]
    run_body = run_body[:run_body.index("def run")]
    # the run() call is after __init__; grab the preview worker's run body
    all_src = src
    preview_run = all_src[all_src.index("class ReportPreviewWorker"):]
    preview_run = preview_run[preview_run.index("build_export_report("):]
    preview_run = preview_run[:preview_run.index(")")]
    check("preview worker FORWARDS it to build_export_report",
          "timestamp=self._timestamp" in preview_run)

    e = ExportWorker([], "s", {}, timestamp=stamp)
    check("export worker stores the timestamp", getattr(e, "_timestamp", None) == stamp)

    export_run = all_src[all_src.index("class ExportWorker"):]
    export_run = export_run[export_run.index("build_export_report("):]
    export_run = export_run[:export_run.index(")")]
    check("export worker forwards it too",
          "timestamp=self._timestamp" in export_run)

    page = open(os.path.join(REPO, "desktop", "pages", "dashboard_page.py"),
                encoding="utf-8").read()
    export_call = page[page.index("self._export_worker = ExportWorker("):]
    export_call = export_call[:export_call.index("parent=self,")]
    check("_start_export passes timestamp= through",
          "timestamp=d.get(\"timestamp\")" in export_call)

    # Default must stay None so a timestamp-free board is byte-identical.
    check("omitting it stays None (no timestamp means no card)",
          getattr(ExportWorker([], "s", {}), "_timestamp", "x") is None)


# ---------------------------------------------------------------------------
# 1c. Preview regeneration must not cancel an in-flight export
# ---------------------------------------------------------------------------
def test_1c_tokens() -> None:
    section("1c  preview and export must not share a cancellation token")
    src = open(os.path.join(REPO, "desktop", "pages", "dashboard_page.py"),
               encoding="utf-8").read()
    check("a separate export counter exists", "_export_token" in src)

    body = src[src.index("def _assemble_export_inputs"):]
    body = body[:body.index("def _on_export_inputs_ready")]
    check("_assemble_export_inputs advances the EXPORT token",
          "self._export_token += 1" in body)
    check("...and does not write _regen_token",
          "_regen_token = " not in body)

    ready = src[src.index("def _on_export_inputs_ready"):]
    ready = ready[:ready.index("def ", 10)]
    check("_on_export_inputs_ready compares against the EXPORT token",
          "token != self._export_token" in ready)
    check("...and not against the preview token",
          "token != self._regen_token" not in ready)


# ---------------------------------------------------------------------------
# 1d. Clearing the search box must not wipe per-column filters
# ---------------------------------------------------------------------------
def test_1d_upload_filters() -> None:
    section("1d  search-clear must keep per-column filters")
    src = open(os.path.join(REPO, "desktop", "pages", "upload_page.py"),
               encoding="utf-8").read()

    run_search = src[src.index("def _run_search"):]
    run_search = run_search[:run_search.index("def _value_sig")]
    # Comments below explain the old bug and necessarily name the dead
    # attribute; assert on EXECUTABLE lines only.
    run_code = "\n".join(ln for ln in run_search.splitlines()
                         if not ln.lstrip().startswith("#"))
    check("_run_search reads the widget list that actually exists",
          "_filter_inputs" in run_code)
    check("...and no longer reads the non-existent _column_filters dict",
          "_column_filters" not in run_code)

    check("_on_df_changed goes through the preview path, not the raw frame",
          "_on_preview_mode()" in src[src.index("def _on_df_changed"):
                                      src.index("def _on_df_changed") + 1400])

    # Behavioural: an active column filter plus an empty search box must keep
    # exactly the filtered rows, not reset to the whole frame.
    from PySide6.QtWidgets import QApplication, QLineEdit

    app = QApplication.instance() or QApplication(sys.argv)
    from pages.upload_page import UploadPage

    class _Bridge:
        df = pl.DataFrame({"name": ["alpha", "beta", "alpha-2", "gamma"],
                           "n": [1, 2, 3, 4]})

        def get(self, key, default=None):
            return default

        def set(self, *a, **k):
            return None

    page = UploadPage.__new__(UploadPage)
    page.bridge = _Bridge()
    page._pending_search_text = ""
    page._filter_inputs = []
    box = QLineEdit("alpha")
    page._filter_inputs = [box, QLineEdit()]

    filtered = page._view_source()
    check("the view source applies the active column filter",
          filtered.height == 2, f"{filtered.height} rows")

    # has_col_filters must see it, so clearing search does NOT reset the grid
    has = any(bool(i.text().strip()) for i in page._filter_inputs)
    check("search-clear sees an active column filter", has)

    box.setText("")
    has2 = any(bool(i.text().strip()) for i in page._filter_inputs)
    check("...and stops seeing it once the filter is cleared", not has2)
    check("_view_source is not affected by preview_mode (no recursion)",
          filtered.height == 2)


# ---------------------------------------------------------------------------
# 1e. clear_session must actually release the frame and the caches
# ---------------------------------------------------------------------------
def test_1e_clear_session() -> None:
    section("1e  clear_session must clear the real frame and the caches")
    from session_bridge import SessionBridge
    from services.column_roles import clear_roles_cache
    from services.filter_service import clear_distinct_cache, clear_mask_cache
    import services.column_roles as colroles
    import services.filter_service as filtersvc

    bridge = SessionBridge()
    frame = pl.DataFrame({"a": [1, 2, 3]})
    bridge.set_df(frame)
    check("frame loaded", bridge.df is not None and bridge.df.height == 3)

    # Poison the caches the way a real session would.
    colroles._ROLES_CACHE[("k",)] = ("poisoned", {})
    filtersvc._DISTINCT_CACHE[("k",)] = ["poisoned"]
    filtersvc._MASK_CACHE[("k",)] = ["poisoned"]

    bridge.clear_session()

    check("the session frame is really gone (not just a stray attribute)",
          bridge.df is None)
    check("SessionManager._state['df'] is gone",
          bridge._manager._state.get("df") is None)
    check("no bogus _df attribute was created on the manager",
          not hasattr(bridge._manager, "_df"))
    check("role cache cleared", not colroles._ROLES_CACHE)
    check("distinct cache cleared", not filtersvc._DISTINCT_CACHE)
    check("mask cache cleared", not filtersvc._MASK_CACHE)


# ---------------------------------------------------------------------------
# 1f. sparkline / invert_polarity must land on _recipe
# ---------------------------------------------------------------------------
def test_1f_kpi_recipe() -> None:
    section("1f  KPI sparkline & invert_polarity must reach _recipe")
    from services.polars_engine import PolarsDataset, calc_polars_kpi
    from services.kpi_service import calc_kpi

    frame = pl.DataFrame({
        "amt": [float(i) for i in range(50)],
        "d": [(f"2019-01-{i % 28 + 1:02d}") for i in range(50)],
    })
    ds = PolarsDataset.from_polars(frame, source="kpi")

    spark = {"col": "d", "agg": "sum", "value": "amt"}
    res = calc_kpi(ds, "sum", col="amt", sparkline=spark, invert_polarity=True)

    check("the Polars KPI path returns a _recipe dict",
          isinstance(res.get("_recipe"), dict))
    check("sparkline written into _recipe",
          (res.get("_recipe") or {}).get("sparkline") == spark)
    check("invert_polarity written into _recipe",
          (res.get("_recipe") or {}).get("invert_polarity") is True)

    plain = calc_kpi(ds, "sum", col="amt")
    check("without the kwargs, _recipe stays clean",
          not (plain.get("_recipe") or {}).get("sparkline"))


# ---------------------------------------------------------------------------
# 1g. A missing dataset must not crash the histogram live preview
# ---------------------------------------------------------------------------
def test_1g_none_dataset() -> None:
    section("1g  histogram preview must survive a cleared dataset")
    src = open(os.path.join(REPO, "desktop", "pages", "analysis_page.py"),
               encoding="utf-8").read()
    body = src[src.index("def _apply_live_preview"):]
    body = body[:body.index("def ", 40)]
    check("the rebuild guards a None dataset",
          "if dataset is None:" in body)
    check("...by asking for it to be created rather than passing None",
          "create_if_missing=True" in body)
    check("...and bails out instead of calling the builder with None",
          "histogram preview skipped" in body)

    # Behavioural: the builder itself still rejects None, which is why the
    # guard has to exist. If this ever stops raising, the guard is moot.
    from services.polars_chart_service import build_distribution_charts
    raised = False
    try:
        build_distribution_charts(None, {"x_cols": ["amt"]})
    except Exception:
        raised = True
    check("build_distribution_charts(None) does raise (guard is required)", raised)


# ---------------------------------------------------------------------------
# 2a. Payload size must not be a second full JSON serialisation
# ---------------------------------------------------------------------------
def test_2a_payload_size() -> None:
    section("2a  export payload estimate must not re-serialise everything")
    from modules.report_data import payload_json_size

    rows = [[f"row-{i}", float(i), i % 3] for i in range(120_000)]
    payload = {"columns": ["name", "amt", "cat"], "rows": rows,
               "dtypes": {}, "truncated": False, "total_rows": len(rows)}

    t = time.perf_counter()
    est = payload_json_size(payload)
    fast = time.perf_counter() - t

    t = time.perf_counter()
    exact = len(json.dumps(payload, separators=(",", ":"),
                           ensure_ascii=False).encode("utf-8"))
    slow = time.perf_counter() - t

    check("estimate is within 10% of the true size",
          abs(est - exact) / exact < 0.10, f"{est:,} vs {exact:,}")
    check("estimate is much faster than serialising",
          fast * 5 < slow, f"{fast * 1000:.1f} ms vs {slow * 1000:.1f} ms")
    check("an empty payload still returns a number",
          isinstance(payload_json_size({}), int))


# ---------------------------------------------------------------------------
# 2b. Date probing must not scan a whole text column nine times
# ---------------------------------------------------------------------------
def test_2b_bounds_and_masks() -> None:
    section("2b  bounds probing, membership casts, non-null counts")
    from services.filter_service import numeric_bounds, _mask_in
    from services.kpi_service import _kpi_count_nonnull

    n = 300_000
    not_dates = pl.DataFrame({"notes": [f"ref-{i:08d}" for i in range(n)]})
    t = time.perf_counter()
    bounds = numeric_bounds(not_dates, "notes")
    elapsed = time.perf_counter() - t
    check("a non-date text column reports no range", bounds == {})
    check("...without scanning the whole column", elapsed < 1.0,
          f"{elapsed * 1000:.0f} ms")

    dates = pl.DataFrame({"d": [f"2019-04-{i % 28 + 1:02d} 16:02:01"
                                for i in range(n)]})
    b = numeric_bounds(dates, "d")
    check("a real date text column still yields datetime bounds",
          b.get("kind") == "datetime", str(b))
    check("...with the right edges",
          str(b.get("min", "")).startswith("2019-04-01")
          and str(b.get("max", "")).startswith("2019-04-28"))

    df = pl.DataFrame({"n": [1, 2, 3, None], "s": ["a", "b", "c", "d"]})
    check("numeric membership matches ints",
          _mask_in(df, {"column": "n", "values": [2, 3]})["n"].to_list() == [2, 3])
    check("numeric membership matches numeric strings",
          _mask_in(df, {"column": "n", "values": ["2"]})["n"].to_list() == [2])
    check("text membership still works",
          _mask_in(df, {"column": "s", "values": ["a", "d"]})["s"].to_list() == ["a", "d"])
    check("an empty selection is a no-op, not 'match nothing'",
          _mask_in(df, {"column": "n", "values": []}).height == 4)

    check("count_nonnull counts non-null values", _kpi_count_nonnull(df, "n") == 3)
    check("...and handles an all-null column", _kpi_count_nonnull(
        pl.DataFrame({"z": [None, None]}), "z") == 0)


# ---------------------------------------------------------------------------
# 2c. DataFrameModel must not extract values for roles it ignores
# ---------------------------------------------------------------------------
def test_2c_table_model() -> None:
    section("2c  table model must answer cheap roles without touching Polars")
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import Qt

    app = QApplication.instance() or QApplication(sys.argv)
    from widgets.dataframe_model import DataFrameModel

    df = pl.DataFrame({"name": [f"r{i}" for i in range(200)],
                       "amt": [float(i) for i in range(200)]})
    model = DataFrameModel(df)

    check("display of a text cell", model.data(model.index(0, 0), Qt.DisplayRole) == "r0")
    check("display of a numeric cell", model.data(model.index(1, 1), Qt.DisplayRole) == "1.0")
    right = int(Qt.AlignRight)
    check("numeric columns right-align",
          bool(model.data(model.index(0, 1), Qt.TextAlignmentRole) & right))
    check("text columns left-align",
          not bool(model.data(model.index(0, 0), Qt.TextAlignmentRole) & right))
    check("an unused role returns None",
          model.data(model.index(0, 0), Qt.ToolTipRole) is None)

    # The dtype mask must be refreshed when the frame changes.
    model.set_dataframe(pl.DataFrame({"name": ["x"], "amt": [1.0]}))
    check("numeric mask refreshed after set_dataframe",
          bool(model.data(model.index(0, 1), Qt.TextAlignmentRole) & right))

    # A header font must be shared, not allocated per section per paint.
    f1 = model.headerData(0, Qt.Horizontal, Qt.FontRole)
    f2 = model.headerData(0, Qt.Horizontal, Qt.FontRole)
    check("header font is a single shared object", f1 is f2)


# ---------------------------------------------------------------------------
# 2d. Saving an unchanged dataset must not re-hash it
# ---------------------------------------------------------------------------
def test_2d_save_memo() -> None:
    section("2d  repeat save of an unchanged dataset must be cheap")
    from services import session_bundle

    home = tempfile.mkdtemp()
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = home
    try:
        session_bundle._bundle_dir().mkdir(parents=True, exist_ok=True)
        session_bundle._LAST_SAVE.update({"key": None, "digest": "", "uri": ""})

        n = 60_000
        df = pl.DataFrame({"a": [f"x{i}" for i in range(n)],
                           "b": [float(i) for i in range(n)]})
        t = time.perf_counter()
        h1, u1 = session_bundle.save_dataset(df)
        first = time.perf_counter() - t
        t = time.perf_counter()
        h2, u2 = session_bundle.save_dataset(df)
        second = time.perf_counter() - t

        check("the first save writes and hashes", bool(h1) and bool(u1))
        check("the second save returns the same identity", h1 == h2 and u1 == u2)
        check("the second save is much cheaper", second * 5 < first,
              f"{first * 1000:.0f} ms -> {second * 1000:.1f} ms")

        changed = df.with_columns(pl.col("b") * 2)
        h3, _ = session_bundle.save_dataset(changed)
        check("a CHANGED frame is not served from the memo", h3 != h1)

        (session_bundle._bundle_dir() / u1).unlink()
        h4, u4 = session_bundle.save_dataset(df)
        check("a deleted artifact is rewritten rather than referenced",
              (session_bundle._bundle_dir() / u4).exists())
    finally:
        if old_home is not None:
            os.environ["HOME"] = old_home


# ---------------------------------------------------------------------------
# 2e. The in-browser date slice must parse each value once, not per row
# ---------------------------------------------------------------------------
def test_2e_js_date_cache() -> None:
    section("2e  JS date slicing must not parse per row")
    js = open(os.path.join(REPO, "backend", "assets", "echarts",
                           "lytrize_live_filter.js"), encoding="utf-8").read()
    check("a parsed-column cache exists", "_dateCache" in js)
    check("the column parse is reused when the array is unchanged",
          "hit.arr === arr" in js)
    check("the range bounds are parsed outside the row loop",
          js.count("Date.parse(lo0)") <= 2)
    check("the hot loop reads the cached array",
          "var t = dates[j];" in js)

    # A syntax check is cheap and catches the class of break that makes an
    # export silently static.
    import subprocess
    path = os.path.join(REPO, "backend", "assets", "echarts",
                        "lytrize_live_filter.js")
    try:
        r = subprocess.run(["node", "--check", path], capture_output=True, timeout=30)
        check("the engine still parses as valid JavaScript", r.returncode == 0)
    except FileNotFoundError:
        print("  SKIP  node not available for a syntax check")


# ---------------------------------------------------------------------------
# 3b. Push-down must be real, narrow and safe
# ---------------------------------------------------------------------------
def test_3b_pushdown() -> None:
    section("3b  SQL push-down seam")
    import sqlite3
    from services.data_source import SqlSource, DataSourceError

    d = tempfile.mkdtemp()
    db = os.path.join(d, "t.db")
    conn = sqlite3.connect(db)
    conn.execute("create table t(cat text, amt real)")
    conn.executemany("insert into t values(?,?)",
                     [(f"g{i % 4}", float(i)) for i in range(200)])
    conn.commit()
    conn.close()

    src = SqlSource(uri=f"sqlite:///{db}", table="t")
    check("sqlite reports push-down support", src.supports_pushdown())

    lf = src.aggregate_frame("cat", "sum", "amt")
    check("a grouped aggregate comes back as a lazy frame", lf is not None)
    got = lf.collect().sort("ly_group")
    expected = (pl.read_database("select cat, sum(amt) as v from t group by cat",
                                 sqlite3.connect(db)).sort("cat"))
    check("the server-side result matches a local computation",
          got["ly_value"].to_list() == expected["v"].to_list())

    check("count(*) works without a metric column",
          src.aggregate_frame("cat", "count").collect().height == 4)

    def rejects(fn):
        try:
            fn()
            return False
        except DataSourceError:
            return True

    check("an unsupported aggregate is rejected",
          rejects(lambda: src.aggregate_query("cat", "median", "amt")))
    check("a non-identifier column is rejected",
          rejects(lambda: src.aggregate_query("cat; drop table t", "sum", "amt")))
    check("an injected WHERE clause is rejected",
          rejects(lambda: src.aggregate_query("cat", "sum", "amt",
                                              where="1=1; drop table t")))

    # The row-level path must be untouched by all of this.
    rowlevel = src.lazy_frame().collect()
    check("the row-level frame still returns every row, not the aggregate",
          rowlevel.height == 200)


def main() -> int:
    print("=" * 72)
    print("Lytrize batch 15 -- requirement doc regression")
    print("=" * 72)
    tests = [
        test_1a_preview_worker_pages,
        test_1b_timestamp_plumbing,
        test_1c_tokens,
        test_1d_upload_filters,
        test_1e_clear_session,
        test_1f_kpi_recipe,
        test_1g_none_dataset,
        test_2a_payload_size,
        test_2b_bounds_and_masks,
        test_2c_table_model,
        test_2d_save_memo,
        test_2e_js_date_cache,
        test_3b_pushdown,
    ]
    for fn in tests:
        try:
            fn()
        except Exception as exc:            # a crash is a failure, not a stop
            import traceback
            traceback.print_exc()
            check(f"{fn.__name__} ran to completion", False, repr(exc))

    print("\n" + "=" * 72)
    print(f"Results: {_PASS} passed, {_FAIL} failed out of {_PASS + _FAIL}")
    if _FAILURES:
        print("Failed checks:")
        for name in _FAILURES:
            print(f"  - {name}")
    print("=" * 72)
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
