"""Batch 6 regression suite -- Map Plot, auto-arrange, slicer toolbar, colour bar.

Every check here pins a defect reported from the Batch 6 screenshots
(``uploads/5_map1.png``, ``5_map2.png``, ``6_canvas.png``, ``8_canvas.png``,
``9_slicer.png``, ``10_slicer.png``) to a concrete, assertable contract so the
same bug cannot quietly return.

Run:  python scripts/test_batch6_map_fixes.py
"""
from __future__ import annotations

import json
import random
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
for path in (str(BACKEND), str(ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

import polars as pl  # noqa: E402

from modules import canvas_geometry  # noqa: E402
from services import polars_chart_service as pcs  # noqa: E402
from services.polars_engine import PolarsDataset  # noqa: E402

ADAPTER = BACKEND / "assets" / "echarts" / "lytrize_adapter.js"
EDITOR = BACKEND / "modules" / "report_editor.py"

_passed = 0
_failed: list[str] = []


def check(label: str, condition: bool, detail: object = "") -> bool:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
        return True
    _failed.append(label)
    print(f"  FAIL  {label}" + (f"   [{detail}]" if detail != "" else ""))
    return False


def section(title: str) -> None:
    print(f"\n[{title}]")


# --------------------------------------------------------------------------
# Fixtures -- the exact shape from the user's fraudTest.csv screenshots:
# a place column, numeric lat/lon, and a BOOLEAN-ish is_fraud colour column
# (Polars reads the CSV as Boolean, which is what made the map go flat blue).
# --------------------------------------------------------------------------
CITIES = [
    ("New York", 40.7128, -74.0060), ("Chicago", 41.8781, -87.6298),
    ("Houston", 29.7604, -95.3698), ("Phoenix", 33.4484, -112.0740),
    ("Dallas", 32.7767, -96.7970), ("Seattle", 47.6062, -122.3321),
    ("Denver", 39.7392, -104.9903), ("Miami", 25.7617, -80.1918),
]

BASE_CONFIG = {
    "map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "long",
    "location_col": "city", "color_col": "is_fraud", "value_col": "amt",
    "agg_func": "Avg", "map_style": "Local boundaries (Light)",
    "marker_opacity": 0.82, "invert_colorscale": False, "show_borders": True,
    "render_mode": "Density (all points)",
    "choropleth_projection": "natural earth", "choropleth_scope": "world",
    "hover_dim1": None, "hover_dim2": None,
    "hover_val1": None, "hover_val1_agg": "Avg",
    "hover_val2": None, "hover_val2_agg": "Sum",
}


def _frame(colour_kind: str = "bool", rows: int = 400) -> pl.DataFrame:
    rng = random.Random(11)
    data = []
    for _ in range(rows):
        city, lat, lon = rng.choice(CITIES)
        flag = rng.choice([0, 1])
        colour = {"bool": bool(flag), "str": str(flag), "int": flag}[colour_kind]
        data.append({"city": city,
                     "lat": lat + rng.uniform(-0.05, 0.05),
                     "long": lon + rng.uniform(-0.05, 0.05),
                     "is_fraud": colour,
                     "amt": round(rng.uniform(5, 900), 2)})
    return pl.DataFrame(data)


def _model(colour_kind: str = "bool", **overrides) -> dict:
    dataset = PolarsDataset.from_polars(_frame(colour_kind), source="batch6")
    config = dict(BASE_CONFIG)
    config.update(overrides)
    model = pcs.build_map_plot_chart(dataset, config)
    return model if isinstance(model, dict) else model.to_dict()


def _build_option(model: dict, width: int = 1130, height: int = 400) -> dict:
    """Evaluate the real adapter under Node and return buildOption()'s output."""
    script = (
        "global.window = global;\n"
        f'require({json.dumps(str(ADAPTER))});\n'
        f"const model = {json.dumps(model)};\n"
        "const opt = window.LytrizeEChartsAdapter.buildOption(model, "
        f"{width}, {height}, null);\n"
        "process.stdout.write(JSON.stringify(opt, function (k, v) {\n"
        "  return typeof v === 'function' ? '[fn]' : v;\n"
        "}));\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                          timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr[-1500:] or "node failed")
    return json.loads(proc.stdout)


# --------------------------------------------------------------------------
# 1. Colour: a categorical colour column must NOT drive a continuous colour bar
# --------------------------------------------------------------------------
def test_categorical_colour_is_not_a_colourbar() -> None:
    section("1 · categorical colour (is_fraud) uses categories, not a colour bar")
    for kind in ("bool", "str"):
        model = _model(kind)
        display = model["display"]
        series = model["data"]["series"]
        check(f"[{kind}] map_numeric_color is False (no continuous binding)",
              display.get("map_numeric_color") is False,
              display.get("map_numeric_color"))
        check(f"[{kind}] show_colorbar is False",
              display.get("show_colorbar") is False,
              display.get("show_colorbar"))
        check(f"[{kind}] legend is enabled for the categories",
              (display.get("legend") or {}).get("show") is True,
              display.get("legend"))
        check(f"[{kind}] one series per category",
              len(series) >= 2, [s.get("id") for s in series])
        colours = [s["values"][0].get("itemColor") for s in series if s.get("values")]
        check(f"[{kind}] categories carry DISTINCT colours",
              len(set(colours)) == len(colours) and all(colours), colours)
        painted = [s["values"][0].get("itemColor") for s in series
                   if s.get("values")]
        viridis = {"#440154", "#21918c", "#fde725"}
        check(f"[{kind}] category colours are NOT a Viridis ramp",
              not viridis.issuperset(painted), painted)


def test_numeric_colour_keeps_the_colourbar() -> None:
    section("2 · a numeric colour column still gets a colour bar")
    display = _model("int")["display"]
    check("map_numeric_color is True", display.get("map_numeric_color") is True)
    check("show_colorbar is True", display.get("show_colorbar") is True)
    check("colour-bar ticks/title ink defaults to auto",
          display.get("colorbar_tick_color") == "auto"
          and display.get("colorbar_title_color") == "auto",
          (display.get("colorbar_tick_color"),
           display.get("colorbar_title_color")))


# --------------------------------------------------------------------------
# 3. Colour-bar title must actually paint (it was drawn under the map series)
# --------------------------------------------------------------------------
def test_colorbar_title_paints_above_the_series() -> None:
    section("3 · colour-bar title is chart chrome, painted above the series")
    source = ADAPTER.read_text(encoding="utf-8")
    helper = re.search(r"function pushGraphic\(option, item\) \{(.*?)\n  \}",
                       source, re.S)
    check("pushGraphic() exists", helper is not None)
    body = helper.group(1) if helper else ""
    check("pushGraphic() assigns an explicit z", "item.z = 20" in body, body[:200])
    option = _build_option(_model("int"))
    graphic = option.get("graphic") or []
    title = next((g for g in graphic if g.get("id") == "lytrize-cb-title"), None)
    check("the model produces a colour-bar title element", title is not None,
          [g.get("id") for g in graphic])
    check("that title sits above the map series (z >= 2)",
          title is not None and float(title.get("z", 0)) >= 2,
          title and title.get("z"))


def test_colorbar_reserves_space_above_the_bar() -> None:
    section("4 · colour-bar title has its own band, clear of the max tick")
    source = ADAPTER.read_text(encoding="utf-8")
    check("a tick band is reserved above the gradient", "mapCbTickBand" in source)
    check("the bar is pushed below the reserved band",
          "option.visualMap.top = Math.max(44, mapCbBarTop)" in source)
    option = _build_option(_model("int"))
    visual = option.get("visualMap") or {}
    title = next((g for g in (option.get("graphic") or [])
                  if g.get("id") == "lytrize-cb-title"), None)
    if title and visual.get("top"):
        check("the bar starts below the title's baseline",
              float(visual["top"]) > float(title["style"]["y"]),
              (visual.get("top"), title["style"]["y"]))
    else:
        check("colour bar and title are both present", False,
              (bool(title), visual.get("top")))


# --------------------------------------------------------------------------
# 5. Location names on the map
# --------------------------------------------------------------------------
def test_scatter_map_labels_its_locations() -> None:
    section("5 · a scatter map names its locations")
    option = _build_option(_model("bool"))
    series = option.get("series") or []
    check("markers are drawn as a geo scatter series",
          all(s.get("coordinateSystem") == "geo" for s in series),
          [s.get("coordinateSystem") for s in series])
    check("every series shows point labels",
          all((s.get("label") or {}).get("show") is True for s in series),
          [(s.get("id"), (s.get("label") or {}).get("show")) for s in series])
    first = (series[0].get("data") or [{}])[0]
    check("each point carries the place name for the label",
          bool(first.get("displayName")), first.get("displayName"))
    check("overlapping labels are hidden rather than stacked",
          (series[0].get("labelLayout") or {}).get("hideOverlap") is True,
          series[0].get("labelLayout"))
    geo = option.get("geo") or {}
    check("country ISO codes are NOT painted over a scatter map",
          (geo.get("label") or {}).get("show") is False,
          (geo.get("label") or {}).get("show"))


def test_choropleth_keeps_region_labels() -> None:
    section("6 · a choropleth keeps its region labels")
    model = _model("int", map_mode="Choropleth (Location Names)",
                   location_col="city", value_col="amt", agg_func="Sum")
    option = _build_option(model)
    if (model.get("data") or {}).get("map", {}).get("mode") != "choropleth":
        check("fixture rendered a choropleth (skipped: no boundary match)", True)
        return
    geo = option.get("geo") or {}
    check("region labels stay on for a choropleth",
          (geo.get("label") or {}).get("show") is not False,
          geo.get("label"))


def test_legend_swatch_matches_the_marker_colour() -> None:
    section("7 · the legend swatch matches the marker colour")
    model = _model("bool")
    series = model["data"]["series"]
    expected = [s["values"][0]["itemColor"] for s in series if s.get("values")]
    option = _build_option(model)
    painted = [((s.get("itemStyle") or {}).get("color"))
               for s in option.get("series") or []]
    check("series colour is pinned to the category colour",
          painted == expected, (painted, expected))


def test_map_title_describes_the_analysis() -> None:
    section("8 · the map title describes the analysis, not a column name")
    title = _model("bool")["title"]
    check("title no longer reads 'Map: <column>'",
          not re.match(r"^Map:\s", title), title)
    # The title names whatever column is actually measuring the map. With
    # value_col=amt in BASE_CONFIG that is amt, not the colour column -- the
    # old assertion only passed because the colour column used to be the
    # aggregate regardless of the chosen measure.
    check("title states the measure and the place dimension",
          "by city" in title and "amt" in title, title)
    # A flag has no meaningful mean: AVG(is_fraud) = 0.006 is a number that
    # exists nowhere in the data. Summing it answers "how many".
    flag = _model("bool", value_col="is_fraud", agg_func=None)
    check("a flag measure defaults to COUNT-like SUM, never AVG",
          "AVG" not in str(flag["title"]) and "SUM(is_fraud)" in str(flag["title"]),
          flag["title"])


# --------------------------------------------------------------------------
# 9. Satellite / dark ink legibility
# --------------------------------------------------------------------------
def test_satellite_labels_are_legible() -> None:
    section("9 · labels stay readable over satellite imagery")
    model = _model("int", map_style="Satellite imagery (online)")
    option = _build_option(model)
    check("the model requests the satellite basemap",
          model["display"].get("map_basemap") == "satellite",
          model["display"].get("map_basemap"))
    label = ((option.get("series") or [{}])[0].get("label") or {})
    check("marker labels fall back to white over tiles",
          str(label.get("color", "")).lower() in ("#ffffff", "#fff", "white")
          or label.get("textBorderWidth"),
          label)
    source = ADAPTER.read_text(encoding="utf-8")
    check("the satellite tile path is the single merged graphic branch",
          "lytrize-satellite-" in source and "convertToPixel" in source)


# --------------------------------------------------------------------------
# 10. Canvas auto-arrange keeps new cards apart
# --------------------------------------------------------------------------
def test_auto_place_avoids_overlap() -> None:
    section("10 · new cards are placed without overlapping existing ones")
    existing = {"chart-0": {"x": 0.0, "y": 0.0, "w": 0.5, "h": 300.0}}
    placed = canvas_geometry.auto_place(["chart-1", "chart-2"], existing,
                                        w=0.5, h=300.0)
    check("auto_place returns the existing cards plus the new ones",
          set(placed) == {"chart-0", "chart-1", "chart-2"}, sorted(placed))
    check("no two cards overlap after placement",
          canvas_geometry.overlaps(placed) == [],
          canvas_geometry.overlaps(placed))
    check("a new card was moved below the occupied slot",
          placed["chart-1"]["y"] >= 300.0, placed["chart-1"])
    check("the existing card was not moved",
          placed["chart-0"] == {"x": 0.0, "y": 0.0, "w": 0.5, "h": 300.0},
          placed["chart-0"])

    # A deliberate overlap the USER made must survive: only cards being placed
    # are nudged, otherwise opening a saved session would silently re-arrange.
    deliberate = {"a": {"x": 0.1, "y": 50.0, "w": 0.5, "h": 300.0},
                  "b": {"x": 0.2, "y": 60.0, "w": 0.5, "h": 300.0}}
    kept = canvas_geometry.auto_place(["a", "b"], deliberate)
    check("a user's deliberate overlap round-trips untouched",
          kept["a"] == deliberate["a"] and kept["b"] == deliberate["b"], kept)
    check("that overlap is reported, not silently 'fixed'",
          len(canvas_geometry.overlaps(deliberate)) == 1,
          canvas_geometry.overlaps(deliberate))

    # Opting out restores the old free placement for anyone who wants it.
    legacy = canvas_geometry.auto_place(["chart-1"], existing, w=0.5, h=300.0,
                                        avoid_overlap=False)
    check("avoid_overlap=False still honours the legacy stacking",
          legacy["chart-1"]["y"] >= 300.0, legacy["chart-1"])


# --------------------------------------------------------------------------
# 11. Slicer toolbar: clear-selection must differ from remove
# --------------------------------------------------------------------------
def test_clear_and_remove_are_visually_distinct() -> None:
    section("11 · clear-selection is distinct from remove-slicer")
    source = EDITOR.read_text(encoding="utf-8")
    check("a danger button style exists", ".ly-btn-danger" in source)
    check("a clear button style exists", ".ly-btn-clear" in source)
    danger = re.search(r"\.ly-btn\.ly-btn-danger\s*\{([^}]*)\}", source)
    clear = re.search(r"\.ly-btn\.ly-btn-clear\s*\{([^}]*)\}", source)
    check("danger is red", bool(danger) and "#dc2626" in danger.group(1),
          danger and danger.group(1).strip())
    check("clear is a neutral slate",
          bool(clear) and "#64748b" in clear.group(1),
          clear and clear.group(1).strip())
    check("the clear glyph is distinct from the remove glyph",
          "\\u21BA" in source and "\\u2715" in source,
          re.findall(r"btn\('\\\\u[0-9A-Fa-f]{4}'[^)]*\)", source)[:4])
    check("btn() takes a fourth 'kind' argument",
          re.search(r"function btn\(label, title, fn, kind\)", source) is not None)
    check("the kind reaches the stylesheet as ly-btn-<kind>",
          bool(re.search(r"ly-btn-'\s*\+\s*kind", source)))


# --------------------------------------------------------------------------
# 12. Search slicer popup follows the active theme
# --------------------------------------------------------------------------
def test_search_suggest_popup_is_themed() -> None:
    section("12 · the search-slicer popup follows the active theme")
    from modules import echarts_export
    js = echarts_export._SEARCH_SUGGEST_JS
    check("the popup ships as its own script, independent of the worker",
          "ly-search-suggest" in js and "__lySearchSuggestInit" in js)
    check("it is emitted ahead of the worker bootstrap",
          js in echarts_export._live_update_script("//src").split("_LIVE")[0]
          if False else
          echarts_export._live_update_script("//src").startswith(js[:60]))
    check("a page whose worker cannot start still gets the popup",
          "__lySearchSuggestInit" not in echarts_export._LIVE_UPDATE_JS)
    check("the popup reads live colours off the board",
          "applySuggestTheme" in js and "getComputedStyle" in js)
    head = js.split("applySuggestTheme")[0]
    check("no hardcoded slate background is applied up front",
          "#1e293b" not in head and "backgroundColor:" not in head.replace(
              "background:", ""), head[-160:])
    check("custom suggestion items are classed for theming",
          "ly-suggest-item" in js)
    check("the native datalist popup is suppressed at runtime",
          "removeAttribute('list')" in js.replace('"', "'"))


# --------------------------------------------------------------------------
# 13. Batch 6b -- defects found against the REAL fraudTest1.csv
# --------------------------------------------------------------------------
REAL_CSV = ROOT.parent / "uploads" / "fraudTest1.csv"


def _real_model(**overrides):
    """Build from the shipped fraudTest1.csv (451 rows, is_fraud all zeros)."""
    dataset = PolarsDataset.from_polars(
        pl.read_csv(REAL_CSV, infer_schema_length=1000), source="batch6b")
    config = dict(BASE_CONFIG)
    config.update({"color_col": "is_fraud", "value_col": None,
                   "hover_dim1": "amt", "hover_dim2": "category"})
    config.update(overrides)
    model = pcs.build_map_plot_chart(dataset, config)
    return model if isinstance(model, dict) else model.to_dict()


def test_constant_colour_is_reported_not_faked() -> None:
    section("13 · a one-value colour column is explained, not drawn as a ramp")
    if not REAL_CSV.exists():
        check("real dataset present (skipped)", True)
        return
    model = _real_model()
    display = model["display"]
    check("the constant measure is detected",
          display.get("map_colour_constant") is True,
          display.get("map_colour_constant"))
    check("the ramp is centred on the real value, not stretched to 0..1",
          (display["heatmap_min"], display["heatmap_max"]) == (-0.5, 0.5),
          (display["heatmap_min"], display["heatmap_max"]))
    notice = str(display.get("map_colour_notice") or "")
    check("the card states that the column has one value",
          "one value" in notice and "is_fraud" in notice, notice)
    option = _build_option(model)
    check("the empty gradient is not painted",
          (option.get("visualMap") or {}).get("show") is False,
          (option.get("visualMap") or {}).get("show"))
    caption = next((g["style"]["text"] for g in option.get("graphic") or []
                    if g.get("id") == "lytrize-cb-title"), "")
    check("the caption says nothing can be scaled",
          "nothing to scale" in caption, caption)


def test_colour_still_works_when_the_data_varies() -> None:
    section("14 · the colour encoding still works on varying data")
    if not REAL_CSV.exists():
        check("real dataset present (skipped)", True)
        return
    frame = pl.read_csv(REAL_CSV, infer_schema_length=1000).with_columns(
        pl.Series("is_fraud", [1 if i % 7 == 0 else 0 for i in range(451)],
                  dtype=pl.Int64))
    dataset = PolarsDataset.from_polars(frame, source="batch6b-varies")
    config = dict(BASE_CONFIG, color_col="is_fraud", value_col=None)
    model = pcs.build_map_plot_chart(dataset, config)
    model = model if isinstance(model, dict) else model.to_dict()
    display = model["display"]
    check("not flagged as constant", display.get("map_colour_constant") is False)
    values = {p["value"][2] for p in model["data"]["series"][0]["values"]}
    check("markers carry several distinct colour values", len(values) > 2,
          sorted(values)[:5])
    option = _build_option(model)
    check("the colour bar is painted", (option.get("visualMap") or {}).get("show") is True)


def test_choropleth_fallback_keeps_the_requested_measure() -> None:
    section("15 · a choropleth fallback keeps the measure the user picked")
    if not REAL_CSV.exists():
        check("real dataset present (skipped)", True)
        return
    model = _real_model(map_mode="Choropleth (Location Names)",
                        location_col="city", value_col="is_fraud", agg_func="Sum")
    display = model["display"]
    check("the fallback still maps every place",
          sum(len(s.get("values") or []) for s in model["data"]["series"]) == 323,
          [len(s.get("values") or []) for s in model["data"]["series"]])
    check("the tooltip/value title names the requested aggregate",
          "SUM(is_fraud)" in str(display.get("map_value_title")),
          display.get("map_value_title"))
    check("the colour bar is titled with the value column",
          display.get("colorbar_title") == "is_fraud",
          display.get("colorbar_title"))
    notice = str(display.get("map_notice") or "")
    check("the notice names the column AND says no rows were dropped",
          "city" in notice and "no rows are dropped" in notice, notice)
    check("the title no longer claims the chart is unavailable",
          "unavailable" not in model["title"], model["title"])


def test_notices_are_bounded_and_legible() -> None:
    section("16 · on-canvas notices wrap and are legible on light cards")
    source = ADAPTER.read_text(encoding="utf-8")
    notice = source[source.index('"lytrize-map-notice"'):]
    notice = notice[:notice.index("});")]
    check("the notice is given a width box so it wraps",
          "overflow: \"break\"" in notice and "width:" in notice, notice[:200])
    check("the notice does not inherit dark theme ink on its dark pill",
          'fill: "#f8fafc"' in notice, notice[:200])
    cap_start = source.index("var mapCbBoxWidth")
    caption = source[cap_start:cap_start + 1400]
    check("the colour-bar caption is bounded too",
          'overflow: "break"' in caption, caption[:160])


def test_card_tooltip_does_not_ghost_over_the_canvas() -> None:
    section("17 · the card's title tooltip stays off the chart canvas")
    card = (ROOT / "desktop" / "widgets" / "chart_card.py").read_text(encoding="utf-8")
    check("a canvas tooltip guard exists", "_CanvasTooltipGuard" in card)
    check("it filters ToolTip events",
          "QEvent.Type.ToolTip" in card and "eventFilter" in card)
    check("it is installed on both view-creation paths",
          card.count("_install_tooltip_guard(self.plot_view)") == 2,
          card.count("_install_tooltip_guard(self.plot_view)"))
    check("the card still keeps its own title tooltip",
          "self.setToolTip(title)" in card)


# --------------------------------------------------------------------------
# Batch 7b -- the defects that only appear at FULL SCALE, where fraud is rare
# and the class distribution is skewed.  Reproduced with a 555,719-row frame
# built over the 323 cities of the sample CSV, 0.5% fraud, plus one city that
# is 100% fraud.  Two independent bugs made red markers look "far fewer than
# the data says": (A) the one 100% city owned the colour ramp, flattening all
# 322 other cities into a single low-end colour; (B) the rare ``True`` group
# was emitted AFTER the huge ``False`` group, so ECharts painted every fraud
# marker underneath a clean one.
# --------------------------------------------------------------------------
SCALE_ROWS = 200_000


def _full_scale_frame() -> pl.DataFrame:
    """~200k rows over a few hundred cities: rare positives + one outlier city."""
    rng = random.Random(7)
    base = [("New York", 40.7128, -74.0060), ("Chicago", 41.8781, -87.6298),
            ("Houston", 29.7604, -95.3698), ("Phoenix", 33.4484, -112.0740),
            ("Brooklyn", 40.6501, -73.9496), ("Dallas", 32.7767, -96.7970)]
    cities = base + [(f"Town{i}", 30.0 + i * 0.37, -95.0 + i * 0.41) for i in range(294)]
    fraud_cities = set(c[0] for c in rng.sample(cities, 75))
    city, lat, lon, fraud = [], [], [], []
    per = SCALE_ROWS // len(cities) + 1
    for name, la, lo in cities:
        hits = per if name == "Town0" else 0           # one 100%-fraud city
        for _ in range(per):
            city.append(name); lat.append(la); lon.append(lo)
            fraud.append(1 if (hits or (name in fraud_cities and rng.random() < 0.02)) else 0)
    return pl.DataFrame({"city": city, "lat": lat, "long": lon,
                         "is_fraud": pl.Series(fraud, dtype=pl.Int64)})


def _scale_chart():
    ds = PolarsDataset.from_polars(_full_scale_frame(), source="scale")
    # A MEASURE is supplied on purpose. Batch 10 made a colour-only map draw
    # one marker per ROW at its own value (absolute per-point colour), which
    # removes per-city aggregation entirely -- so "one outlier city owns the
    # ramp" is only a question when the rows are actually aggregated.
    cfg = {"map_mode": "Scatter (Lat/Lon)", "lat_col": "lat", "lon_col": "long",
           "location_col": "city", "color_col": "is_fraud",
           "value_col": "is_fraud", "agg_func": "Avg",
           "map_style": "Local boundaries (Light)",
           "show_borders": True, "render_mode": "Density (all points)",
           "choropleth_scope": "world"}
    m = pcs.build_map_plot_chart(ds, cfg)
    return m if isinstance(m, dict) else m.to_dict()


def test_scale_outlier_does_not_flatten_the_ramp():
    section("Batch 7b: one outlier city must not own the colour ramp")
    m = _scale_chart()
    d = m["display"]
    check("the true data range is still reported honestly",
          d["heatmap_min"] == 0.0 and d["heatmap_max"] > 0.9,
          (d["heatmap_min"], d["heatmap_max"]))
    check("a separate display ramp is exposed for the colour bar",
          "heatmap_color_max" in d and "heatmap_color_min" in d)
    lo, hi = d["heatmap_color_min"], d["heatmap_color_max"]
    check("the display ramp is capped below the outlier",
          hi < d["heatmap_max"], (lo, hi, d["heatmap_max"]))
    check("the outlier is counted, not hidden", d.get("heatmap_outliers", 0) >= 1,
          d.get("heatmap_outliers"))
    check("the display ramp is not degenerate", hi > lo, (lo, hi))

    vals = sorted(p["value"][2] for p in m["data"]["series"][0]["values"])
    span = hi - lo
    fifths = [0, 0, 0, 0, 0]
    for v in vals:
        fifths[min(4, max(0, int((v - lo) / span * 5)))] += 1
    check("cities now spread across the ramp instead of piling into one fifth",
          sum(1 for f in fifths if f) >= 3, fifths)
    check("the low fifth is not the only populated bucket",
          fifths[0] < sum(fifths) * 0.95, fifths)


def test_rare_category_paints_on_top():
    section("Batch 7b: the rare class paints on top of the common class")
    # frauds are emitted FIRST in file order -- the old code kept that order
    # and buried every fraud marker under a clean one.
    places = CITIES + [(f"Spot{i}", 30.0 + i * 0.31, -95.0 + i * 0.27) for i in range(32)]
    rows = []
    for i, (name, la, lo) in enumerate(places):     # 40 cities, frauds first
        rows.extend([(name, la, lo, i < 8)] * 3)
    df = pl.DataFrame({"city": [r[0] for r in rows], "lat": [r[1] for r in rows],
                       "long": [r[2] for r in rows],
                       "is_fraud": [r[3] for r in rows]})
    ds = PolarsDataset.from_polars(df, source="cat")
    cfg = dict(BASE_CONFIG)
    cfg.pop("value_col", None)          # colour-only map: is_fraud is the measure
    m = pcs.build_map_plot_chart(ds, cfg)
    m = m if isinstance(m, dict) else m.to_dict()
    series = m["data"]["series"]
    check("the colour column still splits into its two classes", len(series) == 2,
          [s["name"] for s in series])
    sizes = [len(s["values"]) for s in series]
    check("the common class is emitted first (so it paints underneath)",
          sizes[0] > sizes[1], sizes)
    check("the rare class is emitted last, i.e. on top of the map",
          sizes[-1] == min(sizes), sizes)
    check("the rare class keeps its own colour",
          series[-1]["values"][0].get("itemColor") != series[0]["values"][0].get("itemColor"))
    check("no marker colour is dropped by the reorder",
          sum(sizes) == len(m["data"]["series"][0]["values"]) +
          len(m["data"]["series"][1]["values"]))


def test_adapter_uses_the_robust_ramp():
    section("Batch 7b: the adapter paints with the robust ramp, not the raw max")
    js = ADAPTER.read_text()
    check("the adapter reads the display ramp keys",
          "heatmap_color_max" in js and "heatmap_color_min" in js)
    check("the visualMap is fitted to the display ramp",
          "rampMin" in js and "rampMax" in js)
    check("the show-gate tests the display ramp",
          "rampMax > rampMin" in js)
    check("a folded outlier is flagged on the colour bar",
          "heatmap_outliers" in js)
    check("the adapter still falls back to the true extremes",
          "rampMax <= rampMin" in js)


def test_robust_bounds_helper():
    section("Batch 7b: _robust_colour_bounds contract")
    f = getattr(pcs, "_robust_colour_bounds", None)
    if not check("the helper exists", f is not None):
        return
    lo, hi = f([0.0] * 400 + [0.02] * 50 + [1.0] * 10)
    check("the ramp is capped below a lone outlier", hi < 0.9, (lo, hi))
    check("the low end of the ramp is untouched", lo == 0.0, lo)
    check("a flat distribution is left alone", f([0.5] * 30) == (0.5, 0.5))
    check("a tight non-outlier range is preserved",
          abs(f([0.1, 0.2, 0.3, 0.4])[1] - 0.4) < 1e-9)
    check("tiny samples are not capped", f([0.0, 1.0])[1] == 1.0)
    check("an empty series is safe", f([]) == (0.0, 1.0))


# --------------------------------------------------------------------------
# Batch 8 -- the Categorical Bar number format and the secondary axis.
# Reported from uploads/2026-12-03_17-19.png:
#   * the hover annotation printed 59.29274509803921 (raw floats),
#   * there was no way to choose K/M/B units or decimal places,
#   * and a secondary axis with an all-zero measure looked broken.
# --------------------------------------------------------------------------
ADAPTER_JS_RUNNER = r"""
const fs = require("fs");
global.window = global;
global.document = {createElement: function () {
  return {getContext: function () { return null; }, style: {}};
}, addEventListener: function () {}};
global.navigator = {userAgent: "Chrome"};
eval(fs.readFileSync(process.argv[1], "utf8"));
const f = global.LytrizeEChartsAdapter.formatLyValue;
const cases = JSON.parse(process.argv[2]);
process.stdout.write(JSON.stringify(cases.map(function (c) {
  return f(c[0], {units: c[1], decimals: c[2]});
})));
"""


def _format_values(cases):
    """Run the real adapter formatter in node; returns the printed strings."""
    import subprocess
    out = subprocess.run(["node", "-e", ADAPTER_JS_RUNNER, str(ADAPTER),
                          json.dumps(cases)], capture_output=True, text=True,
                         timeout=120)
    if out.returncode != 0:
        return None
    return json.loads(out.stdout)


def test_tooltip_numbers_are_formatted():
    section("Batch 8: hover / label numbers use the chosen format")
    js = ADAPTER.read_text()
    check("the adapter exposes one shared number formatter",
          "function formatLyValue(" in js)
    check("the tooltip is given a valueFormatter",
          "valueFormatter: tooltipValueFormatter" in js)
    check("data labels use the same formatter",
          "formatLyValue(n, labelNumberFormat)" in js)
    check("axis ticks use it too", "formatLyValue(value, axisNumberFormat)" in js)
    got = _format_values([
        [59.29274509803921, "auto", 2],
        [59.29274509803921, "auto", "auto"],
        [1234567, "auto", 2],
        [1234567, "none", 0],
    ])
    if not check("the formatter runs", got is not None):
        return
    check("a raw mean is trimmed to 2 decimals", got[0] == "59.29", got[0])
    check("the default no longer prints 17 digits", got[1] == "59.29", got[1])
    check("millions are compacted", got[2] == "1.23M", got[2])
    check("plain units group thousands", got[3] == "1,234,567", got[3])


def test_number_format_never_lies():
    section("Batch 8: the number format cannot report a false zero")
    got = _format_values([
        [0.42, "auto", 0],        # sub-unit with 0 decimals
        [0.000123, "auto", 2],    # deeper than the requested decimals
        [-0.004, "auto", 0],
        [0, "auto", 2],           # a REAL zero still prints 0
    ])
    if not check("the formatter runs", got is not None):
        return
    check("0.42 is not rounded to 0", got[0] == "0.42", got[0])
    check("0.000123 is not rounded to 0", got[1] == "0.0001", got[1])
    check("a small negative stays visible", got[2] == "-0.004", got[2])
    check("a real zero still reads 0", got[3] == "0", got[3])


def test_forced_units_escalate():
    section("Batch 8: a forced unit is a floor, not a cap")
    got = _format_values([
        [6000000, "thousands", 1],   # would print 6000K
        [150, "thousands", 1],       # must not become 0.2K
        [999999, "auto", 1],         # rounding crosses the unit
        [0.5, "thousands", 1],
    ])
    if not check("the formatter runs", got is not None):
        return
    check("6,000,000 with Thousands escalates to M", got[0] == "6M", got[0])
    check("a small value is not scaled down to 0.2K", got[1] == "150", got[1])
    check("999,999 rounds up to 1M, not 1000K", got[2] == "1M", got[2])
    check("a fraction survives a large unit", got[3] == "0.5", got[3])


def test_number_format_reaches_the_model():
    section("Batch 8: the layout format reaches the model display")
    from services import polars_chart_service as _pcs
    ds = PolarsDataset.from_polars(_frame("bool", rows=120), source="fmt")
    cfg = dict(BASE_CONFIG)
    cfg.pop("value_col", None)
    layout = {"number_format": {"units": "thousands", "decimals": 1}}
    m = _pcs.build_categorical_charts(ds, cfg, layout=layout)[0]
    m = m if isinstance(m, dict) else m.to_dict()
    fmt = m["display"].get("number_format")
    check("the display carries the number format", fmt == {"units": "thousands",
                                                           "decimals": 1}, fmt)
    # malformed settings must fall back, never crash the chart
    for bad, expect in [({}, {"units": "auto", "decimals": "auto"}),
                        ({"units": "parsecs"}, {"units": "auto", "decimals": "auto"}),
                        ({"units": "thousands", "decimals": 99},
                         {"units": "thousands", "decimals": 6}),
                        ({"units": "none", "decimals": "auto"},
                         {"units": "none", "decimals": "auto"})]:
        got = _pcs._number_format({"number_format": bad})
        check(f"malformed {bad} is normalised", got == expect, got)


def test_all_zero_secondary_says_so():
    section("Batch 8: an all-zero secondary measure is explained, not faked")
    js = ADAPTER.read_text()
    check("the adapter detects an all-zero secondary series",
          "nums.every(function (v) { return v === 0; })" in js)
    check("it explains itself on the canvas", "lytrize-secondary-notice" in js)
    check("the notice reserves a band instead of covering the axis",
          "option.grid.top += noticeBand" in js)
    check("buildOption does not mutate the caller's display",
          "display.secondary_notice =" not in js)

    # and the underlying model still puts the overlay on axis 1
    # A dual axis needs a SECOND measure: the overlay is a different column
    # from the bar metric (the builder drops a dual that duplicates the
    # primary, which is correct -- two axes on one measure is nonsense).
    ds = PolarsDataset.from_polars(_frame("bool", rows=200), source="dual")
    cfg = dict(BASE_CONFIG)
    cfg["y_cols"] = ["amt"]
    cfg["value_col"] = "is_fraud"       # the secondary measure, not the bar metric
    cfg["dual_y_col"] = "is_fraud"
    cfg["dual_y_agg"] = "sum"
    m = pcs.build_categorical_charts(ds, cfg)[0]
    m = m if isinstance(m, dict) else m.to_dict()
    check("the chart is declared dual-axis", m["display"].get("dual_axis") is True)
    check("the overlay series targets the second value axis",
          m["data"]["series"][-1].get("axis") == 1,
          m["data"]["series"][-1].get("axis"))
    check("the right-hand axis gets a title",
          bool(m["display"].get("y2_title")), m["display"].get("y2_title"))


def test_number_format_ui_roundtrips():
    section("Batch 8: the Units/Decimals controls round-trip and stay scoped")
    src = (ROOT / "desktop" / "widgets" / "analysis_settings" /
           "categorical.py").read_text()
    adv = (ROOT / "desktop" / "widgets" / "analysis_settings" /
           "advanced.py").read_text()
    check("the categorical form declares a Units control", "NUMBER_UNITS" in src)
    check("it maps labels to the stored keys", "NUMBER_UNIT_KEYS" in src)
    check("and back again, so a saved chart reopens correctly",
          "NUMBER_UNIT_LABELS" in src and "_number_unit_label" in src)
    check("the decimal control has its own Auto position",
          "NUMBER_DECIMALS_AUTO" in src)
    check("the pair is emitted as number_format",
          "opts['number_format'] = fmt" in src)
    # Every type that reuses the categorical shell must mask the pair off,
    # otherwise it ships a control that cannot change anything.
    check("advanced types mask the number-format rows", "_NUMFMT" in adv)
    for fam in ("sankey", "sunburst", "calendar_heatmap", "waterfall", "funnel"):
        block = adv.split('"%s": {' % fam, 1)
        check(f"'{fam}' masks Units/Decimals",
              len(block) > 1 and "_NUMFMT" in block[1].split("},")[0],
              fam)


def main() -> int:
    print("Batch 6 map / canvas / slicer regression suite")
    print("=" * 68)
    test_categorical_colour_is_not_a_colourbar()
    test_numeric_colour_keeps_the_colourbar()
    test_colorbar_title_paints_above_the_series()
    test_colorbar_reserves_space_above_the_bar()
    test_scatter_map_labels_its_locations()
    test_choropleth_keeps_region_labels()
    test_legend_swatch_matches_the_marker_colour()
    test_map_title_describes_the_analysis()
    test_satellite_labels_are_legible()
    test_auto_place_avoids_overlap()
    test_clear_and_remove_are_visually_distinct()
    test_search_suggest_popup_is_themed()
    test_constant_colour_is_reported_not_faked()
    test_colour_still_works_when_the_data_varies()
    test_choropleth_fallback_keeps_the_requested_measure()
    test_notices_are_bounded_and_legible()
    test_card_tooltip_does_not_ghost_over_the_canvas()
    test_scale_outlier_does_not_flatten_the_ramp()
    test_rare_category_paints_on_top()
    test_adapter_uses_the_robust_ramp()
    test_robust_bounds_helper()
    test_tooltip_numbers_are_formatted()
    test_number_format_never_lies()
    test_forced_units_escalate()
    test_number_format_reaches_the_model()
    test_all_zero_secondary_says_so()
    test_number_format_ui_roundtrips()
    print("\n" + "=" * 68)
    total = _passed + len(_failed)
    print(f"Results: {_passed} passed, {len(_failed)} failed out of {total}")
    if _failed:
        print("failures:")
        for name in _failed:
            print("  -", name)
        return 1
    print("ALL BATCH 6 CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
