"""Native Polars chart-data builders for the renderer-neutral chart contract.

This service is the replacement path for chart families as they migrate. It
does not import Plotly or create a rendered figure. Migrated Analysis families
aggregate with Polars and render through ECharts in the Analysis card.
"""

from __future__ import annotations

import math
import json
import logging
import re
import unicodedata
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from modules.chart_model import make_chart_model, validate_chart_model
from modules.runtime_paths import assets_root as _assets_root_fn

_ASSETS_ROOT = _assets_root_fn()
from services.polars_engine import (
    PolarsDataset, _aggregate_expression, _json_scalar, _parse_dates, pl,
)



# ---------------------------------------------------------------------------
# Semantic Layer Metric resolution for charts
# ---------------------------------------------------------------------------

_METRIC_CONFIG_KEYS = (
    "y", "y_cols", "metric", "metrics", "value", "val", "val_col",
    "size", "z", "color_metric",
)
_DIM_CONFIG_KEYS = (
    "x", "x_cols", "dim", "dimension", "dimensions", "color", "group",
    "group_by", "rows", "cols", "row", "col", "date", "date_col",
    "location", "lat", "lon", "source", "target", "path", "stage",
)


def resolve_semantic_metric_chart(
    dataset: Any,
    config: dict,
    layout: Optional[dict] = None,
    *,
    data_model: Any = None,
    semantic_catalog: Any = None,
    active_filters: Any = None,
) -> tuple[Any, dict, dict, Optional[dict]]:
    """Detect ``metric:<id>`` bindings in *config* and evaluate them via the
    relationship-aware semantic query planner.

    Returns ``(effective_dataset, updated_config, updated_layout, semantic_meta)``.
    When *config* references no semantic metrics, returns inputs unchanged with
    ``semantic_meta = None`` at zero runtime cost.
    """
    from services.semantic_model import is_metric_ref, metric_id_from_ref
    from services.semantic_query_planner import AnalyticalQuery, execute_semantic_query
    from services.polars_engine import ensure_dataset

    cfg = dict(config or {})
    lay = dict(layout or {})

    # 1. Discover any metric:<id> references in config
    metric_refs: list[str] = []
    seen_m: set[str] = set()

    def _scan_val(v: Any) -> None:
        if isinstance(v, str) and is_metric_ref(v):
            if v not in seen_m:
                seen_m.add(v)
                metric_refs.append(v)
        elif isinstance(v, (list, tuple)):
            for item in v:
                if isinstance(item, str) and is_metric_ref(item) and item not in seen_m:
                    seen_m.add(item)
                    metric_refs.append(item)

    for k in _METRIC_CONFIG_KEYS:
        if k in cfg:
            _scan_val(cfg[k])

    if not metric_refs:
        return dataset, cfg, lay, None

    # 2. Gather grouping dimensions from config (excluding metric refs / "None")
    dims: list[str] = []
    seen_d: set[str] = set()

    def _collect_dim(v: Any) -> None:
        if isinstance(v, str):
            s = v.strip()
            if s and s != "None" and not is_metric_ref(s) and s not in seen_d:
                seen_d.add(s)
                dims.append(s)
        elif isinstance(v, (list, tuple)):
            for item in v:
                if isinstance(item, str):
                    s = item.strip()
                    if s and s != "None" and not is_metric_ref(s) and s not in seen_d:
                        seen_d.add(s)
                        dims.append(s)

    for k in _DIM_CONFIG_KEYS:
        if k in cfg:
            _collect_dim(cfg[k])

    # 3. Execute multi-grain / filter-aware semantic query
    catalog = semantic_catalog
    if catalog is None and data_model is not None and hasattr(data_model, "semantic_catalog"):
        catalog = data_model.semantic_catalog
    source = data_model if data_model is not None else (
        dataset.frame.collect() if hasattr(dataset, "frame") and hasattr(dataset.frame, "collect") else dataset
    )

    qres = execute_semantic_query(
        source,
        AnalyticalQuery(
            metrics=metric_refs,
            dimensions=dims,
            filters=active_filters,
        ),
        catalog=catalog,
    )

    # 4. Map metric:<id> -> clean display column name in the pre-aggregated frame
    ref_to_col: dict[str, str] = {}
    first_spec = None
    for ref, col_name in zip(metric_refs, qres.metric_columns):
        ref_to_col[ref] = col_name
        if first_spec is None and catalog is not None:
            first_spec = catalog.get_metric(ref)

    def _replace_val(v: Any) -> Any:
        if isinstance(v, str) and v in ref_to_col:
            return ref_to_col[v]
        if isinstance(v, list):
            return [ref_to_col.get(x, x) if isinstance(x, str) else x for x in v]
        return v

    for k in _METRIC_CONFIG_KEYS:
        if k in cfg:
            cfg[k] = _replace_val(cfg[k])

    # Since the semantic query already evaluated the exact aggregate per dimension
    # tuple (1 row per group), Sum is the identity aggregation for downstream builders.
    if "agg" in cfg or "aggregation" in cfg:
        cfg["agg"] = "Sum"
        if "aggregation" in cfg:
            cfg["aggregation"] = "Sum"

    # Apply metric default formatting if user left layout unit/decimals at default
    if first_spec is not None:
        if first_spec.unit and first_spec.unit != "auto" and not lay.get("value_unit"):
            lay["value_unit"] = first_spec.unit
        if first_spec.decimals is not None and "value_decimals" not in lay:
            lay["value_decimals"] = int(first_spec.decimals)

    preagg_ds = ensure_dataset(qres.df, source="semantic-query")
    semantic_meta = {
        "metric_ids": [metric_id_from_ref(r) for r in metric_refs],
        "metric_refs": list(metric_refs),
        "metric_columns": list(qres.metric_columns),
        "dimensions": list(dims),
        "grain_tables": list(qres.grains_used),
    }
    return preagg_ds, cfg, lay, semantic_meta


_AGGREGATIONS = {
    "avg": "mean", "average": "mean", "mean": "mean",
    "sum": "sum", "median": "median", "count": "count",
    "min": "min", "max": "max",
}
# How many legend entries a reader can actually scan. Past this the legend is
# a scroll widget rather than a key, pie slices are thinner than the stroke
# that outlines them, and the palette wraps so two merchants share a colour.
#
# Auto (top_n = 0) folds to this many slices INCLUDING the "Other" bucket.
AUTO_TOP_N_CAP = 12
# Above this many categories an unfolded chart says so in its title.
_AUTO_UNFOLDED_NOTE = 20


def _explicit_top_n(raw) -> bool:
    """True when the stored setting is a deliberate 1..N, not Auto."""
    if isinstance(raw, str) and raw.strip().lower() in ("all", "none", "off"):
        return True
    try:
        return int(raw or 0) > 0
    except (TypeError, ValueError):
        return False


def _resolve_top_n(raw) -> Optional[int]:
    """Turn the stored Top N setting into a fold count, or None for all.

    ``0``/absent/unparseable -> Auto (fold to AUTO_TOP_N_CAP).
    A positive int          -> that many named slices, plus an Other bucket.
    A negative int or "all" -> None, i.e. show every category.

    There is deliberately no size parameter: the chart model is built on a
    worker thread before any card exists, so "how many entries fit in this
    particular card" cannot be decided here without inventing a size. The
    renderer adapts the legend band to the real card and wraps it; this
    constant only decides how many categories are worth naming.
    """
    if isinstance(raw, str) and raw.strip().lower() in ("all", "none", "off"):
        return None
    try:
        value = int(raw or 0)
    except (TypeError, ValueError):
        value = 0
    if value < 0:
        return None
    return AUTO_TOP_N_CAP if value == 0 else value


_SORTS = {
    "value (desc)": "value_desc", "value ↓": "value_desc",
    "value (asc)": "value_asc", "value ↑": "value_asc",
    "category (a-z)": "category_asc", "category a→z": "category_asc",
    "category (z-a)": "category_desc", "category z→a": "category_desc",
}

log = logging.getLogger(__name__)

def _numeric_values_expr(name: str, schema) -> "pl.Expr":
    """A Float64 expression for a column that may hold currency / thousands.

    Real-world exports carry numbers as text: "$1,234.56", "2,000",
    "(500)" (accounting negatives), "30%" and padded values. A bare
    ``cast(pl.Float64, strict=False)`` turns every one of those into null,
    which silently emptied histograms and dropped scatter points for such
    columns. Strip the decoration and parse; numeric columns keep the plain
    cast path.
    """
    dtype = None
    try:
        dtype = schema.get(name) if hasattr(schema, "get") else None
    except Exception:
        dtype = None
    try:
        numeric = dtype is not None and (dtype.is_numeric() or dtype == pl.Boolean)
    except Exception:
        numeric = False
    if numeric:
        return pl.col(name).cast(pl.Float64, strict=False).fill_nan(None)
    return (pl.col(name).cast(pl.String, strict=False).fill_null("")
            .str.replace_all(r"\(\s*([^()]*)\s*\)", "-${1}")
            # Strip ANY currency symbol (₹, $, €, £, ¥, ...) plus grouping
            # commas, percent signs and whitespace. The old [,$%\s] class kept
            # ₹ and friends, which nulled out every value in an INR-formatted
            # column -- the chart then drew an empty histogram and the bins
            # slider appeared to do nothing at all.
            .str.replace_all(r"\p{Sc}|[,\s%]", "")
            .cast(pl.Float64, strict=False).fill_nan(None))


def _palette(name: Any) -> list[str]:
    """Perform palette."""
    if isinstance(name, (list, tuple)) and name:
        return [str(c) for c in name if c]
    try:
        from modules.charts import COLORS, PALETTES
        return list(PALETTES.get(str(name), COLORS))
    except Exception:
        return ["#6163df", "#8566fc", "#3390c8", "#f59e0b",
                "#ef4444", "#10b981", "#ec4899", "#f97316"]


def _robust_colour_bounds(values: list[float]) -> tuple[float, float]:
    """Colour domain that a single outlier cannot flatten.

    Rates and sums are heavily skewed -- a city with 40 frauds in 45 rows
    scores ~0.89 while every ordinary city scores < 0.03. Fitting the ramp to
    min..max then parks ~99% of the markers on the SAME low-end colour, so a
    map of 75 fraud-cities looks like one red dot. Measured on a full-scale
    fraud set: 322 of 323 cities fell in the lowest fifth of the ramp.

    So the top of the domain is held at a high percentile instead of the
    maximum whenever the maximum is a clear outlier. Points above it are not
    lost -- ECharts clamps them to the top colour, which is exactly the
    reading you want ("this city is at or above the top of the scale").
    """
    if not values:
        return 0.0, 1.0
    lo, hi = min(values), max(values)
    if hi == lo or len(values) < 20:
        return lo, hi
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(len(ordered) * 0.98) - 1))
    p98 = ordered[idx]
    # Only re-scale when the top of the range really is an outlier: the top 2%
    # of values must span less than a quarter of the full range.
    if p98 > lo and (hi - lo) > 4 * (p98 - lo):
        return lo, p98
    return lo, hi


def _heatmap_palette(name: Any, diverging: bool) -> list[str]:
    """Perform heatmap palette."""
    scales = {
        "rdbu": ["#2166ac", "#f7f7f7", "#b2182b"],
        "rdylbu": ["#2c7bb6", "#ffffbf", "#d7191c"],
        "rdylgn": ["#1a9850", "#ffffbf", "#d73027"],
        "prgn": ["#7b3294", "#f7f7f7", "#008837"],
        "piyg": ["#c51b7d", "#f7f7f7", "#4d9221"],
        "brbg": ["#8c510a", "#f5f5f5", "#01665e"],
        "spectral": ["#3288bd", "#ffffbf", "#d53e4f"],
        "blues": ["#f7fbff", "#6baed6", "#08306b"],
        "viridis": ["#440154", "#21918c", "#fde725"],
        "plasma": ["#0d0887", "#cc4778", "#f0f921"],
        "magma": ["#000004", "#b73779", "#fcfdbf"],
        "cividis": ["#00204c", "#7d7c78", "#fee838"],
        "turbo": ["#30123b", "#a4fc3c", "#7a0403"],
        "inferno": ["#000004", "#bc3754", "#fcffa4"],
        "greys": ["#ffffff", "#969696", "#000000"],
        "ylgnbu": ["#ffffd9", "#41b6c4", "#081d58"],
        "ylorrd": ["#ffffb2", "#fd8d3c", "#800026"],
        "oranges": ["#fff5eb", "#fd8d3c", "#7f2704"],
        "pubu": ["#fff7fb", "#67a9cf", "#023858"],
        "bupu": ["#f7fcfd", "#8c96c6", "#4d004b"],
        "reds": ["#fff5f0", "#fb6a4a", "#67000d"],
    }
    fallback = "rdbu" if diverging else "blues"
    return list(scales.get(str(name or fallback).strip().lower(), scales[fallback]))


def _interp_hex_color(c1: str, c2: str, t: float) -> str:
    """Linearly interpolate between two `#rrggbb` hex colours at *t* in [0, 1]."""
    def _rgb(h: str) -> tuple[int, int, int]:
        s = h.lstrip("#")
        if len(s) == 3:
            s = "".join(ch * 2 for ch in s)
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)

    r1, g1, b1 = _rgb(c1)
    r2, g2, b2 = _rgb(c2)
    r = max(0, min(255, round(r1 + (r2 - r1) * t)))
    g = max(0, min(255, round(g1 + (g2 - g1) * t)))
    b = max(0, min(255, round(b1 + (b2 - b1) * t)))
    return f"#{r:02x}{g:02x}{b:02x}"


def _sample_colorscale_stops(name: Any, count: int, *, invert: bool = False) -> list[str]:
    """Sample *count* well-separated hex colours along a named colour scale."""
    stops = _heatmap_palette(
        name,
        diverging=str(name or "").strip().lower() in {
            "rdbu", "rdylbu", "rdylgn", "prgn", "piyg", "brbg", "spectral",
        },
    )
    if invert:
        stops = list(reversed(stops))
    n = max(2, int(count or 2))
    if len(stops) < 2:
        return [stops[0]] * n
    # Keep stops inside [0.16, 0.94] so pale endpoints stay legible against light backgrounds.
    lo_t, hi_t = 0.16, 0.94
    out: list[str] = []
    segs = len(stops) - 1
    for i in range(n):
        pos = lo_t + (hi_t - lo_t) * (i / max(1, n - 1))
        scaled = pos * segs
        idx = min(segs - 1, max(0, int(scaled)))
        frac = scaled - idx
        out.append(_interp_hex_color(stops[idx], stops[idx + 1], frac))
    return out


def _heatmap_display_options(layout: Optional[dict], typography: Optional[dict],
                             previous: Optional[dict] = None,
                             diverging: bool = True,
                             colorscale: Optional[str] = None,
                             default_title: str = "") -> dict:
    """Heatmap colour-bar / annotation options, shared by build + live edit.

    The GENERATION path and the LIVE-PREVIEW path must agree, otherwise a
    chart looks one way right after Generate and changes appearance the
    moment it is edited. Both used to compute these separately -- the
    generation path hard-coded its own defaults (legend hidden, annotations
    forced on at size 10, colour bar ticks in the dark-theme greys), so the
    colour-bar and annotation controls did nothing until the user touched
    the chart once.

    This helper is the single definition, used by both. ``previous`` is the
    display block already on the model, so an option that is not set keeps
    whatever the model had rather than snapping back to a hard-coded value.
    """
    layout, typography = dict(layout or {}), dict(typography or {})
    previous = dict(previous or {})
    prev_labels = dict(previous.get("labels") or {})

    def pick(key, fallback):
        value = layout.get(key)
        return fallback if value is None else value

    scale = colorscale if colorscale is not None else pick(
        "heatmap_colorscale", "RdBu")

    annotation_size = pick("heatmap_annotation_size", 10)
    # A stored 10 is the untouched default, so the typography value wins --
    # this is the same "10 means unset" rule the live-preview path uses.
    if annotation_size in (None, 10, "10"):
        annotation_size = (typography.get("value_label_size")
                           or annotation_size or 10)

    annotation_color = pick("heatmap_annotation_color", None)
    if not annotation_color:
        annotation_color = prev_labels.get("color") or "auto"

    options = {
        "heatmap_colors": _heatmap_palette(scale, diverging),
        "colorbar_title": str(pick("colorbar_title",
                                    previous.get("colorbar_title",
                                                 default_title))),
        "colorbar_title_size": int(pick("colorbar_title_size",
                                        previous.get("colorbar_title_size", 11))),
        "colorbar_title_color": pick("colorbar_title_color",
                                     previous.get("colorbar_title_color",
                                                  "auto")),
        "colorbar_tick_size": int(pick("colorbar_tick_size",
                                       previous.get("colorbar_tick_size", 10))),
        "colorbar_tick_color": pick("colorbar_tick_color",
                                    previous.get("colorbar_tick_color",
                                                 "auto")),
        "show_colorbar": bool(pick("show_colorbar",
                                   previous.get("show_colorbar", True))),
        "colorbar_position": str(pick("colorbar_position",
                                      previous.get("colorbar_position",
                                                   "right"))).lower(),
        "colorbar_orientation": str(pick("colorbar_orientation",
                                         previous.get("colorbar_orientation",
                                                      "auto"))).lower(),
        "colorbar_border": bool(pick("show_border",
                                     previous.get("colorbar_border", False))),
        "show_border": bool(pick("show_border",
                                 previous.get("show_border", False))),
        "labels": {
            "show": bool(pick("heatmap_show_text", prev_labels.get("show", True))),
            "font_size": int(annotation_size),
            "color": annotation_color,
            "precision": int(pick("heatmap_annotation_precision",
                                  prev_labels.get("precision", 2))),
        },
        "number_format": _number_format(layout) if layout.get("number_format") is not None else (previous.get("number_format") or _number_format(layout)),
    }
    return options


def _display(layout: Optional[dict], typography: Optional[dict], palette) -> dict:
    """Perform display."""
    layout = dict(layout or {})
    typography = dict(typography or {})
    legend_position = str(layout.get("legend_position", "Bottom Center"))
    position = legend_position.lower()
    orientation = str(layout.get("legend_orientation", "Auto")).lower()
    if orientation == "auto":
        orientation = "vertical" if position in {"left", "right"} else "horizontal"
    text_info = str(layout.get("pie_textinfo", "label+percent")).lower()
    label_position = str(layout.get("label_position", "outside")).lower()
    if label_position == "auto":
        label_position = "outside"
    formatter = ("label+percent" if text_info == "label+percent" else
                 "label+value" if text_info == "label+value" else
                 "percent" if text_info == "percent" else
                 "value" if text_info == "value" else "label")
    pie_value_size = typography.get("slice_value_size",
                                   layout.get("pie_value_size", 11))
    if pie_value_size in (None, 11, "11"):
        pie_value_size = typography.get("value_label_size", pie_value_size)
    return {
        "title_size": typography.get("header_size", 20),
        "title_align": _header_align(typography.get("header_align", "left")),
        "title_weight": 700 if "bold" in str(typography.get("header_font_style", "")).lower()
        else 600,
        "text_color": typography.get("axis_tick_color", "auto"),
        "palette": palette,
        "chart_background": "transparent",
        "legend": {
            "show": True,
            "position": position,
            "layout": orientation,
            "title": layout.get("legend_title", ""),
            "font_size": typography.get("legend_item_size", 11),
            "title_font_size": typography.get("legend_title_size", 12),
            "click": (False if str(layout.get("legend_itemclick", "toggle")).lower() in ("false", "none")
                      else ("single" if str(layout.get("legend_itemclick", "toggle")).lower() in ("toggleothers", "single")
                            else True)),
        },
        "number_format": _number_format(layout),
        "labels": {
            "show": bool(layout.get("show_value_labels", True)),
            "position": label_position,
            "formatter": formatter,
            "font_size": pie_value_size,
            "color": typography.get("slice_value_color",
                                    layout.get("pie_value_color", "auto")),
        },
        "donut": float(layout.get("donut_hole", 0) or 0) > 0,
        "donut_ratio": max(0, min(80, round(float(layout.get("donut_hole", 0) or 0) * 100))),
        "donut_center_total": bool(layout.get("donut_center_total", False)),
        "center_total_precision": max(0, min(6, int(layout.get("center_total_precision", 2) or 0))),
        "center_total_size": int(typography.get("pie_center_total_size", pie_value_size or 12)),
        "center_total_color": typography.get("pie_center_total_color",
                                              layout.get("pie_value_color", "auto")),
        "center_total_family": str(
            typography.get("pie_center_total_family")
            or typography.get("family")
            or "Inter"
        ),
        "center_total_style": str(typography.get("pie_center_total_style") or "Bold"),
        "pull_slices": max(0.0, min(0.5, float(layout.get("pull_slices", 0.0) or 0.0))),
        "rotation": int(layout.get("pie_rotation", 0) or 0),
        "direction": layout.get("pie_direction", "clockwise"),
    }


def build_pie_chart(dataset: PolarsDataset, config: dict, *,
                    roles: Optional[dict] = None,
                    layout: Optional[dict] = None,
                    typography: Optional[dict] = None,
                    uid: Optional[str] = None) -> Optional[dict]:
    """Aggregate one Pie & Donut chart in Polars and return ChartModel v1."""
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_pie_chart requires a PolarsDataset")
    config = dict(config or {})
    schema = dataset.schema
    role_dims = list((roles or {}).get("dimensions") or [])
    if not role_dims:
        role_dims = dataset.roles().get("dimensions", [])
    dimension = config.get("x")
    if isinstance(dimension, (list, tuple)):
        dimension = dimension[0] if dimension else None
    if dimension in (None, "", "None"):
        dimension = next((name for name in role_dims if name in schema), None)
    if dimension not in schema or dimension == dataset.row_id:
        return None

    metric = config.get("y")
    if isinstance(metric, (list, tuple)):
        metric = metric[0] if metric else None
    if metric in (None, "", "None"):
        metric = None
    if metric is not None and (metric not in schema or metric == dataset.row_id):
        return None

    raw_agg = str(config.get("agg", "Avg")).strip().lower()
    operation = _AGGREGATIONS.get(raw_agg, "mean") if metric else "count"
    sort = _SORTS.get(str(config.get("sort", "Value ↓")).strip().lower(),
                      "value_desc")
    top_n = _resolve_top_n(config.get("top_n", 0))
    palette = _palette((layout or {}).get("palette") or config.get("palette"))
    result = dataset.aggregate(
        dimension, metric, operation, sort=sort, top_n=top_n,
        include_other=True, uid=uid or str(uuid.uuid4()),
        recipe={"chart_type": "pie_chart", "config": config},
    )
    values = result["data"]["series"][0]["values"]
    if not values:
        return None
    result["chart_type"] = "pie_chart"
    result["data"]["series"][0]["type"] = "pie"

    if metric is None:
        base_title = f"Distribution of {dimension}"
    else:
        agg_label = {"mean": "Average", "sum": "Sum", "median": "Median",
                     "count": "Count", "min": "Min", "max": "Max"}[operation]
        base_title = f"{agg_label} {metric} Split by {dimension}"
    if top_n and len(values) > top_n:
        base_title += f" (Top {top_n})"
    elif top_n is None and len(values) > _AUTO_UNFOLDED_NOTE:
        # We chose not to fold because the tail was too heavy to summarise.
        # Say so once, in the title, instead of leaving the reader to wonder
        # why there are 233 legend entries.
        base_title += f" (all {len(values)})"
    title = str((layout or {}).get("title") or base_title)
    result["title"] = title
    result["recipe"] = {"version": 1, "chart_type": "pie_chart",
                        "config": config, "layout": dict(layout or {}),
                        "typography": dict(typography or {})}
    result["display"] = _display(layout, typography, palette)
    return validate_chart_model(result)


def apply_pie_display_options(model: dict, layout: dict,
                              typography: dict) -> dict:
    """Apply live Layout/Typography settings directly to a Pie ChartModel."""
    model = validate_chart_model(model)
    result = dict(model)
    pal_override = (layout or {}).get("palette")
    palette = (_palette(pal_override) if pal_override
               else list((model.get("display") or {}).get("palette") or []))
    result["display"] = _display(layout, typography, palette)
    title = str((layout or {}).get("title") or "").strip()
    if title:
        result["title"] = title
    result["recipe"] = {**dict(model.get("recipe") or {}),
                        "layout": dict(layout or {}),
                        "typography": dict(typography or {})}
    return validate_chart_model(result)


def build_categorical_charts(dataset: PolarsDataset, config: dict, *,
                             roles: Optional[dict] = None,
                             layout: Optional[dict] = None,
                             typography: Optional[dict] = None) -> list[dict]:
    """Build categorical bar charts, including a secondary metric when selected.

    The legacy runner emits one chart for each selected dimension/metric pair.
    Preserve that behavior while expressing the secondary metric as a line
    series on a second ECharts value axis.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_categorical_charts requires a PolarsDataset")
    config = dict(config or {})
    layout = dict(layout or {})
    layout.setdefault("show_value_labels", False)
    schema = dataset.schema
    role_dims = list((roles or {}).get("dimensions") or [])
    if not role_dims:
        role_dims = (list((roles or {}).get("categorical") or []) +
                     list((roles or {}).get("datetime") or []))
    if not role_dims:
        role_dims = dataset.roles().get("dimensions", [])
    raw_dims = config.get("x_cols", config.get("x"))
    if isinstance(raw_dims, str):
        raw_dims = [raw_dims]
    dimensions = [name for name in (raw_dims or role_dims[:4])
                   if name in schema and name != dataset.row_id]
    raw_metrics = config.get("y_cols", config.get("y"))
    if isinstance(raw_metrics, str):
        raw_metrics = [raw_metrics]
    metrics = [name for name in (raw_metrics or [])
               if name in schema and name != dataset.row_id]
    dual_metric = config.get("dual_y", config.get("dual_y_col"))
    if isinstance(dual_metric, (list, tuple)):
        dual_metric = dual_metric[0] if dual_metric else None
    if (dual_metric in (None, "", "None") or dual_metric not in schema
            or dual_metric == dataset.row_id):
        dual_metric = None
    dual_agg = _AGGREGATIONS.get(
        str(config.get("dual_y_agg") or config.get("agg", "mean")).strip().lower(),
        "mean")
    if not dimensions:
        return []

    operation = _AGGREGATIONS.get(str(config.get("agg", "mean")).strip().lower(), "mean")
    sort = _SORTS.get(str(config.get("sort_by", "Value (Desc)")).lower(),
                      _SORTS.get(str(config.get("sort", "Value ↓")).lower(),
                                 "value_desc"))
    # Bars get the same fold, but their legend is per-series rather than
    # per-category, so the reason here is axis readability, not legend
    # paging: 233 bar labels cannot be drawn without overlap.
    top_n = _resolve_top_n(config.get("top_n", 0))

    direction = str(config.get("direction", "Vertical (Column chart)"))
    horizontal = "horizontal" in direction.lower()
    palette = _palette(config.get("palette"))
    models = []
    for dimension in dimensions:
        for metric in (metrics or [None]):
            agg = operation if metric else "count"
            model = dataset.aggregate(
                dimension, metric, agg, sort=sort, top_n=top_n,
                # Fold, do not drop: with include_other=False the tail simply
                # vanished, so a Top-12 bar chart silently understated the
                # total. The Other bar keeps the total honest.
                include_other=True,
                uid=str(uuid.uuid4()),
                recipe={"chart_type": "categorical", "config": config},
            )
            values = model["data"]["series"][0]["values"]
            if not values:
                continue
            series = list(model["data"]["series"])
            if dual_metric and metric and dual_metric != metric:
                cat_keys = [str(category) for category, _value in values]
                sec_frame = dataset.frame
                if cat_keys and "Other (" not in cat_keys[-1]:
                    sec_frame = sec_frame.filter(
                        pl.col(dimension).cast(pl.String, strict=False).is_in(cat_keys)
                    )
                sec_ds = PolarsDataset(
                    sec_frame, dataset.source, dataset.revision, dataset.row_id
                )
                secondary = sec_ds.aggregate(
                    dimension, dual_metric, dual_agg, sort="category_asc",
                    include_other=False,
                    recipe={"chart_type": "categorical", "config": config},
                )["data"]["series"][0]["values"]
                secondary_values = {str(category): value for category, value in secondary}
                secondary_series = {
                    "id": f"{dual_metric}-secondary",
                    "name": f"{dual_agg.title()} {dual_metric}",
                    "type": "line", "axis": 1,
                    "values": [[category, secondary_values.get(str(category))]
                               for category, _value in values],
                    "style": {"dash": "dashed"},
                }
                series.append(secondary_series)
            model["chart_type"] = "categorical"
            model["data"]["series"] = series
            model["data"]["series"][0]["type"] = "bar"
            agg_label = {"mean": "Mean", "sum": "Sum", "median": "Median",
                         "count": "Count", "min": "Min", "max": "Max"}[agg]
            # A chart TITLE describes the analysis. It must not repeat the
            # chart type: the card already draws it as "Column"/"Bar", and the
            # old prefix produced literal strings like
            #   "Column Counts: grocery_pos"          (no measure)
            #   "Column: Mean amt by category & Sum is_fraud"
            # which read as a stray "Column:" label glued onto the sentence.
            # The full stop in the type name is what leaked through.
            if metric is None:
                title = f"Row count by {dimension}"
                x_title, y_title = ("Count", dimension) if horizontal else (dimension, "Count")
            else:
                title = f"{agg_label} {metric} by {dimension}"
                x_title, y_title = ((agg_label + " " + metric, dimension)
                                    if horizontal else (dimension, agg_label + " " + metric))
            if top_n:
                # A bar chart is drawn in the ORDER the dimension was sorted,
                # so "(Top N)" only means something when that order is by
                # value. On a count chart sorted a-z it would read "Top 12"
                # while showing the first twelve letters -- so the note names
                # what was kept instead of implying a ranking.
                if sort in ("value_desc", "value_asc"):
                    title += f" (Top {top_n})"
                else:
                    title += f" ({top_n} shown)"
            display = _categorical_display(layout, typography, palette)
            display.update({"orientation": "horizontal" if horizontal else "vertical",
                            "x_title": (layout or {}).get("x_label") or x_title,
                            "y_title": (layout or {}).get("y_label") or y_title})
            if len(series) > 1:
                title += f" & {dual_agg.title()} {dual_metric}"
                model["data"]["dimensions"] = list(dict.fromkeys(
                    list(model["data"].get("dimensions") or []) + [dual_metric]))
                display.update({
                    "dual_axis": True,
                    "dual_axis_orientation": "x" if horizontal else "y",
                    "x2_title": (layout or {}).get("x2_label") or
                    (f"{dual_agg.title()} {dual_metric}" if horizontal else ""),
                    "y2_title": (layout or {}).get("y2_label") or
                    (f"{dual_agg.title()} {dual_metric}" if not horizontal else ""),
                })
                display["legend"]["show"] = True
            model["title"] = str((layout or {}).get("title") or title)
            model["display"] = display
            model["recipe"] = {"version": 1, "chart_type": "categorical",
                               "config": config, "layout": dict(layout or {}),
                               "typography": dict(typography or {})}
            models.append(validate_chart_model(model))
    return models


def build_statistical_charts(dataset: PolarsDataset, config: dict, *,
                             roles: Optional[dict] = None,
                             layout: Optional[dict] = None,
                             typography: Optional[dict] = None) -> list[dict]:
    """Build the Statistical Analysis grouped summary bars in Polars."""
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_statistical_charts requires a PolarsDataset")
    config, schema = dict(config or {}), dataset.schema
    role_numeric = list((roles or {}).get("numeric") or [])
    if not role_numeric:
        role_numeric = dataset.roles().get("numeric", [])
    raw_metrics = config.get("y_cols", config.get("y"))
    if isinstance(raw_metrics, str):
        raw_metrics = [raw_metrics]
    metrics = [name for name in (raw_metrics or role_numeric)
               if name in schema and name != dataset.row_id
               and schema[name].is_numeric()]
    if not metrics:
        return []
    group = config.get("x_cols", config.get("x"))
    if isinstance(group, (list, tuple)):
        group = group[0] if group else None
    if group in (None, "", "None") or group not in schema or group == dataset.row_id:
        group = None

    statistic_names = ["Mean", "Min", "Max", "Std Dev"]
    palette = _palette(config.get("palette"))
    if group:
        selected_metrics = [
            _numeric_values_expr(metric, schema).alias(f"__m{metric_index}")
            for metric_index, metric in enumerate(metrics)
        ]
        stat_exprs = []
        for metric_index in range(len(metrics)):
            metric_expr = pl.col(f"__m{metric_index}")
            stat_exprs.extend([
                metric_expr.mean().alias(f"m{metric_index}_Mean"),
                metric_expr.min().alias(f"m{metric_index}_Min"),
                metric_expr.max().alias(f"m{metric_index}_Max"),
                metric_expr.std(ddof=1).alias(f"m{metric_index}_Std Dev"),
            ])
        grouped = (dataset.frame.select([pl.col(group), *selected_metrics])
                   .filter(pl.col(group).is_not_null())
                   .group_by(group).agg(stat_exprs).sort(group).collect())
        if grouped.height == 0:
            return []
        categories = [_json_scalar(value) for value in grouped.get_column(group).to_list()]
        models = []
        for metric_index, metric in enumerate(metrics):
            series = []
            for stat in statistic_names:
                values = [[category, _json_scalar(value)]
                          for category, value in zip(
                              categories, grouped.get_column(f"m{metric_index}_{stat}").to_list())]
                series.append({"id": stat.lower().replace(" ", "-"),
                               "name": stat, "type": "bar", "values": values})
            title = f"Statistics of {metric} by {group}"
            x_title, y_title = group, "Value"
            display = _categorical_display(layout, typography, palette)
            display.update({
                "legend": {**display["legend"], "show": True},
                "orientation": "vertical",
                "x_title": (layout or {}).get("x_label") or x_title,
                "y_title": (layout or {}).get("y_label") or y_title,
                "bar_mode": str((layout or {}).get("bar_mode", "group")).lower(),
            })
            models.append(make_chart_model(
                uid=str(uuid.uuid4()), chart_type="categorical",
                title=str((layout or {}).get("title") or title),
                data={"dimensions": [group, metric], "series": series},
                recipe={"version": 1, "chart_type": "statistical", "config": config,
                        "layout": dict(layout or {}), "typography": dict(typography or {})},
                display=display,
                source={"engine": "polars", "revision": dataset.revision,
                        "row_id": dataset.row_id},
            ))
        return models

    # The no-group summary puts metric names on the category axis and keeps
    # the four statistic families as distinct bar series. Collect once so a
    # CSV-backed LazyFrame is not rescanned for every selected metric.
    stat_exprs = []
    for metric_index, metric in enumerate(metrics):
        metric_expr = _numeric_values_expr(metric, schema)
        stat_exprs.extend([
            metric_expr.mean().alias(f"m{metric_index}_Mean"),
            metric_expr.min().alias(f"m{metric_index}_Min"),
            metric_expr.max().alias(f"m{metric_index}_Max"),
            metric_expr.std(ddof=1).alias(f"m{metric_index}_Std Dev"),
        ])
    summary = dataset.frame.select(stat_exprs).collect().row(0, named=True)
    series = []
    for stat in statistic_names:
        series.append({
            "id": stat.lower().replace(" ", "-"), "name": stat,
            "type": "bar",
            "values": [[metric, _json_scalar(summary.get(f"m{metric_index}_{stat}"))]
                       for metric_index, metric in enumerate(metrics)],
        })
    title, x_title, y_title = "Statistical Summary", "Column", "Value"
    display = _categorical_display(layout, typography, palette)
    display.update({
        "legend": {**display["legend"], "show": True},
        "orientation": "vertical",
        "x_title": (layout or {}).get("x_label") or x_title,
        "y_title": (layout or {}).get("y_label") or y_title,
        "bar_mode": str((layout or {}).get("bar_mode", "group")).lower(),
    })
    return [make_chart_model(
        uid=str(uuid.uuid4()), chart_type="categorical",
        title=str((layout or {}).get("title") or title),
        data={"dimensions": list(metrics), "series": series},
        recipe={"version": 1, "chart_type": "statistical", "config": config,
                "layout": dict(layout or {}), "typography": dict(typography or {})},
        display=display,
        source={"engine": "polars", "revision": dataset.revision,
                "row_id": dataset.row_id},
    )]


def build_correlation_chart(dataset: PolarsDataset, config: dict, *,
                            roles: Optional[dict] = None,
                            layout: Optional[dict] = None,
                            typography: Optional[dict] = None) -> Optional[dict]:
    """Build a Pearson correlation matrix directly from Polars expressions."""
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_correlation_chart requires a PolarsDataset")
    config, schema = dict(config or {}), dataset.schema
    role_numeric = list((roles or {}).get("numeric") or [])
    if not role_numeric:
        role_numeric = dataset.roles().get("numeric", [])
    raw_columns = config.get("x_cols", config.get("x"))
    if isinstance(raw_columns, str):
        raw_columns = [raw_columns]
    columns = list(dict.fromkeys(
        name for name in (raw_columns or role_numeric)
        if name in schema and name != dataset.row_id and schema[name].is_numeric()))
    if len(columns) < 2:
        return None
    expressions = [pl.col(name).cast(pl.Float64, strict=False)
                   .fill_nan(None).alias(f"__c{i}")
                   for i, name in enumerate(columns)]
    typed = dataset.frame.select(expressions)
    correlation_expressions = [
        pl.corr(pl.col(f"__c{i}"), pl.col(f"__c{j}")).alias(f"r{i}_{j}")
        for i in range(len(columns)) for j in range(len(columns))
    ]
    correlation_row = typed.select(correlation_expressions).collect().row(0)
    values = []
    value_index = 0
    for row_index, row_name in enumerate(columns):
        for column_index, column_name in enumerate(columns):
            value = correlation_row[value_index]
            value_index += 1
            values.append([column_name, row_name, _json_scalar(value)])

    palette = _palette(config.get("palette"))
    display = _categorical_display(layout, typography, palette)
    # Same helper the live-edit path uses, so the colour bar and the cell
    # annotations are editable from the moment the chart is generated -- not
    # only after the chart is touched once.
    display.update(_heatmap_display_options(
        layout, typography, previous=display, diverging=True,
        colorscale=str((layout or {}).get("heatmap_colorscale", "RdBu"))))
    display.update({
        "heatmap_rows": columns,
        "heatmap_columns": columns,
        "heatmap_min": -1,
        "heatmap_max": 1,
        "legend": {**display["legend"], "show": False},
        "x_title": "", "y_title": "",
    })
    return make_chart_model(
        uid=str(uuid.uuid4()), chart_type="matrix_heatmap",
        title=str((layout or {}).get("title") or "Correlation Heatmap"),
        data={"dimensions": columns,
              "series": [{"id": "correlation", "name": "Correlation",
                          "type": "heatmap", "values": values}]},
        recipe={"version": 1, "chart_type": "correlation", "config": config,
                "layout": dict(layout or {}), "typography": dict(typography or {})},
        display=display,
        source={"engine": "polars", "revision": dataset.revision,
                "row_id": dataset.row_id},
    )


def build_matrix_heatmap_chart(dataset: PolarsDataset, config: dict, *,
                               roles: Optional[dict] = None,
                               layout: Optional[dict] = None,
                               typography: Optional[dict] = None,
                               max_categories: int = 40) -> Optional[dict]:
    """Build the cross-tab Matrix Heatmap from Polars aggregates.

    The output is a sparse semantic heatmap (category, category, value)
    consumed by the same ECharts adapter as Correlation. Only the grouped
    result is collected; source rows remain in the Polars query plan.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_matrix_heatmap_chart requires a PolarsDataset")
    config, schema = dict(config or {}), dataset.schema
    role_dims = list((roles or {}).get("dimensions") or [])
    if not role_dims:
        role_dims = dataset.roles().get("dimensions", [])
    role_numeric = list((roles or {}).get("numeric") or [])
    if not role_numeric:
        role_numeric = dataset.roles().get("numeric", [])

    index_col = config.get("index_col") or next(
        (column for column in role_dims if column in schema),
        next((column for column in schema if column != dataset.row_id), None))
    columns_col = config.get("columns_col") or next(
        (column for column in role_dims if column in schema and column != index_col),
        next((column for column in schema
              if column not in {dataset.row_id, index_col}), None))
    values_col = config.get("values_col") or next(
        (column for column in role_numeric if column in schema), None)
    if (not index_col or not columns_col or not values_col or
            any(column not in schema for column in
                (index_col, columns_col, values_col))):
        return None

    raw_agg = str(config.get("agg", "Avg")).strip().lower()
    operation = _AGGREGATIONS.get(raw_agg, "mean")
    agg_label = {"mean": "AVG", "sum": "SUM", "median": "MEDIAN", "min": "MIN",
                 "max": "MAX", "count": "COUNT"}.get(operation, operation.upper())
    sort_name = str(config.get("sort_rows", "Value ↓")).strip().lower()
    sort_rows = _SORTS.get(sort_name, "value_desc")
    try:
        top_n = int(config.get("top_n_rows", 0) or 0) or None
    except (TypeError, ValueError):
        top_n = None

    matrix_frame = dataset.frame.select(
        pl.col(index_col).alias("__row"),
        pl.col(columns_col).alias("__column"),
        pl.col(values_col).alias("__metric"),
    )
    valid_keys = pl.col("__row").is_not_null() & pl.col("__column").is_not_null()
    for key in (index_col, columns_col):
        if schema[key].is_float():
            alias = "__row" if key == index_col else "__column"
            valid_keys = valid_keys & ~pl.col(alias).is_nan()
    if operation == "count":
        aggregate = pl.col("__metric").count().alias("__value")
    else:
        aggregate = _aggregate_expression(operation, "__metric").alias("__value")
    try:
        grouped = matrix_frame.filter(valid_keys).group_by(
            ["__row", "__column"]
        ).agg(aggregate).collect()
    except Exception:
        return None
    if grouped.height == 0:
        return None

    # Pandas pivot_table sorts its category keys. Keep that stable ordering
    # when ties occur during the same absolute-sum category cap as the legacy
    # view, then apply the selected row/column ordering.
    def key_text(value):
        return str(_json_scalar(value))

    grouped_rows = grouped.to_dicts()
    row_categories = {key_text(row["__row"]): row["__row"] for row in grouped_rows}
    column_categories = {key_text(row["__column"]): row["__column"]
                         for row in grouped_rows}

    def category_order(labels, source_values):
        try:
            return sorted(labels, key=lambda label: source_values[label])
        except TypeError:
            return sorted(labels)

    all_rows = category_order(row_categories, row_categories)
    all_columns = category_order(column_categories, column_categories)
    cells = {}
    for row in grouped_rows:
        row_name, col_name = key_text(row["__row"]), key_text(row["__column"])
        value = _json_scalar(row["__value"])
        cells[(row_name, col_name)] = value

    try:
        row_cap = col_cap = max(1, int(max_categories))
    except (TypeError, ValueError):
        row_cap = col_cap = 40
    row_strength = {
        row: sum(abs(value) for col in all_columns
                 if (value := cells.get((row, col))) is not None)
        for row in all_rows
    }
    col_strength = {
        col: sum(abs(value) for row in all_rows
                 if (value := cells.get((row, col))) is not None)
        for col in all_columns
    }
    if len(all_rows) > row_cap:
        row_order = {row: index for index, row in enumerate(all_rows)}
        all_rows = sorted(all_rows,
                          key=lambda row: (-row_strength[row], row_order[row]))[:row_cap]
    if len(all_columns) > col_cap:
        column_order = {column: index for index, column in enumerate(all_columns)}
        all_columns = sorted(all_columns,
                             key=lambda col: (-col_strength[col], column_order[col]))[:col_cap]

    def mean_or_none(values):
        valid = [value for value in values if value is not None]
        return sum(valid) / len(valid) if valid else None

    if sort_rows in {"value_desc", "value_asc"}:
        row_tie_order = {row: index for index, row in enumerate(
            category_order(all_rows, row_categories))}
        row_means = {
            row: mean_or_none([cells.get((row, col)) for col in all_columns])
            for row in all_rows
        }
        all_rows.sort(key=lambda row: (
            row_means[row] is None,
            (row_means[row] or 0) * (1 if sort_rows == "value_asc" else -1),
            row_tie_order[row],
        ))
        column_tie_order = {column: index for index, column in enumerate(
            category_order(all_columns, column_categories))}
        col_means = {
            col: mean_or_none([cells.get((row, col)) for row in all_rows])
            for col in all_columns
        }
        all_columns.sort(key=lambda col: (
            col_means[col] is None,
            -(col_means[col] or 0),
            column_tie_order[col],
        ))
    elif sort_rows == "category_desc":
        all_rows = category_order(all_rows, row_categories)[::-1]
    if top_n and top_n > 0:
        all_rows = all_rows[:top_n]
    if not all_rows or not all_columns:
        return None

    total_rows = len({key_text(row["__row"]) for row in grouped_rows})
    total_columns = len({key_text(row["__column"]) for row in grouped_rows})
    truncated = total_rows > row_cap or total_columns > col_cap
    title = (f"Matrix ({agg_label}): {values_col}  ·  "
             f"{index_col} × {columns_col}")
    if truncated:
        title += (f"  (top {len(all_rows)}×{len(all_columns)} of "
                  f"{total_rows}×{total_columns})")
    title = str((layout or {}).get("title") or title)

    value_list = [value for row in all_rows for col in all_columns
                  if (value := cells.get((row, col))) is not None]
    diverging = operation in {"mean", "median", "std"}
    colorscale = str((layout or {}).get("heatmap_colorscale", "RdBu"))
    heat_colors = _heatmap_palette(colorscale, diverging)
    heat_min = heat_max = None
    if value_list:
        if diverging:
            center = sum(value_list) / len(value_list)
            extent = max(abs(min(value_list) - center), abs(max(value_list) - center))
            if extent == 0:
                extent = 1.0
            heat_min, heat_max = center - extent, center + extent
        else:
            heat_min, heat_max = min(value_list), max(value_list)
            if heat_min == heat_max:
                heat_min, heat_max = heat_min - 0.5, heat_max + 0.5
    palette = _palette(config.get("palette"))
    display = _categorical_display(layout, typography, palette)
    # Colour-bar and annotation options come from the SAME helper the live
    # edit path uses, so a freshly generated chart already honours the
    # colour-bar title, tick sizes/colours, annotation size/colour and
    # precision the user picked -- instead of only honouring them after the
    # chart was touched once.
    display.update(_heatmap_display_options(
        layout, typography, previous=display, diverging=diverging,
        colorscale=colorscale,
        default_title=f"{agg_label}({values_col})"))
    display.update({
        "heatmap_rows": all_rows,
        "heatmap_columns": all_columns,
        "heatmap_min": heat_min,
        "heatmap_max": heat_max,
        "heatmap_colors": heat_colors,
        "x_title": (layout or {}).get("x_label") or columns_col,
        "y_title": (layout or {}).get("y_label") or index_col,
        "legend": {**display["legend"], "show": False},
    })
    points = [[column, row, cells.get((row, column))]
              for row in all_rows for column in all_columns]
    return make_chart_model(
        uid=str(uuid.uuid4()), chart_type="matrix_heatmap", title=title,
        data={"dimensions": [index_col, columns_col, values_col],
              "series": [{"id": "matrix", "name": f"{agg_label}({values_col})",
                          "type": "heatmap", "values": points}]},
        recipe={"version": 1, "chart_type": "matrix_heatmap", "config": config,
                "layout": dict(layout or {}), "typography": dict(typography or {})},
        display=display,
        source={"engine": "polars", "revision": dataset.revision,
                "row_id": dataset.row_id},
    )


def build_matrix_table_chart(dataset: PolarsDataset, config: dict, *,
                             roles: Optional[dict] = None,
                             layout: Optional[dict] = None,
                             typography: Optional[dict] = None) -> Optional[dict]:
    """Build a scrollable Pivot Table model from the Polars cross-tab."""
    config, layout = dict(config or {}), dict(layout or {})
    matrix = build_matrix_heatmap_chart(
        dataset, config, roles=roles, layout=layout, typography=typography,
        max_categories=300)
    if matrix is None:
        return None
    index_col, columns_col, values_col = matrix["data"]["dimensions"]
    rows = list(matrix["display"].get("heatmap_rows") or [])
    columns = list(matrix["display"].get("heatmap_columns") or [])
    values = {(str(point[1]), str(point[0])): point[2]
              for point in matrix["data"]["series"][0]["values"]}

    operation = _AGGREGATIONS.get(str(config.get("agg", "avg")).strip().lower(), "mean")
    total_header = {
        "sum": "Overall Total", "mean": "Overall Average",
        "median": "Overall Median", "min": "Overall Minimum",
        "max": "Overall Maximum", "count": "Overall Count",
    }.get(operation, f"{operation.upper()}({values_col})")

    # Keep the rightmost summary column equivalent to the old table: aggregate
    # each row category over its original records, independent of the capped
    # or sorted cross-tab columns.
    totals = {}
    try:
        total_frame = dataset.frame.select(
            pl.col(index_col).alias("__row"),
            pl.col(values_col).alias("__metric"),
        )
        valid_rows = pl.col("__row").is_not_null()
        if dataset.schema[index_col].is_float():
            valid_rows = valid_rows & ~pl.col("__row").is_nan()
        if operation == "count":
            total_expr = pl.col("__metric").count().alias("__total")
        else:
            total_expr = _aggregate_expression(operation, "__metric").alias("__total")
        total_frame = total_frame.filter(valid_rows).group_by("__row").agg(total_expr).collect()
        totals = {str(_json_scalar(row["__row"])): _json_scalar(row["__total"])
                  for row in total_frame.to_dicts()}
    except Exception:
        totals = {}

    headers = [str(index_col), *columns, total_header]
    table_rows = [
        [row, *[values.get((str(row), str(column))) for column in columns],
         totals.get(str(row))]
        for row in rows
    ]
    hierarchy_meta = []
    hierarchy = [str(name) for name in (config.get("row_hierarchy") or [])
                 if str(name) in dataset.schema and str(name) not in
                 {columns_col, values_col}]
    hierarchy = list(dict.fromkeys(hierarchy))[:3]
    if len(hierarchy) >= 2:
        try:
            source = dataset.frame.select(
                *[pl.col(name).alias(f"__h{i}") for i, name in enumerate(hierarchy)],
                pl.col(columns_col).alias("__column"),
                pl.col(values_col).alias("__metric"),
            )
            valid = pl.col("__column").is_not_null()
            for i, name in enumerate(hierarchy):
                valid = valid & pl.col(f"__h{i}").is_not_null()
                if dataset.schema[name].is_float():
                    valid = valid & ~pl.col(f"__h{i}").is_nan()
            if dataset.schema[columns_col].is_float():
                valid = valid & ~pl.col("__column").is_nan()
            hierarchy_rows = []
            seen_paths = set()
            filtered_source = source.filter(valid)
            total_expr = (pl.col("__metric").count().alias("__total")
                          if operation == "count" else
                          _aggregate_expression(operation, "__metric").alias("__total"))
            cell_expr = (pl.col("__metric").count().alias("__value")
                         if operation == "count" else
                         _aggregate_expression(operation, "__metric").alias("__value"))
            cell_plans = []
            total_plans = []
            for depth in range(1, len(hierarchy) + 1):
                keys = [f"__h{i}" for i in range(depth)]
                cell_plans.append(filtered_source.group_by([*keys, "__column"]).agg(cell_expr))
                total_plans.append(filtered_source.group_by(keys).agg(total_expr))
            # Single-pass parallel Polars execution for ALL depths & totals instead of
            # running one full scan per hierarchy node.
            collected_all = pl.collect_all([*cell_plans, *total_plans])
            cell_frames = collected_all[:len(hierarchy)]
            total_frames = collected_all[len(hierarchy):]
            for depth_idx in range(len(hierarchy)):
                depth = depth_idx + 1
                keys = [f"__h{i}" for i in range(depth)]
                grouped = cell_frames[depth_idx]
                totals_df = total_frames[depth_idx]
                grouped_map = {}
                for record in grouped.to_dicts():
                    path = tuple(_json_scalar(record[k]) for k in keys)
                    col_key = str(_json_scalar(record["__column"]))
                    grouped_map[(path, col_key)] = _json_scalar(record["__value"])
                    seen_paths.add(path)
                totals_map = {}
                for record in totals_df.to_dicts():
                    path = tuple(_json_scalar(record[k]) for k in keys)
                    totals_map[path] = _json_scalar(record["__total"])
                paths = sorted({path for path, _column in grouped_map},
                               key=lambda path: tuple(str(part) for part in path))
                for path in paths:
                    vals = [grouped_map.get((path, str(column))) for column in columns]
                    total = totals_map.get(path)
                    hierarchy_rows.append([str(path[-1]), *vals, total])
                    hierarchy_meta.append({"depth": depth - 1,
                                           "path": [str(part) for part in path],
                                           "has_children": depth < len(hierarchy) and
                                               any(candidate[:depth] == path for candidate in seen_paths)})
            if hierarchy_rows:
                ordered = sorted(zip(hierarchy_rows, hierarchy_meta),
                                 key=lambda item: tuple(item[1]["path"]))
                table_rows = [item[0] for item in ordered]
                hierarchy_meta = [item[1] for item in ordered]
        except Exception:
            # Fall back to the existing single-index table if a legacy recipe
            # contains an invalid hierarchy column or unsupported grouping.
            hierarchy_meta = []

    if hierarchy_meta:
        headers[0] = " / ".join(hierarchy)
    try:
        from desktop.theme import current_mode
        table_theme = current_mode()
    except Exception:
        table_theme = "light"
    table_display = {
        "table_font_size": int(layout.get("table_font_size", 11)),
        "table_header_font_size": int(layout.get("table_header_font_size", 12)),
        "table_row_height": int(layout.get("table_row_height", 26)),
        "table_header_height": int(layout.get("table_header_height", 28)),
        "table_index_align": str(layout.get("table_index_align", "left")),
        "table_data_align": str(layout.get("table_data_align", "right")),
        "table_number_format": str(layout.get("table_number_format", ",.2f")),
        "number_format": _number_format(layout),
        "table_font_color": str(layout.get("table_font_color", "auto")),
        "table_header_color": str(layout.get("table_header_color", "#6163df")),
        "table_stripe_even_color": str(layout.get("table_stripe_even_color", "auto")),
        "table_stripe_odd_color": str(layout.get("table_stripe_odd_color", "auto")),
        "theme_mode": str((typography or {}).get("theme_mode") or table_theme),
        "table_hierarchy": hierarchy_meta,
        "table_font_family": str((typography or {}).get("family", "Inter")),
        "table_header_font_family": str((typography or {}).get(
            "header_family", (typography or {}).get("family", "Inter"))),
        "title_size": int((typography or {}).get("header_size", 20)),
        "title_color": str((typography or {}).get("header_color", "auto")),
        "title_font_style": str((typography or {}).get("header_font_style", "Bold")),
        "title_align": _header_align((typography or {}).get("header_align")),
        "text_color": str((typography or {}).get("axis_tick_color", "auto")),
        "chart_background": "transparent",
    }
    return make_chart_model(
        uid=str(uuid.uuid4()), chart_type="data_table",
        title=str(layout.get("title") or matrix["title"]),
        data={"dimensions": headers,
              "series": [{"id": "pivot", "name": "Pivot Table",
                          "type": "table", "values": table_rows}]},
        recipe={"version": 1, "chart_type": "matrix_table", "config": config,
                "layout": layout, "typography": dict(typography or {})},
        display=table_display,
        source={"engine": "polars", "revision": dataset.revision,
                "row_id": dataset.row_id},
    )


def build_descriptive_table_chart(dataset: PolarsDataset, *,
                                  roles: Optional[dict] = None,
                                  layout: Optional[dict] = None,
                                  typography: Optional[dict] = None) -> Optional[dict]:
    """Build the Descriptive Statistics table from a Polars snapshot.

    This keeps the established ``describe().T`` contract (count, mean, sample
    standard deviation, extrema and quartiles) while emitting the same native
    table ChartModel used by Pivot Table. Float NaNs are treated as missing,
    matching pandas ``describe`` semantics.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_descriptive_table_chart requires a PolarsDataset")
    schema = dataset.schema
    if roles is not None and "numeric" in roles:
        role_numeric = list(roles.get("numeric") or [])
        numeric = [
            name for name in role_numeric
            if name in schema and name != dataset.row_id and schema[name].is_numeric()
        ]
    else:
        numeric = [
            name for name, dtype in schema.items()
            if name != dataset.row_id and dtype.is_numeric()
        ]
    if not numeric:
        return None

    stats = ("Count", "Mean", "Std", "Min", "25%", "50%", "75%", "Max")
    expressions = []
    for index, name in enumerate(numeric):
        value = pl.col(name)
        if schema[name].is_float():
            value = pl.when(value.is_nan()).then(None).otherwise(value)
        expressions.extend((
            value.count().alias(f"{index}_count"),
            value.mean().alias(f"{index}_mean"),
            value.std(ddof=1).alias(f"{index}_std"),
            value.min().alias(f"{index}_min"),
            value.quantile(0.25, interpolation="linear").alias(f"{index}_q25"),
            value.quantile(0.50, interpolation="linear").alias(f"{index}_q50"),
            value.quantile(0.75, interpolation="linear").alias(f"{index}_q75"),
            value.max().alias(f"{index}_max"),
        ))
    result = dataset.frame.select(expressions).collect().row(0, named=True)
    stat_keys = ("count", "mean", "std", "min", "q25", "q50", "q75", "max")
    rows = []
    for index, name in enumerate(numeric):
        row = [name]
        for key in stat_keys:
            value = _json_scalar(result.get(f"{index}_{key}"))
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                value = round(value, 4)
            row.append(value)
        rows.append(row)

    layout, typography = dict(layout or {}), dict(typography or {})
    return make_chart_model(
        uid=str(uuid.uuid4()), chart_type="data_table",
        title=str(layout.get("title") or "Descriptive Statistics"),
        data={"dimensions": ["Column", *stats],
              "series": [{"id": "descriptive", "name": "Descriptive Statistics",
                          "type": "table", "values": rows}]},
        recipe={"version": 1, "chart_type": "descriptive", "config": {},
                "layout": layout, "typography": typography},
        display={
            "table_font_size": int(layout.get("table_font_size", 11)),
            "table_header_font_size": int(layout.get("table_header_font_size", 12)),
            "table_row_height": int(layout.get("table_row_height", 26)),
            "table_header_height": int(layout.get("table_header_height", 28)),
            "table_index_align": "left", "table_data_align": "right",
            "table_number_format": str(layout.get("table_number_format", "compact")),
            "number_format": _number_format(layout),
            "table_font_color": str(layout.get("table_font_color", "auto")),
            "table_header_color": str(layout.get("table_header_color", "transparent")),
            "table_stripe_even_color": str(layout.get("table_stripe_even_color", "transparent")),
            "table_stripe_odd_color": str(layout.get("table_stripe_odd_color", "transparent")),
            "table_transparent_surface": True,
            "title_size": int(typography.get("header_size", 20)),
            "text_color": str(typography.get("axis_tick_color", "auto")),
            "chart_background": "transparent",
        },
        source={"engine": "polars", "revision": dataset.revision,
                "row_id": dataset.row_id},
    )


def _outlier_summary(dataset: PolarsDataset, column: str,
                     multiplier: float) -> Optional[dict]:
    """Calculate IQR fences and source row IDs for one numeric column."""
    schema = dataset.schema
    dtype = schema.get(column)
    if dtype is None or column == dataset.row_id or not dtype.is_numeric():
        return None
    value = pl.col(column)
    if dtype.is_float():
        value = pl.when(value.is_finite()).then(value).otherwise(None)
    stats = dataset.frame.select(
        pl.len().alias("row_count"),
        value.count().alias("count"),
        value.quantile(0.25, interpolation="linear").alias("q1"),
        value.quantile(0.75, interpolation="linear").alias("q3"),
        pl.col(dataset.row_id).min().alias("row_id_min"),
        pl.col(dataset.row_id).max().alias("row_id_max"),
    ).collect().row(0, named=True)
    if not stats.get("count"):
        return None
    q1, q3 = stats.get("q1"), stats.get("q3")
    if q1 is None or q3 is None:
        return None
    q1, q3 = float(q1), float(q3)
    iqr = q3 - q1
    lower = q1 - float(multiplier) * iqr
    upper = q3 + float(multiplier) * iqr
    outside = value.is_not_null() & ((value < lower) | (value > upper))
    out_rows = (dataset.frame.filter(outside)
                .select(dataset.row_id, column).sort(dataset.row_id).collect())
    row_count = int(stats.get("row_count") or 0)
    row_ids = [int(row[dataset.row_id]) for row in out_rows.to_dicts()]
    return {
        "q1": q1, "q3": q3, "iqr": iqr, "lo": lower, "hi": upper,
        "out_count": len(row_ids),
        "pct": round(len(row_ids) / row_count * 100, 2) if row_count else 0.0,
        "row_ids": row_ids,
        "row_count": row_count,
        "row_id_min": int(stats["row_id_min"] or 0),
        "row_id_max": int(stats["row_id_max"] or 0),
    }


def detect_outliers_polars(dataset: PolarsDataset, columns: list,
                           multiplier: float = 1.5) -> dict:
    """Return IQR results and stable snapshot row IDs using Polars."""
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("detect_outliers_polars requires a PolarsDataset")
    multiplier = float(multiplier)
    if not math.isfinite(multiplier) or multiplier < 0:
        raise ValueError("IQR multiplier must be a finite non-negative number")
    results = {}
    for column in dict.fromkeys(str(name) for name in (columns or [])):
        summary = _outlier_summary(dataset, column, multiplier)
        if summary is not None:
            results[column] = summary
    return results


def _header_align(value, default="left"):
    """Clamp the header alignment key to the three the renderer honours.

    Unknown stored values fall back to *default*, matching the Plotly
    display pass, so a stale/corrupt config never reaches ECharts as an
    ignored string.
    """
    a = str(value or "").strip().lower()
    return a if a in ("left", "center", "right") else default


def build_outlier_charts(dataset: PolarsDataset, columns: list, *,
                         multiplier: float = 1.5,
                         typography: Optional[dict] = None,
                         roles: Optional[dict] = None,  # accepted for a uniform builder signature; columns are explicit
                         normal_sample_limit: int = 8_000,
                         outlier_sample_limit: int = 20_000) -> list[dict]:
    """Build ECharts scatter models with Polars-computed IQR fences.

    The summary and row-ID list remain exact. Only rendered points are bounded
    for large normal/outlier sets, and the title records when point sampling
    was needed.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_outlier_charts requires a PolarsDataset")
    typography = dict(typography or {})
    schema = dataset.schema
    models = []
    for column, info in detect_outliers_polars(
            dataset, columns, multiplier).items():
        value = pl.col(column)
        if schema[column].is_float():
            value = pl.when(value.is_finite()).then(value).otherwise(None)
        outside = value.is_not_null() & (
            (value < info["lo"]) | (value > info["hi"]))
        selected = [dataset.row_id, column]
        normal_lazy = dataset.frame.filter(value.is_not_null() & ~outside).select(selected)
        outlier_lazy = dataset.frame.filter(outside).select(selected)
        counts_df = pl.collect_all([
            normal_lazy.select(pl.len().alias("n")),
            outlier_lazy.select(pl.len().alias("n")),
        ])
        normal_count = int(counts_df[0].item())
        outlier_count = int(counts_df[1].item())
        normal_sampled = normal_count > normal_sample_limit
        outlier_sampled = outlier_count > outlier_sample_limit
        if normal_sampled:
            step = max(1, (normal_count + normal_sample_limit - 1) // normal_sample_limit)
            normal_lazy = (normal_lazy.with_row_index("__ly_ns")
                           .filter((pl.col("__ly_ns") % step) == 0)
                           .drop("__ly_ns").limit(normal_sample_limit))
        if outlier_sampled:
            step = max(1, (outlier_count + outlier_sample_limit - 1) // outlier_sample_limit)
            outlier_lazy = (outlier_lazy.with_row_index("__ly_os")
                            .filter((pl.col("__ly_os") % step) == 0)
                            .drop("__ly_os").limit(outlier_sample_limit))
        normal, outliers = pl.collect_all([
            normal_lazy.sort(dataset.row_id),
            outlier_lazy.sort(dataset.row_id),
        ])
        normal_values = [[int(row[dataset.row_id]), _json_scalar(row[column])]
                         for row in normal.to_dicts()]
        outlier_values = [[int(row[dataset.row_id]), _json_scalar(row[column])]
                          for row in outliers.to_dicts()]
        x_min = info["row_id_min"]
        x_max = max(x_min + 1, info["row_id_max"])
        series = [
            {"id": "normal", "name": "Normal", "type": "scatter",
             "values": normal_values, "style": {"color": "#6163df"}},
            {"id": "outlier", "name": "Outlier", "type": "scatter",
             "values": outlier_values, "style": {"color": "#ef4444"}},
            {"id": "lower-fence", "name": f"Lower fence ({info['lo']:.4g})",
             "type": "line", "values": [[x_min, info["lo"]], [x_max, info["lo"]]],
             "style": {"color": "#f59e0b", "dash": "dashed"}},
            {"id": "upper-fence", "name": f"Upper fence ({info['hi']:.4g})",
             "type": "line", "values": [[x_min, info["hi"]], [x_max, info["hi"]]],
             "style": {"color": "#f59e0b", "dash": "dashed"}},
        ]
        sample_note = ""
        if normal_sampled or outlier_sampled:
            sample_note = (f" · displayed {len(normal_values):,} normal and "
                           f"{len(outlier_values):,} outlier points")
        title = (f"Outliers — {column} ({info['out_count']:,} detected"
                 f"{sample_note})")
        models.append(make_chart_model(
            uid=str(uuid.uuid4()), chart_type="scatter_plot", title=title,
            data={"dimensions": [dataset.row_id, column], "series": series},
            recipe={"version": 1, "chart_type": "outlier",
                    "config": {"column": column, "multiplier": multiplier}},
            display={
                "title_size": int(typography.get("header_size", 18)),
                "text_color": str(typography.get("axis_tick_color", "auto")),
                "x_title": "Source row ID", "y_title": column,
                "symbol_size": 6, "symbol_opacity": 0.6,
                "legend": {"show": True, "position": "top right",
                           "layout": "vertical", "font_size": 10,
                           "click": True},
                "labels": {"show": False}, "chart_background": "transparent",
                "outlier_summary": {k: info[k] for k in
                                     ("q1", "q3", "iqr", "lo", "hi",
                                      "out_count", "pct")},
                "point_sampling": {"normal": normal_sampled,
                                    "outlier": outlier_sampled},
            },
            source={"engine": "polars", "revision": dataset.revision,
                    "row_id": dataset.row_id},
        ))
    return models


def build_data_quality_charts(dataset: PolarsDataset, *,
                              sample_rows: int = 100,
                              max_columns: int = 80,
                              roles: Optional[dict] = None) -> list[dict]:  # uniform builder signature; scans every column
    """Summarize missing values and duplicate rows as native ECharts models.

    Missing counts treat both Polars nulls and floating NaNs as missing, to
    match pandas ``isnull``. Duplicate count preserves pandas' default
    ``duplicated(keep='first')`` meaning: repeated rows after the first.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_data_quality_charts requires a PolarsDataset")
    schema = dataset.schema
    columns = [name for name in schema if name != dataset.row_id]
    row_count = int(dataset.frame.select(pl.len()).collect().item())
    if not columns:
        return []

    def missing_expr(name):
        expr = pl.col(name).is_null()
        if schema[name].is_float():
            expr = expr | pl.col(name).is_nan()
        return expr

    missing_counts = dataset.frame.select([
        missing_expr(name).sum().alias(name) for name in columns
    ]).collect().row(0, named=True) if row_count else {name: 0 for name in columns}
    missing = [(name, int(missing_counts.get(name) or 0))
               for name in columns if int(missing_counts.get(name) or 0) > 0]
    models = []
    if missing:
        missing.sort(key=lambda item: (-item[1], item[0]))
        shown = missing[:max_columns]
        labels = [name for name, _ in shown]
        percentages = [round(count * 100 / row_count, 2) if row_count else 0
                       for _, count in shown]
        title = "Missing % by Column"
        if len(missing) > len(shown):
            title += f" (top {len(shown)} of {len(missing)})"
        models.append(make_chart_model(
            uid=str(uuid.uuid4()), chart_type="categorical", title=title,
            data={"dimensions": ["Column", "Missing %"], "series": [{
                "id": "missing-percent", "name": "Missing %", "type": "bar",
                "values": [[name, value] for name, value in zip(labels, percentages)],
            }]},
            recipe={"version": 1, "chart_type": "data_quality",
                    "config": {"view": "missing_summary"}},
            display={"title_size": 18, "text_color": "auto",
                     "x_title": "Column", "y_title": "Missing %",
                     "legend": {"show": False}, "labels": {"show": True},
                     "chart_background": "transparent"},
            source={"engine": "polars", "revision": dataset.revision},
        ))

        sample_count = max(0, int(sample_rows))
        heat_columns = columns[:max_columns]
        sample = (dataset.frame.sort(dataset.row_id).head(sample_count)
                  .select([dataset.row_id] + heat_columns).collect())
        row_labels = [str(row[dataset.row_id]) for row in sample.to_dicts()]
        cells = []
        for row_index, row in enumerate(sample.to_dicts()):
            for column_index, name in enumerate(heat_columns):
                cell_missing = row[name] is None
                if schema[name].is_float() and row[name] is not None:
                    try:
                        cell_missing = cell_missing or not math.isfinite(float(row[name]))
                    except (TypeError, ValueError):
                        pass
                cells.append([name, row_labels[row_index], 1 if cell_missing else 0])
        heat_title = "Missing Values Map"
        if row_count > len(row_labels) or len(columns) > len(heat_columns):
            heat_title += " (sampled)"
        models.append(make_chart_model(
            uid=str(uuid.uuid4()), chart_type="matrix_heatmap", title=heat_title,
            data={"dimensions": ["Column", "Source row ID", "Missing"],
                  "series": [{"id": "missing-map", "name": "Missing",
                              "type": "heatmap", "values": cells}]},
            recipe={"version": 1, "chart_type": "data_quality",
                    "config": {"view": "missing_map", "sample_rows": sample_rows}},
            display={"heatmap_rows": row_labels, "heatmap_columns": heat_columns,
                     "heatmap_min": 0, "heatmap_max": 1,
                     "heatmap_colors": ["#1e293b", "#ef4444"],
                     "show_colorbar": False,
                     "x_title": "Column", "y_title": "Source row ID",
                     "legend": {"show": False},
                     "labels": {"show": False},
                     "chart_background": "transparent"},
            source={"engine": "polars", "revision": dataset.revision,
                    "row_id": dataset.row_id},
        ))

    try:
        duplicate_excess = 0
        if row_count and columns:
            groups = dataset.frame.group_by(columns).len().filter(pl.col("len") > 1)
            duplicate_excess = int(groups.select(
                (pl.col("len") - 1).sum().fill_null(0)
            ).collect().item() or 0)
    except Exception:
        # Unsupported nested key types should not prevent missing-value
        # diagnostics from being shown.
        duplicate_excess = 0
    if duplicate_excess:
        unique_rows = max(row_count - duplicate_excess, 0)
        models.append(make_chart_model(
            uid=str(uuid.uuid4()), chart_type="pie_chart",
            title=f"Row Uniqueness — {duplicate_excess:,} duplicates of {row_count:,}",
            data={"dimensions": ["Row status", "Count"], "series": [{
                "id": "row-uniqueness", "name": "Rows", "type": "pie",
                "values": [["Unique", unique_rows], ["Duplicate", duplicate_excess]],
            }]},
            recipe={"version": 1, "chart_type": "data_quality",
                    "config": {"view": "duplicates"}},
            display={"title_size": 18, "text_color": "auto",
                     "palette": ["#6163df", "#ef4444"], "donut": True,
                     "donut_ratio": 48, "legend": {"show": True,
                     "position": "bottom", "layout": "horizontal"},
                     "labels": {"show": True, "formatter": "label+value"},
                     "chart_background": "transparent"},
            source={"engine": "polars", "revision": dataset.revision},
        ))
    return models


@lru_cache(maxsize=1)
def _natural_earth_lookup() -> dict:
    """Perform natural earth lookup."""
    asset = (_ASSETS_ROOT / "echarts" / "maps" / "natural-earth" /
             "lookup.json")
    try:
        data = json.loads(asset.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Natural Earth map lookup is unavailable: {exc}") from exc
    if not data.get("admin1_centers") or not data.get("us_state_centers"):
        try:
            from services.geo_engine import load_city_gazetteer
            gaz = load_city_gazetteer()
            if not data.get("admin1_centers") and gaz.get("admin1_centers"):
                data["admin1_centers"] = gaz["admin1_centers"]
            if not data.get("us_state_centers") and gaz.get("us_state_centers"):
                data["us_state_centers"] = gaz["us_state_centers"]
        except Exception:
            pass
    return data


def _resolve_place_lookup(
    dataset: PolarsDataset,
    schema: dict[str, Any],
    location_col: str,
    lookup: dict[str, Any],
    config: dict,
) -> tuple[list[dict[str, Any]], list[str], Optional[str], Optional[str], list[str]]:
    """Geocode distinct place strings (+ optional sibling country/state columns) offline.

    Returns ``(resolved_rows, join_cols, country_hint_col, state_hint_col, unresolved_names)``.
    """
    from services.geo_engine import (
        _col_name_tokens,
        normalize_place_text,
        resolve_place_coordinates,
    )

    country_hint_col = next(
        (
            c for c in schema
            if c not in (dataset.row_id, location_col)
            and any(t in ("country", "nation", "iso", "iso2", "iso3") for t in _col_name_tokens(c))
        ),
        None,
    )
    state_hint_col = next(
        (
            c for c in schema
            if c not in (dataset.row_id, location_col, country_hint_col)
            and any(t in ("state", "province") for t in _col_name_tokens(c))
        ),
        None,
    )
    custom_aliases = {
        normalize_place_text(k): str(v)
        for k, v in (config.get("geo_aliases") or {}).items()
        if str(v or "").strip()
    }
    key_cols = [location_col]
    if country_hint_col:
        key_cols.append(country_hint_col)
    if state_hint_col:
        key_cols.append(state_hint_col)

    unique_rows = (
        dataset.frame.select([pl.col(c).cast(pl.String) for c in key_cols])
        .filter(pl.col(location_col).is_not_null())
        .unique()
        .collect()
        .to_dicts()
    )
    resolved_rows: list[dict[str, Any]] = []
    unresolved_set: set[str] = set()
    resolved_loc_names: set[str] = set()
    for row in unique_rows:
        loc_val = row.get(location_col)
        if loc_val is None or not str(loc_val).strip():
            continue
        pt = resolve_place_coordinates(
            loc_val,
            lookup,
            country_hint=row.get(country_hint_col) if country_hint_col else None,
            state_hint=row.get(state_hint_col) if state_hint_col else None,
            custom_aliases=custom_aliases,
        )
        if pt is not None:
            rec = {c: row.get(c) for c in key_cols}
            rec["__ly_lon"] = float(pt[0])
            rec["__ly_lat"] = float(pt[1])
            resolved_rows.append(rec)
            resolved_loc_names.add(str(loc_val))
        else:
            unresolved_set.add(str(loc_val))
    unresolved = sorted(loc for loc in unresolved_set if loc not in resolved_loc_names)
    return resolved_rows, key_cols, country_hint_col, state_hint_col, unresolved


def _geo_norm(value: Any) -> str:
    """Perform geo norm."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _map_binary_flag(frame, column: str) -> bool:
    """True when `column` only ever holds two flag-like values.

    A 0/1 (or -1/1) column is a FLAG: summing it answers "how many", which is
    what the user means by "fraud on the map". Averaging it answers "what
    fraction", which is a number nobody asked for and which the tooltip then
    contradicts (AVG(is_fraud) = 0.008, tooltip "AVG(is_fraud): 1").

    Bounded on purpose: only integer columns are worth a scan, and the result
    is a single n_unique, not a materialisation.
    """
    try:
        distinct = (frame.select(pl.col(column).drop_nulls().unique().sort())
                    .limit(8).collect().to_series().to_list())
    except Exception:
        return False
    if not 1 <= len(distinct) <= 2:
        return False
    try:
        values = {int(v) for v in distinct}
    except (TypeError, ValueError):
        return False
    return values <= {-1, 0, 1, 2} and len(values) >= 1


def _map_agg_expr(column: str, operation: str, schema=None):
    """Aggregation expression that tolerates string-typed numeric columns.

    CSV exports carry numbers as text ("$1,234.56"); a bare pl.col(...).sum()
    on such a column raises "sum operation not supported for dtype str" and
    the whole map chart vanished. When a schema is supplied and the column is
    not natively numeric, parse it the same way the rest of the service does.
    """
    if schema is not None:
        try:
            dtype = schema.get(column)
            native_numeric = dtype is not None and (dtype.is_numeric() or dtype == pl.Boolean)
        except Exception:
            native_numeric = False
        if not native_numeric:
            value = _numeric_values_expr(column, schema)
        else:
            value = pl.col(column)
    else:
        value = pl.col(column)
    if operation == "mean":
        return value.mean()
    if operation == "median":
        return value.median()
    if operation == "min":
        return value.min()
    if operation == "max":
        return value.max()
    if operation == "count":
        return value.count()
    return value.sum()


def build_choropleth_chart(dataset: PolarsDataset, config: dict, *,
                           layout: Optional[dict] = None,
                           typography: Optional[dict] = None) -> Optional[dict]:
    """Build an offline Natural Earth choropleth model from Polars aggregates.

    The bundled maps are generalized cartographic boundaries. This builder
    resolves names/codes to those local features, aggregates values in Polars,
    and records unresolved category names for the map tooltip notice.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_choropleth_chart requires a PolarsDataset")
    config, layout, typography = (dict(config or {}), dict(layout or {}),
                                  dict(typography or {}))
    schema = dataset.schema
    geo_col = config.get("geo_col") or config.get("location_col")
    if geo_col not in schema or geo_col == dataset.row_id:
        return None

    def empty_model(message: str) -> dict:
        return make_chart_model(
            uid=str(uuid.uuid4()), chart_type="map_plot",
            title=f"Choropleth: {geo_col}",
            data={"dimensions": [str(geo_col)], "map": {}, "series": []},
            recipe={"version": 1, "chart_type": "map_plot", "config": config,
                    "layout": layout, "typography": typography},
            display={"empty_message": message,
                     "text_color": typography.get("axis_tick_color", "auto"),
                     "title_size": typography.get("header_size", 20),
                     "legend": {"show": False}},
            source={"engine": "polars", "revision": dataset.revision})

    def coordinate_fallback() -> Optional[dict]:
        lat_col = config.get("lat_col")
        lon_col = config.get("lon_col")
        if lat_col not in schema or not schema[lat_col].is_numeric():
            lat_col = next((name for name, dtype in schema.items()
                            if "lat" in name.lower() and dtype.is_numeric()), None)
        if lon_col not in schema or not schema[lon_col].is_numeric():
            lon_col = next((name for name, dtype in schema.items()
                            if any(part in name.lower() for part in ("lon", "lng", "long"))
                            and dtype.is_numeric()), None)
        resolved_via_gazetteer = False
        if not lat_col or not lon_col:
            resolved_rows, _, _, _, _unres = _resolve_place_lookup(
                dataset, schema, geo_col, _natural_earth_lookup(), config
            )
            if not resolved_rows:
                return None
            resolved_via_gazetteer = True

        point_config = dict(config)
        point_layout = dict(layout)
        # Preserve Choropleth fill semantics: if Value is blank and Colour is numeric,
        # promote Colour into Value so places aggregate cleanly instead of stacking rows.
        value_col = config.get("value_col")
        color_col = config.get("color_col")
        value_dtype = schema.get(value_col) if value_col in schema else None
        color_dtype = schema.get(color_col) if color_col in schema else None
        value_is_numeric = bool(value_dtype is not None and
                                getattr(value_dtype, "is_numeric", lambda: False)())
        color_is_numeric = bool(color_dtype is not None and
                                getattr(color_dtype, "is_numeric", lambda: False)())
        if (not value_col or not value_is_numeric) and color_col and color_is_numeric:
            point_config["value_col"] = color_col
            value_col = color_col
            value_is_numeric = True

        map_mode_low = str(config.get("map_mode") or "").strip().lower()
        if map_mode_low.startswith("3d globe"):
            point_config["_map_visualization"] = "globe"
        elif map_mode_low.startswith("extruded map"):
            point_config["_map_visualization"] = "extruded"

        if not point_layout.get("heatmap_colorscale") and config.get("choropleth_colorscale"):
            point_layout["heatmap_colorscale"] = config["choropleth_colorscale"]

        point_config.update({
            "map_mode": "Scatter (Lat/Lon)",
            "lat_col": lat_col,
            "lon_col": lon_col,
            "location_col": geo_col,
            "_force_group_location": True,
        })
        model = build_map_plot_chart(dataset, point_config, layout=point_layout,
                                     typography=typography)
        if model:
            display = model["display"]
            if value_col and value_is_numeric:
                _fb_op = _AGGREGATIONS.get(
                    str(config.get("agg_func") or "sum").strip().lower(),
                    str(config.get("agg_func") or "sum").strip().lower(),
                )
                _fb_label = "AVG" if _fb_op == "mean" else _fb_op.upper()
                display["map_numeric_color"] = True
                display["show_colorbar"] = bool(layout.get("show_colorbar", config.get("show_colorbar", True)))
                display["colorbar_title"] = str(
                    layout.get("colorbar_title") or value_col)
                display["map_value_title"] = f"{_fb_label}({value_col})"
            elif value_col:
                display["map_numeric_color"] = False
                display["show_colorbar"] = False
                display["map_value_title"] = "Rows"

            placed = sum(len(series.get("values") or [])
                         for series in model.get("data", {}).get("series") or [])
            if resolved_via_gazetteer:
                model["title"] = (
                    str(layout.get("title") or "").strip()
                    or f"{display.get('map_value_title', 'Value')} by {geo_col}"
                )
                unres_cnt = len(display.get("map_unresolved") or [])
                if unres_cnt:
                    model["title"] += f" · {unres_cnt:,} unmatched"
                display["map_notice"] = (
                    f"Mapped {placed:,} “{geo_col}” locations via offline city/place geocoding."
                )
            else:
                model["title"] = (f"{display.get('map_value_title', 'Value')} by {geo_col}"
                                  f" · no {geo_col} boundaries; coordinates used")
                display["map_notice"] = (
                    f"“{geo_col}” has no bundled boundary layer — "
                    f"mapped the {placed:,} matching {geo_col} values from their "
                    f"latitude/longitude instead. Values are per {geo_col}; "
                    f"no rows are dropped.")
            return validate_chart_model(model)
        return None
    lookup = _natural_earth_lookup()
    country_aliases = lookup["country_aliases"]
    state_aliases = lookup["us_state_aliases"]
    admin1_aliases = lookup.get("admin1_aliases", state_aliases)
    unique_values = (dataset.frame.select(
        pl.col(geo_col).cast(pl.String).drop_nulls().unique()
    ).collect().to_series().to_list())
    normalized_values = [_geo_norm(value) for value in unique_values]
    column_name = _geo_norm(geo_col)
    col_words = column_name.split()
    prefer_state = any(word in col_words
                       for word in ("state", "province", "region"))
    prefer_country = any(word in col_words
                         for word in ("country", "nation", "territory", "geo"))
    prefer_city = any(word in col_words
                      for word in ("city", "town", "locality", "municipality"))

    def country_key(text: str) -> Optional[str]:
        found = country_aliases.get(text)
        if found:
            return found
        words = text.split()
        if len(words) > 1 and words[0] == "the":
            found = country_aliases.get(" ".join(words[1:]))
            if found:
                return found
        for size in (3, 2):
            if len(words) >= size and (found := country_aliases.get(" ".join(words[:size]))):
                return found
        return country_aliases.get(words[-1]) if words else None

    def admin1_key(text: str) -> Optional[str]:
        found = admin1_aliases.get(text)
        if found:
            return found
        # Ambiguous bare names (for example "Florida", which Uruguay also
        # publishes) stay unresolvable worldwide, but a US-flavoured column
        # still means the US state; us_state_aliases is USA-only.
        found = state_aliases.get(text)
        if found:
            return found
        words = text.split()
        # Accept common qualifiers when the source contains a state/province
        # name plus its country (for example "California, USA"). The bare
        # alias table only includes subdivision names when they are unique.
        for qualifier in ("united states of america", "united states", "usa", "us"):
            q = qualifier.split()
            if words[:len(q)] == q:
                found = admin1_aliases.get(" ".join(words[len(q):]))
            elif len(words) >= len(q) and words[-len(q):] == q:
                found = admin1_aliases.get(" ".join(words[:-len(q)]))
            if found:
                return found
        return None

    custom_aliases = {
        _geo_norm(k): str(v)
        for k, v in (config.get("geo_aliases") or {}).items()
        if str(v or "").strip()
    }
    state_hits = sum(value in state_aliases for value in normalized_values)
    admin1_hits = sum((admin1_key(value) is not None or value in custom_aliases) for value in normalized_values)
    country_hits = sum((country_key(value) is not None or value in custom_aliases) for value in normalized_values)
    denominator = max(len(normalized_values), 1)
    if (prefer_state and max(state_hits, admin1_hits) / denominator >= 0.4):
        map_id, map_asset, aliases, names, resolver = (
            "lytrize_ne_admin1_10m", "admin1-10m", admin1_aliases,
            lookup.get("admin1_names", lookup["us_state_names"]),
            admin1_key)
    elif prefer_country and country_hits / denominator >= 0.4:
        map_id, map_asset, aliases, names, resolver = (
            "lytrize_ne_countries_50m", "countries-50m", country_aliases,
            lookup["country_names"], country_key)
    elif country_hits / denominator >= 0.4:
        map_id, map_asset, aliases, names, resolver = (
            "lytrize_ne_countries_50m", "countries-50m", country_aliases,
            lookup["country_names"], country_key)
    elif admin1_hits / denominator >= 0.4 and (
        not prefer_city or prefer_state or (admin1_hits / denominator >= 0.85)
    ):
        map_id, map_asset, aliases, names, resolver = (
            "lytrize_ne_admin1_10m", "admin1-10m", admin1_aliases,
            lookup.get("admin1_names", lookup["us_state_names"]),
            admin1_key)
    else:
        fb = coordinate_fallback()
        if fb is not None:
            return fb
        log.warning("No Natural Earth match for map column %s", geo_col)
        if prefer_city:
            boundary_hint = next(
                (
                    col for col in schema
                    if col not in (dataset.row_id, geo_col)
                    and any(
                        tok in _geo_norm(col).split()
                        for tok in ("country", "nation", "state", "province", "region")
                    )
                ),
                None,
            )
            if boundary_hint:
                return empty_model(
                    f"“{geo_col}” contains city names without polygon boundaries. "
                    f"Switch Location to “{boundary_hint}” for a full Choropleth map, "
                    f"or supply Latitude/Longitude for city points."
                )
        return empty_model(
            f"No bundled boundary matches {geo_col}. Choose a country or state/province column, or switch to coordinate scatter.")

    source_to_key = {}
    for value in unique_values:
        norm_val = _geo_norm(value)
        mapped_val = custom_aliases.get(norm_val) or resolver(norm_val)
        source_to_key[str(value)] = mapped_val
    resolved_keys = {key for key in source_to_key.values() if key}
    unresolved = sorted(str(value) for value, key in source_to_key.items() if not key)
    if not resolved_keys:
        return coordinate_fallback() or empty_model(
            f"No bundled boundary matches values in {geo_col}. Choose a country or state/province column, or switch to coordinate scatter.")

    def _is_col_numeric(col_name: Optional[str]) -> bool:
        if not col_name or col_name not in schema or col_name == dataset.row_id:
            return False
        try:
            if schema[col_name].is_numeric():
                return True
        except Exception:
            pass
        try:
            return bool(dataset.frame.select(
                _numeric_values_expr(col_name, schema).is_not_null().sum()
            ).collect().item())
        except Exception:
            return False

    value_col = config.get("value_col")
    if value_col not in schema or value_col == dataset.row_id:
        value_col = None
    color_col = config.get("color_col")
    if color_col not in schema or color_col in (dataset.row_id, geo_col):
        color_col = None

    numeric_value = _is_col_numeric(value_col)
    numeric_color = _is_col_numeric(color_col)

    # Semantics match UI hints: Colour colors regions when numeric; Value is the
    # measure per region (if both differ and Colour is numeric, Colour drives
    # the polygon fill/ramp while Value appears in tooltip details).
    if numeric_color and (not numeric_value or color_col != value_col):
        fill_col = color_col
        fill_is_numeric = True
        secondary_value_col = value_col if (value_col and numeric_value and value_col != fill_col) else None
        secondary_cat_color = None
    else:
        fill_col = value_col
        fill_is_numeric = numeric_value
        secondary_value_col = None
        secondary_cat_color = color_col if (color_col and not numeric_color and color_col != fill_col) else None

    raw_op = str(config.get("agg_func") or "sum").strip().lower()
    operation = _AGGREGATIONS.get(raw_op, raw_op)
    if operation not in {"sum", "mean", "median", "count", "min", "max"}:
        operation = "sum"
    if not fill_col or not fill_is_numeric:
        operation = "count"
    agg_label = "AVG" if operation == "mean" else operation.upper()

    mapped = dataset.frame.with_columns(
        pl.col(geo_col).cast(pl.String).replace_strict(
            source_to_key, default=None, return_dtype=pl.String
        ).alias("__ly_map_key")
    ).filter(pl.col("__ly_map_key").is_not_null())
    aggregations = []
    if operation == "count" and (not fill_col or not fill_is_numeric):
        aggregations.append(pl.len().alias("__ly_value"))
    else:
        mapped = mapped.with_columns(
            _numeric_values_expr(fill_col, schema).alias("__ly_value_num"))
        aggregations.append(_map_agg_expr("__ly_value_num", operation)
                            .alias("__ly_value"))

    extra_columns = []
    if secondary_value_col:
        aggregations.append(
            _map_agg_expr(secondary_value_col, operation, schema).alias("__ly_sec_val")
        )
        extra_columns.append(("__ly_sec_val", f"{agg_label}({secondary_value_col})"))
    if secondary_cat_color:
        aggregations.append(
            pl.col(secondary_cat_color).drop_nulls().first().alias("__ly_color_dim")
        )
        extra_columns.append(("__ly_color_dim", str(secondary_cat_color)))
    hover_dims = config.get("hover_dims") or [config.get("hover_dim1"),
                                                config.get("hover_dim2")]
    for index, column in enumerate(hover_dims):
        if column in schema and column not in (dataset.row_id, geo_col, fill_col, secondary_value_col, secondary_cat_color):
            alias = f"__ly_dim_{index}"
            aggregations.append(pl.col(column).drop_nulls().first().alias(alias))
            extra_columns.append((alias, str(column)))
    for index, key in enumerate(("hover_val1", "hover_val2")):
        column = config.get(key)
        if column not in schema or column in (dataset.row_id, geo_col):
            continue
        agg_name = str(config.get(f"{key}_agg") or "sum").lower()
        agg_name = _AGGREGATIONS.get(agg_name, agg_name)
        if agg_name not in {"sum", "mean", "median", "count", "min", "max"}:
            agg_name = "sum"
        if not schema[column].is_numeric():
            agg_name = "count"
        hv_label = "AVG" if agg_name == "mean" else agg_name.upper()
        alias = f"__ly_val_{index}"
        aggregations.append(_map_agg_expr(column, agg_name, schema).alias(alias))
        extra_columns.append((alias, f"{hv_label}({column})"))

    if fill_col and not fill_is_numeric:
        mapped = mapped.filter(pl.col(fill_col).is_not_null())

    denom_col = config.get("denominator_col")
    if denom_col not in schema or denom_col in (dataset.row_id, geo_col):
        denom_col = None
    norm_mode = str(config.get("normalization") or "none").strip().lower()
    use_denom = bool(denom_col and norm_mode in {"rate_per_denominator", "per_1k", "rate"})
    if use_denom:
        aggregations.append(
            _map_agg_expr(denom_col, "sum", schema).alias("__ly_denom")
        )

    try:
        total_choropleth_rows = int(dataset.frame.select(pl.len()).collect().item())
    except Exception:
        total_choropleth_rows = 0
    matched_rows = 0
    try:
        matched_rows = int(mapped.select(pl.len()).collect().item())
    except Exception:
        matched_rows = 0

    try:
        result = mapped.group_by("__ly_map_key").agg(aggregations).collect()
    except Exception as exc:
        log.warning("Polars choropleth aggregation failed: %s", exc)
        return None
    raw_rows = result.to_dicts()
    # Apply rate / % of total / benchmark normalization AFTER regional aggregation
    if use_denom:
        scale = 1000.0 if norm_mode == "per_1k" else 1.0
        for row in raw_rows:
            num = _json_scalar(row.get("__ly_value"))
            den = _json_scalar(row.get("__ly_denom"))
            if num is None or den is None or float(den) == 0.0:
                row["__ly_value"] = None
            else:
                row["__ly_value"] = (float(num) / float(den)) * scale
    elif norm_mode in {"pct_total", "% of total"}:
        total_sum = sum(
            float(row["__ly_value"])
            for row in raw_rows
            if row.get("__ly_value") is not None and math.isfinite(float(row["__ly_value"]))
        )
        if total_sum != 0.0:
            for row in raw_rows:
                if row.get("__ly_value") is not None:
                    row["__ly_value"] = (float(row["__ly_value"]) * 100.0) / total_sum
    elif norm_mode in {"index_benchmark", "index"}:
        vals = [
            float(row["__ly_value"])
            for row in raw_rows
            if row.get("__ly_value") is not None and math.isfinite(float(row["__ly_value"]))
        ]
        avg_bench = (sum(vals) / len(vals)) if vals else 0.0
        if avg_bench != 0.0:
            for row in raw_rows:
                if row.get("__ly_value") is not None:
                    row["__ly_value"] = (float(row["__ly_value"]) * 100.0) / avg_bench

    rows = []
    values_for_scale = []
    for row in raw_rows:
        value = _json_scalar(row.get("__ly_value"))
        if value is None:
            continue
        value = float(value)
        if not math.isfinite(value):
            continue
        key = str(row["__ly_map_key"])
        values_for_scale.append(value)
        tooltip = {label: _json_scalar(row.get(alias))
                   for alias, label in extra_columns}
        rows.append([key, value, names.get(key, key), tooltip])
    if not rows:
        return None

    scale_name = str(layout.get("heatmap_colorscale") or
                     config.get("choropleth_colorscale") or "Blues").lower()
    colors = _heatmap_palette(scale_name, diverging=scale_name in {"rdbu", "rdylgn"})
    if bool(config.get("invert_colorscale")):
        colors.reverse()
    minimum, maximum = min(values_for_scale), max(values_for_scale)
    if minimum == maximum:
        maximum = minimum + 1
    classification = str(config.get("classification") or "linear").strip().lower()
    cls_classes = max(2, min(9, int(config.get("classification_classes") or 5)))
    heatmap_breaks = []
    if classification != "linear" and values_for_scale:
        from services.geo_engine import classify_values
        heatmap_breaks = classify_values(values_for_scale, classification, cls_classes)
    projection = str(config.get("choropleth_projection") or "natural earth").lower()
    if projection not in {"natural earth", "mercator", "equirectangular"}:
        projection = "natural earth"
    scope = str(config.get("choropleth_scope") or "world").lower()
    if map_id == "lytrize_ne_admin1_10m" and scope == "world":
        scope = "usa"
    # Approximate longitude spans (degrees) for the known scopes, used to
    # re-frame the view against the real panel size in the renderer: ECharts
    # sizes the projection's base fit to 0.92*min(W,H), so a zoom picked
    # without knowing the panel opens country views zoomed out.
    scope_view = {
        "world": ([0, 0], 1, None), "usa": ([-98, 39], 5.5, 59.0),
        "europe": ([15, 52], 5.5, 40.0), "asia": ([95, 34], 3.6, 115.0),
        "africa": ([20, 0], 4.6, 66.0), "north america": ([-100, 42], 4.1, 78.0),
        "south america": ([-60, -15], 4.6, 60.0),
    }
    center, zoom, map_frame_span = scope_view.get(scope, scope_view["world"])
    title = str(layout.get("title") or
                f"Choropleth: {agg_label}({fill_col or 'Rows'}) by {geo_col}")
    if unresolved:
        title += f" · {len(unresolved):,} unmatched"
    display = {
        "title_size": int(typography.get("header_size", 20)),
        "text_color": str(typography.get("axis_tick_color", "auto")),
        "map_asset": map_asset, "map_id": map_id,
        "map_center": center, "map_zoom": zoom,
        "map_frame_span": map_frame_span,
        "map_projection": projection,
        "map_scope": scope,
        "map_borders": bool(config.get("choropleth_show_borders",
                                        config.get("show_borders", True))),
        "map_basemap": "satellite" if "satellite" in str(config.get("map_style", "")).lower() else "boundaries",
        "map_theme": "dark" if "dark" in str(config.get("map_style", "")).lower() else "light",
        "map_land_color": "#1e293b" if "dark" in str(config.get("map_style", "")).lower() else "#e8edf4",
        "map_border_color": "#64748b" if "dark" in str(config.get("map_style", "")).lower() else "#9aa8ba",
        "map_unresolved": unresolved,
        "map_value_title": f"{agg_label}({fill_col or 'Rows'})",
        "heatmap_min": minimum, "heatmap_max": maximum,
        "heatmap_breaks": heatmap_breaks,
        "heatmap_classification": classification,
        "heatmap_colors": colors,
        "show_colorbar": bool(layout.get("show_colorbar", True)),
        "colorbar_title": str(layout.get("colorbar_title") or
                               f"{agg_label}({fill_col or 'Rows'})"),
        "colorbar_title_size": int(layout.get("colorbar_title_size", 11)),
        "colorbar_title_color": str(layout.get("colorbar_title_color", "auto")),
        "colorbar_tick_color": str(layout.get("colorbar_tick_color", "auto")),
        "colorbar_tick_size": int(layout.get("colorbar_tick_size", 10)),
        "colorbar_position": str(layout.get("colorbar_position", "right")).lower(),
        "colorbar_orientation": str(layout.get("colorbar_orientation", "auto")).lower(),
        "colorbar_border": bool(layout.get("show_border", False)),
        "chart_background": "transparent",
        "legend": {"show": False},
        "labels": {"show": False},
    }
    unresolved_row_count = max(0, total_choropleth_rows - matched_rows)
    choro_diag = {
        "total_rows": int(total_choropleth_rows),
        "valid_rows": int(matched_rows),
        "matched_rows": int(matched_rows),
        "excluded_rows": int(unresolved_row_count),
        "excluded_pct": round((unresolved_row_count * 100.0 / total_choropleth_rows), 2)
        if total_choropleth_rows > 0 else 0.0,
        "unmatched_keys": int(len(unresolved)),
        "unresolved_names": unresolved[:50],
    }
    return make_chart_model(
        uid=str(uuid.uuid4()), chart_type="map_plot", title=title,
        data={"dimensions": [geo_col, fill_col or "Rows"],
              "map": {
                  "id": map_id,
                  "asset": map_asset,
                  "mode": "choropleth",
                  "key_map": {str(k): str(v) for k, v in source_to_key.items() if v},
                  "name_map": {str(k): str(names.get(k, k)) for k in resolved_keys},
                  "diagnostics": choro_diag,
              },
              "series": [{"id": "choropleth", "name": title,
                          "type": "map", "values": rows}]},
        recipe={"version": 1, "chart_type": "map_plot", "config": config,
                "layout": layout, "typography": typography},
        display={
            **display,
            "map_diagnostics_notice": (
                f"{len(unresolved):,} unmatched {geo_col} value(s) "
                f"({unresolved_row_count:,} of {total_choropleth_rows:,} rows)"
                if unresolved else ""
            ),
        },
        source={"engine": "polars", "revision": dataset.revision,
                "boundary_dataset": "Natural Earth", "boundary_version": lookup["version"]},
    )


def _haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Perform haversine km."""
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def _build_extended_geo_layer(
    dataset: PolarsDataset,
    config: dict,
    *,
    layout: Optional[dict] = None,
    typography: Optional[dict] = None,
) -> Optional[dict]:
    """Build ChartModels for Flow / OD Arcs, Routes / Paths, and GeoJSON layers."""
    from services.geo_engine import parse_coordinate_expr, parse_wkt_or_geojson_geometry

    layout = dict(layout or {})
    typography = dict(typography or {})
    schema = dataset.schema
    map_mode = str(config.get("map_mode", "")).strip().lower()
    lookup = _natural_earth_lookup()
    map_id, map_asset = "lytrize_ne_countries_50m", "countries-50m"
    dark = "dark" in str(config.get("map_style", "")).lower()
    satellite = "satellite" in str(config.get("map_style", "")).lower()
    palette_name = str(layout.get("heatmap_colorscale") or config.get("choropleth_colorscale") or "Plasma")
    colors = _heatmap_palette(palette_name, diverging=palette_name.lower() in {"rdbu", "rdylgn"})
    if bool(config.get("invert_colorscale")):
        colors.reverse()

    value_col = config.get("value_col")
    if value_col not in schema or value_col == dataset.row_id:
        value_col = None
    agg = str(config.get("agg_func") or "sum").strip().lower()
    agg = {"avg": "mean", "average": "mean"}.get(agg, agg)
    if agg not in {"sum", "mean", "median", "count", "min", "max"}:
        agg = "sum"

    base_display = {
        "title_size": int(typography.get("header_size", 20)),
        "text_color": str(typography.get("axis_tick_color", "auto")),
        "chart_background": "transparent",
        "legend": {"show": False},
        "map_asset": map_asset,
        "map_id": map_id,
        "map_projection": str(config.get("choropleth_projection") or "natural earth"),
        "map_scope": str(config.get("choropleth_scope") or "world").lower(),
        "map_borders": bool(config.get("show_borders", True)),
        "map_basemap": "satellite" if satellite else "boundaries",
        "map_theme": "dark" if dark else "light",
        "map_land_color": "#1e293b" if dark else "#e8edf4",
        "map_border_color": "#64748b" if dark else "#9aa8ba",
        "heatmap_colors": colors,
        "show_colorbar": bool(layout.get("show_colorbar", bool(value_col))),
        "colorbar_title": str(layout.get("colorbar_title") or value_col or "Count"),
        "colorbar_title_size": int(layout.get("colorbar_title_size", 11)),
        "colorbar_title_color": str(layout.get("colorbar_title_color", "auto")),
        "colorbar_tick_color": str(layout.get("colorbar_tick_color", "auto")),
        "colorbar_tick_size": int(layout.get("colorbar_tick_size", 10)),
        "colorbar_position": str(layout.get("colorbar_position", "right")).lower(),
        "colorbar_orientation": str(layout.get("colorbar_orientation", "auto")).lower(),
        "colorbar_border": bool(layout.get("show_border", False)),
        "map_marker_opacity": float(config.get("marker_opacity", 0.82)),
    }

    if map_mode.startswith("flow"):
        olat, olon = config.get("origin_lat_col"), config.get("origin_lon_col")
        dlat, dlon = config.get("dest_lat_col"), config.get("dest_lon_col")
        ocol, dcol = config.get("origin_col"), config.get("dest_col")
        has_coords = all(c in schema for c in (olat, olon, dlat, dlon) if c)
        has_coord_cols = bool(olat in schema and olon in schema and dlat in schema and dlon in schema)
        if has_coord_cols and has_coords:
            sel = [olat, olon, dlat, dlon]
            if ocol in schema and ocol not in sel:
                sel.append(ocol)
            if dcol in schema and dcol not in sel:
                sel.append(dcol)
            if value_col and value_col not in sel:
                sel.append(value_col)
            lf = dataset.frame.select(sel).with_columns(
                parse_coordinate_expr(olat, schema.get(olat)).alias("__olat"),
                parse_coordinate_expr(olon, schema.get(olon)).alias("__olon"),
                parse_coordinate_expr(dlat, schema.get(dlat)).alias("__dlat"),
                parse_coordinate_expr(dlon, schema.get(dlon)).alias("__dlon"),
            ).filter(
                pl.col("__olat").is_between(-90, 90) & pl.col("__olon").is_between(-180, 180)
                & pl.col("__dlat").is_between(-90, 90) & pl.col("__dlon").is_between(-180, 180)
            )
            group_cols = [ocol, dcol] if (ocol in schema and dcol in schema) else ["__olon", "__olat", "__dlon", "__dlat"]
            aggs = [
                pl.col("__olon").first().alias("__olon"),
                pl.col("__olat").first().alias("__olat"),
                pl.col("__dlon").first().alias("__dlon"),
                pl.col("__dlat").first().alias("__dlat"),
                pl.len().alias("__ly_count"),
            ] if group_cols == [ocol, dcol] else [pl.len().alias("__ly_count")]
            if value_col:
                aggs.append(_map_agg_expr(value_col, agg, schema).alias("__ly_metric"))
            grouped = (
                lf.group_by(group_cols).agg(aggs)
                .sort("__ly_metric" if value_col else "__ly_count", descending=True)
                .limit(250).collect().to_dicts()
            )
        elif ocol in schema and dcol in schema:
            from services.geo_engine import resolve_place_coordinates
            sel = [ocol, dcol] + ([value_col] if value_col and value_col not in (ocol, dcol) else [])
            aggs = [pl.len().alias("__ly_count")]
            if value_col:
                aggs.append(_map_agg_expr(value_col, agg, schema).alias("__ly_metric"))
            raw_pairs = (
                dataset.frame.select(sel)
                .filter(pl.col(ocol).is_not_null() & pl.col(dcol).is_not_null())
                .group_by([ocol, dcol]).agg(aggs)
                .sort("__ly_metric" if value_col else "__ly_count", descending=True)
                .limit(350).collect().to_dicts()
            )
            grouped = []
            for row in raw_pairs:
                oc = resolve_place_coordinates(row[ocol], lookup)
                dc = resolve_place_coordinates(row[dcol], lookup)
                if oc and dc:
                    grouped.append({
                        ocol: row[ocol], dcol: row[dcol],
                        "__olon": oc[0], "__olat": oc[1], "__dlon": dc[0], "__dlat": dc[1],
                        "__ly_count": row["__ly_count"], "__ly_metric": row.get("__ly_metric"),
                    })
                if len(grouped) >= 250:
                    break
        else:
            return None
        if not grouped:
            return None
        items, lons, lats, vals = [], [], [], []
        for row in grouped:
            v = float(row.get("__ly_metric") if row.get("__ly_metric") is not None else row.get("__ly_count", 1))
            if not math.isfinite(v):
                continue
            o_pt = [float(row["__olon"]), float(row["__olat"])]
            d_pt = [float(row["__dlon"]), float(row["__dlat"])]
            o_lbl = str(row.get(ocol) or f"{o_pt[1]:.2f},{o_pt[0]:.2f}")
            d_lbl = str(row.get(dcol) or f"{d_pt[1]:.2f},{d_pt[0]:.2f}")
            dist = _haversine_km(o_pt[0], o_pt[1], d_pt[0], d_pt[1])
            items.append({
                "name": f"{o_lbl} → {d_lbl}",
                "fromName": o_lbl, "toName": d_lbl,
                "coords": [o_pt, d_pt],
                "value": v,
                "details": {"Origin": o_lbl, "Destination": d_lbl,
                            "Trips": int(row.get("__ly_count") or 0),
                            "Distance (km)": round(dist, 1)},
            })
            lons.extend((o_pt[0], d_pt[0]))
            lats.extend((o_pt[1], d_pt[1]))
            vals.append(v)
        if not items:
            return None
        lo, hi = min(vals), max(vals)
        if lo == hi:
            hi = lo + 1.0
        span = max(max(lons) - min(lons), (max(lats) - min(lats)) * 1.35, 10.0)
        base_display.update({
            "map_mode": "flows",
            "map_center": [(min(lons) + max(lons)) / 2.0, (min(lats) + max(lats)) / 2.0],
            "map_zoom": max(1.5, min(10.0, 240.0 / span)),
            "map_frame_span": float(span),
            "heatmap_min": lo, "heatmap_max": hi,
            "map_numeric_color": True,
            "map_value_title": f"{agg.upper()}({value_col or 'Trips'})",
        })
        title = str(layout.get("title") or f"Flow Map: {ocol or olat} → {dcol or dlat}")
        return make_chart_model(
            uid=str(uuid.uuid4()), chart_type="map_plot", title=title,
            data={"dimensions": [ocol or olat or "origin", dcol or dlat or "dest"],
                  "map": {"id": map_id, "asset": map_asset, "mode": "flows",
                          "diagnostics": {"total_flows": len(items), "capped_at": 250}},
                  "series": [{"id": "flows", "name": title, "type": "lines", "values": items}]},
            recipe={"version": 1, "chart_type": "map_plot", "config": config,
                    "layout": layout, "typography": typography},
            display=base_display,
            source={"engine": "polars", "revision": dataset.revision},
        )

    if map_mode.startswith("routes"):
        lat, lon = config.get("lat_col"), config.get("lon_col")
        if lat not in schema or lon not in schema:
            return None
        route_col = config.get("route_id_col") if config.get("route_id_col") in schema else None
        time_col = config.get("time_col") if config.get("time_col") in schema else None
        sel = [lat, lon]
        for c in (route_col, time_col, value_col):
            if c and c not in sel:
                sel.append(c)
        lf = dataset.frame.select(sel).with_columns(
            parse_coordinate_expr(lat, schema.get(lat)).alias("__ly_lat"),
            parse_coordinate_expr(lon, schema.get(lon)).alias("__ly_lon"),
        ).filter(pl.col("__ly_lat").is_between(-90, 90) & pl.col("__ly_lon").is_between(-180, 180))
        if time_col:
            lf = lf.sort([route_col, time_col] if route_col else [time_col])
        elif route_col:
            lf = lf.sort(route_col)
        # Bound memory cleanly while preserving route geometry
        total_pts = int(lf.select(pl.len()).collect().item())
        stride = max(1, (total_pts + 29999) // 30000)
        if stride > 1:
            lf = lf.with_row_index("__ridx").filter((pl.col("__ridx") % stride) == 0)
        rows = lf.collect().to_dicts()
        tracks: dict[str, list[dict]] = {}
        for r in rows:
            rk = str(r.get(route_col) or "Route 1") if route_col else "Route 1"
            tracks.setdefault(rk, []).append(r)
        items, lons, lats, vals = [], [], [], []
        for rk, pts in list(tracks.items())[:100]:
            if len(pts) < 2:
                continue
            coords = [[float(p["__ly_lon"]), float(p["__ly_lat"])] for p in pts]
            dist = sum(_haversine_km(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
                       for i in range(len(coords) - 1))
            val = float(len(coords))
            if value_col:
                nums = [float(p[value_col]) for p in pts if p.get(value_col) is not None and math.isfinite(float(p[value_col]))]
                if nums:
                    val = (sum(nums) / len(nums)) if agg == "mean" else sum(nums)
            items.append({
                "name": rk, "coords": coords, "value": val,
                "details": {"Route": rk, "Waypoints": len(coords), "Distance (km)": round(dist, 2)},
            })
            for c in coords:
                lons.append(c[0]); lats.append(c[1])
            vals.append(val)
        if not items:
            return None
        lo, hi = min(vals), max(vals)
        if lo == hi:
            hi = lo + 1.0
        span = max(max(lons) - min(lons), (max(lats) - min(lats)) * 1.35, 5.0)
        base_display.update({
            "map_mode": "routes",
            "map_center": [(min(lons) + max(lons)) / 2.0, (min(lats) + max(lats)) / 2.0],
            "map_zoom": max(1.5, min(12.0, 240.0 / span)),
            "map_frame_span": float(span),
            "heatmap_min": lo, "heatmap_max": hi,
            "map_numeric_color": True,
            "map_value_title": value_col or "Waypoints",
        })
        title = str(layout.get("title") or f"Routes: {route_col or 'Path'}")
        return make_chart_model(
            uid=str(uuid.uuid4()), chart_type="map_plot", title=title,
            data={"dimensions": [lat, lon],
                  "map": {"id": map_id, "asset": map_asset, "mode": "routes",
                          "diagnostics": {"routes": len(items), "total_waypoints": total_pts}},
                  "series": [{"id": "routes", "name": title, "type": "lines", "values": items}]},
            recipe={"version": 1, "chart_type": "map_plot", "config": config,
                    "layout": layout, "typography": typography},
            display=base_display,
            source={"engine": "polars", "revision": dataset.revision},
        )

    # GeoJSON / Geometry column layer
    geom_col = config.get("geometry_col")
    custom_path = str(config.get("custom_geojson_path") or "").strip()
    features, values_list, lons, lats = [], [], [], []
    if custom_path and Path(custom_path).is_file():
        try:
            raw_gj = json.loads(Path(custom_path).read_text(encoding="utf-8"))
            if isinstance(raw_gj, dict) and raw_gj.get("type") == "FeatureCollection":
                for idx_f, feat in enumerate((raw_gj.get("features") or [])[:5000]):
                    if isinstance(feat, dict) and feat.get("geometry"):
                        fcopy = dict(feat)
                        props = dict(fcopy.get("properties") or {})
                        props.setdefault("name", props.get("NAME") or props.get("id") or f"Feature {idx_f + 1}")
                        fcopy["properties"] = props
                        features.append(fcopy)
        except Exception as exc:
            log.warning("Could not parse GeoJSON file %s: %s", custom_path, exc)
    elif geom_col in schema:
        loc_col = config.get("location_col") if config.get("location_col") in schema else None
        sel = [geom_col] + ([loc_col] if loc_col else []) + ([value_col] if value_col else [])
        raw_rows = dataset.frame.select(list(dict.fromkeys(sel))).limit(4000).collect().to_dicts()
        for idx_r, row in enumerate(raw_rows):
            geom = parse_wkt_or_geojson_geometry(row.get(geom_col))
            if not geom:
                continue
            fname = str(row.get(loc_col) or f"Feature {idx_r + 1}") if loc_col else f"Feature {idx_r + 1}"
            val = None
            if value_col and row.get(value_col) is not None:
                try:
                    fv = float(row[value_col])
                    if math.isfinite(fv):
                        val = fv
                        values_list.append(fv)
                except (TypeError, ValueError):
                    val = None
            features.append({
                "type": "Feature",
                "id": fname,
                "properties": {"name": fname, "value": val if val is not None else 1.0},
                "geometry": geom,
            })
    if not features:
        return None
    def _collect_coords(obj):
        if isinstance(obj, list):
            if len(obj) >= 2 and isinstance(obj[0], (int, float)) and isinstance(obj[1], (int, float)):
                lons.append(float(obj[0])); lats.append(float(obj[1]))
            else:
                for sub in obj:
                    _collect_coords(sub)
    for ft in features[:500]:
        _collect_coords((ft.get("geometry") or {}).get("coordinates"))
    if lons and lats:
        span = max(max(lons) - min(lons), (max(lats) - min(lats)) * 1.35, 5.0)
        center = [(min(lons) + max(lons)) / 2.0, (min(lats) + max(lats)) / 2.0]
        zoom = max(1.5, min(12.0, 240.0 / span))
    else:
        center, zoom, span = [0.0, 0.0], 1.5, 180.0
    fc = {"type": "FeatureCollection", "features": features}
    lo, hi = (min(values_list), max(values_list)) if values_list else (0.0, 1.0)
    if lo == hi:
        hi = lo + 1.0
    base_display.update({
        "map_mode": "geojson",
        "map_center": center, "map_zoom": zoom, "map_frame_span": float(span),
        "heatmap_min": lo, "heatmap_max": hi, "map_numeric_color": bool(values_list),
        "map_value_title": value_col or "Feature",
    })
    title = str(layout.get("title") or f"Geometry Layer ({len(features):,} features)")
    return make_chart_model(
        uid=str(uuid.uuid4()), chart_type="map_plot", title=title,
        data={"dimensions": [geom_col or "geometry"],
              "map": {"id": f"lytrize_custom_{uuid.uuid4().hex[:8]}",
                      "asset": "custom-geojson", "mode": "geojson",
                      "custom_geojson": fc,
                      "diagnostics": {"features": len(features)}},
              "series": [{"id": "geojson", "name": title, "type": "map",
                          "values": [[f["properties"]["name"], f["properties"].get("value", 1.0), f["properties"]["name"], {}] for f in features]}]},
        recipe={"version": 1, "chart_type": "map_plot", "config": config,
                "layout": layout, "typography": typography},
        display=base_display,
        source={"engine": "polars", "revision": dataset.revision},
    )


def build_map_plot_chart(dataset: PolarsDataset, config: dict, *,
                        layout: Optional[dict] = None,
                        typography: Optional[dict] = None) -> Optional[dict]:
    """Build an offline ECharts map model for every Map Plot mode.

    Coordinate scatter supports bounded sampled points and a lossless spatial
    density aggregation. When coordinates are absent, known country and US
    state names are placed at coarse local boundary centers. No tile server is
    contacted. Location-name choropleths use the dedicated region aggregator.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_map_plot_chart requires a PolarsDataset")
    config, layout, typography = (dict(config or {}), dict(layout or {}),
                                  dict(typography or {}))
    map_mode = str(config.get("map_mode", "")).strip().lower()
    if map_mode.startswith("flow") or map_mode.startswith("routes") or map_mode.startswith("geojson"):
        return _build_extended_geo_layer(dataset, config, layout=layout, typography=typography)
    is_3d_map = map_mode.startswith("3d globe") or map_mode.startswith("extruded map")
    if (map_mode.startswith("choropleth") or is_3d_map or
            (config.get("geo_col") and not config.get("lat_col") and
             not config.get("lon_col"))):
        model = build_choropleth_chart(dataset, config, layout=layout,
                                       typography=typography)
        if model and is_3d_map:
            model["display"]["map_visualization"] = (
                "globe" if map_mode.startswith("3d globe") else "extruded")
            model["display"]["map_interaction"] = (
                "drag-to-rotate" if map_mode.startswith("3d globe") else "wheel-to-zoom")
        return model
    from services.geo_engine import (
        compute_coordinate_diagnostics,
        is_coordinate_dtype_valid,
        parse_coordinate_expr,
    )

    schema = dataset.schema
    names = list(schema)

    def _ly_coord_ok(name):
        if name not in schema or name == dataset.row_id:
            return False
        dtype = schema.get(name)
        if not is_coordinate_dtype_valid(dtype):
            return False
        try:
            if dtype.is_numeric():
                return True
        except Exception:
            return False
        try:
            return bool(dataset.frame.select(
                parse_coordinate_expr(name, dtype).is_not_null().sum()
            ).collect().item())
        except Exception:
            return False

    def _ly_numeric_ok(name):
        if name not in schema or name == dataset.row_id:
            return False
        try:
            if schema[name].is_numeric() or schema[name] == pl.Boolean:
                return True
        except Exception:
            return False
        try:
            return bool(dataset.frame.select(
                _numeric_values_expr(name, schema).is_not_null().sum()
            ).collect().item())
        except Exception:
            return False

    lat = config.get("lat_col")
    lon = config.get("lon_col")
    if not _ly_coord_ok(lat):
        lat = next((c for c in names if "lat" in c.lower() and _ly_coord_ok(c)), None)
    if not _ly_coord_ok(lon) or lon == lat:
        # A numeric pick that resolves to the SAME column as latitude is
        # unusable (kept as-is it stretched the whole map onto one axis).
        lon = next((c for c in names if any(k in c.lower() for k in ("lon", "lng", "long"))
                    and _ly_coord_ok(c) and c != lat), None)
    if bool(config.get("swap_lat_lon")) and lat in schema and lon in schema:
        lat, lon = lon, lat
    location = config.get("location_col")
    location = location if location in schema else None
    if location in (lat, lon):
        # A coordinate column is not a place name: grouping by it produced
        # "910 locations" with bare longitude values on hover instead of
        # city names.
        location = None
    if not location:
        # Zero-config fallback for the common transactions-export shape (a
        # string column named like a place): makes per-city aggregation and
        # city-named hover work without filling a second field first.
        string_like = [getattr(pl, "String", None), getattr(pl, "Categorical", None)]
        string_like = [s for s in string_like if s is not None]

        def _is_string_like(col):
            try:
                return schema.get(col) in string_like
            except Exception:
                return False
        for token in ("city", "town", "locality", "municipality", "state",
                      "province", "region", "county", "place", "location"):
            candidate = next((c for c in names
                              if token in str(c).lower() and _is_string_like(c)), None)
            if candidate:
                location = candidate
                break
    value_col = config.get("value_col")
    value_col = value_col if _ly_numeric_ok(value_col) else None
    color_col = config.get("color_col")
    color_col = color_col if color_col in schema else None
    mode = str(config.get("render_mode") or "Density (all points)").lower()
    sampled = mode.startswith("sample")
    clustered_mode = mode.startswith("cluster")
    hexbin_mode = mode.startswith("hex")
    kde_mode = mode.startswith("kde")
    density = mode.startswith("density")
    input_count = None
    map_id, map_asset = "lytrize_ne_countries_50m", "countries-50m"
    lookup = _natural_earth_lookup()

    selected_cols = []
    point_lookup = None
    place_resolved_rows: Optional[list[dict[str, Any]]] = None
    place_join_cols: list[str] = []
    unresolved_names: list[str] = []
    if lat in schema and lon in schema:
        selected_cols += [lat, lon]
        # When coordinates and a location are both selected, location-valued
        # measures are aggregated per location below. Keep that grouping
        # column in the projection as well as the coordinates.
        if location:
            selected_cols.append(location)
    elif location:
        place_resolved_rows, place_join_cols, _ch_col, _sh_col, unresolved_names = _resolve_place_lookup(
            dataset, schema, location, lookup, config
        )
        if not place_resolved_rows:
            return make_chart_model(
                uid=str(uuid.uuid4()), chart_type="map_plot",
                title=f"Map: {location}",
                data={"dimensions": [str(location)], "map": {}, "series": []},
                recipe={"version": 1, "chart_type": "map_plot", "config": config,
                        "layout": layout, "typography": typography},
                display={
                    "empty_message": (
                        f"Could not decode city/place names in “{location}” offline. "
                        "Click “Resolve Unmatched…” to map names to known cities or coordinates (lat, lon)."
                    ),
                    "text_color": typography.get("axis_tick_color", "auto"),
                    "title_size": typography.get("header_size", 20),
                    "legend": {"show": False},
                    "map_unresolved": unresolved_names,
                },
                source={"engine": "polars", "revision": dataset.revision},
            )
        selected_cols.extend(place_join_cols)
        if len(place_resolved_rows) <= 5000:
            point_lookup = {
                str(r[location]): [r["__ly_lon"], r["__ly_lat"]]
                for r in place_resolved_rows
            }
    else:
        return None

    extras = []
    hover_dims = config.get("hover_dims") or [config.get("hover_dim1"), config.get("hover_dim2")]
    for col in hover_dims:
        if col in schema and col not in selected_cols and col != value_col:
            extras.append((col, "first", str(col)))
    for key in ("hover_val1", "hover_val2"):
        col = config.get(key)
        if col not in schema:
            continue
        agg = str(config.get(f"{key}_agg") or "sum").strip().lower()
        agg = {"avg": "mean", "average": "mean"}.get(agg, agg)
        if agg not in {"sum", "mean", "median", "count", "min", "max"}:
            agg = "sum"
        if not schema[col].is_numeric():
            agg = "count"
        extras.append((col, agg, f"{agg.upper()}({col})"))
    for col in (value_col, color_col, config.get("size_col"), *(x[0] for x in extras)):
        if col in schema and col not in selected_cols:
            selected_cols.append(col)
    if not selected_cols:
        return None

    frame = dataset.frame.select(list(dict.fromkeys(selected_cols)))
    row_index = "__ly_map_row"
    while row_index in selected_cols:
        row_index = "_" + row_index
    coord_diag: dict[str, Any] = {}
    if lat in schema and lon in schema:
        lat_expr = parse_coordinate_expr(lat, schema.get(lat))
        lon_expr = parse_coordinate_expr(lon, schema.get(lon))
        try:
            coord_diag = compute_coordinate_diagnostics(frame, lat_expr, lon_expr)
        except Exception:
            coord_diag = {}
        # Preserve valid zero coordinates including (0, 0) -- never reject on zero equality.
        frame = frame.with_columns(
            lat_expr.alias("__ly_lat"),
            lon_expr.alias("__ly_lon"),
        ).filter(pl.col("__ly_lat").is_finite() & pl.col("__ly_lon").is_finite()
                 & pl.col("__ly_lat").is_between(-90.0, 90.0)
                 & pl.col("__ly_lon").is_between(-180.0, 180.0))
        if coord_diag.get("valid_rows", 1) == 0 and coord_diag.get("total_rows", 0) > 0:
            msg = (
                f"Coordinates in {lat}/{lon} appear swapped ({coord_diag['swapped_candidate_rows']:,} "
                f"rows have {lat} outside [-90, 90] and {lon} inside [-90, 90]). "
                "Enable Swap Lat/Lon to plot them."
                if coord_diag.get("swap_likely") else
                f"All {coord_diag['total_rows']:,} rows in {lat}/{lon} have null, "
                f"unparseable, or out-of-range coordinates."
            )
            return make_chart_model(
                uid=str(uuid.uuid4()), chart_type="map_plot",
                title=f"Map: {lat} / {lon}",
                data={"dimensions": [lat, lon], "map": {"diagnostics": coord_diag}, "series": []},
                recipe={"version": 1, "chart_type": "map_plot", "config": config,
                        "layout": layout, "typography": typography},
                display={"empty_message": msg,
                         "text_color": typography.get("axis_tick_color", "auto"),
                         "title_size": typography.get("header_size", 20),
                         "legend": {"show": False},
                         "map_diagnostics_notice": msg},
                source={"engine": "polars", "revision": dataset.revision},
            )
    else:
        lookup_lf = pl.LazyFrame(place_resolved_rows)
        cast_cols = [pl.col(c).cast(pl.String).alias(c) for c in place_join_cols]
        frame = (
            frame.with_columns(cast_cols)
            .join(lookup_lf, on=place_join_cols, how="left")
            .filter(pl.col("__ly_lat").is_not_null() & pl.col("__ly_lon").is_not_null())
        )

    # If a place column and any measure are present, aggregate one marker per
    # place. The measure is the Value column, or the Colour column when it is
    # numeric -- is_fraud being the canonical case. Per-place aggregation is
    # what "fraud sum in US cities" means; a 45x45 density grid can only ever
    # answer "how many points landed in a cell".
    colour_is_numeric = False
    try:
        _cdtype = schema.get(color_col) if color_col else None
        colour_is_numeric = bool(_cdtype is not None and
                                 (_cdtype.is_numeric() or _cdtype == pl.Boolean))
    except Exception:
        colour_is_numeric = False
    metric_col = value_col or (color_col if colour_is_numeric else None)
    # An unset aggregate over a BINARY column means "how many", not "what
    # fraction" -- AVG(is_fraud) is 0.006 for the fraud dataset, a number the
    # user never sees anywhere and cannot interpret. A flag counts.
    _metric_dtype = schema.get(metric_col) if metric_col else None
    _metric_is_flag = False
    try:
        _metric_is_flag = bool(
            _metric_dtype == pl.Boolean or
            (_metric_dtype is not None and _metric_dtype.is_integer() and
             metric_col in schema and
             _map_binary_flag(frame, metric_col)))
    except Exception:
        _metric_is_flag = False
    # A flag's "how many" is the count of its POSITIVE rows. The shipped
    # fraud data encodes fraud as 1 and everything else as -1, so a plain SUM
    # gave "New York: -1184 frauds" -- a negative count, which is not a number
    # the user can act on and is why the map looked wrong even when the colour
    # column was right.
    _metric_positive = 1
    if _metric_is_flag and metric_col:
        try:
            _pos = (frame.select(pl.col(metric_col).drop_nulls().unique().sort())
                    .limit(8).collect().to_series().to_list())
            _ints = sorted({int(v) for v in _pos if v is not None})
            _metric_positive = _ints[-1] if _ints else 1
        except Exception:
            _metric_positive = 1
    _default_agg = "sum" if _metric_is_flag else "mean"
    agg_normalized = str(config.get("agg_func") or _default_agg).strip().lower()
    agg_normalized = {"avg": "mean", "average": "mean"}.get(agg_normalized,
                                                           agg_normalized)
    if agg_normalized not in {"sum", "mean", "median", "count", "min", "max"}:
        agg_normalized = "mean"
    agg_label = {"mean": "AVG", "sum": "SUM", "median": "MEDIAN",
                 "count": "COUNT", "min": "MIN", "max": "MAX"}.get(
                     agg_normalized, agg_normalized.upper())
    # PER-POINT vs PER-LOCATION is the crux of the map's colour semantics.
    #
    # Collapsing rows into one marker per city is right when the user asked
    # for a MEASURE ("fraud SUM by city"), but it silently deletes the data
    # when they asked to see a COLUMN ("colour the map by amt"): 3,000 rows in
    # New York became ONE marker carrying AVG(amt), and every row-level value
    # the user wanted to look at was gone. Worse, a value-less column (is_fraud)
    # then came out as AVG(is_fraud) = 0.0 -- a number that exists nowhere in
    # the data -- while the tooltip said "AVG(is_fraud): 1".
    #
    # So: aggregate only when a measure is actually supplied. A colour-only
    # map draws one marker per row, which is what makes "absolute per-point
    # value" true. Marker opacity is lowered for that case further down.
    color_only_mode = bool(location and color_col and not value_col)
    _colour_continuous = False
    _colour_is_flag = False
    try:
        _colour_dtype = schema.get(color_col) if color_col else None
        _colour_continuous = bool(_colour_dtype is not None
                                  and _colour_dtype.is_numeric()
                                  and _colour_dtype != pl.Boolean)
        _colour_is_flag = bool(
            color_col is not None and (
                _colour_dtype == pl.Boolean or
                (_colour_dtype is not None and _colour_dtype.is_integer()
                 and _map_binary_flag(frame, color_col))
            )
        )
    except Exception:
        _colour_continuous = False
        _colour_is_flag = False
    geocoded_places = place_resolved_rows is not None
    _colour_is_categorical = bool(color_col and (not _colour_continuous or _colour_is_flag))
    if geocoded_places and color_only_mode and (metric_col or bool(config.get("_force_group_location"))):
        color_only_mode = False
    group_location = bool(
        location
        and (metric_col or geocoded_places)
        and not color_only_mode
        and not hexbin_mode
        and not kde_mode
        and not clustered_mode
    )
    grid_density = bool(density and not group_location and not color_only_mode and not _colour_is_categorical)
    exact_coord_scatter = bool(density and not group_location and not grid_density)
    if color_only_mode and not density:
        sampled = True

    aggregated_colour = bool(group_location and color_col == metric_col)
    absolute_colour = bool(color_col and not aggregated_colour)
    colour_drives_value = bool(group_location and colour_is_numeric
                               and color_col != metric_col
                               and _metric_is_flag)
    if colour_drives_value:
        metric_title = f"{agg_label}({color_col})"
    elif metric_col:
        metric_title = f"{agg_label}({metric_col})" if (grid_density or exact_coord_scatter or group_location) else str(metric_col)
    elif color_only_mode and color_col:
        metric_title = str(color_col)
    else:
        metric_title = "Count"

    if kde_mode:
        map_render_kind = "kde"
    elif hexbin_mode:
        map_render_kind = "hexbin"
    elif clustered_mode:
        map_render_kind = "cluster"
    else:
        map_render_kind = "density" if grid_density else "scatter"

    def _cap_scatter_frame(lf: pl.LazyFrame, cap: int, cat_col: Optional[str], *,
                           proportional: bool = False) -> tuple[pl.LazyFrame, bool, int]:
        total_n = int(lf.select(pl.len()).collect().item())
        if total_n <= cap:
            return lf, False, total_n
        if cat_col and _colour_is_categorical:
            try:
                counts_df = lf.group_by(cat_col).agg(pl.len().alias("__n")).collect()
                if 1 <= counts_df.height <= 25:
                    pairs = sorted(
                        [(row[cat_col], int(row["__n"])) for row in counts_df.to_dicts()],
                        key=lambda kv: kv[1],
                    )
                    rem_cap = cap
                    rem_groups = len(pairs)
                    stride_map: dict[str, int] = {}
                    for k_val, cnt in pairs:
                        if proportional:
                            # Preserve real class proportions (e.g. 99.4% vs 0.6%)
                            # while guaranteeing >= 1 representative point per rare class.
                            share = min(cnt, max(1, int(round(cap * (cnt / max(1, total_n))))))
                        else:
                            share = max(1, rem_cap // max(1, rem_groups))
                        if cnt <= share:
                            stride_map[str(k_val)] = 1
                            rem_cap = max(0, rem_cap - cnt)
                        else:
                            stride_map[str(k_val)] = max(1, (cnt + share - 1) // share)
                            rem_cap = max(0, rem_cap - share)
                        rem_groups -= 1
                    strat = (
                        lf.with_columns(
                            pl.int_range(pl.len()).over(cat_col).alias("__grp_idx"),
                            pl.col(cat_col).cast(pl.String).replace_strict(
                                stride_map, default=max(1, total_n // cap), return_dtype=pl.Int64
                            ).alias("__grp_stride"),
                        )
                        .filter((pl.col("__grp_idx") % pl.col("__grp_stride")) == 0)
                        .limit(cap)
                        .drop(["__grp_idx", "__grp_stride"])
                    )
                    return strat, True, total_n
            except Exception:
                pass
        stride = max((total_n + cap - 1) // cap, 1)
        return (
            lf.with_row_index(row_index).filter((pl.col(row_index) % stride) == 0).limit(cap),
            True,
            total_n,
        )

    effective_sampled = False
    if sampled and not group_location:
        if coord_diag.get("valid_rows") is not None:
            input_count = int(coord_diag["valid_rows"])
        else:
            input_count = int(frame.select(pl.len()).collect().item())
    group_by_cols: list[str] = [location] if group_location else []
    if group_location:
        if color_col and _colour_is_categorical and color_col != location:
            # Categorical/flag Colour (e.g., is_fraud = 0/1) splits each place
            # by category instead of flattening rows via MAX(is_fraud) / AVG(is_fraud).
            group_by_cols.append(color_col)
        agg = agg_normalized
        if not metric_col:
            _metric_expr = pl.len().cast(pl.Float64)
        elif _metric_is_flag and agg == "sum":
            # COUNT of positive flag rows, never a signed sum of sentinels.
            if _metric_dtype == pl.Boolean:
                _metric_expr = pl.col(metric_col).cast(pl.Int8, strict=False).eq(1).sum()
            else:
                _metric_expr = (pl.col(metric_col) == _metric_positive).sum()
        else:
            _metric_expr = _map_agg_expr(metric_col, agg, schema)
        group_aggs = [
            pl.col("__ly_lon").first(), pl.col("__ly_lat").first(),
            _metric_expr.alias("__ly_metric"),
            pl.len().alias("__ly_count"),
        ]
        if color_col:
            color_dtype = schema.get(color_col)
            color_is_bool = False
            color_is_numeric = False
            try:
                color_is_bool = bool(color_dtype is not None and color_dtype == pl.Boolean)
                color_is_numeric = bool(color_dtype is not None and
                                        color_dtype.is_numeric() and
                                        color_dtype != pl.Boolean)
            except Exception:
                color_is_numeric = False
            if _colour_is_categorical and color_col != location:
                group_aggs.append(pl.col(color_col).drop_nulls().cast(pl.String)
                                  .first().alias("__ly_color_label"))
            elif color_is_bool:
                group_aggs.append(pl.col(color_col).drop_nulls().cast(pl.String)
                                  .first().alias("__ly_color"))
            elif color_is_numeric:
                _flag_colour = False
                try:
                    _flag_colour = bool(
                        color_dtype.is_integer() and _map_binary_flag(frame, color_col))
                except Exception:
                    _flag_colour = False
                if _flag_colour and agg == "sum":
                    _colour_pos = 1
                    try:
                        _cpos = (frame.select(pl.col(color_col).drop_nulls().unique().sort())
                                 .limit(8).collect().to_series().to_list())
                        _cints = sorted({int(v) for v in _cpos if v is not None})
                        _colour_pos = _cints[-1] if _cints else 1
                    except Exception:
                        _colour_pos = 1
                    _colour_expr = (pl.col(color_col) == _colour_pos).sum()
                else:
                    _colour_expr = _map_agg_expr(color_col, agg, schema)
                group_aggs.append(_colour_expr.alias("__ly_color"))
            else:
                group_aggs.append(pl.col(color_col).drop_nulls().first()
                                  .alias("__ly_color"))
        if config.get("size_col") in schema and config.get("size_col") != value_col:
            group_aggs.append(_map_agg_expr(config["size_col"], agg, schema).alias("__ly_size"))
        for i, (column, fn, _label) in enumerate(extras):
            group_aggs.append(
                pl.col(column).drop_nulls().first().alias(f"__ly_extra_{i}")
                if fn == "first" else
                _map_agg_expr(column, fn, schema).alias(f"__ly_extra_{i}"))
        frame = frame.group_by(group_by_cols).agg(group_aggs)
        lat, lon = "__ly_lat", "__ly_lon"
    elif hexbin_mode:
        from services.geo_engine import aggregate_hexbin_polars
        hex_deg = float(config.get("hex_radius") or 1.5)
        hex_metric_expr = _map_agg_expr(metric_col, agg_normalized, schema) if metric_col else None
        extra_aggs = []
        for idx_ex, (col_ex, fn_ex, _lbl_ex) in enumerate(extras):
            extra_aggs.append(
                pl.col(col_ex).drop_nulls().first().alias(f"__ly_extra_{idx_ex}")
                if fn_ex == "first" else
                _map_agg_expr(col_ex, fn_ex, schema).alias(f"__ly_extra_{idx_ex}")
            )
        hex_bins = aggregate_hexbin_polars(frame, hex_metric_expr, hex_deg=hex_deg, extra_aggs=extra_aggs)
        hex_pts = []
        hex_vals = []
        for hb in hex_bins:
            det = {"Rows in hex": hb["count"]}
            for idx_ex, (_c, _f, lbl_ex) in enumerate(extras):
                det[lbl_ex] = _json_scalar(hb["row"].get(f"__ly_extra_{idx_ex}"))
            hex_pts.append({
                "name": f"Hex ({hb['lat']:.2f}, {hb['lon']:.2f})",
                "value": [hb["lon"], hb["lat"], hb["value"]],
                "ring": hb["ring"],
                "details": det,
            })
            hex_vals.append(hb["value"])
        if not hex_pts:
            return None
        series = [{"id": "hexbin", "name": metric_title, "type": "hexbin", "values": hex_pts}]
        hex_rows = [{"__ly_lon": p["value"][0], "__ly_lat": p["value"][1], "__ly_count": p["details"]["Rows in hex"]} for p in hex_pts]
        numeric_values = hex_vals
        categorical = False
    elif exact_coord_scatter:
        # Collapse exact duplicate (lat, lon[, categorical colour]) points in Polars
        # so 100% of rows and rare category markers (e.g. fraud points at city coords)
        # survive without dropping 99% to naive striding, while applying Aggregation to Size/Value.
        input_count = int(coord_diag.get("valid_rows") or frame.select(pl.len()).collect().item())
        coord_keys = ["__ly_lat", "__ly_lon"] + ([color_col] if (color_col and _colour_is_categorical) else [])
        coord_aggs = [pl.len().alias("__ly_count")]
        if location and location not in coord_keys:
            coord_aggs.append(pl.col(location).drop_nulls().first().alias(location))
        if metric_col and metric_col not in coord_keys:
            coord_aggs.append(_map_agg_expr(metric_col, agg_normalized, schema).alias("__ly_metric"))
        if color_col and color_col not in coord_keys:
            if _colour_continuous:
                coord_aggs.append(_map_agg_expr(color_col, agg_normalized, schema).alias("__ly_color"))
            else:
                coord_aggs.append(pl.col(color_col).drop_nulls().first().alias("__ly_color"))
        _coord_size = config.get("size_col")
        if _coord_size in schema and schema.get(_coord_size) != pl.Boolean and _coord_size != dataset.row_id:
            coord_aggs.append(_map_agg_expr(_coord_size, agg_normalized, schema).alias("__ly_size"))
        for i, (column, fn, _label) in enumerate(extras):
            coord_aggs.append(
                pl.col(column).drop_nulls().first().alias(f"__ly_extra_{i}")
                if fn == "first" else
                _map_agg_expr(column, fn, schema).alias(f"__ly_extra_{i}")
            )
        frame = frame.group_by(coord_keys).agg(coord_aggs)
        frame, effective_sampled, _coord_unique = _cap_scatter_frame(frame, 30000, color_col if _colour_is_categorical else None)
    elif sampled or clustered_mode or kde_mode:
        cap = 5000 if sampled else 30000
        frame, effective_sampled, input_count = _cap_scatter_frame(
            frame, cap, color_col if (_colour_is_categorical and not kde_mode) else None,
            proportional=sampled,
        )
        effective_sampled = bool(effective_sampled and sampled)
    elif grid_density:
        # A bounded 45x45 grid means all source rows contribute while the
        # resulting model remains small enough for interactive Qt WebEngine.
        density_size_col = config.get("size_col")
        if density_size_col not in schema or schema.get(density_size_col) == pl.Boolean:
            density_size_col = None
        density_metric = metric_col
        density_aggs = [pl.col("__ly_lat").mean(), pl.col("__ly_lon").mean(),
                        pl.len().alias("__ly_count")]
        if density_metric:
            density_aggs.append(
                _map_agg_expr(density_metric, agg_normalized, schema).alias("__ly_metric"))
        if density_size_col:
            density_aggs.append(
                _map_agg_expr(density_size_col, agg_normalized, schema).alias("__ly_size"))
        if color_col and color_col not in (location,):
            if _colour_continuous:
                density_aggs.append(
                    _map_agg_expr(color_col, agg_normalized, schema).alias("__ly_color"))
            else:
                density_aggs.append(pl.col(color_col).drop_nulls().first().alias("__ly_color"))
        for index, (column, operation, _label) in enumerate(extras):
            density_aggs.append(
                pl.col(column).drop_nulls().first().alias(f"__ly_extra_{index}")
                if operation == "first" else
                _map_agg_expr(column, operation, schema).alias(f"__ly_extra_{index}"))
        frame = frame.with_columns(
            (((pl.col("__ly_lat").clip(-90, 90) + 90) * (45 / 180)).floor().clip(0, 44)).alias("__ly_ybin"),
            (((pl.col("__ly_lon").clip(-180, 180) + 180) * (45 / 360)).floor().clip(0, 44)).alias("__ly_xbin"),
        ).group_by(["__ly_ybin", "__ly_xbin"]).agg(density_aggs)
    # A TWO-VALUE flag (is_fraud = 0/1 or 1/-1, a boolean) is a CATEGORY, not a
    # continuous number. Running it through a Viridis ramp gave every
    # non-fraud point the SAME deep blue -- a solid mass of blue with a few red
    # dots and a 0..1 colorbar, which reads as "no information". Two labelled
    # hues plus a legend says "fraud / not fraud" at a glance.
    # Must happen BEFORE the collect: a column added to `frame` afterwards is
    # not in `rows` and the whole thing becomes a no-op.
    flag_colour_categorical = bool(group_location and color_col and _colour_is_categorical and color_col != location)
    if (color_col is not None and not group_location and not grid_density
            and map_render_kind == "scatter"):
        try:
            _distinct = (frame.select(pl.col(color_col).drop_nulls().unique().sort())
                         .limit(8).collect().to_series().to_list())
            _isnum = False
            try:
                _dt = schema.get(color_col)
                _isnum = bool(_dt is not None and _dt.is_numeric() and _dt != pl.Boolean)
            except Exception:
                _isnum = False
            flag_colour_categorical = bool(_isnum and 1 <= len(_distinct) <= 2)
        except Exception:
            flag_colour_categorical = False
    if flag_colour_categorical:
        frame = frame.with_columns(
            pl.col(color_col).cast(pl.String).alias("__ly_color_label"))

    rows = hex_rows if hexbin_mode else frame.collect().to_dicts()
    if not rows:
        return None
    # Normalize model inputs to finite JSON numbers and a compact row schema.
    explicit_size_col = config.get("size_col")
    if explicit_size_col not in schema or schema.get(explicit_size_col) == pl.Boolean or explicit_size_col == dataset.row_id:
        explicit_size_col = None
    effective_size_by_value = bool(layout.get("size_by_value", False) or explicit_size_col is not None)
    size_legend_min_val: Optional[float] = None
    size_legend_max_val: Optional[float] = None
    size_legend_title: str = ""
    if hexbin_mode:
        pass
    elif grid_density and not group_location:
        data = []
        raw_d_sizes = []
        if explicit_size_col:
            for row in rows:
                try:
                    sv = float(row.get("__ly_size"))
                    if math.isfinite(sv):
                        raw_d_sizes.append(sv)
                except (TypeError, ValueError):
                    continue
        d_smin, d_smax = ((min(raw_d_sizes), max(raw_d_sizes)) if raw_d_sizes else (0.0, 0.0))
        if explicit_size_col and raw_d_sizes and d_smax > d_smin:
            size_legend_min_val, size_legend_max_val = float(d_smin), float(d_smax)
            size_legend_title = f"{agg_label}({explicit_size_col})" 
        d_low, d_high = float(config.get("marker_size_min", 6)), float(config.get("marker_size_max", 28))
        for row in rows:
            raw_measure = row.get("__ly_metric")
            if raw_measure is None:
                raw_measure = row.get("__ly_count", 0)
            measure = float(raw_measure)
            if math.isfinite(measure):
                details = {"Rows in cell": row.get("__ly_count")}
                if color_col and row.get("__ly_color") is not None:
                    details[color_col] = _json_scalar(row.get("__ly_color"))
                if explicit_size_col and row.get("__ly_size") is not None:
                    details[explicit_size_col] = _json_scalar(row.get("__ly_size"))
                for index, (_column, _operation, label) in enumerate(extras):
                    details[label] = _json_scalar(row.get(f"__ly_extra_{index}"))
                pt_val = [float(row["__ly_lon"]), float(row["__ly_lat"]), measure]
                if explicit_size_col and raw_d_sizes and d_smax > d_smin:
                    sv = float(row.get("__ly_size") or d_smin)
                    t = max(0.0, min(1.0, (sv - d_smin) / (d_smax - d_smin)))
                    pt_val.append(d_low + math.sqrt(t) * (d_high - d_low))
                elif explicit_size_col:
                    pt_val.append(max(d_low, 10.0))
                data.append({"name": "Density", "value": pt_val, "details": details})
        series = [{"id": "density", "name": "Density", "type": "heatmap", "values": data}]
        numeric_values = [x["value"][2] for x in data]
        categorical = False
    else:
        def _is_color_scalar(value):
            # Polars Boolean arrives as Python bool, which isinstance()s as
            # int and silently defeated both the categorical detector (every
            # boolean was skipped, leaving zero colour groups) and the numeric
            # detector. Treat bools as labels everywhere in the colour path;
            # only real int/float are continuous colour signals.
            return isinstance(value, (int, float)) and not isinstance(value, bool)

        def _schema_is_numeric(name):
            try:
                dtype = schema.get(name)
                return bool(dtype is not None and dtype.is_numeric()
                            and dtype != pl.Boolean)
            except Exception:
                return False

        color_source = "__ly_color" if (group_location and color_col) or (exact_coord_scatter and color_col and "__ly_color" in rows[0]) else color_col
        numeric_color_column = bool(color_col and _schema_is_numeric(color_col))
        if flag_colour_categorical:
            color_source = "__ly_color_label"
            numeric_color_column = False
        if color_col is not None:
            metric_key = color_source if numeric_color_column else (
                "__ly_metric" if (group_location or (exact_coord_scatter and metric_col)) else None)
        else:
            metric_key = "__ly_metric" if (group_location or (exact_coord_scatter and metric_col)) else value_col

        # Keep map_value_title aligned with whatever value metric_key actually emits
        # so the tooltip never repeats the Value column's key over Colour's number!
        if metric_key == color_source and color_col and numeric_color_column:
            if group_location:
                _is_pos_sum = bool(_colour_is_flag and agg_normalized == "sum")
                metric_title = f"Positive({color_col})" if _is_pos_sum else f"{agg_label}({color_col})"
            elif exact_coord_scatter:
                metric_title = f"{agg_label}({color_col})" if "__ly_color" in rows[0] else str(color_col)
            else:
                metric_title = str(color_col)
        elif metric_key == "__ly_metric" and metric_col:
            metric_title = f"{agg_label}({metric_col})"
        elif metric_key and metric_key == value_col:
            metric_title = str(value_col)

        categories = []
        for row in rows:
            candidate = row.get(color_source) if color_source else None
            if candidate is not None and not _is_color_scalar(candidate):
                label = str(candidate)
                if label not in categories:
                    categories.append(label)
        categorical = bool(color_col and categories and len(categories) <= 25)
        requested_size = config.get("size_col")
        if bool(layout.get("size_by_value")) and group_location:
            size_col = "__ly_metric"
        else:
            if not requested_size and bool(layout.get("size_by_value")):
                requested_size = value_col
            size_col = requested_size if requested_size in schema else None
        numeric_values, series = [], []
        groups = categories if categorical else [None]
        has_ly_size = bool(rows and "__ly_size" in rows[0])
        size_key = ("__ly_size" if has_ly_size and size_col else
                    ("__ly_metric" if (group_location or exact_coord_scatter) and size_col and size_col == metric_col and metric_col else size_col))
        raw_sizes = []
        if size_key:
            for row in rows:
                try:
                    raw_sizes.append(float(row.get(size_key)))
                except (TypeError, ValueError):
                    continue
        raw_sizes = [value for value in raw_sizes if math.isfinite(value)]
        size_low = float(config.get("marker_size_min", 4))
        size_high = float(config.get("marker_size_max", 22))
        size_min_raw, size_max_raw = ((min(raw_sizes), max(raw_sizes))
                                      if raw_sizes else (0.0, 0.0))
        if raw_sizes and size_max_raw > size_min_raw:
            size_legend_min_val, size_legend_max_val = float(size_min_raw), float(size_max_raw)
            if explicit_size_col:
                size_legend_title = (
                    f"{agg_label}({explicit_size_col})"
                    if (group_location or exact_coord_scatter)
                    else str(explicit_size_col)
                )
            elif size_key == "__ly_metric" and metric_col:
                size_legend_title = f"{agg_label}({metric_col})"
            elif size_col:
                size_legend_title = str(size_col)
        # Precompute total row count per shared coordinate/location so tooltips
        # can surface both record count and location share (%) for co-located categories.
        loc_totals: dict[Any, int] = {}
        if group_location or exact_coord_scatter:
            for _r in rows:
                _rcnt = _r.get("__ly_count")
                if _rcnt is None:
                    continue
                try:
                    _rcnt_i = int(_rcnt)
                except (TypeError, ValueError):
                    continue
                if group_location and location:
                    _lk: Any = str(_r.get(location) or "")
                else:
                    try:
                        _lk = (
                            round(float(_r.get("__ly_lon", 0.0)), 5),
                            round(float(_r.get("__ly_lat", 0.0)), 5),
                        )
                    except (TypeError, ValueError):
                        continue
                loc_totals[_lk] = loc_totals.get(_lk, 0) + _rcnt_i
        # Category colours come from a QUALITATIVE palette. Slicing a
        # continuous Viridis ramp gave "fraud" and "not fraud" two shades of
        # the same blue, which is why a categorical map looked like one flat
        # colour with no readable legend. Continuous ramps stay for the
        # colorbar; discrete categories get distinct hues.
        palette_name = str(layout.get("heatmap_colorscale") or config.get("choropleth_colorscale") or "").strip()
        if categorical:
            if palette_name:
                # Honour the chosen Colorscale (e.g. YlOrRd, Plasma, Viridis, Blues)
                # for binary 0/1 and categorical map markers.
                palette = _sample_colorscale_stops(
                    palette_name,
                    max(2, len(groups)),
                    invert=bool(config.get("invert_colorscale")),
                )
            else:
                _palettes = {}
                try:
                    from modules.charts import PALETTES as _palettes
                except Exception:
                    _palettes = {}
                _wanted = str(layout.get("palette") or config.get("palette") or "")
                _fallback = next((k for k in _palettes if "vibrant" in k.lower()), "")
                palette = _palette(_wanted or _fallback or "Default Blue-Purple")
                if config.get("invert_colorscale"):
                    palette.reverse()
        else:
            palette = _heatmap_palette(palette_name or "Viridis", diverging=(palette_name or "").lower() in {"rdbu", "rdylgn"})
            if config.get("invert_colorscale"):
                palette.reverse()
        for group_index, group_name in enumerate(groups):
            values = []
            for row in rows:
                label = str(row.get(color_source)) if color_source and row.get(color_source) is not None else None
                if categorical and label != group_name:
                    continue
                try:
                    longitude, latitude = float(row.get("__ly_lon", row.get(lon) if lon in schema else None)), float(row.get("__ly_lat", row.get(lat) if lat in schema else None))
                except (TypeError, ValueError):
                    continue
                metric = row.get(metric_key) if metric_key else None
                numeric_color = (float(metric) if metric is not None and
                                 _is_color_scalar(metric) else None)
                if numeric_color is not None and math.isfinite(numeric_color):
                    numeric_values.append(numeric_color)
                size_value = row.get(size_key) if size_key else None
                try:
                    size_value = float(size_value) if size_value is not None else 1.0
                except (TypeError, ValueError):
                    size_value = 1.0
                if raw_sizes and size_max_raw > size_min_raw:
                    t = max(0.0, min(1.0, (size_value - size_min_raw) / (size_max_raw - size_min_raw)))
                    size_value = size_low + math.sqrt(t) * (size_high - size_low)
                else:
                    size_value = max(size_low, 8)
                details = {}
                if (group_location or exact_coord_scatter) and metric_col and metric_key != "__ly_metric":
                    v_lbl = f"{agg_label}({metric_col})"
                    if v_lbl != metric_title and row.get("__ly_metric") is not None:
                        details[v_lbl] = _json_scalar(row.get("__ly_metric"))
                if (color_only_mode or exact_coord_scatter or flag_colour_categorical) and color_col:
                    raw_col_val = row.get(color_source if flag_colour_categorical else (color_col if not (exact_coord_scatter and _colour_continuous) else color_source))
                    if raw_col_val is None:
                        raw_col_val = row.get(color_col)
                    c_lbl = str(color_col)
                    if raw_col_val is not None and c_lbl != metric_title and c_lbl not in details:
                        details[c_lbl] = _json_scalar(raw_col_val)
                if explicit_size_col and size_key:
                    sz_raw = row.get(size_key)
                    if sz_raw is not None:
                        sz_lbl = (f"{agg_label}({explicit_size_col})"
                                  if (group_location or exact_coord_scatter)
                                  else str(explicit_size_col))
                        if sz_lbl != metric_title and sz_lbl not in details:
                            details[sz_lbl] = _json_scalar(sz_raw)
                for i, (col, fn, label) in enumerate(extras):
                    ev = _json_scalar(row.get(f"__ly_extra_{i}") if (group_location or exact_coord_scatter) else row.get(col))
                    if ev is not None and label != metric_title:
                        details[label] = ev
                point_name = row.get(location) if location else None
                if point_name is None:
                    point_name = row.get(row_index)
                if point_name is None:
                    point_name = "Location"
                point = {"name": str(point_name),
                    "displayName": str(point_name),
                    "value": [longitude, latitude, numeric_color, size_value],
                    "details": details}
                if (group_location or exact_coord_scatter) and row.get("__ly_count") is not None:
                    try:
                        _pt_cnt = int(row.get("__ly_count"))
                        point["count"] = _pt_cnt
                        _pt_lk: Any = (
                            str(row.get(location) or "")
                            if (group_location and location)
                            else (round(longitude, 5), round(latitude, 5))
                        )
                        _pt_tot = loc_totals.get(_pt_lk, _pt_cnt)
                        if _pt_tot > _pt_cnt and _pt_tot > 0:
                            point["locationShare"] = round(100.0 * _pt_cnt / _pt_tot, 1)
                    except (TypeError, ValueError):
                        pass
                if categorical:
                    point["itemColor"] = palette[group_index % len(palette)]
                values.append(point)
            if values:
                series.append({"id": f"locations-{group_index}", "name": str(group_name or (color_col or "Locations")),
                    "type": "scatter", "values": values})
        # ECharts paints series in array order, so the LAST series wins the
        # overlap. Category groups arrive in first-seen data order, which means
        # a large "false"/"0" group can be emitted after a rare "true"/"1"
        # group and bury every fraud marker underneath it -- the map then shows
        # "very few red markers" even though they are all there. Order by
        # descending group size so the small, interesting category is painted
        # on top. Only positional order changes; colours stay with their own
        # category because each point carries its own itemColor.
        series.sort(key=lambda item: -len(item.get("values") or []))
        if not series:
            return None

    if not series:
        return None
    values_for_center = [r.get("__ly_lat") for r in rows if r.get("__ly_lat") is not None]
    lon_for_center = [r.get("__ly_lon") for r in rows if r.get("__ly_lon") is not None]
    center = [sum(lon_for_center) / len(lon_for_center), sum(values_for_center) / len(values_for_center)] if lon_for_center and values_for_center else [0, 0]
    scope = str(config.get("choropleth_scope") or "world").lower()
    zoom = {"world": 1, "usa": 2.5, "europe": 2.5, "asia": 1.7, "africa": 2,
            "north america": 1.8, "south america": 2}.get(scope, 1)
    scope_centers = {"usa": [-98, 39], "europe": [15, 52], "asia": [95, 34],
                     "africa": [20, 0], "north america": [-100, 42],
                     "south america": [-60, -15]}
    map_frame_span = None
    if scope != "world":
        center = scope_centers.get(scope, center)
        map_frame_span = {"usa": 59.0, "europe": 40.0, "asia": 115.0,
                          "africa": 66.0, "north america": 78.0,
                          "south america": 60.0}.get(scope)
    elif values_for_center and lon_for_center:
        # Frame the actual data, not the mean of it: a bbox centre with a zoom
        # that fills the card width. The old mean-centre + 90/span heuristic
        # opened country-specific datasets at world scale ("map shows up
        # zoomed out ... data is US"). The latitude span is stretched for the
        # Mercator/Natural Earth y-factor so wide-country datasets still fit,
        # and the zoom is capped so a single-city dataset doesn't max out.
        lon_lo, lon_hi = min(lon_for_center), max(lon_for_center)
        lat_lo, lat_hi = min(values_for_center), max(values_for_center)
        center = [(lon_lo + lon_hi) / 2, (lat_lo + lat_hi) / 2]
        span = max(lon_hi - lon_lo, (lat_hi - lat_lo) * 1.35, 7.5)
        zoom = max(1.5, min(12.0, 240.0 / span))
        map_frame_span = float(span)
    min_value = min(numeric_values) if numeric_values else 0
    max_value = max(numeric_values) if numeric_values else 1
    # A constant colour measure is a DEGENERATE ramp, not a 0..1 one. Inflating
    # the max to min + 1 put a lone value (every city at AVG(is_fraud) = 0)
    # near the bottom of a 0..1 bar and left the other 90% of the gradient
    # empty -- which reads as "colour is broken" instead of "this column has no
    # variation". Keep the ramp centred on the real value so the bar says that.
    colour_is_constant = bool(numeric_values) and min_value == max_value
    # Fit the ramp robustly. `numeric_values` is the per-point colour measure,
    # which is what the ramp actually has to spread across.
    color_min_value, color_max_value = _robust_colour_bounds(numeric_values)
    outlier_points = sum(1 for value in numeric_values
                         if value > color_max_value) if numeric_values else 0
    if min_value == max_value:
        span = abs(min_value) if min_value else 1.0
        min_value = min_value - span * 0.5
        max_value = max_value + span * 0.5
        if min_value == max_value:
            max_value = min_value + 1
    if kde_mode:
        map_point_mode_label = "kde"
    elif hexbin_mode:
        map_point_mode_label = "hexbin"
    elif clustered_mode:
        map_point_mode_label = "cluster"
    elif color_only_mode:
        map_point_mode_label = "row"
    elif group_location:
        map_point_mode_label = "location"
    else:
        map_point_mode_label = "density"

    classification = str(config.get("classification") or "linear").strip().lower()
    cls_classes = max(2, min(9, int(config.get("classification_classes") or 5)))
    heatmap_breaks = []
    if classification != "linear" and numeric_values and not categorical:
        from services.geo_engine import classify_values
        heatmap_breaks = classify_values(numeric_values, classification, cls_classes)

    display = {
        "title_size": int(typography.get("header_size", 20)),
        "text_color": str(typography.get("axis_tick_color", "auto")),
        "chart_background": "transparent",
        "legend": {
            "show": bool(layout.get("show_legend", True)) if categorical else False,
            "position": str(layout.get("legend_position") or "bottom left").lower(),
            "layout": str(layout.get("legend_orientation") or "auto").lower(),
            "font_size": int(typography.get("legend_item_size", 10)),
        },
        "map_asset": map_asset, "map_id": map_id, "map_center": center,
        "map_zoom": zoom, "map_frame_span": map_frame_span,
        "map_projection": str(config.get("choropleth_projection") or "natural earth"),
        "map_scope": scope, "map_borders": bool(config.get("show_borders", True)),
        "map_basemap": "satellite" if "satellite" in str(config.get("map_style", "")).lower() else "boundaries",
        "map_theme": "dark" if "dark" in str(config.get("map_style", "")).lower() else "light",
        "map_land_color": "#1e293b" if "dark" in str(config.get("map_style", "")).lower() else "#e8edf4",
        "map_border_color": "#64748b" if "dark" in str(config.get("map_style", "")).lower() else "#9aa8ba",
        "map_mode": map_render_kind, "map_sampled": effective_sampled,
        "map_cluster_radius": int(config.get("cluster_radius") or 42),
        "map_kde_radius": int(config.get("kde_radius") or 24),
        "map_hex_radius": float(config.get("hex_radius") or 1.5),
        "heatmap_breaks": heatmap_breaks,
        "heatmap_classification": classification,
        "map_unresolved": unresolved_names,
        # NOTE: `density` stays True for the grid aggregation path only; a
        # grouped location map (rendered as geo scatter) must still be able
        # to drive the colorbar, so gate on the effective render kind.
        # A CATEGORICAL colour (a boolean/string "is_fraud", a region, a
        # channel) is drawn by the legend and painted through each point's own
        # itemColor. Reporting it as a numeric colour made the adapter bind a
        # continuous visualMap over the same points: the gradient overrode the
        # category colours AND the colorbar range came from the aggregated
        # measure, so the map showed a colourbar with no legend, no visible
        # categories and one flat blue instead of the palette. The two are
        # mutually exclusive -- pick the categorical route and drop the bar.
        "map_colour_constant": colour_is_constant,
        # A flat map is almost always a DATA result, not a rendering fault:
        # the chosen colour column has a single distinct value, so every
        # marker is identical. Say that on the card instead of leaving the
        # user to conclude the chart is broken.
        "map_colour_notice": (
            f"\u201c{color_col}\u201d has one value"
            f" ({_json_scalar(numeric_values[0]) if numeric_values else 0}) "
            f"across all {len(rows):,} grouped points \u2014 colour cannot "
            f"separate them. Pick a colour column with more than one value."
            if colour_is_constant and color_col else ""),
        "map_numeric_color": bool(numeric_values and not categorical
                                  and map_render_kind not in {"density", "kde", "hexbin"}),
        "map_point_count": int(input_count if (effective_sampled or exact_coord_scatter) else
                                (sum(int(r.get("__ly_count") or 0) for r in rows)
                                 if (grid_density or hexbin_mode or group_location) else len(rows))),
        "map_value_title": metric_title,
        # Say out loud which of the two colour semantics this map is using,
        # so the card, the tooltip and any legend agree instead of each
        # inventing its own reading of the same number.
        "map_colour_absolute": bool(absolute_colour),
        "map_point_mode": map_point_mode_label,
        # A per-ROW scatter stacks thousands of markers on one city; at the
        # default 0.82 opacity that is a solid blob where density cannot be
        # seen. Grouped (one marker per place) keeps the user's setting.
        "map_marker_opacity": (float(config.get("marker_opacity", 0.82))
                               if not color_only_mode else
                               float(config.get("marker_opacity", 0.45)) * 0.5),
        "map_marker_min": int(config.get("marker_size_min", 4)), "map_marker_max": int(config.get("marker_size_max", 22)),
        "map_marker_size": int(layout.get("marker_size", 6)),
        "map_size_by_value": effective_size_by_value,
        "map_size_title": size_legend_title,
        "map_size_min_val": size_legend_min_val,
        "map_size_max_val": size_legend_max_val,
        "map_notice": (
            f"Proportional sample: {sum(len(s.get('values') or []) for s in series):,} of {input_count:,} rows"
            if (effective_sampled and input_count) else
            (f"Grouped {input_count:,} rows into {len(rows):,} markers"
             if (exact_coord_scatter and input_count and input_count > len(rows)) else "")
        ),
        "map_diagnostics_notice": (
            f"Possible swapped lat/lon ({coord_diag['swapped_candidate_rows']:,} rows)"
            if coord_diag.get("swap_likely") else
            (f"{coord_diag['excluded_rows']:,} of {coord_diag['total_rows']:,} invalid rows excluded "
             f"({coord_diag['excluded_pct']}%)"
             if coord_diag.get("excluded_rows", 0) > 0 else
             (f"{len(unresolved_names):,} unmatched {location} value(s)"
              if unresolved_names else ""))
        ),
        "heatmap_min": min_value, "heatmap_max": max_value,
        # The domain the RAMP is fitted to (may be tighter than min..max so a
        # single outlier cannot flatten every other marker), plus the true
        # extremes so the tooltip and caption can still quote them.
        "heatmap_color_min": color_min_value,
        "heatmap_color_max": color_max_value,
        "heatmap_outliers": int(outlier_points),
        "heatmap_colors": _heatmap_palette(str(layout.get("heatmap_colorscale") or config.get("choropleth_colorscale") or "Viridis"), diverging=False),
        "show_colorbar": bool(layout.get("show_colorbar",
                                        bool(numeric_values) and not categorical)),
        "colorbar_title": str(layout.get("colorbar_title") or color_col or value_col or "Count"),
        "colorbar_title_size": int(layout.get("colorbar_title_size", 11)),
        "colorbar_title_color": str(layout.get("colorbar_title_color", "auto")),
        "colorbar_tick_size": int(layout.get("colorbar_tick_size", 10)),
        "colorbar_tick_color": str(layout.get("colorbar_tick_color", "auto")),
        "colorbar_position": str(layout.get("colorbar_position", "right")).lower(),
        "colorbar_orientation": str(layout.get("colorbar_orientation", "auto")).lower(),
        "colorbar_border": bool(layout.get("show_border", False)),
    }
    # The title used to be the placeholder-looking "Map: city" -- it named a
    # COLUMN, not the analysis, and read like a stray graphic on the card.
    # Say what the map shows instead: <measure> by <place>.
    # Avoid naming a Colour-only flag/category map as "MAX(is_fraud) by city":
    # when Value is empty and Colour is categorical/flag, name after Size or Place/Colour.
    title_measure = metric_title
    if not value_col and _colour_is_categorical:
        if explicit_size_col:
            title_measure = f"{agg_label}({explicit_size_col})"
        elif color_col:
            title_measure = str(color_col)
    if location:
        default_title = f"{title_measure} by {location}" if (value_col or explicit_size_col or not color_col) else f"{location} by {title_measure}"
    elif lat in schema and lon in schema:
        default_title = f"{title_measure} by {lat} / {lon}"
    else:
        default_title = f"{metric_title} by location"
    if unresolved_names:
        default_title += f" · {len(unresolved_names):,} unmatched"
    if effective_sampled:
        default_title += f" of {input_count:,} valid rows"
    title = str(layout.get("title") or default_title)
    if coord_diag and coord_diag.get("excluded_rows", 0) > 0:
        diag_summary = dict(coord_diag)
    elif coord_diag:
        diag_summary = dict(coord_diag)
    else:
        diag_summary = {
            "total_rows": len(rows),
            "valid_rows": len(rows),
            "excluded_rows": 0,
            "excluded_pct": 0.0,
            "unmatched_keys": len(unresolved_names),
        }
    if effective_sampled:
        diag_summary["sampled"] = True
        diag_summary["sample_size"] = sum(len(s.get("values") or []) for s in series)
        diag_summary["sampling_method"] = "deterministic_stride"
    map_meta = {"id": map_id, "asset": map_asset, "mode": map_render_kind,
                "diagnostics": diag_summary}
    if point_lookup:
        map_meta["center_map"] = {
            str(k): [float(pt[0]), float(pt[1])]
            for k, pt in point_lookup.items()
            if pt is not None and len(pt) >= 2
        }
    return make_chart_model(uid=str(uuid.uuid4()), chart_type="map_plot", title=title,
        data={"dimensions": [lat or location, lon or "location"],
              "map": map_meta,
              "series": series},
        recipe={"version": 1, "chart_type": "map_plot", "config": config,
                "layout": layout, "typography": typography}, display=display,
        source={"engine": "polars", "revision": dataset.revision,
                "boundary_dataset": "Natural Earth", "boundary_version": lookup["version"]})


def _categorical_display(layout: Optional[dict], typography: Optional[dict],
                         palette: list[str], *, theme_mode: Optional[str] = None) -> dict:
    """Perform categorical display."""
    layout, typography = dict(layout or {}), dict(typography or {})
    position = str(layout.get("legend_position", "Top Right")).lower()
    orientation = str(layout.get("legend_orientation", "Auto")).lower()
    if orientation == "auto":
        orientation = "vertical" if position.startswith(("left", "right")) else "horizontal"
    if not theme_mode:
        try:
            from desktop.theme import current_mode
            theme_mode = current_mode()
        except Exception:
            theme_mode = "light"
    return {
        "theme_mode": theme_mode,
        "title_size": typography.get("header_size", 20),
        "title_align": _header_align(typography.get("header_align", "left")),
        "title_weight": 700 if "bold" in str(typography.get("header_font_style", "")).lower() else 600,
        "text_color": typography.get("axis_tick_color", "auto"),
        "palette": palette,
        "chart_background": "transparent",
        # Charts sharing the categorical family (bars, statistical bars) DO
        # draw a legend -- per-category rows for single-series bars, one row
        # per series otherwise. The builders whose legend would be noise (time
        # series, correlation, heatmaps, plain histograms) flip "show" back
        # off explicitly; the live-edit paths keep the model's stored value.
        "legend": {"show": True, "position": position,
                   "layout": orientation, "title": layout.get("legend_title", ""),
                   "font_size": typography.get("legend_item_size", 11),
                   "title_font_size": typography.get("legend_title_size", 12),
                   "item_color": typography.get("legend_item_color", ""),
                   "title_color": typography.get("legend_title_color", ""),
                   "click": (False if str(layout.get("legend_itemclick", "toggle")).lower() in ("false", "none")
                             else ("single" if str(layout.get("legend_itemclick", "toggle")).lower() in ("toggleothers", "single")
                                   else True))},
        "labels": {"show": bool(layout.get("show_value_labels", False)),
                   "position": str(layout.get("label_position", "outside")).lower(),
                   "font_size": typography.get("value_label_size", 11),
                   "color": layout.get("value_label_color", "auto")},
        "bar_mode": str(layout.get("bar_mode", "group")).lower(),
        # Keep these renderer-neutral controls on the model in both the
        # generation and live-preview paths. The ECharts adapter translates
        # bar_gap to category spacing and line_width to lineStyle.width.
        "bar_gap": max(0.0, min(0.9, float(layout.get("bar_gap", 0.28)))),
        "line_width": max(1, min(10, int(layout.get("line_width", 2)))),
        # Grid on by default and written EXPLICITLY: an undefined display key
        # forced the renderer to fall back to the saved recipe every time.
        "show_grid": bool(layout.get("show_grid", True)),
        # Display formatting for printed numbers (K/M/B units and decimal
        # places). Copied onto the model so the adapter never has to guess,
        # and so a saved chart reopens with the format it was saved with.
        "number_format": _number_format(layout),
    }


def _number_format(layout: Optional[dict]) -> dict:
    """Normalise the Units/Decimals pair into a renderer-safe dict.

    Display only -- the underlying values are never altered. ``units`` is one
    of auto/none/thousands/millions/billions; ``decimals`` is an int 0..6 or
    the string "auto". An absent or malformed setting yields the defaults
    (auto units, auto decimals), which is the short form the charts already
    used, so old saved charts render exactly as before.
    """
    layout = dict(layout or {})
    raw = layout.get("number_format")
    if not isinstance(raw, dict):
        raw = {}
    units = str(raw.get("units") or "auto").strip().lower()
    if units not in {"auto", "none", "thousands", "millions", "billions", "trillions"}:
        units = "auto"
    decimals = raw.get("decimals")
    if decimals in (None, "", "auto"):
        decimals = "auto"
    else:
        try:
            decimals = max(0, min(6, int(decimals)))
        except (TypeError, ValueError):
            decimals = "auto"
    return {"units": units, "decimals": decimals}


def build_nightingale_rose_chart(dataset: PolarsDataset, config: dict, *,
                                roles: Optional[dict] = None,
                                layout: Optional[dict] = None,
                                typography: Optional[dict] = None,
                                uid: Optional[str] = None) -> Optional[dict]:
    """Build a polar-area rose chart from the same aggregated data as a pie.

    Validates non-negative magnitudes (radial sectors require non-negative
    values) and keeps Generate / live-edit display parity locked with
    ``donut: False`` so live editing cannot accidentally re-enable a donut hole.
    """
    config = dict(config or {})
    layout = dict(layout or {})
    typography = dict(typography or {})
    layout["donut_hole"] = 0.0
    model = build_pie_chart(dataset, config, roles=roles, layout=layout,
                            typography=typography, uid=uid)
    if not model:
        return None
    raw_vals = ((model.get("data") or {}).get("series") or [{}])[0].get("values") or []
    neg_count = sum(1 for _k, v in raw_vals if v is not None and float(v) < 0.0)
    pos_sum = sum(float(v) for _k, v in raw_vals if v is not None and float(v) > 0.0)
    if neg_count > 0 or pos_sum <= 0.0:
        msg = (
            f"Nightingale Rose requires non-negative values (found {neg_count} negative "
            f"category total(s)). Use Categorical Bar or Waterfall for signed values."
            if neg_count > 0 else
            "Nightingale Rose requires at least one positive value (all totals are zero)."
        )
        return make_chart_model(
            uid=uid or str(uuid.uuid4()),
            chart_type="nightingale_rose",
            title=str(layout.get("title") or model.get("title") or "Nightingale Rose"),
            data={"dimensions": (model.get("data") or {}).get("dimensions") or [],
                  "series": [{"id": "main", "name": "value", "type": "pie", "values": []}]},
            recipe={"version": 1, "chart_type": "nightingale_rose", "config": config,
                    "layout": layout, "typography": typography},
            display={**_display(layout, typography, _palette(config.get("palette"))),
                     "donut": False, "rose_type": str(layout.get("rose_type", "area")),
                     "empty_message": msg, "legend": {"show": False}},
            source={"engine": "polars", "revision": dataset.revision},
        )
    model["chart_type"] = "nightingale_rose"
    model["title"] = str(layout.get("title") or
                         model.get("title", "Nightingale Rose"))
    model["display"] = {**dict(model.get("display") or {}),
                         "donut": False,
                         "inner_radius": 0.0,
                         "rose_type": str(layout.get("rose_type", "area")),
                         "rose_diagnostics": {"total": float(pos_sum), "categories": len(raw_vals)}}
    model["recipe"] = {**dict(model.get("recipe") or {}),
                       "chart_type": "nightingale_rose",
                       "layout": layout,
                       "typography": typography}
    return validate_chart_model(model)


def _resolve_adv_agg(dataset: PolarsDataset, config: dict, schema: dict,
                     metric: Optional[str], entity_col: Optional[str]) -> tuple[str, pl.Expr, Optional[str]]:
    """Return (normalized_op, agg_expr, error_message_if_invalid)."""
    raw_agg = str(config.get("agg") or "Sum").strip().lower()
    if raw_agg in {"row count", "row_count", "rows"}:
        return "count", pl.len().alias("__value"), None
    if raw_agg in {"distinct", "distinct count", "distinct_count", "nunique"}:
        key = entity_col if (entity_col and entity_col in schema) else metric
        if key and key in schema:
            return "nunique", pl.col(key).drop_nulls().n_unique().alias("__value"), None
        return "count", pl.len().alias("__value"), None
    op = _AGGREGATIONS.get(raw_agg, "sum")
    if metric is None:
        return "count", pl.len().alias("__value"), None
    if metric not in schema:
        return op, pl.len().alias("__value"), f"Selected metric column '{metric}' is missing from the dataset."
    dtype = schema.get(metric)
    if dtype == pl.Boolean and op in {"sum", "mean", "median"}:
        return op, pl.col(metric).cast(pl.Float64, strict=False).alias("__value").sum() if op == "sum" else _aggregate_expression(op, metric).alias("__value"), None
    try:
        is_num = bool(dtype is not None and dtype.is_numeric())
    except Exception:
        is_num = False
    if not is_num and op != "count":
        valid_n = int(dataset.frame.select(_numeric_values_expr(metric, schema).is_not_null().sum()).collect().item())
        if valid_n == 0:
            return op, pl.len().alias("__value"), (
                f"Metric '{metric}' contains no valid numeric values for {op.upper()} "
                f"(switch Value to 'Row count' or Aggregation to 'Count' / 'Distinct Count')."
            )
        val_expr = _numeric_values_expr(metric, schema)
        mapping = {"sum": val_expr.sum(), "mean": val_expr.mean(), "median": val_expr.median(),
                   "min": val_expr.min(), "max": val_expr.max(), "count": val_expr.count()}
        return op, mapping[op].alias("__value"), None
    return op, _aggregate_expression(op, metric).alias("__value"), None


def build_advanced_chart(dataset: PolarsDataset, config: dict, *,
                         roles: Optional[dict] = None,
                         layout: Optional[dict] = None,
                         typography: Optional[dict] = None,
                         uid: Optional[str] = None) -> Optional[dict]:
    """Build enterprise-grade Sankey, Sunburst, Calendar, Waterfall, or Funnel ChartModels.

    All grouping, ordering, conversion math, subtotal steps, and diagnostics are
    computed in Polars; only bounded JSON-safe semantic structures leave Python.
    """
    config, layout, typography = dict(config or {}), dict(layout or {}), dict(typography or {})
    kind = str(config.get("chart_type") or "").strip()
    schema = dataset.schema
    roles = roles or dataset.roles()
    metric = config.get("value_col") or config.get("y")
    if metric in ("", "None", "Row count") or metric not in schema or metric == dataset.row_id:
        metric = None
    entity_col = config.get("entity_col")
    if entity_col in ("", "None") or entity_col not in schema or entity_col == dataset.row_id:
        entity_col = None

    operation, metric_agg_expr, agg_err = _resolve_adv_agg(dataset, config, schema, metric, entity_col)
    palette = _palette(layout.get("palette") or config.get("palette"))
    chart_uid = uid or str(uuid.uuid4())
    num_fmt = _number_format(layout)

    def _empty_adv(title_text: str, msg: str, dims: list) -> dict:
        disp = {**_display(layout, typography, palette),
                "empty_message": msg, "legend": {"show": False}}
        return make_chart_model(
            uid=chart_uid, chart_type=kind, title=str(layout.get("title") or title_text),
            data={"dimensions": dims, "series": []},
            recipe={"version": 1, "chart_type": kind, "config": config,
                    "layout": layout, "typography": typography},
            display=disp,
            source={"engine": "polars", "revision": dataset.revision},
        )

    if agg_err:
        return _empty_adv(kind.replace("_", " ").title(), agg_err, [])

    agg_lbl = {"sum": "Sum", "mean": "Avg", "median": "Median",
               "min": "Min", "max": "Max", "count": "Count",
               "nunique": "Distinct"}.get(operation, operation.upper())
    metric_name = f"{agg_lbl}({entity_col or metric or 'Rows'})"

    if kind == "sankey":
        dimensions = list(roles.get("categorical", []))
        source = config.get("source_col") or (dimensions[0] if dimensions else None)
        target = config.get("target_col") or (dimensions[1] if len(dimensions) > 1 else None)
        if source not in schema or target not in schema:
            return _empty_adv("Sankey Diagram", "Select distinct Source and Target columns.", [])
        if source == target:
            return _empty_adv(f"{source} → {target}",
                              f"Source and Target cannot be the same column ('{source}').", [source])
        stage_cols = [source, target]
        for extra_k in ("stage3_col", "stage4_col"):
            sc = config.get(extra_k)
            if sc in schema and sc != dataset.row_id and sc not in stage_cols:
                stage_cols.append(sc)
        multi_stage = len(stage_cols) > 2

        total_rows = int(dataset.frame.select(pl.len()).collect().item())
        null_rows = 0
        self_loops = 0
        neg_weights = 0
        cycle_edges = 0
        raw_links = []
        seen_cols = stage_cols + ([metric] if metric else []) + ([entity_col] if entity_col and entity_col not in stage_cols else [])
        base_lf = dataset.frame.select(list(dict.fromkeys(seen_cols)))

        for si in range(len(stage_cols) - 1):
            c_a, c_b = stage_cols[si], stage_cols[si + 1]
            sub = base_lf.filter(pl.col(c_a).is_not_null() & pl.col(c_b).is_not_null())
            grp = sub.group_by([c_a, c_b]).agg(metric_agg_expr).collect()
            for a_raw, b_raw, v_raw in grp.iter_rows():
                sa = str(_json_scalar(a_raw))
                sb = str(_json_scalar(b_raw))
                val = float(_json_scalar(v_raw) or 0.0)
                if not sa or not sb:
                    null_rows += 1
                    continue
                if not math.isfinite(val) or val <= 0.0:
                    if val < 0.0:
                        neg_weights += 1
                    continue
                src_node = f"{si + 1}: {sa}" if multi_stage else sa
                dst_node = f"{si + 2}: {sb}" if multi_stage else sb
                if src_node == dst_node:
                    self_loops += 1
                    continue
                raw_links.append({"source": src_node, "target": dst_node, "value": val, "stage": si + 1})

        if not raw_links:
            return _empty_adv(" → ".join(stage_cols),
                              "No positive valid flows found between the selected columns.", stage_cols)

        # Deterministic sort by descending weight, then source/target tie-break
        raw_links.sort(key=lambda lk: (-lk["value"], lk["source"], lk["target"]))
        # Detect and break cycles cleanly so ECharts DAG layout never fails silently
        adj: dict[str, set[str]] = {}
        dag_links = []
        def _reaches(start: str, goal: str) -> bool:
            stack, visited = [start], set()
            while stack:
                cur = stack.pop()
                if cur == goal:
                    return True
                if cur in visited:
                    continue
                visited.add(cur)
                stack.extend(adj.get(cur, ()))
            return False

        for lk in raw_links:
            if _reaches(lk["target"], lk["source"]):
                cycle_edges += 1
                continue
            adj.setdefault(lk["source"], set()).add(lk["target"])
            dag_links.append(lk)

        try:
            raw_cap = str(config.get("top_n") or "120").strip().lower()
            max_links = None if raw_cap == "all" else max(10, min(1000, int(raw_cap)))
        except (TypeError, ValueError):
            max_links = 120

        total_flow = sum(lk["value"] for lk in dag_links)
        kept_links = dag_links[:max_links] if max_links is not None else dag_links
        dropped_links = max(0, len(dag_links) - len(kept_links))
        dropped_flow = sum(lk["value"] for lk in dag_links[len(kept_links):]) if dropped_links else 0.0
        kept_flow = sum(lk["value"] for lk in kept_links)
        names = sorted({lk["source"] for lk in kept_links} | {lk["target"] for lk in kept_links})
        diag_notes = []
        if dropped_links:
            diag_notes.append(f"Top {len(kept_links)} of {len(dag_links)} links ({dropped_links} omitted, flow={dropped_flow:,.2f})")
        if self_loops or cycle_edges:
            diag_notes.append(f"Excluded {self_loops} self-loop(s), {cycle_edges} cycle(s)")
        if neg_weights:
            diag_notes.append(f"Ignored {neg_weights} non-positive edge(s)")
        data = {
            "dimensions": stage_cols,
            "series": [],
            "sankey": {
                "nodes": [{"name": name} for name in names],
                "links": kept_links,
                "total_flow": kept_flow,
                "full_flow": total_flow,
                "diagnostics": {
                    "total_rows": total_rows,
                    "kept_links": len(kept_links),
                    "total_links": len(dag_links),
                    "dropped_links": dropped_links,
                    "dropped_flow": round(dropped_flow, 4),
                    "self_loops": self_loops,
                    "cycles_removed": cycle_edges,
                    "negative_excluded": neg_weights,
                },
            },
        }
        title = " → ".join(stage_cols)
        if dropped_links:
            title += f" (Top {len(kept_links)} links)"
        notice_str = " · ".join(diag_notes)

    elif kind == "sunburst":
        raw_paths = config.get("path_cols") or roles.get("dimensions", [])[:3]
        if isinstance(raw_paths, str):
            raw_paths = [raw_paths]
        paths = [c for c in raw_paths if c in schema and c != dataset.row_id][:5]
        if not paths:
            return _empty_adv("Sunburst Chart", "Select one or more hierarchy columns.", [])
        null_policy = str(config.get("null_policy") or "exclude").strip().lower()
        sort_pref = str(config.get("sunburst_sort") or layout.get("sunburst_sort") or "desc").strip().lower()
        try:
            raw_cap = str(config.get("top_n") or "15").strip().lower()
            max_per_level = None if raw_cap == "all" else max(3, min(100, int(raw_cap)))
        except (TypeError, ValueError):
            max_per_level = 15

        total_rows = int(dataset.frame.select(pl.len()).collect().item())
        lf = dataset.frame
        if null_policy == "unknown":
            lf = lf.with_columns([
                pl.col(c).cast(pl.String, strict=False).fill_null("Unknown").alias(c)
                for c in paths
            ])
            null_rows = 0
        else:
            valid_mask = pl.all_horizontal([pl.col(c).is_not_null() for c in paths])
            lf = lf.filter(valid_mask)
            valid_cnt = int(lf.select(pl.len()).collect().item())
            null_rows = max(0, total_rows - valid_cnt)

        # Preserve source order when sort_pref == "source"
        if sort_pref in {"source", "none"}:
            grouped_df = (
                lf.with_row_index("__src_idx")
                .group_by(paths)
                .agg([metric_agg_expr, pl.col("__src_idx").min().alias("__ord")])
                .sort("__ord")
                .collect()
            )
        else:
            grouped_df = lf.group_by(paths).agg(metric_agg_expr).collect()

        root = {"name": "All", "children": [], "_map": {}, "_order": 0}
        neg_excluded = 0
        for row_idx, row in enumerate(grouped_df.iter_rows(named=True)):
            val = float(_json_scalar(row.get("__value")) or 0.0)
            if not math.isfinite(val) or val < 0.0:
                if val < 0.0:
                    neg_excluded += 1
                continue
            node = root
            for depth, col in enumerate(paths):
                name = str(_json_scalar(row[col]) or "Unknown")
                cmap = node["_map"]
                child = cmap.get(name)
                if child is None:
                    child = {"name": name, "children": [], "_map": {}, "_order": int(row.get("__ord", row_idx))}
                    cmap[name] = child
                    node["children"].append(child)
                node = child
            node["value"] = node.get("value", 0.0) + val

        folded_branches = 0
        def finalize(node):
            nonlocal folded_branches
            node.pop("_map", None)
            node.pop("_order", None)
            children = node.get("children") or []
            if children:
                children = [finalize(c) for c in children]
                if sort_pref == "asc":
                    children.sort(key=lambda c: (float(c.get("value", 0)), str(c.get("name", ""))))
                elif sort_pref == "desc":
                    children.sort(key=lambda c: (-float(c.get("value", 0)), str(c.get("name", ""))))
                if max_per_level is not None and len(children) > max_per_level:
                    head = children[:max_per_level - 1]
                    tail = children[max_per_level - 1:]
                    other_sum = sum(float(c.get("value", 0)) for c in tail)
                    if other_sum > 0.0:
                        head.append({"name": f"Other ({len(tail)})", "value": other_sum, "_is_other": True})
                    folded_branches += len(tail)
                    children = head
                node["children"] = children
                node["value"] = sum(float(child.get("value", 0)) for child in children)
            else:
                node.pop("children", None)
            return node

        final_tree = finalize(root)
        if not final_tree.get("children") or float(final_tree.get("value", 0)) <= 0.0:
            return _empty_adv(" / ".join(paths), "No positive hierarchical totals available for Sunburst.", paths)
        diag_notes = []
        if null_rows:
            diag_notes.append(f"{null_rows:,} null-path row(s) excluded")
        if neg_excluded:
            diag_notes.append(f"{neg_excluded} negative group(s) excluded")
        if folded_branches:
            diag_notes.append(f"Folded {folded_branches} tail node(s) into Other (totals preserved)")
        data = {
            "dimensions": paths, "series": [], "tree": [final_tree],
            "sunburst_diagnostics": {
                "total_rows": total_rows, "null_rows": null_rows,
                "negative_excluded": neg_excluded, "folded_children": folded_branches,
                "root_total": float(final_tree.get("value", 0)),
            },
        }
        title = f"{metric_name}: " + " / ".join(paths)
        notice_str = " · ".join(diag_notes)

    elif kind == "calendar_heatmap":
        date_col = config.get("date_col") or next(iter(roles.get("datetime", [])), None)
        if date_col not in schema:
            return _empty_adv("Calendar Heatmap", "Select a valid Date/Datetime column.", [])
        total_rows = int(dataset.frame.select(pl.len()).collect().item())
        date_expr = _parse_dates(dataset, date_col).cast(pl.Date, strict=False).alias("__date")
        grouped = (dataset.frame.with_columns(date_expr).filter(pl.col("__date").is_not_null())
                   .group_by("__date").agg(metric_agg_expr).sort("__date").collect())
        day_map: dict[str, float] = {}
        for day, value in grouped.iter_rows():
            sv = _json_scalar(value)
            if day is not None and sv is not None and math.isfinite(float(sv)):
                day_map[str(_json_scalar(day))] = float(sv)
        if not day_map:
            return _empty_adv("Calendar Heatmap", f"No parseable calendar dates in '{date_col}'.", [date_col])

        sorted_days = sorted(day_map.keys())
        missing_policy = str(config.get("missing_policy") or "blank").strip().lower()
        values = []
        if missing_policy == "zero":
            import datetime as _dt
            d0 = _dt.date.fromisoformat(sorted_days[0])
            d1 = _dt.date.fromisoformat(sorted_days[-1])
            span_days = (d1 - d0).days
            if span_days <= 3660:
                cur = d0
                while cur <= d1:
                    ds_str = cur.isoformat()
                    values.append([ds_str, day_map.get(ds_str, 0.0)])
                    cur += _dt.timedelta(days=1)
            else:
                values = [[d, day_map[d]] for d in sorted_days]
        else:
            values = [[d, day_map[d]] for d in sorted_days]

        raw_nums = sorted(float(v[1]) for v in values)
        cmin, cmax = raw_nums[0], raw_nums[-1]
        if cmax <= cmin:
            cmax = cmin + 1.0
        scale_mode = str(config.get("color_scale_mode") or "minmax").strip().lower()
        rob_lo, rob_hi = cmin, cmax
        if scale_mode == "robust" and len(raw_nums) >= 20:
            rob_lo = raw_nums[max(0, int(len(raw_nums) * 0.05))]
            rob_hi = raw_nums[min(len(raw_nums) - 1, int(len(raw_nums) * 0.95))]
            if rob_hi <= rob_lo:
                rob_lo, rob_hi = cmin, cmax
        data = {
            "dimensions": [date_col], "series": [],
            "calendar": {
                "values": values, "range": [sorted_days[0], sorted_days[-1]],
                "observed_days": len(day_map), "missing_policy": missing_policy,
            },
        }
        title = f"Daily {metric_name} ({date_col})"
        notice_str = f"{len(day_map):,} active day(s) · {sorted_days[0]} → {sorted_days[-1]}"

    elif kind == "waterfall":
        dimension = config.get("x")
        if isinstance(dimension, (list, tuple)):
            dimension = dimension[0] if dimension else None
        if dimension not in schema or dimension == dataset.row_id:
            return _empty_adv("Waterfall", "Select a category / step column.", [])

        order_col = config.get("order_col")
        if order_col in ("", "None") or order_col not in schema or order_col == dataset.row_id:
            order_col = None
        step_type_col = config.get("step_type_col")
        if step_type_col in ("", "None") or step_type_col not in schema or step_type_col == dataset.row_id:
            step_type_col = None
        breakdown_col = config.get("breakdown_col")
        if breakdown_col in ("", "None") or breakdown_col not in schema or breakdown_col in (dataset.row_id, dimension):
            breakdown_col = None
        order_mode = str(config.get("order_mode") or "source").strip().lower()

        lf = dataset.frame.filter(pl.col(dimension).is_not_null()).with_row_index("__src_idx")
        aggs = [metric_agg_expr, pl.col("__src_idx").min().alias("__src_ord")]
        if order_col and order_col != dimension:
            aggs.append(pl.col(order_col).drop_nulls().min().alias("__usr_ord"))
        if step_type_col and step_type_col != dimension:
            aggs.append(pl.col(step_type_col).drop_nulls().first().alias("__step_type"))

        grouped_lf = lf.group_by(dimension).agg(aggs)
        if order_mode in {"order_col"} and order_col:
            grouped_lf = grouped_lf.sort("__usr_ord" if order_col != dimension else dimension)
        elif order_mode in {"category_asc", "alpha"}:
            grouped_lf = grouped_lf.sort(dimension)
        elif order_mode in {"value_desc"}:
            grouped_lf = grouped_lf.sort("__value", descending=True)
        elif order_mode in {"value_asc"}:
            grouped_lf = grouped_lf.sort("__value", descending=False)
        else:
            grouped_lf = grouped_lf.sort("__src_ord")

        all_rows = grouped_lf.collect().to_dicts()
        if not all_rows:
            return _empty_adv("Waterfall", f"No non-null categories in '{dimension}'.", [dimension])
        try:
            raw_cap = str(config.get("top_n") or "60").strip().lower()
            cap = None if raw_cap == "all" else max(3, min(300, int(raw_cap)))
        except (TypeError, ValueError):
            cap = 60
        kept_rows = all_rows[:cap] if cap is not None else all_rows
        omitted_steps = max(0, len(all_rows) - len(kept_rows))

        contrib_map: dict[str, list[dict[str, Any]]] = {}
        if breakdown_col:
            c_df = (lf.filter(pl.col(breakdown_col).is_not_null())
                    .group_by([dimension, breakdown_col]).agg(metric_agg_expr)
                    .sort("__value", descending=True).collect())
            for r in c_df.to_dicts():
                dk = str(_json_scalar(r[dimension]))
                bk = str(_json_scalar(r[breakdown_col]))
                bv = float(_json_scalar(r["__value"]) or 0.0)
                contrib_map.setdefault(dk, []).append({"name": bk, "value": bv})

        running = float(layout.get("waterfall_start", 0) or 0.0)
        steps, values, totals_names = [], [], []
        for r in kept_rows:
            name = str(_json_scalar(r[dimension]))
            val = float(_json_scalar(r["__value"]) or 0.0)
            if not math.isfinite(val):
                continue
            raw_st = str(_json_scalar(r.get("__step_type")) or "").strip().lower()
            if not raw_st:
                nl = name.strip().lower()
                if nl in {"start", "opening", "opening balance", "initial"}:
                    raw_st = "start"
                elif "subtotal" in nl:
                    raw_st = "subtotal"
                elif nl in {"total", "net total", "ending balance", "closing balance", "grand total"}:
                    raw_st = "total"
                else:
                    raw_st = "delta"
            if raw_st in {"start", "opening", "initial"}:
                st = "start"
                start_v, end_v = 0.0, val
                running = val
                totals_names.append(name)
            elif raw_st in {"subtotal", "sub-total"}:
                st = "subtotal"
                start_v, end_v = 0.0, running
                val = running
                totals_names.append(name)
            elif raw_st in {"total", "end", "ending"}:
                st = "total"
                start_v, end_v = 0.0, val if step_type_col or val != 0.0 else running
                if not step_type_col and nl in {"total", "net total", "ending balance"} and val == 0.0:
                    end_v = running
                    val = running
                running = end_v
                totals_names.append(name)
            else:
                st = "increase" if val >= 0.0 else "decrease"
                start_v = running
                running += val
                end_v = running
            steps.append({
                "name": name, "value": val, "step_type": st,
                "start": start_v, "end": end_v,
                "is_total": st in {"start", "subtotal", "total"},
                "contributors": contrib_map.get(name, [])[:6],
            })
            values.append([name, val])
        if not steps:
            return _empty_adv("Waterfall", "No finite Waterfall steps produced.", [dimension])
        data = {
            "dimensions": [dimension],
            "series": [{"id": metric or "count", "name": metric_name, "type": "bar", "values": values}],
            "waterfall_totals": totals_names,
            "waterfall_steps": steps,
            "waterfall_diagnostics": {"kept_steps": len(steps), "total_steps": len(all_rows), "omitted_steps": omitted_steps},
        }
        title = f"Waterfall: {metric_name} by {dimension}"
        notice_str = f"{omitted_steps} step(s) omitted (cap={cap})" if omitted_steps else ""

    elif kind == "funnel":
        dimension = config.get("x")
        if isinstance(dimension, (list, tuple)):
            dimension = dimension[0] if dimension else None
        if dimension not in schema or dimension == dataset.row_id:
            return _empty_adv("Funnel", "Select a stage column.", [])

        order_col = config.get("order_col")
        if order_col in ("", "None") or order_col not in schema or order_col == dataset.row_id:
            order_col = None
        segment_col = config.get("segment_col")
        if segment_col in ("", "None") or segment_col not in schema or segment_col in (dataset.row_id, dimension):
            segment_col = None
        order_mode = str(config.get("order_mode") or ("order_col" if order_col else "source")).strip().lower()

        lf = dataset.frame.filter(pl.col(dimension).is_not_null()).with_row_index("__src_idx")
        aggs = [metric_agg_expr, pl.col("__src_idx").min().alias("__src_ord")]
        if order_col and order_col != dimension:
            aggs.append(pl.col(order_col).drop_nulls().min().alias("__usr_ord"))
        grouped_lf = lf.group_by(dimension).agg(aggs)
        if order_mode == "order_col" and order_col:
            grouped_lf = grouped_lf.sort("__usr_ord" if order_col != dimension else dimension)
        elif order_mode == "value_desc":
            grouped_lf = grouped_lf.sort("__value", descending=True)
        elif order_mode == "value_asc":
            grouped_lf = grouped_lf.sort("__value", descending=False)
        else:
            grouped_lf = grouped_lf.sort("__src_ord")

        all_rows = grouped_lf.collect().to_dicts()
        if not all_rows:
            return _empty_adv("Funnel", f"No valid stages in '{dimension}'.", [dimension])
        try:
            raw_cap = str(config.get("top_n") or "60").strip().lower()
            cap = None if raw_cap == "all" else max(2, min(200, int(raw_cap)))
        except (TypeError, ValueError):
            cap = 60
        kept_rows = all_rows[:cap] if cap is not None else all_rows
        omitted_stages = max(0, len(all_rows) - len(kept_rows))

        seg_map: dict[str, dict[str, float]] = {}
        if segment_col:
            s_df = (lf.filter(pl.col(segment_col).is_not_null())
                    .group_by([dimension, segment_col]).agg(metric_agg_expr)
                    .sort("__value", descending=True).collect())
            for r in s_df.to_dicts():
                st_k = str(_json_scalar(r[dimension]))
                sg_k = str(_json_scalar(r[segment_col]))
                sv = float(_json_scalar(r["__value"]) or 0.0)
                seg_map.setdefault(st_k, {})[sg_k] = sv

        stages, values = [], []
        first_val = None
        prev_val = None
        for r in kept_rows:
            name = str(_json_scalar(r[dimension]))
            val = float(_json_scalar(r["__value"]) or 0.0)
            if not math.isfinite(val):
                continue
            if first_val is None:
                first_val = val
            overall_conv = (val * 100.0 / first_val) if (first_val is not None and first_val > 0.0) else None
            stage_conv = (val * 100.0 / prev_val) if (prev_val is not None and prev_val > 0.0) else (100.0 if prev_val is None and val > 0.0 else None)
            drop_cnt = (prev_val - val) if prev_val is not None else 0.0
            drop_rate = (100.0 - stage_conv) if (stage_conv is not None and prev_val is not None) else None
            stages.append({
                "name": name, "value": val,
                "overall_conversion": round(overall_conv, 2) if overall_conv is not None else None,
                "stage_conversion": round(stage_conv, 2) if stage_conv is not None else None,
                "drop_off_count": round(drop_cnt, 4),
                "drop_off_rate": round(drop_rate, 2) if drop_rate is not None else None,
                "segments": seg_map.get(name, {}),
            })
            values.append([name, val])
            prev_val = val
        if not stages:
            return _empty_adv("Funnel", "No finite stages produced.", [dimension])
        data = {
            "dimensions": [dimension],
            "series": [{"id": metric or "count", "name": metric_name, "type": "bar", "values": values}],
            "funnel_stages": stages,
            "funnel_diagnostics": {"kept_stages": len(stages), "total_stages": len(all_rows), "omitted_stages": omitted_stages},
        }
        title = f"Funnel: {metric_name} by {dimension}"
        notice_str = f"{omitted_stages} stage(s) omitted (cap={cap})" if omitted_stages else ""
    else:
        return None

    cs_name = str(layout.get("heatmap_colorscale") or config.get("heatmap_colorscale") or "Blues")
    cs_div = cs_name.strip().lower() in {"rdbu", "rdylgn", "rdylbu", "prgn", "piyg", "brbg", "spectral"}
    base_disp = {
        **_display(layout, typography, palette),
        "palette": palette,
        "text_color": typography.get("axis_tick_color", "auto"),
        "heatmap_colors": _heatmap_palette(cs_name, cs_div),
        "x_title": str(layout.get("x_label") or (data.get("dimensions") or [""])[0]),
        "y_title": str(layout.get("y_label") or metric_name),
        "value_title": metric_name,
        "units": num_fmt["units"],
        "decimals": num_fmt["decimals"],
        "adv_notice": notice_str,
    }
    if kind == "calendar_heatmap":
        base_disp["heatmap_color_min"] = rob_lo
        base_disp["heatmap_color_max"] = rob_hi
    if kind == "waterfall":
        default_pal = _palette(None)
        if palette and palette != default_pal and len(palette) >= 3:
            base_disp.setdefault("increase_color", palette[0])
            base_disp.setdefault("decrease_color", palette[1])
            base_disp.setdefault("total_color", palette[2])
    if kind == "funnel" and "funnel_sort" not in layout:
        # Preserve sequential business process order when sorted by source/order_col
        base_disp["funnel_sort"] = "none" if order_mode in {"source", "order_col"} else (
            "ascending" if order_mode == "value_asc" else "descending"
        )
    model = make_chart_model(
        uid=chart_uid, chart_type=kind,
        title=str(layout.get("title") or title), data=data,
        recipe={"version": 1, "chart_type": kind, "config": config,
                "layout": layout, "typography": typography},
        display=base_disp,
        source={"engine": "polars", "revision": dataset.revision},
    )
    return apply_chart_model_display_options(model, layout, typography)


def apply_chart_model_display_options(model: dict, layout: dict,
                                      typography: dict) -> dict:
    """Apply live display controls for migrated native chart families."""
    prevalidated_data = None
    if (isinstance(model, dict) and model.get("schema_version") == 1
            and model.get("kind") == "chart"
            and isinstance(model.get("data"), dict)
            and model.get("chart_type") not in {"pie_chart", "pie", "nightingale_rose", "map_plot"}):
        prevalidated_data = model["data"]
        model = {**model, "data": {"dimensions": [], "series": []}}

    def _finish_display(candidate: dict) -> dict:
        out = validate_chart_model(candidate)
        if prevalidated_data is not None:
            out["data"] = prevalidated_data
        return out

    model = validate_chart_model(model)
    typography = dict(typography or {})
    layout = dict(layout or {})
    previous_display = dict(model.get("display") or {})
    theme_mode = previous_display.get("theme_mode")
    if not theme_mode:
        try:
            from desktop.theme import current_mode
            theme_mode = current_mode()
        except Exception:
            theme_mode = "light"
    try:
        from font_bundle import resolve
        for key in ("family", "header_family"):
            if typography.get(key):
                typography[key] = resolve(typography[key])
    except Exception:
        pass
    if model.get("chart_type") in {"pie_chart", "pie", "nightingale_rose"}:
        result = apply_pie_display_options(model, layout, typography)
        if result.get("chart_type") == "nightingale_rose":
            result["display"]["donut"] = False
            result["display"]["inner_radius"] = 0.0
            result["display"]["rose_type"] = str((layout or {}).get(
                "rose_type", (result.get("display") or {}).get("rose_type", "area")))
            result["recipe"] = {**dict(result.get("recipe") or {}),
                                "layout": dict(layout or {}),
                                "typography": dict(typography or {})}
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    if model.get("chart_type") in {"sankey", "sunburst", "calendar_heatmap",
                                   "waterfall", "funnel", }:
        result = dict(model)
        previous = dict(model.get("display") or {})
        num_fmt = _number_format(layout)
        result["display"] = {
            **previous,
            "sankey_orient": str((layout or {}).get("sankey_orient", previous.get("sankey_orient", "horizontal"))),
            "sankey_align": str((layout or {}).get("sankey_align", previous.get("sankey_align", "justify"))),
            "sankey_link_color": str((layout or {}).get("sankey_link_color", previous.get("sankey_link_color", "gradient"))),
            "sankey_node_gap": int((layout or {}).get("sankey_node_gap", previous.get("sankey_node_gap", 10))),
            "sankey_node_width": int((layout or {}).get("sankey_node_width", previous.get("sankey_node_width", 18))),
            "sankey_iterations": max(0, min(64, int((layout or {}).get("sankey_iterations", previous.get("sankey_iterations", 32))))),
            "sunburst_node_click": str((layout or {}).get("sunburst_node_click", previous.get("sunburst_node_click", "rootToNode"))),
            "sunburst_inner_radius": int((layout or {}).get("sunburst_inner_radius", previous.get("sunburst_inner_radius", 0))),
            "sunburst_sort": str((layout or {}).get("sunburst_sort", previous.get("sunburst_sort", "desc"))),
            "sunburst_label_rotate": str((layout or {}).get("sunburst_label_rotate", previous.get("sunburst_label_rotate", "radial"))),
            "calendar_orient": str((layout or {}).get("calendar_orient", previous.get("calendar_orient", "horizontal"))),
            "calendar_first_day": int(1 if str((layout or {}).get("calendar_week_start", previous.get("calendar_week_start", "Monday"))).lower() != "sunday" else 0),
            "calendar_week_start": str((layout or {}).get("calendar_week_start", previous.get("calendar_week_start", "Monday"))),
            "calendar_cell_size": (
                ["auto", max(8, min(48, int(layout["calendar_cell_height"])))]
                if "calendar_cell_height" in (layout or {})
                else previous.get("calendar_cell_size", ["auto", 18])
            ),
            "show_colorbar": bool(layout.get("show_colorbar", previous.get("show_colorbar", True))),
            "waterfall_start": float((layout or {}).get("waterfall_start", previous.get("waterfall_start", 0))),
            "waterfall_connectors": bool(layout.get("waterfall_connectors", previous.get("waterfall_connectors", True))),
            "waterfall_labels": bool(layout.get("waterfall_labels", previous.get("waterfall_labels", True))),
            "increase_color": str(layout.get("increase_color", previous.get("increase_color", "#10b981"))),
            "decrease_color": str(layout.get("decrease_color", previous.get("decrease_color", "#ef4444"))),
            "total_color": str(layout.get("total_color", previous.get("total_color", "#6366f1"))),
            "funnel_border_color": str(layout.get("funnel_border_color", previous.get("funnel_border_color", "#ffffff"))),
            "x_title": layout["x_label"] if "x_label" in layout else previous.get("x_title", ""),
            "y_title": layout["y_label"] if "y_label" in layout else previous.get("y_title", ""),
            "show_grid": bool(layout.get("show_grid", previous.get("show_grid", True))),
            "units": num_fmt["units"],
            "decimals": num_fmt["decimals"],
            "funnel_sort": str((layout or {}).get("funnel_sort", previous.get("funnel_sort", "none"))),
            "funnel_orient": str((layout or {}).get("funnel_orient", previous.get("funnel_orient", "vertical"))),
            "funnel_label_mode": str((layout or {}).get("funnel_label_mode", previous.get("funnel_label_mode", "val_pct_first"))),
            "funnel_label_position": str((layout or {}).get("funnel_label_position", previous.get("funnel_label_position", "inside"))),
            "funnel_gap": max(0, min(40, int((layout or {}).get("funnel_gap", previous.get("funnel_gap", 2))))),
            "funnel_min_size": max(0, min(100, int((layout or {}).get("funnel_min_size", previous.get("funnel_min_size", 0))))),
            "funnel_max_size": max(1, min(100, int((layout or {}).get("funnel_max_size", previous.get("funnel_max_size", 100))))),
            "heatmap_colors": (
                _heatmap_palette(
                    layout["heatmap_colorscale"],
                    str(layout["heatmap_colorscale"]).strip().lower() in {"rdbu", "rdylgn", "rdylbu", "prgn", "piyg", "brbg", "spectral"},
                )
                if "heatmap_colorscale" in layout and layout["heatmap_colorscale"]
                else previous.get("heatmap_colors")
            ),
            "map_projection": str((layout or {}).get("map_projection", previous.get("map_projection", "natural earth"))),
            "title_size": int((typography or {}).get("header_size", previous.get("title_size", 20))),
            "text_color": str((typography or {}).get("axis_tick_color", previous.get("text_color", "auto"))),
            "palette": _palette(layout["palette"]) if layout.get("palette") else previous.get("palette", _palette(None)),
        }
        title = str((layout or {}).get("title") or "").strip()
        if title:
            result["title"] = title
        result["recipe"] = {**dict(model.get("recipe") or {}),
                            "layout": dict(layout or {}),
                            "typography": dict(typography or {})}
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    if model.get("chart_type") == "map_plot":
        result = dict(model)
        previous = dict(model.get("display") or {})
        layout, typography = dict(layout or {}), dict(typography or {})
        recipe = dict(model.get("recipe") or {})
        recipe_config = dict(recipe.get("config") or {})
        palette_name = layout.get("heatmap_colorscale") or recipe_config.get(
            "choropleth_colorscale", "Blues")
        invert_cs = bool(recipe_config.get("invert_colorscale"))
        palette = _heatmap_palette(str(palette_name),
                                   diverging=str(palette_name).lower() in {"rdbu", "rdylgn"})
        if invert_cs:
            palette.reverse()
        prev_legend = dict(previous.get("legend") or {})
        old_data = dict(model.get("data") or {})
        old_series = list(old_data.get("series") or [])
        is_cat_series = (
            not previous.get("map_numeric_color")
            and len(old_series) > 0
            and any(
                isinstance(pt, dict) and "itemColor" in pt
                for s in old_series for pt in (s.get("values") or [])[:1]
            )
        )
        if is_cat_series and palette_name:
            cat_colors = _sample_colorscale_stops(str(palette_name), max(2, len(old_series)), invert=invert_cs)
            new_series = []
            for s in old_series:
                s_copy = dict(s)
                sid = str(s_copy.get("id") or "")
                try:
                    g_idx = int(sid.rsplit("-", 1)[1]) if "-" in sid else len(new_series)
                except (TypeError, ValueError):
                    g_idx = len(new_series)
                hue = cat_colors[g_idx % len(cat_colors)]
                s_copy["values"] = [
                    {**pt, "itemColor": hue} if isinstance(pt, dict) else pt
                    for pt in (s_copy.get("values") or [])
                ]
                new_series.append(s_copy)
            result["data"] = {**old_data, "series": new_series}

        _is_choro_map = (old_data.get("map") or {}).get("mode") in {"choropleth", "geojson"}
        result["display"] = {
            **previous,
            "text_color": str(typography.get("axis_tick_color",
                                               previous.get("text_color", "auto"))),
            "title_size": int(typography.get("header_size", previous.get("title_size", 20))),
            "typography": dict(typography),
            "heatmap_colors": palette,
            "legend": {
                **prev_legend,
                "show": False if _is_choro_map else bool(layout.get("show_legend", prev_legend.get("show", len(old_series) > 1))),
                "position": str(layout.get("legend_position") or prev_legend.get("position") or "bottom left").lower(),
                "layout": str(layout.get("legend_orientation") or prev_legend.get("layout") or "auto").lower(),
            },
            "show_colorbar": bool(layout.get("show_colorbar", previous.get("show_colorbar", True))),
            "colorbar_title": str(layout.get("colorbar_title", previous.get("colorbar_title", ""))),
            "colorbar_title_size": int(layout.get("colorbar_title_size", previous.get("colorbar_title_size", 11))),
            "colorbar_title_color": str(layout.get("colorbar_title_color", previous.get("colorbar_title_color", "auto"))),
            "colorbar_tick_size": int(layout.get("colorbar_tick_size", previous.get("colorbar_tick_size", 10))),
            "colorbar_tick_color": str(layout.get("colorbar_tick_color", previous.get("colorbar_tick_color", "auto"))),
            "colorbar_position": str(layout.get("colorbar_position", previous.get("colorbar_position", "right"))).lower(),
            "colorbar_orientation": str(layout.get("colorbar_orientation", previous.get("colorbar_orientation", "auto"))).lower(),
            "colorbar_border": bool(layout.get("show_border", previous.get("colorbar_border", False))),
            "map_marker_size": int(layout.get("marker_size", previous.get("map_marker_size", 6))),
            "map_marker_opacity": float(layout.get("marker_opacity", previous.get("map_marker_opacity", 0.82))),
            "map_size_by_value": bool(layout.get("size_by_value") or recipe_config.get("size_col") or previous.get("map_size_by_value", False)),
            "number_format": _number_format(layout),
        }
        title = str(layout.get("title") or "").strip()
        if title:
            result["title"] = title
        recipe["layout"] = layout
        recipe["typography"] = typography
        result["recipe"] = recipe
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    if model.get("chart_type") == "categorical":
        result = dict(model)
        previous = model.get("display") or {}
        pal = _palette(layout["palette"]) if layout.get("palette") else list(previous.get("palette") or _palette(None))
        if layout.get("palette") and isinstance(prevalidated_data, dict):
            raw_series = prevalidated_data.get("series")
            if isinstance(raw_series, list) and any(
                isinstance(sr, dict) and (sr.get("axis") == 1 or str(sr.get("id", "")).endswith("-secondary"))
                and isinstance(sr.get("style"), dict) and "color" in sr["style"]
                for sr in raw_series
            ):
                new_series = []
                for sr in raw_series:
                    if (isinstance(sr, dict)
                            and (sr.get("axis") == 1 or str(sr.get("id", "")).endswith("-secondary"))
                            and isinstance(sr.get("style"), dict) and "color" in sr["style"]):
                        st = dict(sr["style"])
                        st.pop("color", None)
                        sr = {**sr, "style": st}
                    new_series.append(sr)
                prevalidated_data = {**prevalidated_data, "series": new_series}
        result["display"] = _categorical_display(
            layout, typography, pal, theme_mode=theme_mode)
        result["display"].update({
            "legend": {
                **result["display"]["legend"],
                "show": bool(layout.get("show_legend", (previous.get("legend") or {}).get("show", True))),
            },
            "orientation": previous.get("orientation", "vertical"),
            "x_title": layout["x_label"] if "x_label" in layout else previous.get("x_title", ""),
            "y_title": layout["y_label"] if "y_label" in layout else previous.get("y_title", ""),
            "dual_axis": bool(previous.get("dual_axis", False)),
            "dual_axis_orientation": previous.get("dual_axis_orientation", "y"),
            "x2_title": layout["x2_label"] if "x2_label" in layout else previous.get("x2_title", ""),
            "y2_title": layout["y2_label"] if "y2_label" in layout else previous.get("y2_title", ""),
            "show_grid": bool(layout.get("show_grid", previous.get("show_grid", True))),
            "primary_show_value_labels": bool(layout.get("primary_show_value_labels",
                layout.get("show_value_labels", (previous.get("labels") or {}).get("show", False)))),
            "secondary_show_value_labels": bool(layout.get("secondary_show_value_labels",
                layout.get("show_value_labels", (previous.get("labels") or {}).get("show", False)))),
            "show_border": bool(layout.get("show_border", previous.get("show_border", False))),
            "bar_gap": float(layout.get("bar_gap", previous.get("bar_gap", 0.28))),
            "bar_mode": str(layout.get("bar_mode", previous.get("bar_mode", "group"))).lower(),
            "line_width": int(layout.get("line_width", previous.get("line_width", 2))),
        })
        title = str((layout or {}).get("title") or "").strip()
        if title:
            result["title"] = title
        result["recipe"] = {**dict(model.get("recipe") or {}),
                            "layout": dict(layout or {}),
                            "typography": dict(typography or {})}
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    if model.get("chart_type") == "data_table":
        result = dict(model)
        previous = model.get("display") or {}
        layout, typography = dict(layout or {}), dict(typography or {})
        result["display"] = {
            **previous,
            "theme_mode": theme_mode,
            "table_font_size": int(layout.get("table_font_size", previous.get("table_font_size", 11))),
            "table_header_font_size": int(layout.get("table_header_font_size", previous.get("table_header_font_size", 12))),
            "table_row_height": int(layout.get("table_row_height", previous.get("table_row_height", 26))),
            "table_header_height": int(layout.get("table_header_height", previous.get("table_header_height", 28))),
            "table_index_align": str(layout.get("table_index_align", previous.get("table_index_align", "left"))),
            "table_data_align": str(layout.get("table_data_align", previous.get("table_data_align", "right"))),
            "table_number_format": str(layout.get("table_number_format", previous.get("table_number_format", ",.2f"))),
            "number_format": _number_format(layout) if layout.get("number_format") is not None else (previous.get("number_format") or _number_format(layout)),
            "table_font_color": str(layout.get("table_font_color", previous.get("table_font_color", "auto"))),
            "table_header_color": str(layout.get("table_header_color", previous.get("table_header_color", "#6163df"))),
            "table_stripe_even_color": str(layout.get("table_stripe_even_color", previous.get("table_stripe_even_color", "auto"))),
            "table_stripe_odd_color": str(layout.get("table_stripe_odd_color", previous.get("table_stripe_odd_color", "auto"))),
            "table_heat_enabled": bool(layout.get("table_heat_enabled", previous.get("table_heat_enabled", True))),
            "table_heat_color": str(layout.get("table_heat_color", previous.get("table_heat_color", "#1e40af"))),
            "table_font_family": str(typography.get("family", previous.get("table_font_family", "Inter"))),
            "table_header_font_family": str(typography.get("header_family", typography.get("family", previous.get("table_header_font_family", "Inter")))),
            "title_size": int(typography.get("header_size", previous.get("title_size", 14))),
            "title_font_style": str(typography.get("header_font_style", previous.get("title_font_style", "Bold"))),
            "title_align": _header_align(typography.get("header_align", previous.get("title_align", "left"))),
            "title_color": str(typography.get("header_color", previous.get("title_color", "auto"))),
            "text_color": str(typography.get("axis_tick_color", previous.get("text_color", "auto"))),
        }
        title = str(layout.get("title") or "").strip()
        if title:
            result["title"] = title
        result["recipe"] = {**dict(model.get("recipe") or {}),
                            "layout": layout, "typography": typography}
        return _finish_display(result)
    if model.get("chart_type") == "matrix_heatmap":
        result = dict(model)
        previous = model.get("display") or {}
        recipe_config = dict((model.get("recipe") or {}).get("config") or {})
        operation = _AGGREGATIONS.get(
            str(recipe_config.get("agg", "avg")).strip().lower(), "mean")
        diverging = operation in {"mean", "median", "std"}
        result["display"] = dict(previous)
        result["display"].update({
            "text_color": (typography or {}).get(
                "axis_tick_color", previous.get("text_color", "auto")),
        })
        # The SAME helper the generation path uses -- one definition, so the
        # two paths cannot drift apart again.
        result["display"].update(_heatmap_display_options(
            layout, typography, previous=previous, diverging=diverging))
        if "x_label" in (layout or {}):
            result["display"]["x_title"] = layout["x_label"]
        if "y_label" in (layout or {}):
            result["display"]["y_title"] = layout["y_label"]
        title = str((layout or {}).get("title") or "").strip()
        if title:
            result["title"] = title
        result["recipe"] = {**dict(model.get("recipe") or {}),
                            "layout": dict(layout or {}),
                            "typography": dict(typography or {})}
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    if model.get("chart_type") == "time_series":
        result = dict(model)
        previous = model.get("display") or {}
        pal = _palette(layout["palette"]) if layout.get("palette") else list(previous.get("palette") or _palette(None))
        result["display"] = _categorical_display(
            layout, typography, pal, theme_mode=theme_mode)
        result["display"].update({
            # A single time-series line has no legend; only the dual-axis
            # overlay showed one at build time, so live edits keep whatever
            # the model had instead of the categorical family default.
            "legend": {**(result["display"].get("legend") or {}),
                       "show": bool(layout.get("show_legend", (previous.get("legend") or {}).get("show", False)))},
            "orientation": "vertical",
            "x_title": layout["x_label"] if "x_label" in layout else previous.get("x_title", ""),
            "y_title": layout["y_label"] if "y_label" in layout else previous.get("y_title", ""),
            "dual_axis": bool(previous.get("dual_axis", False)),
            "y2_title": layout["y2_label"] if "y2_label" in layout else previous.get("y2_title", ""),
            "show_grid": bool(layout.get("show_grid", previous.get("show_grid", True))),
            "show_border": bool(layout.get("show_border", previous.get("show_border", False))),
            "line_width": int((layout or {}).get("line_width", previous.get("line_width", 2))),
            "markers": bool((layout or {}).get("show_markers", previous.get("markers", True))),
            "marker_size": int((layout or {}).get("marker_size", previous.get("marker_size", 6))),
            "line_shape": str((layout or {}).get(
                "line_shape", previous.get("line_shape", "linear"))),
            "smooth": str((layout or {}).get(
                "line_shape", previous.get("line_shape", "linear"))) == "spline",
            "line_fill": (layout or {}).get("line_fill", previous.get("line_fill", "none")),
            "theme_mode": theme_mode,
        })
        title = str((layout or {}).get("title") or "").strip()
        if title:
            result["title"] = title
        result["recipe"] = {**dict(model.get("recipe") or {}),
                            "layout": dict(layout or {}),
                            "typography": dict(typography or {})}
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    if model.get("chart_type") == "line_area":
        result = dict(model)
        previous = model.get("display") or {}
        pal = _palette(layout["palette"]) if layout.get("palette") else list(previous.get("palette") or _palette(None))
        raw_mode = str(layout.get("area_mode", previous.get("area_mode", "line")) or "line").strip().lower()
        mode_map = {
            "line": "line",
            "area": "area",
            "stacked area": "stacked_area",
            "stacked_area": "stacked_area",
            "100% stacked area": "stacked_area_100",
            "stacked_area_100": "stacked_area_100",
        }
        area_mode = mode_map.get(raw_mode, "line")
        try:
            area_opacity = max(0.05, min(1.0, float(layout.get("area_opacity", previous.get("area_opacity", 0.30)))))
        except (TypeError, ValueError):
            area_opacity = float(previous.get("area_opacity", 0.30))
        line_shape = str(layout.get("line_shape", previous.get("line_shape", "linear")) or "linear")
        line_style = str(layout.get("line_style", previous.get("line_style", "solid")) or "solid").lower()
        if line_style not in {"solid", "dashed", "dotted"}:
            line_style = "solid"
        result["display"] = _categorical_display(
            layout, typography, pal, theme_mode=theme_mode)
        result["display"].update({
            "legend": {
                **(result["display"].get("legend") or {}),
                "show": bool(layout.get("show_legend", (previous.get("legend") or {}).get("show", True))),
            },
            "orientation": "vertical",
            "x_title": layout["x_label"] if "x_label" in layout else previous.get("x_title", ""),
            "y_title": layout["y_label"] if "y_label" in layout else previous.get("y_title", ""),
            "dual_axis": bool(previous.get("dual_axis", False)),
            "y2_title": layout["y2_label"] if "y2_label" in layout else previous.get("y2_title", ""),
            "show_grid": bool(layout.get("show_grid", previous.get("show_grid", True))),
            "show_border": bool(layout.get("show_border", previous.get("show_border", False))),
            "line_width": int(layout.get("line_width", previous.get("line_width", 2))),
            "line_style": line_style,
            "markers": bool(layout.get("show_markers", previous.get("markers", True))),
            "marker_size": int(layout.get("marker_size", previous.get("marker_size", 6))),
            "line_shape": line_shape,
            "smooth": line_shape == "spline",
            "area_mode": area_mode,
            "area_opacity": area_opacity,
            "area_gradient": bool(layout.get("area_gradient", previous.get("area_gradient", True))),
            "connect_nulls": bool(layout.get("connect_nulls", previous.get("connect_nulls", False))),
            "line_fill": ("tonexty" if area_mode in {"stacked_area", "stacked_area_100"}
                          else ("tozeroy" if area_mode == "area" else "none")),
            "theme_mode": theme_mode,
        })
        title = str((layout or {}).get("title") or "").strip()
        if title:
            result["title"] = title
        result["recipe"] = {**dict(model.get("recipe") or {}),
                            "layout": dict(layout or {}),
                            "typography": dict(typography or {})}
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    if model.get("chart_type") == "distribution":
        result = dict(model)
        previous = model.get("display") or {}
        pal = _palette(layout["palette"]) if layout.get("palette") else list(previous.get("palette") or _palette(None))
        display = _categorical_display(
            layout, typography, pal, theme_mode=theme_mode)
        display["legend"]["show"] = bool(
            (previous.get("legend") or {}).get("show", False))
        display["orientation"] = "vertical"
        dims = list((model.get("data") or {}).get("dimensions") or [])
        default_x = str(dims[0]) if dims else str(previous.get("x_title", ""))
        display["x_title"] = str(layout.get("x_label") or "").strip() or default_x
        display["y_title"] = str(layout.get("y_label") or "").strip() or "Count"
        display["show_grid"] = bool(layout.get("show_grid", previous.get("show_grid", True)))
        display["show_border"] = bool(layout.get("show_border", previous.get("show_border", False)))
        display["histogram_overlay"] = display.get("bar_mode") == "overlay"
        try:
            bins_raw = (layout or {}).get(
                "histogram_bins", previous.get("histogram_bins", 35))
            display["histogram_bins"] = max(1, int(round(float(bins_raw))))
        except (TypeError, ValueError):
            # One bad layout key must not take down the whole display pass.
            if "histogram_bins" in previous:
                display["histogram_bins"] = previous["histogram_bins"]
        try:
            opacity_raw = (layout or {}).get(
                "histogram_opacity", previous.get("histogram_opacity", 0.75))
            opacity = float(opacity_raw)
            if opacity != opacity:  # NaN
                raise ValueError("opacity is NaN")
            display["histogram_opacity"] = max(0.1, min(1.0, opacity))
        except (TypeError, ValueError):
            if "histogram_opacity" in previous:
                display["histogram_opacity"] = previous["histogram_opacity"]
        display["theme_mode"] = theme_mode
        result["display"] = display
        title = str((layout or {}).get("title") or "").strip()
        if title:
            result["title"] = title
        result["recipe"] = {**dict(model.get("recipe") or {}),
                            "layout": dict(layout or {}),
                            "typography": dict(typography or {})}
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    if model.get("chart_type") == "scatter_plot":
        result = dict(model)
        previous = model.get("display") or {}
        pal = _palette(layout["palette"]) if layout.get("palette") else list(previous.get("palette") or _palette(None))
        display = _categorical_display(
            layout, typography, pal, theme_mode=theme_mode)
        display.update({
            "orientation": "vertical",
            "x_title": layout["x_label"] if "x_label" in layout else previous.get("x_title", ""),
            "y_title": layout["y_label"] if "y_label" in layout else previous.get("y_title", ""),
            "show_grid": bool(layout.get("show_grid", previous.get("show_grid", True))),
            "show_border": bool(layout.get("show_border", previous.get("show_border", False))),
            "symbol_size": int((layout or {}).get("marker_size", previous.get("symbol_size", 6))),
            "symbol_opacity": float((layout or {}).get("marker_opacity", previous.get("symbol_opacity", 0.8))),
            "line_width": int((layout or {}).get("line_width", previous.get("line_width", 2))),
            "line_shape": str((layout or {}).get("line_shape", previous.get("line_shape", "linear"))),
            "line_fill": str((layout or {}).get("line_fill", previous.get("line_fill", "none"))),
            # The adapter decides whether the trendline's points are drawn from
            # display.markers; the scatter branch never wrote it, so the live
            # "Show markers" toggle did nothing.
            "markers": bool((layout or {}).get("show_markers", previous.get("markers", True))),
            "renderer": ("svg" if str((layout or {}).get(
                "render_mode", previous.get("renderer", "canvas"))).lower() == "svg"
                else "canvas"),
            "size_by_value": previous.get("size_by_value", False),
            # Canvas mode is the dense/progressive path; svg is the crisp
            # path for small charts. Live edits have to follow the SAME
            # render_mode the user just picked, not the value the chart was
            # born with -- otherwise the dropdown looks dead on re-render.
            "large": str((layout or {}).get(
                "render_mode", previous.get("renderer", "canvas"))).lower() != "svg",
            "legend": {**display["legend"],
                       "show": bool(layout.get("show_legend", (previous.get("legend") or {}).get("show", False)))},
            "theme_mode": theme_mode,
        })
        title = str((layout or {}).get("title") or "").strip()
        if title:
            result["title"] = title
        result["display"] = display
        result["recipe"] = {**dict(model.get("recipe") or {}),
                            "layout": dict(layout or {}),
                            "typography": dict(typography or {})}
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    result = dict(model)
    previous = dict(model.get("display") or {})
    layout, typography = dict(layout or {}), dict(typography or {})
    result["display"] = {
        **previous,
        "theme_mode": theme_mode,
        "title_size": int(typography.get("header_size", previous.get("title_size", 20))),
        "text_color": str(typography.get("axis_tick_color", previous.get("text_color", "auto"))),
        "show_grid": bool(layout.get("show_grid", previous.get("show_grid", True))),
        "show_border": bool(layout.get("show_border", previous.get("show_border", False))),
    }
    if "x_label" in layout:
        result["display"]["x_title"] = layout["x_label"]
    if "y_label" in layout:
        result["display"]["y_title"] = layout["y_label"]
    title = str(layout.get("title") or "").strip()
    if title:
        result["title"] = title
    result["recipe"] = {**dict(model.get("recipe") or {}),
                        "layout": layout, "typography": typography}
    return _finish_display(result)


def build_time_series_chart(dataset: PolarsDataset, config: dict, *,
                            roles: Optional[dict] = None,
                            layout: Optional[dict] = None,
                            typography: Optional[dict] = None) -> Optional[dict]:
    """Build a Polars time series, optionally with a second metric and axis."""
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_time_series_chart requires a PolarsDataset")
    config = dict(config or {})
    schema = dataset.schema

    def _first(value):
        if isinstance(value, (list, tuple)):
            return value[0] if value else None
        return value

    date_col = _first(config.get("x"))
    if date_col in (None, "", "None"):
        # ``build_analysis_config`` forwards the resolved columns as
        # ``x_cols``/``y_cols`` rather than the raw ``x``/``y`` widget keys,
        # so read those too -- otherwise the desktop path (which goes
        # through the config builder) produced an empty chart every time.
        date_col = _first(config.get("x_cols"))
    if date_col in (None, "", "None"):
        date_cols = list((roles or {}).get("datetime") or [])
        date_col = next((col for col in date_cols if col in schema), None)
    metric = _first(config.get("y"))
    if metric in (None, "", "None"):
        metric = _first(config.get("y_cols"))
    if metric in (None, "", "None"):
        num_pool = list((roles or {}).get("numeric") or [])
        metric = next((col for col in num_pool if col in schema), None)
    if metric in (None, "", "None") or metric not in schema or metric == dataset.row_id:
        return None
    if date_col not in schema or date_col == dataset.row_id:
        return None

    dual_col = config.get("dual_y_ts", config.get("dual_y_col"))
    if isinstance(dual_col, (list, tuple)):
        dual_col = dual_col[0] if dual_col else None
    if dual_col in (None, "", "None") or dual_col == metric or dual_col not in schema:
        dual_col = None
    if dual_col is not None:
        primary_config = dict(config)
        primary_config.pop("dual_y_ts", None)
        primary_config.pop("dual_y_col", None)
        secondary_config = dict(primary_config)
        secondary_config["y"] = dual_col
        secondary_config["agg"] = config.get("dual_y_agg") or config.get("agg", "Avg")
        primary = build_time_series_chart(
            dataset, primary_config, roles=roles, layout=layout,
            typography=typography)
        secondary = build_time_series_chart(
            dataset, secondary_config, roles=roles, layout=layout,
            typography=typography)
        if primary is None:
            return secondary
        if secondary is None:
            return primary
        merged = dict(primary)
        merged["data"] = dict(primary["data"])
        primary_series = list(primary["data"].get("series") or [])
        secondary_series = list(secondary["data"].get("series") or [])
        if secondary_series:
            second = dict(secondary_series[0])
            second["axis"] = 1
            merged["data"]["series"] = primary_series + [second]
        merged["title"] = str((layout or {}).get("title") or
                              f"{primary['title']} & {secondary['title']}")
        merged["display"] = dict(primary.get("display") or {})
        merged["display"].update({
            "dual_axis": True,
            "y2_title": (layout or {}).get("y2_label") or dual_col,
        })
        merged["recipe"] = {
            "version": 1, "chart_type": "time_series",
            "config": config, "layout": dict(layout or {}),
            "typography": dict(typography or {}),
        }
        return validate_chart_model(merged)

    operation = _AGGREGATIONS.get(str(config.get("agg", "Avg")).strip().lower(), "mean")
    part_map = {
        "none": None, "": None,
        "year": "year",
        "quarter": "quarter",
        "month": "month", "month (number)": "month",
        "month name": "month_name", "month_name": "month_name",
        "weekday name": "weekday_name", "weekday_name": "weekday_name", "day of week": "weekday_name",
        "day": "day", "date (yyyy-mm-dd)": "day",
        "hour": "hour", "hour (24h)": "hour",
    }
    raw_part = str(config.get("date_part", "None") or "None").strip()
    part = part_map.get(raw_part.lower(), raw_part)
    date_expr = _parse_dates(dataset, date_col)
    metric_expr = _numeric_values_expr(metric, schema)
    base = (dataset.frame.select(pl.col(dataset.row_id), date_expr.alias("__date"),
                                 metric_expr.alias("__metric"))
            .filter(pl.col("__date").is_not_null()))

    _raw_sampling_info: Optional[dict] = None
    if part in (None, "", "None"):
        raw_df = (base.filter(pl.col("__metric").is_not_null())
                  .sort(["__date", dataset.row_id])
                  .select("__date", "__metric").collect())
        total_raw = raw_df.height
        if total_raw > 4000:
            n_buckets = 2000
            bucket_expr = ((pl.int_range(0, total_raw) * n_buckets) // total_raw).alias("__bkt")
            indexed = raw_df.with_row_index("__pos").with_columns(bucket_expr)
            extremes = (
                indexed.group_by("__bkt", maintain_order=True)
                .agg(
                    pl.col("__pos").sort_by("__metric").first().alias("__lo_pos"),
                    pl.col("__pos").sort_by("__metric").last().alias("__hi_pos"),
                )
            )
            keep_pos = (
                pl.concat([
                    extremes.select(pl.col("__lo_pos").alias("__pos")),
                    extremes.select(pl.col("__hi_pos").alias("__pos")),
                    pl.DataFrame(
                        {"__pos": [0, total_raw - 1]},
                        schema={"__pos": indexed.schema["__pos"]},
                    ),
                ])
                .unique()
                .sort("__pos")
            )
            raw_df = indexed.join(keep_pos, on="__pos", how="semi").select("__date", "__metric")
            _raw_sampling_info = {
                "downsampled": True,
                "original_points": int(total_raw),
                "displayed_points": int(raw_df.height),
            }
        dt_dtype = raw_df.schema.get("__date")
        if dt_dtype == pl.Date:
            date_strs = raw_df["__date"].dt.strftime("%Y-%m-%d").to_list()
            metric_vals = raw_df["__metric"].to_list()
            values = [[d, v if (v is None or math.isfinite(v)) else None]
                      for d, v in zip(date_strs, metric_vals)]
        elif dt_dtype is not None and "Datetime" in str(dt_dtype):
            date_strs = raw_df["__date"].dt.strftime("%Y-%m-%dT%H:%M:%S").to_list()
            metric_vals = raw_df["__metric"].to_list()
            values = [[d, v if (v is None or math.isfinite(v)) else None]
                      for d, v in zip(date_strs, metric_vals)]
        else:
            rows = list(raw_df.iter_rows())
            values = [[_json_scalar(date), _json_scalar(value)]
                      for date, value in rows if value is not None]
        raw_df = None
        x_title = date_col
        # The card header already says "Time Series"; repeating it in the
        # title left no room for the thing the user needs to read.
        title = f"{metric} over {date_col}"
    else:
        if part == "year":
            keyed = base.with_columns(pl.col("__date").dt.year().alias("__bucket"))
            grouped = keyed.group_by("__bucket").agg(_aggregate_expression(operation, "__metric").alias("__value"))
            result = grouped.sort("__bucket").collect()
            values = [(str(year), value) for year, value in result.iter_rows()]
            x_title = "Year"
        elif part == "quarter":
            keyed = base.with_columns(
                pl.col("__date").dt.year().alias("__year"),
                pl.col("__date").dt.quarter().alias("__period"))
            grouped = keyed.group_by(["__year", "__period"]).agg(
                _aggregate_expression(operation, "__metric").alias("__value"))
            result = grouped.sort(["__year", "__period"]).collect()
            values = [(f"{year} Q{quarter}", value)
                      for year, quarter, value in result.iter_rows()]
            x_title = "Quarter"
        elif part == "month":
            keyed = base.with_columns(pl.col("__date").dt.month().alias("__bucket"))
            grouped = keyed.group_by("__bucket").agg(
                _aggregate_expression(operation, "__metric").alias("__value"))
            result = grouped.sort("__bucket").collect()
            values = [(str(int(bucket)), value)
                      for bucket, value in result.iter_rows() if bucket is not None]
            x_title = "Month"
        elif part == "day":
            keyed = base.with_columns(pl.col("__date").dt.day().alias("__bucket"))
            grouped = keyed.group_by("__bucket").agg(
                _aggregate_expression(operation, "__metric").alias("__value"))
            result = grouped.sort("__bucket").collect()
            values = [(str(int(bucket)), value)
                      for bucket, value in result.iter_rows() if bucket is not None]
            x_title = "Day"
        elif part == "hour":
            keyed = base.with_columns(pl.col("__date").dt.hour().alias("__bucket"))
            grouped = keyed.group_by("__bucket").agg(
                _aggregate_expression(operation, "__metric").alias("__value"))
            result = grouped.sort("__bucket").collect()
            values = [(f"{int(bucket):02d}:00", value)
                      for bucket, value in result.iter_rows() if bucket is not None]
            x_title = "Hour"
        elif part in {"month_name", "weekday_name"}:
            ordinal = pl.col("__date").dt.month() if part == "month_name" else pl.col("__date").dt.weekday()
            keyed = base.with_columns(ordinal.alias("__bucket"))
            grouped = keyed.group_by("__bucket").agg(
                _aggregate_expression(operation, "__metric").alias("__value"))
            result = grouped.sort("__bucket").collect()
            names = (["January", "February", "March", "April", "May", "June",
                      "July", "August", "September", "October", "November", "December"]
                     if part == "month_name" else
                     ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"])
            values = [(names[int(index) - 1], value)
                      for index, value in result.iter_rows() if index is not None]
            x_title = "Month" if part == "month_name" else "Weekday"
        else:
            # An unknown saved granularity should behave like raw dates rather
            # than silently grouping on a guessed unit.
            raw_df = (base.filter(pl.col("__metric").is_not_null())
                      .sort(["__date", dataset.row_id])
                      .select("__date", "__metric").limit(4000).collect())
            rows = list(raw_df.iter_rows())
            values = [[_json_scalar(date), _json_scalar(value)] for date, value in rows]
            x_title = date_col
        if part not in {"year", "quarter", "month", "day", "hour",
                        "month_name", "weekday_name"}:
            # An unknown saved granularity: describe the bucket the same way
            # the raw-date branch does.
            title = f"{metric} over {date_col}"
        else:
            _granularity = {"year": "Year", "quarter": "Quarter", "month": "Month",
                            "day": "Day", "hour": "Hour", "month_name": "Month",
                            "weekday_name": "Weekday"}.get(part, part)
            title = f"{metric} by {_granularity}"
            title = f"{operation.title()} {metric} by {x_title}"
    if part in (None, "", "None"):
        values = [pair for pair in values if pair[1] is not None]
    elif isinstance(part, str) and part not in {"year", "quarter", "month", "day", "hour", "month_name", "weekday_name"}:
        values = [[x, _json_scalar(y)] for x, y in values if y is not None]
    else:
        values = [[x, _json_scalar(y)] for x, y in values if y is not None]
    if not values:
        return None

    palette = _palette(config.get("palette"))
    display = _categorical_display(layout, typography, palette)
    display.update({"orientation": "vertical", "x_title": (layout or {}).get("x_label") or x_title,
                    "y_title": (layout or {}).get("y_label") or metric,
                    "line_width": int((layout or {}).get("line_width", 2)),
                    "markers": bool((layout or {}).get("show_markers", True)),
                    "marker_size": int((layout or {}).get("marker_size", 6)),
                    "line_shape": str((layout or {}).get("line_shape", "linear")),
                    "smooth": str((layout or {}).get("line_shape", "linear")) == "spline",
                    "line_fill": (layout or {}).get("line_fill", "none"),
                    "legend": {**display["legend"], "show": False}})
    if _raw_sampling_info:
        display["point_sampling"] = _raw_sampling_info
    title = str((layout or {}).get("title") or title)
    from modules.chart_model import make_chart_model
    return make_chart_model(
        uid=str(uuid.uuid4()), chart_type="time_series", title=title,
        data={"dimensions": [date_col],
              "series": [{"id": metric, "name": metric, "type": "line",
                          "values": values}]},
        recipe={"version": 1, "chart_type": "time_series", "config": config,
                "layout": dict(layout or {}), "typography": dict(typography or {})},
        display=display,
        source={"engine": "polars", "revision": dataset.revision,
                "row_id": dataset.row_id},
    )


def build_line_area_chart(dataset: PolarsDataset, config: dict, *,
                          roles: Optional[dict] = None,
                          layout: Optional[dict] = None,
                          typography: Optional[dict] = None) -> Optional[dict]:
    """Build a multi-series Line & Area chart with optional Split-By and Secondary Y-Axis."""
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_line_area_chart requires a PolarsDataset")
    config = dict(config or {})
    layout = dict(layout or {})
    typography = dict(typography or {})
    schema = dataset.schema

    def _first(val):
        if isinstance(val, (list, tuple)):
            return val[0] if val else None
        return val

    x_col = _first(config.get("x"))
    if x_col in (None, "", "None"):
        x_col = _first(config.get("x_cols"))
    if x_col in (None, "", "None"):
        pool = (list((roles or {}).get("datetime") or [])
                + list((roles or {}).get("categorical") or [])
                + list((roles or {}).get("numeric") or []))
        x_col = next((c for c in pool if c in schema and c != dataset.row_id), None)
    if x_col not in schema or x_col == dataset.row_id:
        return None

    raw_y = config.get("y")
    if raw_y in (None, "", "None", []):
        raw_y = config.get("y_cols")
    if isinstance(raw_y, str):
        metrics = [raw_y] if raw_y not in ("", "None") else []
    elif isinstance(raw_y, (list, tuple)):
        metrics = [str(c) for c in raw_y if c not in (None, "", "None")]
    else:
        metrics = []
    metrics = [m for m in metrics if m in schema and m != dataset.row_id]
    if not metrics:
        num_pool = list((roles or {}).get("numeric") or [])
        first_num = next((c for c in num_pool if c in schema and c != x_col and c != dataset.row_id), None)
        if first_num:
            metrics = [first_num]
    if not metrics:
        return None

    color_col = _first(config.get("color_col"))
    if color_col in (None, "", "None") or color_col not in schema or color_col == x_col or color_col == dataset.row_id:
        color_col = None

    operation = _AGGREGATIONS.get(str(config.get("agg", "Avg")).strip().lower(), "mean")
    agg_label = {"mean": "Mean", "sum": "Sum", "median": "Median",
                 "count": "Count", "min": "Min", "max": "Max"}.get(operation, operation.title())

    sort_raw = str(config.get("sort_by", config.get("sort", "Category (A-Z)")) or "Category (A-Z)").strip().lower()
    sort_map = {
        "category (a-z)": "category_asc", "category_asc": "category_asc", "x-axis (a-z)": "category_asc",
        "category (z-a)": "category_desc", "category_desc": "category_desc", "x-axis (z-a)": "category_desc",
        "value (desc)": "value_desc", "value_desc": "value_desc",
        "value (asc)": "value_asc", "value_asc": "value_asc",
    }
    sort_mode = sort_map.get(sort_raw, "category_asc")
    try:
        top_n = max(0, int(config.get("top_n", 0) or 0))
    except (TypeError, ValueError):
        top_n = 0

    dual_col = _first(config.get("dual_y", config.get("dual_y_col")))
    if dual_col in (None, "", "None") or dual_col not in schema or dual_col in metrics or dual_col == dataset.row_id:
        dual_col = None
    dual_agg = _AGGREGATIONS.get(str(config.get("dual_y_agg", "Avg")).strip().lower(), "mean")

    def _agg_expr(col_name: str, op: str) -> pl.Expr:
        expr = _numeric_values_expr(col_name, schema)
        if op == "sum":
            return expr.sum()
        if op == "median":
            return expr.median()
        if op == "min":
            return expr.min()
        if op == "max":
            return expr.max()
        if op == "count":
            return expr.count()
        return expr.mean()

    x_expr = pl.col(x_col).cast(pl.String, strict=False).alias("__x")
    series_list: list[dict] = []
    categories: list[str] = []

    if color_col is not None:
        # Pivot single primary metric by color_col groups (Top 12 groups by count/magnitude)
        primary_metric = metrics[0]
        g_expr = pl.col(color_col).cast(pl.String, strict=False).fill_null("(Missing)").alias("__g")
        grouped = (
            dataset.frame
            .select(x_expr, g_expr, pl.col(primary_metric))
            .filter(pl.col("__x").is_not_null())
            .group_by(["__x", "__g"])
            .agg(_agg_expr(primary_metric, operation).alias("__val"))
            .collect()
        )
        if grouped.is_empty():
            return None
        # Determine X order
        x_totals = (
            grouped.group_by("__x")
            .agg(pl.col("__val").sum().alias("__tot"))
        )
        if sort_mode == "value_desc":
            x_totals = x_totals.sort(["__tot", "__x"], descending=[True, False], nulls_last=True)
        elif sort_mode == "value_asc":
            x_totals = x_totals.sort(["__tot", "__x"], descending=[False, False], nulls_last=True)
        elif sort_mode == "category_desc":
            x_totals = x_totals.sort("__x", descending=True, nulls_last=True)
        else:
            x_totals = x_totals.sort("__x", descending=False, nulls_last=True)
        if top_n > 0:
            x_totals = x_totals.head(top_n)
        categories = [str(v) for v in x_totals["__x"].to_list()]
        cat_set = set(categories)
        grouped = grouped.filter(pl.col("__x").is_in(list(cat_set)))
        # Top 12 series groups
        top_groups = (
            grouped.group_by("__g")
            .agg(pl.col("__val").abs().sum().alias("__gtot"))
            .sort(["__gtot", "__g"], descending=[True, False], nulls_last=True)
            .head(12)["__g"].to_list()
        )
        lookup: dict[tuple[str, str], Any] = {}
        for rx, rg, rv in grouped.iter_rows():
            lookup[(str(rx), str(rg))] = _json_scalar(rv)
        for grp in top_groups:
            gname = str(grp)
            series_list.append({
                "id": f"{primary_metric}__{gname}",
                "name": gname,
                "type": "line",
                "values": [[cat, lookup.get((cat, gname))] for cat in categories],
            })
        default_title = f"{agg_label} {primary_metric} by {x_col} (split by {color_col})"
        y_title = f"{agg_label} {primary_metric}"
    else:
        agg_exprs = [_agg_expr(m, operation).alias(f"__m_{i}") for i, m in enumerate(metrics)]
        grouped = (
            dataset.frame
            .select([x_expr] + [pl.col(m) for m in metrics])
            .filter(pl.col("__x").is_not_null())
            .group_by("__x")
            .agg(agg_exprs)
            .collect()
        )
        if grouped.is_empty():
            return None
        if sort_mode == "value_desc":
            grouped = grouped.sort(["__m_0", "__x"], descending=[True, False], nulls_last=True)
        elif sort_mode == "value_asc":
            grouped = grouped.sort(["__m_0", "__x"], descending=[False, False], nulls_last=True)
        elif sort_mode == "category_desc":
            grouped = grouped.sort("__x", descending=True, nulls_last=True)
        else:
            grouped = grouped.sort("__x", descending=False, nulls_last=True)
        if top_n > 0:
            grouped = grouped.head(top_n)
        categories = [str(v) for v in grouped["__x"].to_list()]
        for i, m in enumerate(metrics):
            col_vals = grouped[f"__m_{i}"].to_list()
            series_list.append({
                "id": m,
                "name": f"{agg_label} {m}" if len(metrics) > 1 else m,
                "type": "line",
                "values": [[categories[idx], _json_scalar(col_vals[idx])]
                           for idx in range(len(categories))],
            })
        if len(metrics) == 1:
            default_title = f"{agg_label} {metrics[0]} by {x_col}"
            y_title = f"{agg_label} {metrics[0]}"
        else:
            joined = ", ".join(metrics[:3]) + (f" (+{len(metrics) - 3})" if len(metrics) > 3 else "")
            default_title = f"{agg_label} {joined} by {x_col}"
            y_title = agg_label

    if not series_list or not categories:
        return None

    has_dual = False
    if dual_col is not None:
        sec_df = (
            dataset.frame
            .select(x_expr, pl.col(dual_col))
            .filter(pl.col("__x").is_in(categories))
            .group_by("__x")
            .agg(_agg_expr(dual_col, dual_agg).alias("__sec"))
            .collect()
        )
        sec_map = {str(rx): _json_scalar(rv) for rx, rv in sec_df.iter_rows()}
        dual_agg_lbl = {"mean": "Mean", "sum": "Sum", "median": "Median",
                        "count": "Count", "min": "Min", "max": "Max"}.get(dual_agg, dual_agg.title())
        series_list.append({
            "id": f"{dual_col}-secondary",
            "name": f"{dual_agg_lbl} {dual_col}",
            "type": "line",
            "axis": 1,
            "values": [[cat, sec_map.get(cat)] for cat in categories],
            "style": {"dash": "dashed"},
        })
        has_dual = True
        default_title += f" & {dual_agg_lbl} {dual_col}"

    raw_mode = str(layout.get("area_mode") or config.get("area_mode") or "Line").strip().lower()
    mode_map = {
        "line": "line",
        "area": "area",
        "stacked area": "stacked_area",
        "stacked_area": "stacked_area",
        "100% stacked area": "stacked_area_100",
        "stacked_area_100": "stacked_area_100",
    }
    area_mode = mode_map.get(raw_mode, "line")
    try:
        area_opacity = max(0.05, min(1.0, float(layout.get("area_opacity", 0.30))))
    except (TypeError, ValueError):
        area_opacity = 0.30
    line_shape = str(layout.get("line_shape", "linear") or "linear")
    line_style = str(layout.get("line_style", "solid") or "solid").lower()
    if line_style not in {"solid", "dashed", "dotted"}:
        line_style = "solid"

    palette = _palette(layout.get("palette") or config.get("palette"))
    display = _categorical_display(layout, typography, palette)
    display.update({
        "orientation": "vertical",
        "x_title": layout.get("x_label") or x_col,
        "y_title": layout.get("y_label") or y_title,
        "dual_axis": has_dual,
        "y2_title": (layout.get("y2_label") or dual_col) if has_dual else "",
        "line_width": int(layout.get("line_width", 2)),
        "line_style": line_style,
        "markers": bool(layout.get("show_markers", True)),
        "marker_size": int(layout.get("marker_size", 6)),
        "line_shape": line_shape,
        "smooth": line_shape == "spline",
        "area_mode": area_mode,
        "area_opacity": area_opacity,
        "area_gradient": bool(layout.get("area_gradient", True)),
        "connect_nulls": bool(layout.get("connect_nulls", False)),
        "line_fill": ("tonexty" if area_mode in {"stacked_area", "stacked_area_100"}
                      else ("tozeroy" if area_mode == "area" else "none")),
        "legend": {
            **display["legend"],
            "show": bool(layout.get("show_legend", len(series_list) > 1)),
        },
    })
    dims = [x_col] + ([color_col] if color_col else []) + metrics + ([dual_col] if dual_col else [])
    title = str(layout.get("title") or default_title)
    from modules.chart_model import make_chart_model
    return make_chart_model(
        uid=str(uuid.uuid4()), chart_type="line_area", title=title,
        data={"dimensions": list(dict.fromkeys(dims)), "series": series_list},
        recipe={"version": 1, "chart_type": "line_area", "config": config,
                "layout": layout, "typography": typography},
        display=display,
        source={"engine": "polars", "revision": dataset.revision,
                "row_id": dataset.row_id},
    )


def build_distribution_charts(dataset: PolarsDataset, config: dict, *,
                              roles: Optional[dict] = None,
                              layout: Optional[dict] = None,
                              typography: Optional[dict] = None) -> list[dict]:
    """Build exact Polars histograms for selected metrics, optionally grouped.

    The legacy sampling cap is unnecessary here: Polars computes the bin
    aggregates natively without materializing every source row in Python.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_distribution_charts requires a PolarsDataset")
    config = dict(config or {})
    schema = dataset.schema
    numeric = list((roles or {}).get("numeric") or [])
    if not numeric:
        numeric = dataset.roles().get("numeric", [])
    raw_metrics = config.get("x_cols", config.get("x"))
    if isinstance(raw_metrics, str):
        raw_metrics = [raw_metrics]
    metrics = [name for name in (raw_metrics or numeric[:6])
               if name in schema and name != dataset.row_id]
    color_col = config.get("color", config.get("color_col"))
    if isinstance(color_col, (list, tuple)):
        color_col = color_col[0] if color_col else None
    if color_col in (None, "", "None") or color_col not in schema or color_col == dataset.row_id:
        color_col = None
    try:
        bins = max(5, min(200, int((layout or {}).get("histogram_bins", 35))))
    except (TypeError, ValueError):
        bins = 35
    try:
        opacity = max(0.1, min(1.0, float((layout or {}).get("histogram_opacity", 0.75))))
    except (TypeError, ValueError):
        opacity = 0.75

    palette = _palette((layout or {}).get("palette") or config.get("palette"))
    models = []
    # Pass 1: prepare bases and batch ALL min/max queries into ONE collect_all pass.
    metric_bases = []
    bound_plans = []
    for metric in metrics:
        values_expr = _numeric_values_expr(metric, schema)
        base = dataset.frame.select(
            values_expr.alias("__value"),
            (pl.col(color_col).cast(pl.String, strict=False)
             .fill_null("(Missing)").alias("__group") if color_col else
             pl.lit("__all__").alias("__group")),
        ).filter(pl.col("__value").is_not_null())
        metric_bases.append((metric, base))
        bound_plans.append(base.select(
            pl.col("__value").min().alias("__min"),
            pl.col("__value").max().alias("__max"),
        ))
    all_bounds = pl.collect_all(bound_plans) if bound_plans else []

    hist_meta = []
    hist_plans = []
    for (metric, base), bounds in zip(metric_bases, all_bounds):
        if bounds.height == 0 or bounds.item(0, "__min") is None:
            continue
        minimum = float(bounds.item(0, "__min"))
        maximum = float(bounds.item(0, "__max"))
        if not math.isfinite(minimum) or not math.isfinite(maximum):
            continue
        span = maximum - minimum
        if span == 0:
            bin_expr = pl.lit(0, dtype=pl.Int64)
        else:
            bin_expr = (((pl.col("__value") - minimum) / span * bins)
                        .floor().clip(0, bins - 1).cast(pl.Int64))
        hist_meta.append((metric, minimum, maximum, span))
        hist_plans.append(
            base.with_columns(bin_expr.alias("__bin"))
            .group_by(["__group", "__bin"]).agg(pl.len().alias("__count"))
        )

    all_grouped = pl.collect_all(hist_plans) if hist_plans else []
    for (metric, minimum, maximum, span), grouped in zip(hist_meta, all_grouped):
        if not grouped.height:
            continue
        group_totals: dict[str, int] = {}
        counts = {}
        for group, bin_index, count in grouped.iter_rows():
            g_str = str(group)
            c_int = int(count)
            counts[(g_str, int(bin_index))] = c_int
            group_totals[g_str] = group_totals.get(g_str, 0) + c_int
        # Cap high-cardinality color groups to top 24 so ECharts never gets flooded.
        if len(group_totals) > 24:
            top_groups = sorted(group_totals, key=lambda g: -group_totals[g])[:24]
            group_names = sorted(top_groups)
        else:
            group_names = sorted(group_totals)
        if not group_names:
            continue
        width = span / bins if span else 1.0
        labels = []
        for index in range(bins):
            low = minimum + width * index
            high = maximum if index == bins - 1 else minimum + width * (index + 1)
            labels.append(f"{low:,.4g}–{high:,.4g}")
        series = []
        for group in group_names:
            series.append({
                "id": str(group), "name": metric if group == "__all__" else str(group),
                "type": "bar",
                "values": [[labels[index], counts.get((group, index), 0)]
                           for index in range(bins)],
            })
        title = (f"Distribution of {metric}" +
                 (f" by {color_col}" if color_col else ""))
        display = _categorical_display(layout, typography, palette)
        display.update({"orientation": "vertical",
                        "x_title": str((layout or {}).get("x_label") or "").strip() or metric,
                        "y_title": str((layout or {}).get("y_label") or "").strip() or "Count",
                        "show_border": bool((layout or {}).get("show_border", False)),
                        "histogram_bins": bins, "histogram_opacity": opacity,
                        "histogram_overlay": display.get("bar_mode") == "overlay"})
        display["legend"]["show"] = bool(color_col)
        display["labels"]["show"] = bool((layout or {}).get("show_value_labels", True))
        models.append(make_chart_model(
            uid=str(uuid.uuid4()), chart_type="distribution",
            title=str((layout or {}).get("title") or title),
            data={"dimensions": [metric] + ([color_col] if color_col else []),
                  "series": series},
            recipe={"version": 1, "chart_type": "distribution", "config": config,
                    "layout": dict(layout or {}), "typography": dict(typography or {})},
            display=display,
            source={"engine": "polars", "revision": dataset.revision,
                    "row_id": dataset.row_id},
        ))
    return models


def build_scatter_chart(dataset: PolarsDataset, config: dict, *,
                        roles: Optional[dict] = None,
                        layout: Optional[dict] = None,
                        typography: Optional[dict] = None) -> Optional[dict]:
    """Build a scatter chart and optional fit lines from a bounded Polars sample."""
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_scatter_chart requires a PolarsDataset")
    config, schema = dict(config or {}), dataset.schema
    x_col, y_col = config.get("x_col"), config.get("y_col")
    numeric = list((roles or {}).get("numeric") or [])
    if not numeric:
        numeric = dataset.roles().get("numeric", [])
    x_col = x_col if x_col in schema else (numeric[0] if numeric else None)
    y_col = y_col if y_col in schema else (numeric[1] if len(numeric) > 1 else x_col)
    if not x_col or not y_col or x_col == dataset.row_id or y_col == dataset.row_id:
        return None
    color_col = config.get("color_col")
    size_col = config.get("size_col")
    color_col = color_col if color_col in schema and color_col not in (x_col, y_col) else None
    size_col = size_col if size_col in schema and size_col not in (x_col, y_col) else None
    trend = str(config.get("trendline", "None") or "None").strip().lower()

    max_points = 3500
    select = [
        pl.col(dataset.row_id),
        _numeric_values_expr(x_col, schema).alias("__x"),
        _numeric_values_expr(y_col, schema).alias("__y"),
    ]
    if color_col:
        select.append(pl.col(color_col).cast(pl.String, strict=False)
                      .fill_null("(Missing)").alias("__group"))
    else:
        select.append(pl.lit("__all__").alias("__group"))
    if size_col:
        select.append(_numeric_values_expr(size_col, schema).alias("__size"))
    base = (dataset.frame.select(select)
            .filter(pl.col("__x").is_not_null() & pl.col("__y").is_not_null()))
    row_count = int(base.select(pl.len()).collect().item())
    if row_count == 0:
        return None
    sampled = row_count > max_points
    if sampled:
        threshold = int((max_points / row_count) * ((1 << 64) - 1))
        base = (base.with_columns(pl.col(dataset.row_id).hash(seed=17).alias("__sample_hash"))
                .filter(pl.col("__sample_hash") <= threshold)
                .sort("__sample_hash").head(max_points))
    else:
        base = base.sort(dataset.row_id)
    points = base.drop("__sample_hash") if sampled else base
    frame = points.collect()
    if frame.height == 0:
        return None
    raw_sizes = frame.get_column("__size").to_list() if size_col else []
    valid_sizes = [float(value) for value in raw_sizes
                   if value is not None and math.isfinite(float(value))]
    size_min = min(valid_sizes) if valid_sizes else 0.0
    size_max = max(valid_sizes) if valid_sizes else 0.0
    median_size = sorted(valid_sizes)[len(valid_sizes) // 2] if valid_sizes else 0.0
    groups: dict[str, list] = {}
    for row in frame.iter_rows(named=True):
        group = str(row["__group"])
        point = [_json_scalar(row["__x"]), _json_scalar(row["__y"])]
        if size_col and valid_sizes:
            raw_size = row.get("__size")
            raw_size = (float(raw_size) if raw_size is not None
                        and math.isfinite(float(raw_size)) else median_size)
            point.append(4 + ((raw_size - size_min) / (size_max - size_min) * 24
                              if size_max > size_min else 12))
        groups.setdefault(group, []).append(point)
    if not groups:
        return None

    palette = _palette(config.get("palette"))
    series = [{"id": name, "name": y_col if name == "__all__" else name,
               "type": "scatter", "values": values}
              for name, values in sorted(groups.items())]
    if trend not in {"", "none"} and frame.height >= 3:
        # Fit on the same bounded Polars sample used for the visible points.
        # The old runner displayed an OLS line for every non-LOWESS choice;
        # implement the named UI modes explicitly as part of the new model.
        import numpy as np

        x_values = np.asarray(frame.get_column("__x").to_list(), dtype=float)
        y_values = np.asarray(frame.get_column("__y").to_list(), dtype=float)
        trend_x, trend_y = np.asarray([]), np.asarray([])
        trend_name = "Linear trend"
        try:
            if trend == "logarithmic":
                positive = x_values > 0
                fit_x, fit_y = x_values[positive], y_values[positive]
                if len(fit_x) >= 3:
                    coefficients = np.polyfit(np.log(fit_x), fit_y, 1)
                    trend_x = np.sort(fit_x)
                    trend_y = coefficients[0] * np.log(trend_x) + coefficients[1]
                    trend_name = "Logarithmic trend"
            elif trend == "polynomial":
                if len(x_values) >= 3 and np.ptp(x_values) > 0:
                    coefficients = np.polyfit(x_values, y_values, 2)
                    trend_x = np.linspace(float(x_values.min()), float(x_values.max()),
                                          min(250, max(32, len(x_values))))
                    trend_y = np.polyval(coefficients, trend_x)
                    trend_name = "Polynomial trend"
            elif trend == "moving average":
                order = np.argsort(x_values)
                trend_x = x_values[order]
                sorted_y = y_values[order]
                window = max(3, min(51, int(math.ceil(len(sorted_y) * 0.05))))
                trend_y = np.convolve(sorted_y, np.ones(window) / window, mode="same")
                trend_name = "Moving average"
            elif np.ptp(x_values) > 0:
                coefficients = np.polyfit(x_values, y_values, 1)
                trend_x = np.sort(x_values)
                trend_y = np.polyval(coefficients, trend_x)
        except (ValueError, TypeError, FloatingPointError, np.linalg.LinAlgError):
            trend_x, trend_y = np.asarray([]), np.asarray([])
        trend_values = [[float(x), float(y)] for x, y in zip(trend_x, trend_y)
                        if math.isfinite(float(x)) and math.isfinite(float(y))]
        if len(trend_values) >= 2:
            series.append({"id": "trendline", "name": trend_name,
                           "type": "line", "values": trend_values,
                           "style": {"color": "#ef4444", "dash": "dashed"}})
    correlation = None
    if not color_col and frame.height >= 3:
        try:
            correlation = frame.select(pl.corr("__x", "__y")).item()
            if correlation is not None and not math.isfinite(float(correlation)):
                correlation = None
        except Exception:
            correlation = None
    correlation_suffix = (f" · r = {float(correlation):+.3f}"
                          if correlation is not None else "")
    sample_suffix = (f" ({frame.height:,} of {row_count:,} rows)" if sampled else "")
    title = f"{x_col} vs {y_col}{correlation_suffix}{sample_suffix}"
    layout, typography = dict(layout or {}), dict(typography or {})
    display = _categorical_display(layout, typography, palette)
    display.update({
        "orientation": "vertical", "x_title": layout.get("x_label") or x_col,
        "y_title": layout.get("y_label") or y_col,
        "legend": {**display["legend"],
                   "show": bool(color_col or trend not in {"", "none"})},
        "symbol_size": int(layout.get("marker_size", 6)),
        "symbol_opacity": float(layout.get("marker_opacity", 0.8)),
        "renderer": ("svg" if str((layout or {}).get("render_mode",
                                      config.get("render_mode", "canvas"))).lower() == "svg" else "canvas"),
        # ECharts-GL is not bundled; canvas progressive rendering is the
        # offline-safe high-volume mode and is exposed as such in the UI.
        "large": str((layout or {}).get("render_mode",
                       config.get("render_mode", "canvas"))).lower() in {"canvas", "webgl"},
        "line_width": int((layout or {}).get("line_width", 2)),
        "line_shape": str((layout or {}).get("line_shape", "linear")),
        "line_fill": str((layout or {}).get("line_fill", "none")),
        "size_by_value": bool(size_col and size_max > size_min),
        "sampled": sampled, "sample_count": frame.height,
    })
    from modules.chart_model import make_chart_model
    return make_chart_model(
        uid=str(uuid.uuid4()), chart_type="scatter_plot",
        title=str(layout.get("title") or title),
        data={"dimensions": [x_col, y_col] +
              ([color_col] if color_col else []) + ([size_col] if size_col else []),
              "series": series},
        recipe={"version": 1, "chart_type": "scatter_plot", "config": config,
                "layout": layout, "typography": typography},
        display=display,
        source={"engine": "polars", "revision": dataset.revision,
                "row_id": dataset.row_id},
    )
