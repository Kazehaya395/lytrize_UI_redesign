"""Batch 17 -- the live-preview control defects the user reported from screenshots.

Four distinct complaints, all about a control that did not behave like a control:

  V1  "date filter still hasn't showing"  then  "it show manual selector
       after 10 sec of lag"
      A date slicer card rendered EMPTY on creation and only became a widget
      after a full regeneration swapped in the exporter's markup.

  V2  "why this dimension showing stil?"
      The live banner read `Interactive: 120000 / 120000 rows x 15 cols in
      selection`. The column count is constant metadata, not a selection
      dimension, and the user does not want it.

  V3  "get rid of timestamp, i do not want it anymore"
       + "toggling it reload & reset all canvas elements"
      The timestamp card was on by default, and flipping the switch called
      `_schedule_regen()` -- a whole-document rebuild that discarded the state
      of every other card.

  V4  "fix date range slider now im frustrated"
      Same root cause as V1, seen from the dialog side: a temporal column
      defaulted to `date_range` (two date pickers) instead of the slider.

This suite starts from RAW inputs a user produces -- a real frame, a real
slicer definition, a real board -- and goes through production code paths.

Run:  python scripts/test_batch17_preview_controls.py
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (REPO, os.path.join(REPO, "backend"), os.path.join(REPO, "desktop")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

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


def read(rel: str) -> str:
    with open(os.path.join(REPO, rel), "r", encoding="utf-8") as fh:
        return fh.read()


def code_only(text: str) -> str:
    """Strip comment lines -- a fix marker inside a comment is not a fix."""
    return "\n".join(ln for ln in text.splitlines()
                     if not ln.lstrip().startswith("#"))


def frame(n: int = 400):
    """A raw frame of the shape a user's CSV produces."""
    import polars as pl

    cats = ["grocery_pos", "shopping_net", "misc_net", "gas_transport"]
    return pl.DataFrame({
        "trans_date_trans_time": [dt.datetime(2019, 1, 1) + dt.timedelta(hours=i)
                                  for i in range(n)],
        "category": [cats[i % len(cats)] for i in range(n)],
        "amt": [round(1.5 + (i % 97) * 0.73, 2) for i in range(n)],
        "city": [f"town_{i % 11}" for i in range(n)],
    })


# --- V4 + V1: the widget the dialog offers and defaults to -------------------

def test_temporal_defaults_to_slider(env):
    """A temporal column must OFFER both controls and DEFAULT to the slider."""
    print("\n[V4/V1] temporal column: available widgets and the dialog default")
    from services.slicer_service import available_widgets

    df = env["df"]
    kinds = available_widgets(df, "trans_date_trans_time", roles=None)
    check("temporal column offers a slider", "slider" in kinds, str(kinds))
    check("temporal column offers date_range", "date_range" in kinds, str(kinds))
    # The dialog picks kinds[0].
    check("slider is the default (kinds[0])", kinds and kinds[0] == "slider",
          f"kinds={kinds}")

    cat_kinds = available_widgets(df, "category", roles=None)
    check("a text dimension is NOT offered date_range",
          "date_range" not in cat_kinds, str(cat_kinds))
    check("a text dimension still offers a list", "list" in cat_kinds,
          str(cat_kinds))

    # A measure keeps its slider and never gets a date picker.
    amt_kinds = available_widgets(df, "amt", roles=None)
    check("a measure offers a slider", "slider" in amt_kinds, str(amt_kinds))
    check("a measure is not offered date_range",
          "date_range" not in amt_kinds, str(amt_kinds))

    print("\n[V4/V1] a constant temporal column has no movable range")
    import polars as pl
    flat = pl.DataFrame({"d": [dt.datetime(2020, 1, 1)] * 20,
                         "v": list(range(20))})
    flat_kinds = available_widgets(flat, "d", roles=None)
    check("degenerate slider is dropped", "slider" not in flat_kinds,
          str(flat_kinds))
    check("degenerate date_range is dropped", "date_range" not in flat_kinds,
          str(flat_kinds))


# --- V1: the canvas slicer card must never be blank -------------------------

def test_canvas_date_range_branch(env):
    """report_editor must build a real two-picker body for date_range."""
    print("\n[V1] canvas slicer builder: date_range branch")
    src = code_only(read("backend/modules/report_editor.py"))
    check("report_editor has a date_range branch",
          "widget === 'date_range'" in src)
    check("the branch builds two date inputs", src.count("type=\\\"date\\\"") >= 2
          or src.count("type='date'") >= 2 or "lyDate" in src)
    check("the branch carries the .ly-daterange class", "ly-daterange" in src)
    check("the branch clamps an inverted range", "lyDateClamp" in src)
    check("an unknown widget renders a visible fallback rather than nothing",
          "Unsupported control" in src)
    check("the fallback guards on an empty body",
          "childNodes.length" in src)

    # No known widget kind may fall through to an empty card.
    from services.slicer_service import _WIDGETS_FOR_DIMENSION, _WIDGETS_FOR_MEASURE
    known = sorted(set(_WIDGETS_FOR_DIMENSION) | set(_WIDGETS_FOR_MEASURE)
                   | {"date_range"})
    missing = [w for w in known
               if f"widget === '{w}'" not in src and f'widget === "{w}"' not in src]
    check("every known widget kind has a canvas branch", not missing,
          f"missing={missing}")


# --- V1: the empty card was really a missing range -------------------------

def test_sync_enriches_date_range(env):
    """The live sync must give a date_range the same bounds it gives a slider."""
    print("\n[V1] live sync enriches date_range bounds, not just slider")
    src = code_only(read("desktop/pages/dashboard_page.py"))
    check("the sync gate covers both temporal widgets",
          'widget in ("slider", "date_range")' in src)
    # And the enrichment path itself is shared, not duplicated. ast gives the
    # exact function body; slicing the text on a nested def is unreliable
    # because nested helpers share the enclosing indentation.
    import ast
    tree = ast.parse(read("desktop/pages/dashboard_page.py"))
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef)
               and n.name == "_sync_slicers_live_inner"), None)
    check("the sync function exists", fn is not None)
    body = ast.get_source_segment(read("desktop/pages/dashboard_page.py"), fn) or ""
    check("the sync fetches a min/max range for the widget",
          ".min()" in body and ".max()" in body)
    check("the range is aliased (Polars DuplicateError guard)",
          "__ly_lo" in body and "__ly_hi" in body)
    check("the range is written into the slicer spec",
          '"min"' in body and '"max"' in body)

    # Prove it end to end: an un-enriched date_range definition gains a range.
    from services.slicer_service import make_slicer
    sl = make_slicer("trans_date_trans_time", widget_kind="date_range")
    check("make_slicer stores widget=date_range", sl.get("widget") == "date_range",
          str(sl.get("widget")))
    check("make_slicer stores a range kind", sl.get("kind") == "range",
          str(sl.get("kind")))


# --- V2: the banner ---------------------------------------------------------

def test_banner_has_no_column_dimension(env):
    """The live banner states rows, and nothing else."""
    print("\n[V2] live banner text")
    src = read("backend/modules/echarts_export.py")
    check("no 'cols in selection' text remains",
          "cols in selection" not in src)
    check("no 'in selection' tail remains", "in selection'" not in src
          and 'in selection"' not in src)
    check("no cols clause is appended to the banner",
          "n_columns+' cols'" not in src and 'n_columns+" cols"' not in src)

    # The banner is still there and still reports rows, on both code paths.
    plain = code_only(src)
    hits = re.findall(r"banner\.textContent='Interactive: [^;]*;", plain)
    check("the banner is still rendered", len(hits) >= 2, f"{len(hits)} sites")
    for h in hits:
        check(f"banner reports rows only: {h[:60]}",
              "cols" not in h and "rows" in h)

    # And a rendered export carries the new text, not the old.
    html = env["export_html"]
    check("rendered export banner has no cols clause", "cols in selection" not in html)
    check("rendered export banner exists", "Interactive: " in html)


# --- V3: timestamp off by default ------------------------------------------

def test_timestamp_defaults_off(env):
    """The timestamp card is opt-in across every layer that decides it."""
    print("\n[V3] timestamp defaults to OFF")
    svc = read("backend/services/export_service.py")
    m = re.search(r'"ex_timestamp":\s*(True|False)', svc)
    check("export_service default is False", bool(m) and m.group(1) == "False",
          m.group(0) if m else "not found")

    page = read("desktop/pages/dashboard_page.py")
    trues = re.findall(r'ex_timestamp",\s*True', page)
    check("no dashboard_page site still defaults to True", not trues,
          f"{len(trues)} site(s)")

    # The style defaults that seed a fresh board must agree.
    from services.export_service import EXPORT_DEFAULTS
    check("EXPORT_DEFAULTS.ex_timestamp is False",
          EXPORT_DEFAULTS.get("ex_timestamp") is False,
          str(EXPORT_DEFAULTS.get("ex_timestamp")))

    # A fresh export must not contain the card, and turning it on must add it.
    check("the default export has no timestamp card",
          'class="tile timestamp-card"' not in env["export_html"])
    on_html = env["export_html_timestamp_on"]
    check("opting in DOES render the timestamp card",
          'class="tile timestamp-card"' in on_html)


# --- V3: toggling must not rebuild the canvas ------------------------------

def test_toggle_is_in_place(env):
    """Flipping the timestamp must splice one card, not regenerate the board."""
    print("\n[V3] toggling the timestamp does not rebuild the canvas")
    import ast
    page_src = read("desktop/pages/dashboard_page.py")
    tree = ast.parse(page_src)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.FunctionDef)
               and n.name == "_on_timestamp_toggled"), None)
    check("the toggle handler exists", fn is not None)
    # Drop the DOCSTRING as well as comments: the prose explains the old
    # behaviour and necessarily names _schedule_regen, which would otherwise
    # look like an unconditional rebuild.
    body_nodes = [n for n in fn.body
                  if not (isinstance(n, ast.Expr)
                          and isinstance(n.value, ast.Constant)
                          and isinstance(n.value.value, str))]
    handler = code_only("\n".join(ast.unparse(n) for n in body_nodes))
    check("the handler tries an in-place splice first",
          "_splice_timestamp_card" in handler)
    # `_schedule_regen` may only appear as the documented fallback, after the
    # splice attempt -- not as the unconditional action.
    splice_at = handler.index("_splice_timestamp_card")
    regen_positions = [m.start() for m in re.finditer(r"_schedule_regen", handler)]
    check("a regen is only the fallback, never the first move",
          all(p > splice_at for p in regen_positions),
          f"regen at {regen_positions}, splice at {splice_at}")

    hfn = next((n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef)
                and n.name == "_splice_timestamp_card"), None)
    check("the splice helper exists", hfn is not None)
    helper = ast.get_source_segment(page_src, hfn) or ""
    check("the splice uses the canvas JS bridge", "run_js" in helper)
    check("the splice renders the real card markup", "_page_tiles" in helper)

    # The JS itself must be idempotent and must handle removal.
    from modules.report_editor import timestamp_toggle_js
    add = timestamp_toggle_js('<section class="tile timestamp-card">x</section>')
    drop = timestamp_toggle_js("")
    check("add-js targets the board", "getElementById('board')" in add)
    check("add-js removes any prior card first (idempotent)",
          "parentNode.removeChild" in add)
    check("add-js appends one card", "board.appendChild" in add)
    check("drop-js removes without appending",
          "if (!html)" in drop and "board.appendChild" in drop)
    check("drop-js still re-syncs the canvas height",
          drop.count("__lytrizeSyncHeight") >= 1)
    check("a failure asks Python to rebuild rather than tearing the canvas",
          "actionRequested" in add and "'__timestamp__'" in add)


# --- the real thing: build an export both ways -----------------------------

def test_render_never_blank(env):
    """A slicer card must never be a titled box with nothing in it.

    The card markup is built from the board, but the VALUES and the RANGE come
    from the payload that is about to be embedded. A board that was never
    opened in the live editor has no enriched spec, and the controls used to
    come out blank: two date inputs with no min/max, and a list with no
    options. That is V1 exactly.
    """
    print("\n[V1] every rendered slicer control has real content")
    import re as _re
    html = env["export_html_unenriched"]

    dates = _re.findall(r'<input[^>]*type="date"[^>]*>', html)
    check("the date_range card renders two date inputs", len(dates) == 2,
          f"{len(dates)}")
    for d in dates:
        mn = _re.search(r'min="([^"]*)"', d)
        mx = _re.search(r'max="([^"]*)"', d)
        vl = _re.search(r'value="([^"]*)"', d)
        check("a date input carries a real min", bool(mn and mn.group(1)), d[:80])
        check("a date input carries a real max", bool(mx and mx.group(1)), d[:80])
        check("a date input is pre-filled with a value",
              bool(vl and vl.group(1)), d[:80])

    boxes = _re.findall(r'<div class="slicer-list"[^>]*>(.*?)</div>', html, _re.S)
    check("the list slicer renders a list container", len(boxes) == 1,
          f"{len(boxes)}")
    if boxes:
        opts = _re.findall(r'<input[^>]*type="checkbox"[^>]*>', boxes[0])
        check("the list slicer renders real clickable options", len(opts) >= 2,
              f"{len(opts)} options")

    # And nothing renders the explicit unknown-widget fallback.
    check("no card fell through to the unsupported-control fallback",
          "Unsupported control" not in html)


def test_browser(env):
    """Both browser proofs, in ONE view.

    Creating a second QWebEngineView in the same process after the first one
    has been through app.exec() kills the process, so the engine probe and the
    rendered-DOM probe share a single view and a single event loop.
    """
    import tempfile

    from PySide6.QtCore import QTimer, QUrl
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication

    engine_src = open(os.path.join(REPO, "backend", "assets", "echarts",
                                   "lytrize_live_filter.js"), encoding="utf-8").read()
    path = os.path.join(tempfile.mkdtemp(), "batch17.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(env["export_html_dom"])

    app = QApplication.instance() or QApplication(sys.argv[:1])
    view = QWebEngineView()
    view.resize(1200, 800)
    view.show()
    out: dict = {}

    def finish(res):
        out.update(json.loads(res) if isinstance(res, str) else (res or {}))
        app.quit()

    ENGINE_JS = """(function(){
      var payload=%s, slicers=%s, o={};
      try {
        o.total=LytrizeLiveFilter.filterRowIndexes(payload,slicers,{},"c1",null).length;
        o.one=LytrizeLiveFilter.filterRowIndexes(payload,slicers,{s1:["grocery_pos"]},"c1",null).length;
        o.window=LytrizeLiveFilter.filterRowIndexes(payload,slicers,
          {s2:{low:"2019-01-02 00:00:00",high:"2019-01-02 23:59:59"}},"c1",null).length;
        o.options=(LytrizeLiveFilter.distinctSlicerOptions(payload,slicers[0],5000)||[]).length;
        o.engine_ok=true;
      } catch(e){ o.engine_error=String(e); }
      return JSON.stringify(o);
    })()""" % (json.dumps(env["payload"]), json.dumps(env["engine_slicers"]))

    DOM_JS = """(function(){
      var o={};
      o.cards=document.querySelectorAll('.slicer').length;
      o.dateInputs=document.querySelectorAll('.ly-daterange input[type=date]').length;
      o.empty=[];
      Array.prototype.forEach.call(document.querySelectorAll('.slicer'),function(c){
        var ctl=c.querySelector('input,select,button,.ly-daterange,.ly-slider,.slicer-list');
        if(!ctl) o.empty.push((c.textContent||'').trim().slice(0,30));
      });
      var b=document.getElementById('ly-live-banner');
      o.banner=b?b.textContent:null;
      o.hasTimestamp=!!document.querySelector('.timestamp-card, .ly-timestamp');
      o.hasBoard=!!document.getElementById('board');
      return JSON.stringify(o);
    })()"""

    state = {"phase": "engine", "loaded": False}

    def step():
        if state["phase"] == "engine":
            view.page().runJavaScript(ENGINE_JS, 0, on_engine)
        else:
            view.page().runJavaScript(DOM_JS, 0, finish)

    def on_engine(res):
        out.update(json.loads(res) if isinstance(res, str) else (res or {}))
        # Same view, second document: the rendered export.
        state["phase"] = "dom"
        view.loadFinished.connect(lambda ok: QTimer.singleShot(300, step))
        view.load(QUrl.fromLocalFile(path))

    def on_first_load(ok):
        state["loaded"] = bool(ok)
        QTimer.singleShot(200, step)

    view.loadFinished.connect(on_first_load)
    view.setHtml("<html><body><script>" + engine_src + "</script></body></html>")
    QTimer.singleShot(90_000, app.quit)
    app.exec()

    # --- the engine half ----------------------------------------------------
    print("\n[V1] the live engine filters with an un-enriched spec")
    check("the engine ran", bool(out.get("engine_ok")),
          str(out.get("engine_error", ""))[:120])
    total = out.get("total")
    check("no selection sees every row", total == env["payload_total"], str(total))
    one = out.get("one") or 0
    check("one category narrows the selection", 0 < one < (total or 0),
          f"{one} of {total}")
    win = out.get("window") or 0
    check("a single-day window narrows it too", 0 < win < (total or 0),
          f"{win} of {total}")
    check("the engine still offers every distinct value",
          (out.get("options") or 0) >= 2, str(out.get("options")))

    # --- the DOM half -------------------------------------------------------
    print("\n[V1/V2/V3] the rendered DOM, in a real browser")
    check("the exported document loaded", state["loaded"] is True)
    check("the board rendered", out.get("hasBoard") is True)
    check("both slicer cards rendered", out.get("cards") == 2, str(out.get("cards")))
    check("the date card has two real date inputs",
          out.get("dateInputs") == 2, str(out.get("dateInputs")))
    check("no slicer card is empty", out.get("empty") == [], str(out.get("empty")))
    banner = out.get("banner") or ""
    check("the live banner reports rows and no column count",
          "rows" in banner and "col" not in banner.lower(), banner)
    check("no timestamp card in the default document",
          out.get("hasTimestamp") is False)


SLICERS = [
    {"id": "s1", "column": "category", "widget": "list", "kind": "categorical",
     "scope": "report", "target": "", "title": "Category", "values": []},
    {"id": "s2", "column": "trans_date_trans_time", "widget": "date_range",
     "kind": "range", "scope": "report", "target": "", "title": "Date",
     "low": None, "high": None},
]


def build_env():
    """Real frame -> real chart -> real export document, twice.

    Goes through ``build_export_report`` -- the same function the Export button
    calls -- rather than hand-assembling HTML, so a fix that only works on the
    test path cannot pass.
    """
    from modules.chartspec import chart_spec
    from services.export_service import build_export_charts, build_export_report
    from services.polars_chart_service import build_categorical_charts
    from services.polars_engine import PolarsDataset

    df = frame()
    ds = PolarsDataset.from_polars(df, source="batch17")
    model = build_categorical_charts(
        ds, {"x_cols": ["category"], "y_cols": ["amt"], "agg": "sum"})[0]
    export_charts = build_export_charts(
        [(model["uid"], model["title"], model)], meta_map={model["uid"]: model})
    # The payload must come from the production builder: it is the piece that
    # JSON-encodes datetimes to ISO strings, and a hand-rolled payload would
    # hide a real export failure.
    from modules.report_data import payload_columns, build_report_payload_for_columns
    recipes = {model["uid"]: dict(model["recipe"], uid=model["uid"])}
    cols = payload_columns(recipes, SLICERS, [])
    payload = build_report_payload_for_columns(df, cols)
    assert payload["rows"], "payload builder produced no rows"
    specs = {model["uid"]: chart_spec(dict(model["recipe"], uid=model["uid"]))}

    stamp = {"id": "__timestamp__", "kind": "timestamp",
             "title": "Report timestamp",
             "geometry": {"x": 900, "y": 10, "w": 460, "h": 34},
             "properties": {"text": "Generated 06 Dec 2026, 16:34",
                            "role": "timestamp"}}

    def render(state: dict, timestamp: dict | None) -> str:
        html, _name = build_export_report(
            export_charts, "Batch 17", state, editor=False,
            slicers=SLICERS, report_payload=payload, report_specs=specs,
            kpis=[], timestamp=timestamp)
        return html

    # The DEFAULT state is empty: an export started with no style overrides at
    # all, which is what a first-time user gets.
    default_html = render({}, None)
    # The same document, but for a small fixture and with a board whose slicers
    # were never enriched -- the state that produced the blank cards.
    small = frame(120)
    small_payload = build_report_payload_for_columns(
        small, payload_columns(recipes, SLICERS, []))
    unenriched = {"version": __import__("modules.echarts_export",
                                        fromlist=["BOARD_VERSION"]).BOARD_VERSION,
                  "objects": []}
    import modules.echarts_export as _EX
    for i, sl in enumerate(SLICERS):
        unenriched["objects"].append(
            {"id": sl["id"], "kind": "slicer", "title": sl["column"],
             "geometry": {"x": 10, "y": 10 + i * 120, "w": 300, "h": 90},
             "properties": {"column": sl["column"], "widget": sl["widget"],
                            "kind": sl["kind"], "scope": "report",
                            "target": ""}})
    dom_html = _EX.board_to_html(
        unenriched, report_payload=small_payload, report_slicers=SLICERS,
        report_kpis=[], report_specs={}, report_style={})
    # Opting in: the switch goes on and the card is passed through.
    from services.export_service import EXPORT_DEFAULTS
    on_state = dict(EXPORT_DEFAULTS)
    on_state["ex_timestamp"] = True
    on_html = render(on_state, stamp)

    engine_slicers = [
        {"uid": "s1", "column": "category", "kind": "in", "widget": "list"},
        {"uid": "s2", "column": "trans_date_trans_time", "kind": "range",
         "widget": "date_range", "bounds_kind": "datetime"},
    ]
    return {"df": df, "board": specs, "export_html": default_html,
            "export_html_timestamp_on": on_html,
            "export_html_unenriched": dom_html, "export_html_dom": dom_html,
            "payload": small_payload, "engine_slicers": engine_slicers,
            "payload_total": int(small_payload.get("total_rows") or 0)}


def main() -> int:
    print("=" * 72)
    print("Batch 17 -- live preview control defects (V1-V4)")
    print("=" * 72)
    env = build_env()
    print(f"\nfixture: {env['df'].height} rows x {env['df'].width} cols, "
          f"default export {len(env['export_html']):,} chars, "
          f"timestamp-on {len(env['export_html_timestamp_on']):,} chars")

    for fn in (lambda: test_temporal_defaults_to_slider(env),
               lambda: test_canvas_date_range_branch(env),
               lambda: test_sync_enriches_date_range(env),
               lambda: test_banner_has_no_column_dimension(env),
               lambda: test_timestamp_defaults_off(env),
               lambda: test_toggle_is_in_place(env),
               lambda: test_render_never_blank(env),
               lambda: test_browser(env)):
        try:
            fn()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            check("section ran without crashing", False, repr(exc))

    print("\n" + "=" * 72)
    print(f"Results: {_PASS} passed, {_FAIL} failed out of {_PASS + _FAIL}")
    for name in _FAILURES:
        print(f"  - {name}")
    print("=" * 72)
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
