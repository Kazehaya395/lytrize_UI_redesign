"""services/analysis_service.py — Headless analysis API.

Replaces the analysis registry and configuration layer in
``modules/analysis/__init__.py`` with service functions that accept the active
dataset and a config dict, and return ``(uid, title, chart)`` tuples. Every
supported chart family is dispatched to the Polars builders and returns a
semantic ChartModel. Historical Plotly JSON is handled only by a separate
read-only migration adapter at the persistence boundary.

The ``_WIDGET_SPEC`` schema is extracted here so that the Qt UI can
build its form widgets from the same declarative specification as the
Streamlit UI.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

import pandas as pd

from services.column_roles import (
    dimension_columns, metric_columns, resolve_roles,
)
from modules.charts import PALETTES


# ── Analysis options (same as ANALYSIS_OPTIONS in modules/analysis/__init__) ──

ANALYSIS_OPTIONS = [
    {"id": "descriptive",  "icon": "🗂️", "name": "Descriptive",      "desc": "Summary statistics"},
    {"id": "statistical",  "icon": "📐", "name": "Statistical",       "desc": "Mean, std, min, max"},
    {"id": "distribution", "icon": "📊", "name": "Distribution",      "desc": "Histograms & boxplots"},
    {"id": "correlation",  "icon": "🔗", "name": "Correlation",       "desc": "Correlation matrix"},
    {"id": "categorical",  "icon": "🏷️", "name": "Categorical Bar",   "desc": "Bar charts"},
    {"id": "pie_chart",    "icon": "🍩", "name": "Pie & Donut",       "desc": "Share of total"},
    {"id": "time_series",  "icon": "⏱️", "name": "Time Series",       "desc": "Trends over time"},
    {"id": "line_area",    "icon": "📈", "name": "Line & Area Chart", "desc": "Multi-series lines & filled areas"},
    {"id": "scatter_plot", "icon": "📉",  "name": "Scatter Plot",      "desc": "Variable relationships"},
    {"id": "matrix_heatmap", "icon": "🔲", "name": "Matrix Heatmap",   "desc": "Cross-tab heatmap"},
    {"id": "matrix_table",   "icon": "📋", "name": "Pivot Table",      "desc": "Cross-tab table"},
    {"id": "data_table",     "icon": "📊", "name": "Data Table",       "desc": "Multi-column table"},
    {"id": "map_plot",     "icon": "🗺️", "name": "Map Plot",          "desc": "Offline maps and choropleths"},
    {"id": "nightingale_rose", "icon": "🌹", "name": "Nightingale Rose", "desc": "Polar area comparisons"},
    {"id": "sankey", "icon": "🔀", "name": "Sankey Diagram", "desc": "Flow between categories"},
    {"id": "sunburst", "icon": "☀️", "name": "Sunburst Chart", "desc": "Hierarchical proportions"},
    {"id": "calendar_heatmap", "icon": "🗓️", "name": "Calendar Heatmap", "desc": "Daily activity patterns"},
    {"id": "waterfall", "icon": "🌊", "name": "Waterfall", "desc": "Cumulative changes"},
    {"id": "funnel", "icon": "🔻", "name": "Funnel", "desc": "Stage conversion"},
    {"id": "radial_gauge", "icon": "⏲️", "name": "Radial Gauge", "desc": "KPI progress & target dial"},
]

_NATIVE_BUILDERS = {
    "statistical": "build_statistical_charts",
    "distribution": "build_distribution_charts",
    "correlation": "build_correlation_chart",
    "categorical": "build_categorical_charts",
    "pie_chart": "build_pie_chart",
    "time_series": "build_time_series_chart",
    "line_area": "build_line_area_chart",
    "outlier": "build_outlier_charts",
    "scatter_plot": "build_scatter_chart",
    "matrix_heatmap": "build_matrix_heatmap_chart",
    "matrix_table": "build_matrix_table_chart",
    "data_table": "build_data_table_chart",
    "data_quality": "build_data_quality_charts",
    "nightingale_rose": "build_nightingale_rose_chart",
    "sankey": "build_advanced_chart",
    "sunburst": "build_advanced_chart",
    "calendar_heatmap": "build_advanced_chart",
    "waterfall": "build_advanced_chart",
    "funnel": "build_advanced_chart",
    "radial_gauge": "build_advanced_chart",
}

_NEEDS_AXES = {"statistical", "distribution", "correlation", "categorical",
               "pie_chart", "time_series", "line_area", "scatter_plot", "matrix_heatmap",
               "matrix_table", "data_table"}

AGG_FUNCS = {
    "Avg": "mean",
    "Sum":        "sum",
    "Median":     "median",
    "Count":      "count",
    "Min":        "min",
    "Max":        "max",
}

_AGG_ALIASES = {
    "avg": "mean", "average": "mean", "mean": "mean",
    "sum": "sum", "median": "median", "count": "count",
    "min": "min", "max": "max",
}


def _resolve_agg(raw: Any, default: str = "mean") -> str:
    """Resolve UI aggregation labels ('Avg') OR canonical backend names ('mean')."""
    if raw in AGG_FUNCS:
        return AGG_FUNCS[raw]
    text = str(raw or "").strip().lower()
    return _AGG_ALIASES.get(text, default)

DATE_PARTS = {
    "None":           None,
    "Year":           "Y",
    "Quarter":        "Q",
    "Month (number)": "M",
    "Month Name":     "month_name",
    "Weekday Name":   "weekday_name",
    "Day":            "D",
    "Hour":           "H",
}


# ── Declarative widget spec (same as _WIDGET_SPEC in modules/analysis/__init__) ──

WIDGET_SPEC = {
    "statistical": [
        ("x", "x_cols", "scalar"),
        ("y", "y_cols", "list"),
        ("palette", "palette", "palette"),
    ],
    "distribution": [
        ("x", "x_cols", "list"),
        ("color", "y_cols", "scalar"),
        ("palette", "palette", "palette"),
    ],
    "correlation": [
        ("x", "x_cols", "list"),
        ("palette", "palette", "palette"),
    ],
    "categorical": [
        ("x", "x_cols", "list"),
        ("y", "y_cols", "list"),
        ("agg", "agg", "scalar"),
        ("sort", "sort_by", "scalar_map"),
        ("top_n", "top_n", "number"),
        ("direction", "direction", "scalar"),
        ("dual_y", "dual_y_col", "scalar"),
        ("dual_y_agg", "dual_y_agg", "scalar"),
        ("palette", "palette", "palette"),
    ],
    "pie_chart": [
        ("x", "x_cols", "scalar"),
        ("y", "y_cols", "scalar"),
        ("agg", "agg", "scalar"),
        ("sort", "sort_by", "scalar_map"),
        ("top_n", "top_n", "number"),
        ("palette", "palette", "palette"),
    ],
    "time_series": [
        ("x", "x_cols", "scalar"),
        ("y", "y_cols", "list"),
        ("date_part", "date_part", "scalar"),
        ("agg", "agg", "scalar"),
        ("dual_y_ts", "dual_y_cols", "list"),
        ("dual_y_agg", "dual_y_agg", "scalar"),
        ("palette", "palette", "palette"),
    ],
    "line_area": [
        ("x", "x_cols", "scalar"),
        ("y", "y_cols", "list"),
        ("color_col", "color_col", "scalar"),
        ("area_mode", "area_mode", "scalar"),
        ("agg", "agg", "scalar"),
        ("sort", "sort_by", "scalar_map"),
        ("top_n", "top_n", "number"),
        ("dual_y", "dual_y_cols", "list"),
        ("dual_y_agg", "dual_y_agg", "scalar"),
        ("palette", "palette", "palette"),
    ],
    "scatter_plot": [
        ("x_col", "x_col", "scalar"),
        ("y_col", "y_col", "scalar"),
        ("color_col", "color_col", "scalar"),
        ("size_col", "size_col", "scalar"),
        ("trendline", "trendline", "scalar"),
        ("palette", "palette", "palette"),
        ("render_mode", "render_mode", "scalar"),
    ],
    "outlier": [
        ("columns", "columns", "list"),
        ("multiplier", "multiplier", "number"),
    ],
    "matrix_heatmap": [
        ("index_col", "index_col", "scalar"),
        ("columns_col", "columns_col", "scalar"),
        ("values_col", "values_col", "scalar"),
        ("agg", "agg", "scalar"),
        ("sort_rows", "sort_rows", "scalar_map"),
        ("top_n_rows", "top_n_rows", "number"),
    ],
    "matrix_table": [
        ("index_col", "index_col", "scalar"),
        ("columns_col", "columns_col", "scalar"),
        ("values_col", "values_col", "scalar"),
        ("agg", "agg", "scalar"),
        ("sort_rows", "sort_rows", "scalar_map"),
        ("top_n_rows", "top_n_rows", "number"),
    ],
    "data_table": [
        ("columns", "columns", "list"),
        ("sort_col", "sort_col", "scalar"),
        ("sort_dir", "sort_dir", "scalar"),
        ("top_n_rows", "top_n_rows", "number"),
        ("show_totals", "show_totals", "bool"),
    ],
    "map_plot": [
        ("map_mode", "map_mode", "scalar"),
        ("lat_col", "lat_col", "scalar"),
        ("lon_col", "lon_col", "scalar"),
        ("size_col", "size_col", "scalar"),
        ("swap_lat_lon", "swap_lat_lon", "bool"),
        ("location_col", "location_col", "scalar"),
        ("color_col", "color_col", "scalar"),
        ("value_col", "value_col", "scalar"),
        ("denominator_col", "denominator_col", "scalar"),
        ("normalization", "normalization", "scalar"),
        ("classification", "classification", "scalar"),
        ("classification_classes", "classification_classes", "number"),
        ("hex_radius", "hex_radius", "number"),
        ("cluster_radius", "cluster_radius", "number"),
        ("kde_radius", "kde_radius", "number"),
        ("origin_col", "origin_col", "scalar"),
        ("dest_col", "dest_col", "scalar"),
        ("origin_lat_col", "origin_lat_col", "scalar"),
        ("origin_lon_col", "origin_lon_col", "scalar"),
        ("dest_lat_col", "dest_lat_col", "scalar"),
        ("dest_lon_col", "dest_lon_col", "scalar"),
        ("route_id_col", "route_id_col", "scalar"),
        ("time_col", "time_col", "scalar"),
        ("geometry_col", "geometry_col", "scalar"),
        ("custom_geojson_path", "custom_geojson_path", "scalar"),
        ("geo_aliases", "geo_aliases", "scalar"),
        ("agg_func", "agg_func", "scalar"),
        ("map_style", "map_style", "scalar"),
        ("marker_opacity", "marker_opacity", "number"),
        ("invert_colorscale", "invert_colorscale", "bool"),
        ("show_borders", "show_borders", "bool"),
        ("geo_col", "geo_col", "scalar"),
        ("choropleth_colorscale", "choropleth_colorscale", "scalar"),
        ("choropleth_projection", "choropleth_projection", "scalar"),
        ("choropleth_scope", "choropleth_scope", "scalar"),
        ("choropleth_show_borders", "choropleth_show_borders", "bool"),
        ("render_mode", "render_mode", "scalar"),
        # The extra tooltip fields.  They are part of WIDGET_SPEC so a saved
        # chart can restore them; without the entries here the edit panel would
        # silently drop them on the next generate.
        ("hover_dim1", "hover_dim1", "scalar"),
        ("hover_dim2", "hover_dim2", "scalar"),
        ("hover_val1", "hover_val1", "scalar"),
        ("hover_val1_agg", "hover_val1_agg", "scalar"),
        ("hover_val2", "hover_val2", "scalar"),
        ("hover_val2_agg", "hover_val2_agg", "scalar"),
    ],
    "nightingale_rose": [
        ("x", "x_cols", "scalar"), ("y", "y_cols", "scalar"),
        ("agg", "agg", "scalar"), ("sort", "sort_by", "scalar_map"),
        ("top_n", "top_n", "number"), ("palette", "palette", "palette"),
    ],
    "sankey": [
        ("source_col", "source_col", "scalar"), ("target_col", "target_col", "scalar"),
        ("stage3_col", "stage3_col", "scalar"), ("stage4_col", "stage4_col", "scalar"),
        ("entity_col", "entity_col", "scalar"),
        ("value_col", "value_col", "scalar"), ("agg", "agg", "scalar"),
        ("top_n", "top_n", "scalar"), ("palette", "palette", "palette"),
    ],
    "sunburst": [
        ("path_cols", "path_cols", "list"), ("value_col", "value_col", "scalar"),
        ("agg", "agg", "scalar"), ("null_policy", "null_policy", "scalar"),
        ("top_n", "top_n", "scalar"), ("palette", "palette", "palette"),
    ],
    "calendar_heatmap": [
        ("date_col", "date_col", "scalar"), ("value_col", "value_col", "scalar"),
        ("agg", "agg", "scalar"), ("missing_policy", "missing_policy", "scalar"),
        ("color_scale_mode", "color_scale_mode", "scalar"),
        ("heatmap_colorscale", "heatmap_colorscale", "scalar"), ("palette", "palette", "palette"),
    ],
    "waterfall": [
        ("x", "x_cols", "scalar"), ("y", "y_cols", "scalar"),
        ("value_col", "value_col", "scalar"),
        ("order_mode", "order_mode", "scalar"), ("order_col", "order_col", "scalar"),
        ("step_type_col", "step_type_col", "scalar"), ("breakdown_col", "breakdown_col", "scalar"),
        ("top_n", "top_n", "scalar"), ("agg", "agg", "scalar"), ("palette", "palette", "palette"),
    ],
    "funnel": [
        ("x", "x_cols", "scalar"), ("y", "y_cols", "scalar"),
        ("value_col", "value_col", "scalar"),
        ("order_mode", "order_mode", "scalar"), ("order_col", "order_col", "scalar"),
        ("entity_col", "entity_col", "scalar"), ("segment_col", "segment_col", "scalar"),
        ("top_n", "top_n", "scalar"), ("agg", "agg", "scalar"), ("palette", "palette", "palette"),
    ],
    "radial_gauge": [
        ("value_col", "value_col", "scalar"), ("y", "y_cols", "scalar"),
        ("target_mode", "target_mode", "scalar"), ("target_value", "target_value", "scalar"),
        ("target_col", "target_col", "scalar"), ("target_agg", "target_agg", "scalar"),
        ("agg", "agg", "scalar"), ("palette", "palette", "palette"),
    ],
}


# ── Pure column-type helpers (no st.session_state dependency) ──────────

def _roles_for(df: pd.DataFrame, roles=None, explicit=None,
               value_sig_map=None) -> dict:
    """Perform roles for."""
    if roles is not None:
        return roles
    return resolve_roles(df, explicit, value_sig_map)


def num_cols(df: pd.DataFrame, roles=None, explicit=None,
             value_sig_map=None) -> list:
    """Columns to offer as metrics (the values being measured)."""
    return metric_columns(_roles_for(df, roles, explicit, value_sig_map))


def cat_cols(df: pd.DataFrame, roles=None, explicit=None,
             value_sig_map=None) -> list:
    """Columns to offer as text/category dimensions."""
    return list(_roles_for(df, roles, explicit, value_sig_map)["categorical"])


def dt_cols(df: pd.DataFrame, roles=None, explicit=None,
            value_sig_map=None) -> list:
    """Columns to offer as datetime dimensions."""
    return list(_roles_for(df, roles, explicit, value_sig_map)["datetime"])


def dim_cols(df: pd.DataFrame, roles=None, explicit=None,
             value_sig_map=None) -> list:
    """Every dimension (categorical + datetime) -- for Group by / X axis.

    Use this for "pick a column to break the data down by": a date is a
    legitimate grouping key, so the list must not exclude the datetime
    family the way a text-only pool does.
    """
    return dimension_columns(_roles_for(df, roles, explicit, value_sig_map))


# ── Config dict builder (replaces _collect_kwargs) ─────────────────────

def build_analysis_config(aid: str, df: pd.DataFrame,
                          widget_values: dict[str, Any],
                          roles: Optional[dict] = None) -> dict[str, Any]:
    """Build a keyword-argument dict for a runner from raw widget values.

    Parameters
    ----------
    aid : str
        Analysis type ID (e.g. ``"statistical"``, ``"pie_chart"``).
    df : pd.DataFrame
        The dataset.
    widget_values : dict
        Raw widget values keyed by widget key (as defined in WIDGET_SPEC).
        Missing keys default to sensible defaults.
    roles : dict, optional
        Pre-resolved column families from ``services.column_roles``. Pass the
        same roles the form was built from so the defaults computed here
        (e.g. "first four metrics") honour the user's Column Classification
        instead of re-detecting from raw dtypes. ``None`` falls back to
        auto-detection, which is always safe but may ignore user intent.

    Returns
    -------
    dict
        Keyword arguments suitable for passing to ``run_analysis()``.
    """
    num = num_cols(df, roles=roles)
    cat = cat_cols(df, roles=roles)
    dt = dt_cols(df, roles=roles)
    all_cols = list(df.columns)
    NONE = "None"

    def g(key: str, default: Any = None) -> Any:
        return widget_values.get(key, default)

    _sort_map = {
        "Value ↓":       "Value (Desc)",
        "Value ↑":       "Value (Asc)",
        "Category A→Z":  "Category (A-Z)",
        "Category Z→A":  "Category (Z-A)",
    }

    pal_label = g("palette", list(PALETTES.keys())[0])
    kwargs: dict[str, Any] = {"palette": PALETTES.get(pal_label, list(PALETTES.values())[0])}

    if aid == "statistical":
        x = _single_choice_value(g("x", NONE), NONE)
        kwargs.update(x_cols=None if x is None else [x], y_cols=g("y", num[:4]) or num)

    elif aid == "distribution":
        color = _single_choice_value(g("color", NONE), NONE)
        kwargs.update(x_cols=g("x", num[:4]) or num[:4], y_cols=None if color is None else [color])

    elif aid == "correlation":
        kwargs.update(x_cols=g("x", num) or num)

    elif aid == "categorical":
        # x/y are declared as multi-select ("list") in WIDGET_SPEC, and
        # run_categorical() genuinely supports multiple dimension columns
        # and multiple metric columns (it loops over both, producing one
        # chart per combination) -- but this branch was collapsing both
        # down to a single scalar via _single_choice_value(), which:
        #   (a) meant the multi-select widgets never actually produced
        #       more than one chart no matter how many columns you picked
        #   (b) crashed outright when the x list-selection was empty
        #       (the normal state before a user manually clicks an item):
        #       _single_choice_value([], cat[:2]) returned the whole
        #       cat[:2] LIST as the "scalar" default, which then got
        #       wrapped in another list ([x]) two lines later, producing
        #       a nested list where a flat list of column names was
        #       expected -- confirmed via direct reproduction, not
        #       guessed: kwargs came out as x_cols=[['region','category']].
        # Fixed to pass the list selections straight through, matching
        # what the widget spec already promises and what the runner
        # already supports.
        #
        # Scalar strings are normalised too: WIDGET_SPEC declares x/y as
        # "list", and the Qt form collects them as lists, but a legacy saved
        # config (or a direct API caller) can still hand in a bare column
        # name -- iterating it would split it into characters.
        raw_x = g("x", [])
        if isinstance(raw_x, str):
            raw_x = [raw_x]
        x_list = [v for v in (raw_x or []) if v not in (None, "", NONE)]
        if not x_list:
            x_list = cat[:2] if cat else []
        raw_y = g("y", [])
        if isinstance(raw_y, str):
            raw_y = [raw_y]
        y_list_sel = [v for v in (raw_y or []) if v not in (None, "", NONE)]

        agg = AGG_FUNCS.get(g("agg", "Avg"), "mean")
        raw_sort = g("sort", "Value ↓")
        sort_by = _sort_map.get(raw_sort, "Value (Desc)")
        top_n_v = int(g("top_n", 0) or 0)
        top_n = top_n_v if top_n_v > 0 else None
        kwargs.update(x_cols=x_list or None,
                      y_cols=y_list_sel or None,
                      agg=agg, sort_by=sort_by, top_n=top_n)
        direction = g("direction", "Vertical (Column chart)")
        raw_dual = g("dual_y", NONE)
        dual_y = None if (not raw_dual or raw_dual == NONE) else raw_dual
        y_list = kwargs.get("y_cols") or []
        if dual_y and y_list and dual_y in y_list:
            dual_y = None
        dual_y_agg = AGG_FUNCS.get(g("dual_y_agg", "Avg"), "mean") if dual_y else None
        kwargs.update(direction=direction, dual_y_col=dual_y, dual_y_agg=dual_y_agg)

    elif aid == "pie_chart":
        x = _single_choice_value(g("x", cat[:2] if cat else "None"), cat[:2] if cat else "None")
        y = _single_choice_value(g("y", NONE), NONE)
        agg = AGG_FUNCS.get(g("agg", "Avg"), "mean")
        raw_sort = g("sort", "Value ↓")
        sort_by = _sort_map.get(raw_sort, "Value (Desc)")
        top_n_v = int(g("top_n", 0) or 0)
        top_n = top_n_v if top_n_v > 0 else None
        kwargs.update(x_cols=None if x in (NONE, None, "") else [x],
                      y_cols=None if y in (NONE, None, "") else [y],
                      agg=agg, sort_by=sort_by, top_n=top_n)

    elif aid in {"nightingale_rose", "waterfall", "funnel"}:
        x = _single_choice_value(g("x", cat[0] if cat else NONE), cat[0] if cat else NONE)
        y = _single_choice_value(g("value_col", g("y", num[0] if num else NONE)), NONE)
        raw_agg = g("agg", "Sum")
        kwargs.update(
            x=x, y=y, value_col=y,
            agg=AGG_FUNCS.get(raw_agg, str(raw_agg).lower()),
            sort=g("sort", "Value ↓"),
            sort_by=_sort_map.get(g("sort", "Value ↓"), "value_desc"),
            order_mode=g("order_mode", "source"),
            order_col=_single_choice_value(g("order_col", NONE), NONE),
            step_type_col=_single_choice_value(g("step_type_col", NONE), NONE),
            breakdown_col=_single_choice_value(g("breakdown_col", NONE), NONE),
            entity_col=_single_choice_value(g("entity_col", NONE), NONE),
            segment_col=_single_choice_value(g("segment_col", NONE), NONE),
            top_n=g("top_n", 60),
        )
    elif aid == "radial_gauge":
        y = _single_choice_value(g("value_col", g("y", num[0] if num else NONE)), NONE)
        raw_agg = g("agg", "Avg")
        raw_tmode = str(g("target_mode", "None") or "None").strip()
        raw_tagg = g("target_agg", raw_agg)
        kwargs.update(
            y=y, value_col=y,
            target_mode=raw_tmode,
            target_value=str(g("target_value", "") or "").strip(),
            target_col=_single_choice_value(g("target_col", NONE), NONE),
            target_agg=AGG_FUNCS.get(raw_tagg, str(raw_tagg).lower()),
            agg=AGG_FUNCS.get(raw_agg, str(raw_agg).lower()),
        )
    elif aid == "sankey":
        raw_agg = g("agg", "Sum")
        kwargs.update(
            source_col=g("source_col", cat[0] if cat else None),
            target_col=g("target_col", cat[1] if len(cat) > 1 else None),
            stage3_col=_single_choice_value(g("stage3_col", NONE), NONE),
            stage4_col=_single_choice_value(g("stage4_col", NONE), NONE),
            entity_col=_single_choice_value(g("entity_col", NONE), NONE),
            value_col=_single_choice_value(g("value_col", NONE), NONE),
            agg=AGG_FUNCS.get(raw_agg, str(raw_agg).lower()),
            top_n=g("top_n", 120),
        )
    elif aid == "sunburst":
        path_cols = g("path_cols", cat[:3]) or cat[:3]
        raw_agg = g("agg", "Sum")
        kwargs.update(
            path_cols=list(path_cols) if not isinstance(path_cols, str) else [path_cols],
            value_col=_single_choice_value(g("value_col", NONE), NONE),
            agg=AGG_FUNCS.get(raw_agg, str(raw_agg).lower()),
            null_policy=g("null_policy", "exclude"),
            top_n=g("top_n", 15),
        )
    elif aid == "calendar_heatmap":
        raw_agg = g("agg", "Sum")
        kwargs.update(
            date_col=g("date_col", dt[0] if dt else None),
            value_col=_single_choice_value(g("value_col", NONE), NONE),
            agg=AGG_FUNCS.get(raw_agg, str(raw_agg).lower()),
            missing_policy=g("missing_policy", "blank"),
            color_scale_mode=g("color_scale_mode", "minmax"),
            heatmap_colorscale=g("heatmap_colorscale", "Blues"),
        )

    elif aid == "outlier":
        cols = g("columns", NONE)
        if cols is None:
            cols = g("column")  # legacy scalar key
        if isinstance(cols, str):
            cols = [] if cols in (NONE, "") else [cols]
        if not cols:
            # Default to the metric pool (user's classification wins), so the
            # scan covers exactly what the form showed as metrics.
            cols = list(num)
        try:
            multiplier = float(g("multiplier", 1.5) or 1.5)
        except (TypeError, ValueError):
            multiplier = 1.5
        kwargs.update(columns=[c for c in cols if c in all_cols],
                      multiplier=max(0.5, min(5.0, multiplier)),
                      render_mode=g("render_mode", "svg"))

    elif aid == "scatter_plot":
        def _sp_resolve(key):
            v = g(key, NONE)
            return None if v in (NONE, None, "") else v
        kwargs.update(
            x_col=_sp_resolve("x_col"),
            y_col=_sp_resolve("y_col"),
            color_col=_sp_resolve("color_col"),
            size_col=_sp_resolve("size_col"),
            trendline=g("trendline", "None"),
            # Render mode is a builder-time choice, so it is read here from
            # widget values rather than applied later as a display option. It is
            # deliberately NOT in WIDGET_SPEC: that schema drives the generic
            # fallback panel, and this control lives on the scatter builder's
            # own Layout tab, where it would otherwise be rendered twice.
            render_mode=g("render_mode", "svg"),
        )

    elif aid == "matrix_heatmap":
        def _mh_resolve(key):
            v = g(key, NONE)
            return None if v in (NONE, None, "") else v
        _mh_sort_map = {
            "Value ↓": "value_desc", "Value ↑": "value_asc",
            "Category A→Z": "cat_asc", "Category Z→A": "cat_desc",
        }
        _mh_top_n_v = int(g("top_n_rows", 0) or 0)
        kwargs.update(
            index_col=_mh_resolve("index_col"),
            columns_col=_mh_resolve("columns_col"),
            values_col=_mh_resolve("values_col"),
            agg=AGG_FUNCS.get(g("agg", "Avg"), "mean"),
            sort_rows=_mh_sort_map.get(g("sort_rows", "Value ↓"), "value_desc"),
            top_n_rows=_mh_top_n_v if _mh_top_n_v > 0 else None,
        )

    elif aid == "matrix_table":
        def _mt_resolve(key):
            v = g(key, NONE)
            return None if v in (NONE, None, "") else v
        _mt_sort_map = {
            "Value ↓": "value_desc", "Value ↑": "value_asc",
            "Category A→Z": "cat_asc", "Category Z→A": "cat_desc",
        }
        _mt_top_n_v = int(g("top_n_rows", 0) or 0)
        kwargs.update(
            index_col=_mt_resolve("index_col"),
            columns_col=_mt_resolve("columns_col"),
            values_col=_mt_resolve("values_col"),
            agg=AGG_FUNCS.get(g("agg", "Avg"), "mean"),
            sort_rows=_mt_sort_map.get(g("sort_rows", "Value ↓"), "value_desc"),
            top_n_rows=_mt_top_n_v if _mt_top_n_v > 0 else None,
        )

    elif aid == "data_table":
        _dt_sort_col = g("sort_col", NONE)
        if _dt_sort_col in (NONE, None, ""):
            _dt_sort_col = None
        _dt_sort_dir_raw = str(g("sort_dir", "Ascending") or "Ascending").strip().lower()
        _dt_sort_dir = "desc" if _dt_sort_dir_raw.startswith("desc") or "↓" in _dt_sort_dir_raw else "asc"
        _dt_top_n = int(g("top_n_rows", 200) or 200)
        kwargs.update(
            columns=list(g("columns", []) or []),
            sort_col=_dt_sort_col,
            sort_dir=_dt_sort_dir,
            top_n_rows=_dt_top_n if _dt_top_n > 0 else 200,
            show_totals=bool(g("show_totals", False)),
        )

    elif aid == "map_plot":
        def _mp_resolve(key):
            v = g(key, NONE)
            return None if v in (NONE, None, "") else v
        _mp_mode = g("map_mode", "Scatter (Lat/Lon)")

        def _mp_hover_extras():
            """Read the six extra tooltip fields (2 dims + 2 (col, agg) values)."""
            dims = [d for d in (_mp_resolve("hover_dim1"),
                                _mp_resolve("hover_dim2")) if d]
            values = []
            for vk, ak in (("hover_val1", "hover_val1_agg"),
                           ("hover_val2", "hover_val2_agg")):
                vc = _mp_resolve(vk)
                if vc:
                    values.append((vc, _resolve_agg(g(ak, "Sum"), "sum")))
            return dims, values

        def _apply_hover_extras(kwargs):
            """Attach the hover extras to *kwargs* when any were chosen."""
            dims, values = _mp_hover_extras()
            if dims:
                kwargs["hover_dims"] = dims
            if values:
                kwargs["hover_values"] = values

        if _mp_mode == "Choropleth (Location Names)":
            # The choropleth country column is collected as ``location_col`` by
            # the single Location control the form shows, but this branch names
            # it ``geo_col``. Fall back so a form with only the Location field
            # still produces a working choropleth instead of a silent None.
            _geo = _mp_resolve("geo_col") or _mp_resolve("location_col")
            # The form shows ONE "Borders" checkbox and collects it as
            # ``show_borders``, while the runner parameter is named
            # ``choropleth_show_borders``. Reading only the runner's name left
            # the checkbox unable to change anything: the form's value was
            # dropped and the default True was used every time.
            _borders = bool(g("show_borders",
                              g("choropleth_show_borders", True)))
            kwargs.update(
                map_mode=_mp_mode,
                geo_col=_geo,
                location_col=_geo,
                value_col=_mp_resolve("value_col"),
                color_col=_mp_resolve("color_col"),
                agg_func=_resolve_agg(g("agg_func", "Sum"), "sum"),
                invert_colorscale=bool(g("invert_colorscale", False)),
                map_style=g("map_style", "Local boundaries (Light)"),
                choropleth_colorscale=g("choropleth_colorscale", "Blues"),
                choropleth_projection=g("choropleth_projection", "natural earth"),
                choropleth_scope=g("choropleth_scope", "world"),
                choropleth_show_borders=_borders,
                show_borders=_borders,
                denominator_col=_mp_resolve("denominator_col"),
                normalization=g("normalization", "none"),
                classification=g("classification", "linear"),
                classification_classes=int(g("classification_classes", 5) or 5),
                geo_aliases=g("geo_aliases") or {},
            )
            _apply_hover_extras(kwargs)
        else:
            kwargs.update(
                map_mode=_mp_mode,
                lat_col=_mp_resolve("lat_col"),
                lon_col=_mp_resolve("lon_col"),
                swap_lat_lon=bool(g("swap_lat_lon", False)),
                location_col=_mp_resolve("location_col"),
                value_col=_mp_resolve("value_col"),
                size_col=_mp_resolve("size_col"),
                color_col=_mp_resolve("color_col"),
                denominator_col=_mp_resolve("denominator_col"),
                normalization=g("normalization", "none"),
                classification=g("classification", "linear"),
                classification_classes=int(g("classification_classes", 5) or 5),
                hex_radius=float(g("hex_radius", 1.5) or 1.5),
                cluster_radius=int(g("cluster_radius", 42) or 42),
                kde_radius=int(g("kde_radius", 24) or 24),
                origin_col=_mp_resolve("origin_col"),
                dest_col=_mp_resolve("dest_col"),
                origin_lat_col=_mp_resolve("origin_lat_col"),
                origin_lon_col=_mp_resolve("origin_lon_col"),
                dest_lat_col=_mp_resolve("dest_lat_col"),
                dest_lon_col=_mp_resolve("dest_lon_col"),
                route_id_col=_mp_resolve("route_id_col"),
                time_col=_mp_resolve("time_col"),
                geometry_col=_mp_resolve("geometry_col"),
                custom_geojson_path=_mp_resolve("custom_geojson_path"),
                geo_aliases=g("geo_aliases") or {},
                agg_func=_resolve_agg(g("agg_func", "Avg"), "mean"),
                invert_colorscale=bool(g("invert_colorscale", False)),
                map_style=g("map_style", "Local boundaries (Light)"),
                marker_opacity=float(g("marker_opacity", 0.82)),
                # Density by default: sampling must be an explicit choice,
                # never a silent cap that hides locations from the analysis.
                render_mode=g("render_mode", "Density (all points)"),
                show_borders=bool(g("show_borders",
                                    g("choropleth_show_borders", True))),
            )
            _apply_hover_extras(kwargs)
    elif aid == "time_series":
        x = _single_choice_value(g("x", NONE), NONE)
        raw_y = g("y", num[:1] if num else [])
        if isinstance(raw_y, str):
            y_list = [raw_y] if raw_y not in ("", NONE) else []
        elif isinstance(raw_y, (list, tuple)):
            y_list = list(dict.fromkeys(str(c) for c in raw_y if c not in (None, "", NONE)))
        else:
            y_list = []
        if not y_list and num:
            y_list = [num[0]]
        agg = AGG_FUNCS.get(g("agg", "Avg"), "mean")
        date_part = DATE_PARTS.get(g("date_part", "None"))
        raw_dual = g("dual_y_cols", g("dual_y_ts", g("dual_y", NONE)))
        if isinstance(raw_dual, str):
            dual_list = [raw_dual] if raw_dual not in ("", NONE) else []
        elif isinstance(raw_dual, (list, tuple)):
            dual_list = list(dict.fromkeys(str(c) for c in raw_dual if c not in (None, "", NONE)))
        else:
            dual_list = []
        dual_list = [c for c in dual_list if c not in y_list]
        dual_y = dual_list[0] if dual_list else None
        dual_y_agg = AGG_FUNCS.get(g("dual_y_agg", "Avg"), "mean") if dual_list else None
        kwargs.update(x_cols=None if x in (NONE, None, "") else [x], y_cols=y_list,
                      agg=agg, date_part=date_part, dual_y_col=dual_y,
                      dual_y_cols=dual_list, dual_y_agg=dual_y_agg)
    elif aid == "line_area":
        x = _single_choice_value(g("x", NONE), NONE)
        raw_y = g("y", num[:1] if num else [])
        if isinstance(raw_y, str):
            y_list = [raw_y] if raw_y not in ("", NONE) else []
        elif isinstance(raw_y, (list, tuple)):
            y_list = list(dict.fromkeys(str(c) for c in raw_y if c not in (None, "", NONE)))
        else:
            y_list = []
        if not y_list and num:
            y_list = [num[0]]
        color_col = _single_choice_value(g("color_col", NONE), None)
        agg = _resolve_agg(g("agg", "Avg"), "mean")
        sort_raw = g("sort_by", g("sort", "Category (A-Z)"))
        top_n = int(g("top_n", 0) or 0)
        area_mode = str(g("area_mode", "Line") or "Line")
        raw_dual = g("dual_y_cols", g("dual_y", NONE))
        if isinstance(raw_dual, str):
            dual_list = [raw_dual] if raw_dual not in ("", NONE) else []
        elif isinstance(raw_dual, (list, tuple)):
            dual_list = list(dict.fromkeys(str(c) for c in raw_dual if c not in (None, "", NONE)))
        else:
            dual_list = []
        dual_list = [c for c in dual_list if c not in y_list]
        dual_y = dual_list[0] if dual_list else None
        dual_y_agg = _resolve_agg(g("dual_y_agg", "Avg"), "mean") if dual_list else None
        kwargs.update(
            x_cols=None if x in (NONE, None, "") else [x],
            y_cols=y_list,
            color_col=color_col,
            agg=agg,
            sort_by=sort_raw,
            top_n=top_n,
            area_mode=area_mode,
            dual_y_col=dual_y,
            dual_y_cols=dual_list,
            dual_y_agg=dual_y_agg,
        )

    return kwargs


def _single_choice_value(value, default=None):
    """Return a scalar value from a selectbox/multiselect-compatible value.

    Also treats the literal string "None" as absence, not just Python
    None/"" -- this is the sentinel used throughout this file for a
    combo box's placeholder "no selection" item (see the module-level
    NONE constant), and every other call site in build_analysis_config
    already checks against it explicitly. This function was the one
    place that didn't, so a field left at its default "None" combo
    entry silently passed the literal string through as if it were a
    real column name (confirmed: produced titles like "Dist: revenue by
    None" instead of correctly omitting the color grouping).
    """
    if isinstance(value, list):
        value = next((v for v in value if v not in (None, "", "None")), default)
    return None if value in (None, "", "None") else value


# ── Core analysis runner ───────────────────────────────────────────────

def run_analysis(aid: str, df: pd.DataFrame, roles: Optional[dict] = None,
                 **kwargs) -> list[tuple[str, str, Any]]:
    """Run an analysis and return ``(uid, title, chart_model)`` tuples.

    This is the headless equivalent of the ``_run()`` function in
    ``modules/analysis/__init__.py``, but without any Streamlit dependency.

    Parameters
    ----------
    aid : str
        Analysis type ID (e.g. ``"descriptive"``, ``"correlation"``).
    df : pd.DataFrame
        The dataset.
    roles : dict, optional
        Pre-resolved column families from ``services.column_roles``. Threaded
        into every runner so a chart's default column list is the same pool
        the form offered the user, instead of each runner re-deriving it from
        raw dtypes (which is how a user who reclassified a numeric column as
        a dimension still saw it as a metric in some chart types).
    **kwargs
        Runner-specific keyword arguments (see ``build_analysis_config``).

    Returns
    -------
    list of (uid, title, chart)
        Each tuple contains a stable chart ID, display title, and a semantic
        ChartModel rendered by the bundled ECharts adapter.
    """
    try:
        from services.polars_engine import PolarsDataset, ensure_dataset
        import services.polars_chart_service as builders

        dataset = (df if isinstance(df, PolarsDataset) else
                   ensure_dataset(df, source=f"analysis-{aid}"))
        config = dict(kwargs)
        layout = dict(config.pop("layout", {}) or {})
        typography = dict(config.pop("typography", {}) or {})
        data_model = config.pop("data_model", None)
        semantic_catalog = config.pop("semantic_catalog", None)
        active_filters = config.pop("active_filters", None)
        semantic_meta = None
        if aid not in {"descriptive", "data_quality", "outlier"}:
            try:
                dataset, config, layout, semantic_meta = builders.resolve_semantic_metric_chart(
                    dataset,
                    config,
                    layout,
                    data_model=data_model,
                    semantic_catalog=semantic_catalog,
                    active_filters=active_filters,
                )
            except Exception as _sem_exc:
                import logging as _log
                _log.getLogger(__name__).warning("Semantic metric chart resolution failed: %s", _sem_exc)
        try:
            from font_bundle import resolve
            for key in ("family", "header_family"):
                if typography.get(key):
                    typography[key] = resolve(typography[key])
        except Exception:
            pass
        if aid == "descriptive":
            models = [builders.build_descriptive_table_chart(
                dataset, roles=roles, layout=layout, typography=typography)]
        elif aid == "data_quality":
            models = builders.build_data_quality_charts(dataset, roles=roles)
        elif aid == "outlier":
            columns = config.get("columns") or config.get("column") or []
            if isinstance(columns, str):
                columns = [columns]
            models = builders.build_outlier_charts(
                dataset, columns, multiplier=float(config.get("multiplier", 1.5)),
                typography=typography, roles=roles)
        elif aid == "map_plot":
            model = builders.build_map_plot_chart(
                dataset, config, layout=layout, typography=typography)
            models = [model] if model else []
        else:
            builder_name = _NATIVE_BUILDERS.get(aid)
            if not builder_name:
                return []
            if aid == "pie_chart":
                if "x" not in config:
                    raw_x = config.get("x_cols") or []
                    config["x"] = raw_x[0] if isinstance(raw_x, list) and raw_x else raw_x
                if "y" not in config:
                    raw_y = config.get("y_cols") or []
                    config["y"] = raw_y[0] if isinstance(raw_y, list) and raw_y else raw_y
                if "sort" not in config and "sort_by" in config:
                    config["sort"] = config["sort_by"]
                config["chart_type"] = aid
            elif aid in {"sankey", "sunburst", "calendar_heatmap",
                         "waterfall", "funnel", "radial_gauge"}:
                config["chart_type"] = aid
            builder = getattr(builders, builder_name)
            built = builder(dataset, config, roles=roles, layout=layout,
                            typography=typography)
            models = built if isinstance(built, list) else [built]
        results = []
        for model in models:
            if not model:
                continue
            uid = str(model.get("uid") or uuid.uuid4())
            model["uid"] = uid
            if semantic_meta:
                rec = model.setdefault("recipe", {})
                if isinstance(rec, dict):
                    rec["semantic"] = dict(semantic_meta)
            results.append((uid, str(model.get("title") or aid), model))
        return results
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Native analysis error (%s): %s", aid, e)
        return []


def run_analysis_with_config(aid: str, df: pd.DataFrame,
                              widget_values: dict[str, Any],
                              roles: Optional[dict] = None,
                              *,
                              data_model: Any = None,
                              semantic_catalog: Any = None,
                              active_filters: Any = None,
                              ) -> list[tuple[str, str, Any]]:
    """Convenience: build config from widget values and run analysis in one call.

    ``roles`` is forwarded to BOTH stages on purpose: the config builder uses
    it to compute the same defaults the form showed, and the runner uses it so
    the chart's own column fallbacks agree with those defaults.
    """
    kwargs = build_analysis_config(aid, df, widget_values, roles=roles)
    return run_analysis(
        aid, df, roles=roles,
        data_model=data_model,
        semantic_catalog=semantic_catalog,
        active_filters=active_filters,
        **kwargs,
    )
