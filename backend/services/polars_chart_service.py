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
from services._chart_helpers import (
    _AGGREGATIONS,
    _heatmap_palette,
    _interp_hex_color,
    _number_format,
    _numeric_values_expr,
    _is_auto_palette,
    _palette,
    _robust_colour_bounds,
    _sample_colorscale_stops,
    _tooltip_display,
    _typography_display,
)



# ---------------------------------------------------------------------------
# Semantic Layer Metric resolution for charts
# ---------------------------------------------------------------------------

_METRIC_CONFIG_KEYS = (
    "y", "y_cols", "metric", "metrics", "value", "val", "val_col",
    "size", "z", "color_metric",
    "dual_y", "dual_y_col", "dual_y_cols", "dual_y_ts",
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
        _m_unit = (
            first_spec.normalized_units()
            if hasattr(first_spec, "normalized_units")
            else str(first_spec.unit or "auto").strip().lower()
        )
        _m_dec = (
            first_spec.normalized_decimals()
            if hasattr(first_spec, "normalized_decimals")
            else first_spec.decimals
        )
        if _m_unit and _m_unit != "auto" and not lay.get("value_unit"):
            lay["value_unit"] = _m_unit
        if isinstance(_m_dec, int) and "value_decimals" not in lay:
            lay["value_decimals"] = _m_dec
        elif isinstance(_m_dec, str) and _m_dec.strip().isdigit() and "value_decimals" not in lay:
            lay["value_decimals"] = int(_m_dec.strip())
        if "number_format" not in lay and (_m_unit != "auto" or isinstance(_m_dec, int)):
            lay["number_format"] = {
                "units": _m_unit or "auto",
                "decimals": _m_dec if isinstance(_m_dec, int) else "auto",
            }

    preagg_ds = ensure_dataset(qres.df, source="semantic-query")
    semantic_meta = {
        "metric_ids": [metric_id_from_ref(r) for r in metric_refs],
        "metric_refs": list(metric_refs),
        "metric_columns": list(qres.metric_columns),
        "dimensions": list(dims),
        "grain_tables": list(qres.grains_used),
    }
    return preagg_ds, cfg, lay, semantic_meta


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

    ``0``/absent/unparseable -> None (show all categories without capping).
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
    return None if value == 0 else value


_SORTS = {
    "value (desc)": "value_desc", "value ↓": "value_desc",
    "value (asc)": "value_asc", "value ↑": "value_asc",
    "category (a-z)": "category_asc", "category a→z": "category_asc", "cat_asc": "category_asc",
    "category (z-a)": "category_desc", "category z→a": "category_desc", "cat_desc": "category_desc",
}

log = logging.getLogger(__name__)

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

    raw_ann_size = layout.get("heatmap_annotation_size") if "heatmap_annotation_size" in layout else None
    if raw_ann_size is not None:
        annotation_size = raw_ann_size
    else:
        annotation_size = (typography.get("value_label_size")
                           or prev_labels.get("font_size") or 10)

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


def _legend_display(layout: Optional[dict], typography: Optional[dict]) -> dict:
    """Return normalized legend display dict for native chart models."""
    layout = dict(layout or {})
    typography = dict(typography or {})
    legend_position = str(layout.get("legend_position", "Bottom Center"))
    position = legend_position.lower()
    orientation = str(layout.get("legend_orientation", "Auto")).lower()
    if orientation == "auto":
        orientation = "vertical" if position in {"left", "right"} else "horizontal"
    click_raw = str(layout.get("legend_itemclick", "toggle")).lower()
    click_mode = (
        False if click_raw in ("false", "none")
        else ("single" if click_raw in ("toggleothers", "single") else True)
    )
    return {
        "show": bool(layout.get("show_legend", True)),
        "position": position,
        "layout": orientation,
        "title": layout.get("legend_title", ""),
        "font_size": typography.get("legend_item_size", 11),
        "title_font_size": typography.get("legend_title_size", 12),
        "click": click_mode,
        "order": layout.get("legend_order", "normal"),
    }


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
        "palette_mode": "auto" if _is_auto_palette((layout or {}).get("palette")) else "custom",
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
                    uid: Optional[str] = None,
                    data_model: Any = None) -> Optional[dict]:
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
    if sort in ("alpha_asc", "alpha_desc"):
        _pie_order = _resolve_category_sort_order(dimension, config, data_model=data_model)
        if _pie_order:
            _ord_idx = {str(v): i for i, v in enumerate(_pie_order)}
            _cats = list(result["data"].get("categories") or [])
            if len(_cats) == len(values):
                _pairs = list(zip(_cats, values))
                _pairs.sort(key=lambda p: (0, _ord_idx[str(p[0])]) if str(p[0]) in _ord_idx else (1, str(p[0])), reverse=(sort == "alpha_desc"))
                result["data"]["categories"] = [p[0] for p in _pairs]
                result["data"]["series"][0]["values"] = [p[1] for p in _pairs]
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
    result["display"]["center_total_agg"] = operation
    if metric is not None and operation in ("mean", "median"):
        try:
            _expr = pl.col(metric).cast(pl.Float64, strict=False)
            if schema.get(metric) is not None and schema[metric].is_float():
                _expr = _expr.fill_nan(None)
            _agg_expr = _expr.mean() if operation == "mean" else _expr.median()
            _overall = dataset.frame.select(_agg_expr.alias("__ly_cv")).collect().item()
            if _overall is not None and math.isfinite(float(_overall)):
                result["display"]["center_total_value"] = float(_overall)
        except Exception:
            pass
    return validate_chart_model(result)


def apply_pie_display_options(model: dict, layout: dict,
                              typography: dict) -> dict:
    """Apply live Layout/Typography settings directly to a Pie ChartModel."""
    model = validate_chart_model(model)
    result = dict(model)
    pal_override = (layout or {}).get("palette")
    palette = (_palette(pal_override) if pal_override
               else list((model.get("display") or {}).get("palette") or []))
    prev_display = model.get("display") or {}
    center_agg = prev_display.get("center_total_agg")
    center_val = prev_display.get("center_total_value")
    if not center_agg:
        prev_cfg = (model.get("recipe") or {}).get("config") or {}
        if prev_cfg:
            _m = prev_cfg.get("y")
            if isinstance(_m, (list, tuple)):
                _m = _m[0] if _m else None
            if _m in (None, "", "None"):
                center_agg = "count"
            else:
                center_agg = _AGGREGATIONS.get(
                    str(prev_cfg.get("agg", "Avg")).strip().lower(), "mean"
                )
    result["display"] = _display(layout, typography, palette)
    if center_agg:
        result["display"]["center_total_agg"] = center_agg
    if center_val is not None:
        result["display"]["center_total_value"] = center_val
    title = str((layout or {}).get("title") or "").strip()
    if title:
        result["title"] = title
    result["recipe"] = {**dict(model.get("recipe") or {}),
                        "layout": dict(layout or {}),
                        "typography": dict(typography or {})}
    return validate_chart_model(result)


def _resolve_category_sort_order(
    dimension: str,
    config: Optional[dict] = None,
    data_model: Any = None,
) -> Optional[list[str]]:
    """Return explicit or model-defined category sort order for *dimension*."""
    cfg = config or {}
    explicit = cfg.get("sort_order")
    if isinstance(explicit, (list, tuple)) and explicit:
        return [str(v) for v in explicit]
    sort_orders = cfg.get("sort_orders")
    if isinstance(sort_orders, dict):
        hit = sort_orders.get(dimension)
        if isinstance(hit, (list, tuple)) and hit:
            return [str(v) for v in hit]
    model = data_model if data_model is not None else cfg.get("data_model")
    if model is None or not hasattr(model, "get_sort_by"):
        return None
    dim_str = str(dimension or "")
    candidates: list[tuple[str, str]] = []
    if "." in dim_str:
        tbl, col = dim_str.split(".", 1)
        candidates.append((tbl, col))
    default_tbl = getattr(model, "default_table", None)
    if default_tbl:
        candidates.append((default_tbl, dim_str))
    for tbl_name in (getattr(model, "tables", None) or {}):
        pair = (tbl_name, dim_str)
        if pair not in candidates:
            candidates.append(pair)
    for tbl_name, col_name in candidates:
        try:
            sort_col = model.get_sort_by(tbl_name, col_name)
        except Exception:
            sort_col = None
        if not sort_col or sort_col == col_name:
            continue
        try:
            ref_df = model.get_frame(tbl_name)
            if ref_df is not None and col_name in ref_df.columns and sort_col in ref_df.columns:
                ordered = (
                    ref_df.lazy()
                    .select([
                        pl.col(col_name).cast(pl.String, strict=False).alias("__cat"),
                        pl.col(sort_col),
                    ])
                    .drop_nulls(subset=["__cat"])
                    .unique(subset=["__cat"], keep="first")
                    .sort(sort_col, nulls_last=True)
                    .collect()["__cat"]
                    .to_list()
                )
                if ordered:
                    return [str(v) for v in ordered]
        except Exception:
            continue
    return None


def build_categorical_charts(dataset: PolarsDataset, config: dict, *,
                             roles: Optional[dict] = None,
                             layout: Optional[dict] = None,
                             typography: Optional[dict] = None,
                             data_model: Any = None) -> list[dict]:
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
    # Top N = 0 means show all categories; positive N folds the tail into
    # Other (N) using the exact source-row aggregate.
    _raw_cat_top_n = config.get("top_n", 0)
    try:
        top_n = int(_raw_cat_top_n) if int(_raw_cat_top_n or 0) > 0 else None
    except (TypeError, ValueError):
        top_n = None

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
            sort_order = _resolve_category_sort_order(dimension, config, data_model=data_model)
            if sort_order and sort in ("category_asc", "category_desc"):
                rank = {cat: idx for idx, cat in enumerate(sort_order)}
                has_other = bool(values and "Other (" in str(values[-1][0]))
                other_row = [values[-1]] if has_other else []
                core_rows = list(values[:-1] if has_other else values)
                core_rows.sort(
                    key=lambda item: (rank.get(str(item[0]), len(rank)), str(item[0])),
                    reverse=(sort == "category_desc"),
                )
                values = core_rows + other_row
                model["data"]["series"][0]["values"] = values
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
                "bar_opacity": max(0.2, min(1.0, float((layout or {}).get("bar_opacity", 0.75) or 0.75))),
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
        "bar_opacity": max(0.2, min(1.0, float((layout or {}).get("bar_opacity", 0.75) or 0.75))),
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
    corr_method = str(config.get("method") or "pearson").strip().lower()
    triangle = str(config.get("triangle") or "full").strip().lower()
    if corr_method == "spearman":
        expressions = [pl.col(name).cast(pl.Float64, strict=False)
                       .fill_nan(None).rank(method="average").alias(f"__c{i}")
                       for i, name in enumerate(columns)]
    else:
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
            if triangle == "lower" and column_index > row_index:
                value = None
            elif triangle == "upper" and column_index < row_index:
                value = None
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
                               max_categories: int = 40,
                               data_model: Any = None) -> Optional[dict]:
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

    def _apply_sort_order(labels, custom_order):
        if not custom_order:
            return labels
        ord_map = {str(v): i for i, v in enumerate(custom_order)}
        return sorted(labels, key=lambda lbl: (0, ord_map[str(lbl)]) if str(lbl) in ord_map else (1, str(lbl)))

    all_rows = _apply_sort_order(
        category_order(row_categories, row_categories),
        _resolve_category_sort_order(index_col, config, data_model=data_model),
    )
    all_columns = _apply_sort_order(
        category_order(column_categories, column_categories),
        _resolve_category_sort_order(columns_col, config, data_model=data_model),
    )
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

    # Compute column-wise summary totals and the overall Grand Total for the
    # pinned bottom summary row (Matrix Grand Totals).
    col_totals_map = {}
    grand_total = None
    try:
        col_frame = dataset.frame.select(
            pl.col(columns_col).alias("__col"),
            pl.col(values_col).alias("__metric"),
        )
        valid_cols = pl.col("__col").is_not_null()
        if dataset.schema[columns_col].is_float():
            valid_cols = valid_cols & ~pl.col("__col").is_nan()
        if operation == "count":
            agg_expr = pl.col("__metric").count().alias("__total")
        else:
            agg_expr = _aggregate_expression(operation, "__metric").alias("__total")
        col_tot_df, grand_df = pl.collect_all([
            col_frame.filter(valid_cols).group_by("__col").agg(agg_expr),
            dataset.frame.select(pl.col(values_col).alias("__metric")).select(agg_expr),
        ])
        col_totals_map = {
            str(_json_scalar(r["__col"])): _json_scalar(r["__total"])
            for r in col_tot_df.to_dicts()
        }
        grand_dicts = grand_df.to_dicts()
        if grand_dicts:
            grand_total = _json_scalar(grand_dicts[0].get("__total"))
    except Exception:
        col_totals_map = {}
        grand_total = None

    grand_label = {
        "sum": "Grand Total", "mean": "Overall Average",
        "median": "Overall Median", "min": "Overall Minimum",
        "max": "Overall Maximum", "count": "Grand Count",
    }.get(operation, "Grand Total")
    col_totals_row = [
        grand_label,
        *[col_totals_map.get(str(column)) for column in columns],
        grand_total,
    ]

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
    _raw_style_mode = str(layout.get("table_style_mode") or "").strip().lower()
    if _raw_style_mode not in {"clean", "heat", "data_bars"}:
        _raw_style_mode = "heat" if bool(layout.get("table_heat_enabled", False)) else "clean"
    _raw_show_as = str(layout.get("table_show_values_as", "actual") or "actual").strip().lower()
    if _raw_show_as not in {"actual", "pct_row", "pct_col", "pct_grand"}:
        _raw_show_as = "actual"
    _typo = dict(typography or {})
    table_display = {
        "table_is_pivot": True,
        "table_row_label": str(index_col),
        "table_col_label": str(columns_col),
        "table_metric_name": f"{operation.upper()}({values_col})" if values_col else operation.upper(),
        "table_agg": operation,
        "table_col_totals": col_totals_row,
        "table_has_row_total": bool(layout.get("table_show_row_totals", True)),
        "table_has_col_total": bool(layout.get("table_show_col_totals", True)),
        "table_style_mode": _raw_style_mode,
        "table_show_values_as": _raw_show_as,
        "table_heat_enabled": _raw_style_mode == "heat",
        "table_heat_color": str(layout.get("table_heat_color", "#3b82f6")),
        "table_font_size": int(layout.get("table_font_size", 11)),
        "table_header_font_size": int(layout.get("table_header_font_size", 12)),
        "table_row_height": int(layout.get("table_row_height", 28)),
        "table_header_height": int(layout.get("table_header_height", 32)),
        "table_header_labels": dict(layout.get("table_header_labels") or {}) if isinstance(layout.get("table_header_labels"), dict) else {},
        "show_border": bool(layout.get("show_border", False)),
        "table_index_align": str(layout.get("table_index_align", "left")),
        "table_data_align": str(layout.get("table_data_align", "right")),
        "table_number_format": str(layout.get("table_number_format", ",.2f")),
        "number_format": _number_format(layout),
        "table_font_color": str(layout.get("table_font_color", "auto")),
        "table_header_color": str(layout.get("table_header_color", "#4f46e5")),
        "table_stripe_even_color": str(layout.get("table_stripe_even_color", "auto")),
        "table_stripe_odd_color": str(layout.get("table_stripe_odd_color", "auto")),
        "theme_mode": str(_typo.get("theme_mode") or table_theme),
        "table_hierarchy": hierarchy_meta,
        "table_font_family": str(_typo.get("family", "Inter")),
        "table_header_font_family": str(_typo.get(
            "header_family", _typo.get("family", "Inter"))),
        "title_size": int(_typo.get("header_size", 20)),
        "title_color": str(_typo.get("header_color", "auto")),
        "title_font_style": str(_typo.get("header_font_style", "Bold")),
        "title_align": _header_align(_typo.get("header_align")),
        "text_color": str(_typo.get("axis_tick_color", "auto")),
        "tooltip": {
            "font_size": int(_typo.get("tooltip_size", 12)),
            "color": str(_typo.get("tooltip_color", "auto")),
            "labels": dict(_typo.get("tooltip_labels") or {}),
        },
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


def build_data_table_chart(dataset: PolarsDataset, config: dict, *,
                           roles: Optional[dict] = None,
                           layout: Optional[dict] = None,
                           typography: Optional[dict] = None) -> Optional[dict]:
    """Build a multi-column flat Data Table ChartModel from a PolarsDataset.

    Unlike ``build_matrix_table_chart`` (which builds a 2D cross-tab), this
    builder renders arbitrary selected columns side-by-side — mixing text,
    formatted numeric scores, dates, and status/badge strings — ideal for
    executive scorecard and summary tables built from raw or derived tables.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_data_table_chart requires a PolarsDataset")
    config, layout, typography = (
        dict(config or {}),
        dict(layout or {}),
        dict(typography or {}),
    )
    schema = dataset.schema
    avail_cols = [c for c in schema if c != dataset.row_id]
    if not avail_cols:
        return None

    req_cols = config.get("columns")
    if isinstance(req_cols, str):
        req_cols = [c.strip() for c in req_cols.split(",") if c.strip()]
    if isinstance(req_cols, (list, tuple)) and req_cols:
        cols = [str(c) for c in req_cols if str(c) in schema and str(c) != dataset.row_id]
    else:
        cols = avail_cols[:12]
    if not cols:
        cols = avail_cols[:12]

    frame = dataset.frame.select(cols)
    sort_col = str(config.get("sort_col") or "").strip()
    sort_dir = str(config.get("sort_dir") or "asc").strip().lower()
    if sort_col and sort_col in cols:
        is_desc = sort_dir.startswith("desc") or ("↓" in sort_dir) or sort_dir in ("value_desc", "z_a")
        frame = frame.sort(sort_col, descending=is_desc)

    max_rows = int(config.get("top_n_rows") or config.get("max_rows") or 200)
    max_rows = max(1, min(max_rows, 2000))
    collected = frame.head(max_rows).collect()
    if collected.height == 0:
        return None

    table_rows = [
        [_json_scalar(row.get(c)) for c in cols]
        for row in collected.to_dicts()
    ]

    table_col_totals: list[Any] = []
    if bool(config.get("show_totals", False)):
        for idx, c in enumerate(cols):
            if idx == 0:
                table_col_totals.append("Total")
            elif schema[c].is_numeric():
                try:
                    table_col_totals.append(_json_scalar(collected[c].sum()))
                except Exception:
                    table_col_totals.append(None)
            else:
                table_col_totals.append(None)

    try:
        from desktop.theme import current_mode
        table_theme = current_mode()
    except Exception:
        table_theme = "light"

    table_display = {
        "table_font_size": int(layout.get("table_font_size", 11)),
        "table_header_font_size": int(layout.get("table_header_font_size", 12)),
        "table_row_height": int(layout.get("table_row_height", 28)),
        "table_header_height": int(layout.get("table_header_height", 32)),
        "table_header_labels": dict(layout.get("table_header_labels") or {}) if isinstance(layout.get("table_header_labels"), dict) else {},
        "show_border": bool(layout.get("show_border", False)),
        "table_index_align": str(layout.get("table_index_align", "left")),
        "table_data_align": str(layout.get("table_data_align", "right")),
        "table_number_format": str(layout.get("table_number_format", ",.2f")),
        "number_format": _number_format(layout),
        "table_font_color": str(layout.get("table_font_color", "auto")),
        "table_header_color": str(layout.get("table_header_color", "#4f46e5")),
        "table_stripe_even_color": str(layout.get("table_stripe_even_color", "auto")),
        "table_stripe_odd_color": str(layout.get("table_stripe_odd_color", "auto")),
        "table_heat_enabled": bool(layout.get("table_heat_enabled", False)),
        "table_heat_color": str(layout.get("table_heat_color", "#3b82f6")),
        "table_style_mode": str(layout.get("table_style_mode", "default")),
        "table_has_row_total": False,
        "table_col_totals": table_col_totals,
        "tooltip": _tooltip_display(layout),
        "theme_mode": str(typography.get("theme_mode") or table_theme),
        "table_hierarchy": [],
        "table_font_family": str(typography.get("family", "Inter")),
        "table_header_font_family": str(
            typography.get("header_family", typography.get("family", "Inter"))
        ),
        "title_size": int(typography.get("header_size", 20)),
        "title_color": str(typography.get("header_color", "auto")),
        "title_font_style": str(typography.get("header_font_style", "Bold")),
        "title_align": _header_align(typography.get("header_align")),
        "text_color": str(typography.get("axis_tick_color", "auto")),
        "chart_background": "transparent",
    }
    default_title = f"Data Table ({len(cols)} columns)"
    return make_chart_model(
        uid=str(uuid.uuid4()),
        chart_type="data_table",
        title=str(layout.get("title") or default_title),
        data={
            "dimensions": list(cols),
            "series": [
                {
                    "id": "data_table",
                    "name": "Data Table",
                    "type": "table",
                    "values": table_rows,
                }
            ],
        },
        recipe={
            "version": 1,
            "chart_type": "data_table",
            "config": config,
            "layout": layout,
            "typography": typography,
        },
        display=table_display,
        source={
            "engine": "polars",
            "revision": dataset.revision,
            "row_id": dataset.row_id,
        },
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
                     multiplier: float, method: str = "iqr") -> Optional[dict]:
    """Calculate IQR fences and source row IDs for one numeric column."""
    schema = dataset.schema
    dtype = schema.get(column)
    if dtype is None or column == dataset.row_id or not dtype.is_numeric():
        return None
    value = pl.col(column)
    if dtype.is_float():
        value = pl.when(value.is_finite()).then(value).otherwise(None)
    mkey = str(method or "iqr").strip().lower().replace("-", "").replace(" ", "")
    stats = dataset.frame.select(
        pl.len().alias("row_count"),
        value.count().alias("count"),
        value.quantile(0.25, interpolation="linear").alias("q1"),
        value.quantile(0.50, interpolation="linear").alias("median"),
        value.quantile(0.75, interpolation="linear").alias("q3"),
        value.mean().alias("mean"),
        value.std(ddof=1).alias("std"),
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
    if mkey == "zscore":
        mu = float(stats.get("mean") or 0.0)
        sd = float(stats.get("std") or 0.0)
        lower = mu - float(multiplier) * sd
        upper = mu + float(multiplier) * sd
        method_label = "Z-Score"
    elif mkey == "mad":
        med = float(stats.get("median") or 0.0)
        mad_val = dataset.frame.select((value - med).abs().median().alias("mad")).collect().item()
        mad = float(mad_val or 0.0)
        scaled_mad = 1.4826 * mad
        lower = med - float(multiplier) * scaled_mad
        upper = med + float(multiplier) * scaled_mad
        method_label = "MAD"
    else:
        lower = q1 - float(multiplier) * iqr
        upper = q3 + float(multiplier) * iqr
        method_label = "IQR" 
    outside = value.is_not_null() & ((value < lower) | (value > upper))
    out_rows = (dataset.frame.filter(outside)
                .select(dataset.row_id, column).sort(dataset.row_id).collect())
    row_count = int(stats.get("row_count") or 0)
    row_ids = [int(row[dataset.row_id]) for row in out_rows.to_dicts()]
    return {
        "q1": q1, "q3": q3, "iqr": iqr, "lo": lower, "hi": upper, "method": method_label,
        "out_count": len(row_ids),
        "pct": round(len(row_ids) / row_count * 100, 2) if row_count else 0.0,
        "row_ids": row_ids,
        "row_count": row_count,
        "row_id_min": int(stats["row_id_min"] or 0),
        "row_id_max": int(stats["row_id_max"] or 0),
    }


def detect_outliers_polars(dataset: PolarsDataset, columns: list,
                           multiplier: float = 1.5, method: str = "iqr") -> dict:
    """Return IQR results and stable snapshot row IDs using Polars."""
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("detect_outliers_polars requires a PolarsDataset")
    multiplier = float(multiplier)
    if not math.isfinite(multiplier) or multiplier < 0:
        raise ValueError("IQR multiplier must be a finite non-negative number")
    results = {}
    for column in dict.fromkeys(str(name) for name in (columns or [])):
        summary = _outlier_summary(dataset, column, multiplier, method=method)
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
                         method: str = "iqr",
                         layout: Optional[dict] = None,
                         typography: Optional[dict] = None,
                         roles: Optional[dict] = None,  # accepted for a uniform builder signature; columns are explicit
                         render_mode: str = "canvas",
                         normal_sample_limit: int = 8_000,
                         outlier_sample_limit: int = 20_000) -> list[dict]:
    """Build ECharts scatter models with Polars-computed IQR fences.

    The summary and row-ID list remain exact. Only rendered points are bounded
    for large normal/outlier sets, and the title records when point sampling
    was needed.
    """
    if not isinstance(dataset, PolarsDataset):
        raise TypeError("build_outlier_charts requires a PolarsDataset")
    layout = dict(layout or {})
    typography = dict(typography or {})
    schema = dataset.schema
    models = []
    for column, info in detect_outliers_polars(
            dataset, columns, multiplier, method=method).items():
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
        default_title = (f"Outliers — {column} ({info['out_count']:,} detected"
                         f"{sample_note})")
        title = str(layout.get("title") or "").strip() or default_title
        _rm = str(layout.get("render_mode") or render_mode or "canvas").strip().lower()
        _rm = "canvas" if _rm == "webgl" else (_rm if _rm in ("svg", "canvas") else "canvas")
        _leg = _legend_display(layout, typography)
        _leg["show"] = bool(layout.get("show_legend", True))
        models.append(make_chart_model(
            uid=str(uuid.uuid4()), chart_type="scatter_plot", title=title,
            data={"dimensions": [dataset.row_id, column], "series": series},
            recipe={"version": 1, "chart_type": "outlier",
                    "config": {"column": column, "multiplier": multiplier,
                               "method": str(method or "iqr"), "render_mode": _rm},
                    "layout": layout,
                    "typography": typography},
            display={
                "title_size": int(typography.get("header_size", 18)),
                "text_color": str(typography.get("axis_tick_color", "auto")),
                "typography": _typography_display(typography),
                "x_title": str(layout.get("x_label") or "").strip() or "Source row ID",
                "y_title": str(layout.get("y_label") or "").strip() or column,
                "symbol_size": int(layout.get("marker_size", 6) or 6),
                "symbol_opacity": float(layout.get("marker_opacity", 0.6) if layout.get("marker_opacity") is not None else 0.6),
                "render_mode": _rm,
                "show_grid": bool(layout.get("show_grid", True)),
                "show_border": bool(layout.get("show_border", False)),
                "number_format": _number_format(layout),
                "tooltip": _tooltip_display(layout),
                "legend": _leg,
                "labels": {"show": False}, "chart_background": "transparent",
                "outlier_summary": {
                    **{k: info[k] for k in ("q1", "q3", "iqr", "lo", "hi", "out_count", "pct")},
                    "method": info.get("method", "IQR"),
                },
                "point_sampling": {"normal": normal_sampled,
                                    "outlier": outlier_sampled},
            },
            source={
                "engine": "polars", "revision": dataset.revision,
                "row_id": dataset.row_id,
                "notice": (
                    f"{info.get('method', 'IQR')} · {info['out_count']:,} outliers "
                    f"({info['pct']:.1f}%) · Fences [{info['lo']:.4g}, {info['hi']:.4g}]"
                ),
            },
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
        sample = (dataset.frame.head(sample_count)
                  .select([dataset.row_id] + heat_columns).collect())
        sample_dicts = sample.to_dicts()
        row_labels = [str(row[dataset.row_id]) for row in sample_dicts]
        cells = []
        for row_index, row in enumerate(sample_dicts):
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


# Map & Choropleth builders extracted to services/polars_map_chart_service.py
from services.polars_map_chart_service import (  # noqa: E402,F401
    _natural_earth_lookup,
    _resolve_place_lookup,
    _geo_norm,
    _map_binary_flag,
    _map_agg_expr,
    build_choropleth_chart,
    _haversine_km,
    _build_extended_geo_layer,
    build_map_plot_chart,
)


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
        "palette_mode": "auto" if _is_auto_palette((layout or {}).get("palette")) else "custom",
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
                   "color": (typography.get("value_label_color")
                             if typography.get("value_label_color") not in (None, "", "auto")
                             else layout.get("value_label_color", "auto"))},
        "bar_mode": str(layout.get("bar_mode", "group")).lower(),
        "bar_opacity": max(0.2, min(1.0, float(layout.get("bar_opacity", 0.75) or 0.75))),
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
    _rose_disp = dict(model.get("display") or {})
    _rose_leg = dict(_rose_disp.get("legend") or {})
    _rose_leg["show"] = bool(layout.get("show_legend", True))
    model["display"] = {**_rose_disp,
                         "donut": False,
                         "inner_radius": 0.0,
                         "legend": _rose_leg,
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
    elif kind == "radial_gauge":
        val_row = dataset.frame.select(metric_agg_expr).collect().to_dicts()
        raw_val = val_row[0].get("__value") if val_row else None
        val = float(_json_scalar(raw_val) or 0.0) if raw_val is not None else 0.0
        if not math.isfinite(val):
            return _empty_adv("Radial Gauge", f"No finite numeric values in '{metric or 'Rows'}'.", [])

        target_mode = str(config.get("target_mode") or "").strip().lower()
        raw_target_col = config.get("target_col")
        is_row_count_target = str(raw_target_col or "").strip().lower() == "row count"
        target_col = None if (
            raw_target_col in ("", "None", None, "Row count")
            or raw_target_col not in schema
            or raw_target_col == dataset.row_id
        ) else raw_target_col

        def _opt_float(raw):
            if raw is None:
                return None
            s = str(raw).strip()
            if not s or s.lower() in {"auto", "none", "null"}:
                return None
            try:
                fv = float(s.replace(",", ""))
                return fv if math.isfinite(fv) else None
            except (TypeError, ValueError):
                return None

        # Priority: explicit Layout override -> Generate Manual number -> Generate Column aggregation
        g_target = _opt_float(layout.get("gauge_target"))
        target_label = "Target"
        if g_target is None and target_mode in {"manual", "manual number", ""}:
            manual_t = _opt_float(config.get("target_value"))
            if manual_t is not None:
                g_target = manual_t
                target_label = "Target"
        if g_target is None and target_mode in {"column", "column aggregation", ""} and (target_col is not None or is_row_count_target):
            raw_t_agg = str(config.get("target_agg") or operation or "mean").strip()
            t_cfg = {"agg": raw_t_agg}
            t_entity = target_col if raw_t_agg.lower() in {"nunique", "distinct", "distinct count"} else None
            t_op, t_expr, t_err = _resolve_adv_agg(dataset, t_cfg, schema, target_col, t_entity)
            if not t_err:
                t_row = dataset.frame.select(t_expr.alias("__target")).collect().to_dicts()
                raw_t = t_row[0].get("__target") if t_row else None
                if raw_t is not None:
                    tv = float(_json_scalar(raw_t) or 0.0)
                    if math.isfinite(tv):
                        g_target = tv
                        t_agg_lbl = {"sum": "Sum", "mean": "Avg", "median": "Median",
                                     "min": "Min", "max": "Max", "count": "Count",
                                     "nunique": "Distinct"}.get(t_op, t_op.upper())
                        target_label = f"Target ({t_agg_lbl}({target_col or 'Rows'}))"

        g_min = _opt_float(layout.get("gauge_min"))
        g_max = _opt_float(layout.get("gauge_max"))
        ref_hi = max(val, g_target if g_target is not None else val)
        ref_lo = min(val, g_target if g_target is not None else val)
        if g_min is None:
            g_min = 0.0 if ref_lo >= 0.0 else float(math.floor(ref_lo * 1.15))
        if g_max is None or g_max <= g_min:
            if 0.0 <= ref_hi <= 100.0 and g_min == 0.0:
                g_max = 100.0
            elif ref_hi > g_min:
                span = ref_hi - g_min
                mag = 10.0 ** math.floor(math.log10(max(span, 1e-9)))
                g_max = float(math.ceil((ref_hi * 1.2) / mag) * mag)
            else:
                g_max = g_min + 100.0

        span = max(g_max - g_min, 1e-9)
        pct_of_max = round(((val - g_min) / span) * 100.0, 2)
        pct_of_target = round((val / g_target) * 100.0, 2) if (g_target is not None and abs(g_target) > 1e-12) else None
        delta_target = round(val - g_target, 4) if g_target is not None else None

        data = {
            "dimensions": [],
            "series": [{"id": metric or "count", "name": metric_name, "type": "gauge", "values": [[metric_name, val]]}],
            "gauge": {
                "value": val,
                "min": g_min,
                "max": g_max,
                "target": g_target,
                "target_label": target_label,
                "pct_of_max": pct_of_max,
                "pct_of_target": pct_of_target,
                "delta_target": delta_target,
                "metric_name": metric_name,
            },
        }
        title = f"Radial Gauge: {metric_name}"
        notice_str = ""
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
        for key in ("family", "header_family", "pie_center_total_family"):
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
            _rose_leg = dict(result["display"].get("legend") or {})
            _rose_leg["show"] = bool((layout or {}).get(
                "show_legend", (previous_display.get("legend") or {}).get("show", True)))
            result["display"]["legend"] = _rose_leg
            result["recipe"] = {**dict(result.get("recipe") or {}),
                                "layout": dict(layout or {}),
                                "typography": dict(typography or {})}
        result["display"]["theme_mode"] = theme_mode
        return _finish_display(result)
    if model.get("chart_type") in {"sankey", "sunburst", "calendar_heatmap",
                                   "waterfall", "funnel", "radial_gauge",
                                   "globe_extruded_map"}:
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
            "sankey_draggable": bool((layout or {}).get("sankey_draggable", previous.get("sankey_draggable", True))),
            "sankey_link_opacity": max(0.1, min(100.0, float((layout or {}).get("sankey_link_opacity", previous.get("sankey_link_opacity", 48)) or 48))),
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
            "calendar_year_label": bool((layout or {}).get("calendar_year_label", previous.get("calendar_year_label", True))),
            "colorbar_position": str((layout or {}).get("colorbar_position", previous.get("colorbar_position", "bottom"))).lower(),
            "waterfall_start": (lambda _v, _fb: float(_v) if str(_v).strip() not in ("", "None") else float(_fb))(
                (layout or {}).get("waterfall_start", previous.get("waterfall_start", 0)),
                previous.get("waterfall_start", 0) or 0,
            ),
            "waterfall_connectors": bool(layout.get("waterfall_connectors", previous.get("waterfall_connectors", True))),
            "waterfall_labels": bool(layout.get("waterfall_labels", previous.get("waterfall_labels", True))),
            "increase_color": str(layout.get("increase_color", previous.get("increase_color", "#10b981"))),
            "decrease_color": str(layout.get("decrease_color", previous.get("decrease_color", "#ef4444"))),
            "total_color": str(layout.get("total_color", previous.get("total_color", "#6366f1"))),
            "funnel_border_color": str(layout.get("funnel_border_color", previous.get("funnel_border_color", "#ffffff"))),
            "funnel_border_width": max(0, min(8, int((layout or {}).get("funnel_border_width", previous.get("funnel_border_width", 1)) or 0))),
            "labels": {
                **dict(previous.get("labels") or {}),
                "show": bool((layout or {}).get("show_value_labels", (previous.get("labels") or {}).get("show", True))),
            },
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
            "gauge_style": str((layout or {}).get("gauge_style", previous.get("gauge_style", "progress"))),
            "gauge_arc": str((layout or {}).get("gauge_arc", previous.get("gauge_arc", "220"))),
            "gauge_min": (layout or {}).get("gauge_min", previous.get("gauge_min", "")),
            "gauge_max": (layout or {}).get("gauge_max", previous.get("gauge_max", "")),
            "gauge_target": (layout or {}).get("gauge_target", previous.get("gauge_target", "")),
            "gauge_show_pointer": bool((layout or {}).get("gauge_show_pointer", previous.get("gauge_show_pointer", True))),
            "gauge_show_progress": bool((layout or {}).get("gauge_show_progress", previous.get("gauge_show_progress", True))),
            "gauge_show_ticks": bool((layout or {}).get("gauge_show_ticks", previous.get("gauge_show_ticks", True))),
            "gauge_value_color": str((layout or {}).get("gauge_value_color", previous.get("gauge_value_color", "")) or ""),
            "gauge_target_color": str((layout or {}).get("gauge_target_color", previous.get("gauge_target_color", "")) or ""),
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
            "number_format": num_fmt,
            "typography": _typography_display(typography) if typography else previous.get("typography", _typography_display({})),
            "legend": _legend_display(layout, typography) if (layout or typography) else previous.get("legend", _legend_display({}, {})),
            "tooltip": _tooltip_display(layout, typography) if (layout or typography) else previous.get("tooltip", _tooltip_display({}, {})),
            "palette": _palette(layout["palette"], theme_mode=theme_mode) if layout.get("palette") else previous.get("palette", _palette(None, theme_mode=theme_mode)),
            "palette_mode": "auto" if _is_auto_palette(layout.get("palette") if "palette" in layout else previous.get("palette_mode")) else "custom",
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
        _map_leg = _legend_display(layout, typography)
        result["display"] = {
            **previous,
            "text_color": str(typography.get("axis_tick_color",
                                               previous.get("text_color", "auto"))),
            "title_size": int(typography.get("header_size", previous.get("title_size", 20))),
            "title_align": _header_align(typography.get("header_align", previous.get("title_align", "left"))),
            "title_weight": (
                700 if "bold" in str(typography.get("header_font_style", "")).lower()
                else (previous.get("title_weight", 600) if not typography.get("header_font_style") else 600)
            ),
            "title_color": str(typography.get("header_color", previous.get("title_color", "auto"))),
            "typography": _typography_display(typography) if typography else previous.get("typography", _typography_display({})),
            "tooltip": _tooltip_display(layout, typography) if (layout or typography) else previous.get("tooltip", _tooltip_display({}, {})),
            "heatmap_colors": palette,
            "legend": {
                **prev_legend,
                **_map_leg,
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
            "map_size_by_value": (
                bool(layout["size_by_value"])
                if "size_by_value" in layout
                else bool(recipe_config.get("size_col") or previous.get("map_size_by_value", False))
            ),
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
            "bar_opacity": max(0.2, min(1.0, float(layout.get("bar_opacity", previous.get("bar_opacity", 0.75)) or 0.75))),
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
        _prev_mode = str(previous.get("table_style_mode") or "").strip().lower()
        if _prev_mode not in {"clean", "heat", "data_bars"}:
            _prev_mode = "heat" if bool(previous.get("table_heat_enabled", False)) else "clean"
        _mode = str(layout.get("table_style_mode") or "").strip().lower()
        if _mode not in {"clean", "heat", "data_bars"}:
            if "table_heat_enabled" in layout:
                _mode = "heat" if bool(layout.get("table_heat_enabled")) else "clean"
            else:
                _mode = _prev_mode
        _show_as = str(layout.get("table_show_values_as", previous.get("table_show_values_as", "actual")) or "actual").strip().lower()
        if _show_as not in {"actual", "pct_row", "pct_col", "pct_grand"}:
            _show_as = "actual"
        _prev_tip = previous.get("tooltip") if isinstance(previous.get("tooltip"), dict) else {}
        _tip_labels = typography.get("tooltip_labels") if isinstance(typography.get("tooltip_labels"), dict) else _prev_tip.get("labels", {})
        result["display"] = {
            **previous,
            "theme_mode": theme_mode,
            "table_style_mode": _mode,
            "table_show_values_as": _show_as,
            "table_has_row_total": bool(layout.get("table_show_row_totals", previous.get("table_has_row_total", True))),
            "table_has_col_total": bool(layout.get("table_show_col_totals", previous.get("table_has_col_total", True))),
            "table_font_size": int(layout.get("table_font_size", previous.get("table_font_size", 11))),
            "table_header_font_size": int(layout.get("table_header_font_size", previous.get("table_header_font_size", 12))),
            "table_row_height": int(layout.get("table_row_height", previous.get("table_row_height", 28))),
            "table_header_height": int(layout.get("table_header_height", previous.get("table_header_height", 32))),
            "table_header_labels": (
                dict(layout.get("table_header_labels") or {})
                if "table_header_labels" in layout and isinstance(layout.get("table_header_labels"), dict)
                else dict(previous.get("table_header_labels") or {})
            ),
            "show_border": bool(layout.get("show_border", previous.get("show_border", False))),
            "table_index_align": str(layout.get("table_index_align", previous.get("table_index_align", "left"))),
            "table_data_align": str(layout.get("table_data_align", previous.get("table_data_align", "right"))),
            "table_number_format": str(layout.get("table_number_format", previous.get("table_number_format", ",.2f"))),
            "number_format": _number_format(layout) if layout.get("number_format") is not None else (previous.get("number_format") or _number_format(layout)),
            "table_font_color": str(layout.get("table_font_color", previous.get("table_font_color", "auto"))),
            "table_header_color": str(layout.get("table_header_color", previous.get("table_header_color", "#4f46e5"))),
            "table_stripe_even_color": str(layout.get("table_stripe_even_color", previous.get("table_stripe_even_color", "auto"))),
            "table_stripe_odd_color": str(layout.get("table_stripe_odd_color", previous.get("table_stripe_odd_color", "auto"))),
            "table_heat_enabled": _mode == "heat",
            "table_heat_color": str(layout.get("table_heat_color", previous.get("table_heat_color", "#3b82f6"))),
            "table_font_family": str(typography.get("family", previous.get("table_font_family", "Inter"))),
            "table_header_font_family": str(typography.get("header_family", typography.get("family", previous.get("table_header_font_family", "Inter")))),
            "title_size": int(typography.get("header_size", previous.get("title_size", 20))),
            "title_font_style": str(typography.get("header_font_style", previous.get("title_font_style", "Bold"))),
            "title_align": _header_align(typography.get("header_align", previous.get("title_align", "left"))),
            "title_color": str(typography.get("header_color", previous.get("title_color", "auto"))),
            "text_color": str(typography.get("axis_tick_color", previous.get("text_color", "auto"))),
            "tooltip": {
                "font_size": int(typography.get("tooltip_size", _prev_tip.get("font_size", 12))),
                "color": str(typography.get("tooltip_color", _prev_tip.get("color", "auto"))),
                "labels": dict(_tip_labels or {}),
            },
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
        _hm_layout = dict(layout or {})
        _hm_typo = dict(typography or {})
        result["display"] = dict(previous)
        result["display"].update({
            "text_color": _hm_typo.get(
                "axis_tick_color", previous.get("text_color", "auto")),
            "title_size": int(_hm_typo.get("header_size", previous.get("title_size", 20))),
            "title_color": str(_hm_typo.get("header_color", previous.get("title_color", "auto"))),
            "title_align": _header_align(_hm_typo.get("header_align", previous.get("title_align", "left"))),
            "title_weight": (
                700 if "bold" in str(_hm_typo.get("header_font_style", "")).lower()
                else (previous.get("title_weight", 600) if not _hm_typo.get("header_font_style") else 600)
            ),
            "typography": _typography_display(_hm_typo) if _hm_typo else previous.get("typography", _typography_display({})),
            "tooltip": _tooltip_display(_hm_layout, _hm_typo) if (_hm_layout or _hm_typo) else previous.get("tooltip", _tooltip_display({}, {})),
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
            "line_style": (lambda _ls: _ls if _ls in {"solid", "dashed", "dotted"} else "solid")(
                str((layout or {}).get("line_style", previous.get("line_style", "solid")) or "solid").lower()
            ),
            "markers": bool((layout or {}).get("show_markers", previous.get("markers", True))),
            "marker_size": int((layout or {}).get("marker_size", previous.get("marker_size", 6))),
            "line_shape": str((layout or {}).get(
                "line_shape", previous.get("line_shape", "linear"))),
            "smooth": str((layout or {}).get(
                "line_shape", previous.get("line_shape", "linear"))) == "spline",
            "line_fill": (layout or {}).get("line_fill", previous.get("line_fill", "none")),
            "connect_nulls": bool((layout or {}).get("connect_nulls", previous.get("connect_nulls", False))),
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
            layout["show_legend"] if "show_legend" in layout else (previous.get("legend") or {}).get("show", False))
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
            "line_style": (lambda _ls: _ls if _ls in {"solid", "dashed", "dotted"} else "dashed")(
                str((layout or {}).get("line_style", previous.get("line_style", "dashed")) or "dashed").lower()
            ),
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
    def _col_list(raw):
        if raw in (None, "", "None"):
            return []
        if isinstance(raw, str):
            return [raw] if raw not in ("", "None") else []
        if isinstance(raw, (list, tuple)):
            return list(dict.fromkeys(str(c) for c in raw if c not in (None, "", "None")))
        return []

    primary_metrics = [
        c for c in (_col_list(config.get("y")) or _col_list(config.get("y_cols")))
        if c in schema and c != dataset.row_id
    ]
    if not primary_metrics:
        num_pool = list((roles or {}).get("numeric") or [])
        fallback = next((col for col in num_pool if col in schema and col != dataset.row_id), None)
        if fallback:
            primary_metrics = [fallback]
    if not primary_metrics:
        return None
    if date_col not in schema or date_col == dataset.row_id:
        return None
    metric = primary_metrics[0]

    raw_dual = (
        config.get("dual_y_cols")
        or config.get("dual_y_ts")
        or config.get("dual_y")
        or config.get("dual_y_col")
    )
    dual_metrics = [
        c for c in _col_list(raw_dual)
        if c in schema and c != dataset.row_id and c not in primary_metrics
    ]
    if len(primary_metrics) > 1 or dual_metrics:
        base_cfg = dict(config)
        for k in ("dual_y_ts", "dual_y_col", "dual_y_cols", "dual_y"):
            base_cfg.pop(k, None)
        prim_charts = []
        for pm in primary_metrics:
            pm_cfg = dict(base_cfg)
            pm_cfg["y"] = pm
            pm_cfg["y_cols"] = [pm]
            ch = build_time_series_chart(
                dataset, pm_cfg, roles=roles, layout=layout, typography=typography)
            if ch is not None:
                prim_charts.append((pm, ch))
        sec_charts = []
        sec_agg = config.get("dual_y_agg") or config.get("agg", "Avg")
        for sm in dual_metrics:
            sm_cfg = dict(base_cfg)
            sm_cfg["y"] = sm
            sm_cfg["y_cols"] = [sm]
            sm_cfg["agg"] = sec_agg
            ch = build_time_series_chart(
                dataset, sm_cfg, roles=roles, layout=layout, typography=typography)
            if ch is not None:
                sec_charts.append((sm, ch))
        if not prim_charts and not sec_charts:
            return None
        anchor = prim_charts[0][1] if prim_charts else sec_charts[0][1]
        merged = dict(anchor)
        merged["data"] = dict(anchor["data"])
        merged_series = []
        for pm, ch in prim_charts:
            for s in list(ch["data"].get("series") or []):
                s_copy = dict(s)
                s_copy["axis"] = 0
                merged_series.append(s_copy)
        for sm, ch in sec_charts:
            for s in list(ch["data"].get("series") or []):
                s_copy = dict(s)
                s_copy["id"] = f"{sm}-secondary"
                s_copy["axis"] = 1
                s_style = dict(s_copy.get("style") or {})
                s_style.setdefault("dash", "dashed")
                s_copy["style"] = s_style
                merged_series.append(s_copy)
        merged["data"]["series"] = merged_series
        merged["data"]["dimensions"] = list(dict.fromkeys(
            [date_col] + [pm for pm, _ in prim_charts] + [sm for sm, _ in sec_charts]
        ))
        if (layout or {}).get("title"):
            merged["title"] = str((layout or {}).get("title"))
        elif len(prim_charts) == 1 and len(sec_charts) == 1:
            merged["title"] = f"{prim_charts[0][1]['title']} & {sec_charts[0][1]['title']}"
        else:
            p_names = [pm for pm, _ in prim_charts]
            s_names = [sm for sm, _ in sec_charts]
            p_join = ", ".join(p_names[:3]) + (f" (+{len(p_names) - 3})" if len(p_names) > 3 else "")
            x_lbl = (anchor.get("display") or {}).get("x_title") or date_col
            op_lbl = _AGGREGATIONS.get(str(config.get("agg", "Avg")).strip().lower(), "mean").title()
            title_txt = f"{op_lbl} {p_join} by {x_lbl}" if p_names else ""
            if s_names:
                s_join = ", ".join(s_names[:2]) + (f" (+{len(s_names) - 2})" if len(s_names) > 2 else "")
                s_op_lbl = _AGGREGATIONS.get(str(sec_agg).strip().lower(), "mean").title()
                title_txt = f"{title_txt} & {s_op_lbl} {s_join}" if title_txt else f"{s_op_lbl} {s_join} by {x_lbl}"
            merged["title"] = title_txt
        merged["display"] = dict(anchor.get("display") or {})
        has_dual = bool(sec_charts)
        s_names_all = [sm for sm, _ in sec_charts]
        y2_default = ", ".join(s_names_all[:2]) + (f" (+{len(s_names_all) - 2})" if len(s_names_all) > 2 else "")
        merged["display"].update({
            "dual_axis": has_dual,
            "y2_title": ((layout or {}).get("y2_label") or y2_default) if has_dual else "",
            "legend": {
                **dict(merged["display"].get("legend") or {}),
                "show": bool((layout or {}).get("show_legend", len(merged_series) > 1)),
            },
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
        valid_lazy = base.filter(pl.col("__metric").is_not_null())
        total_raw = int(valid_lazy.select(pl.len()).collect().item())
        if total_raw > 4000:
            n_buckets = 2000
            sorted_lazy = (
                valid_lazy
                .sort(["__date", dataset.row_id])
                .select("__date", "__metric")
                .with_row_index("__pos")
            )
            bucketed_lazy = sorted_lazy.with_columns(
                ((pl.col("__pos").cast(pl.Int64) * n_buckets) // total_raw).alias("__bkt")
            )
            extremes_lazy = bucketed_lazy.group_by("__bkt", maintain_order=True).agg(
                pl.col("__pos").sort_by("__metric").first().alias("__lo_pos"),
                pl.col("__date").sort_by("__metric").first().alias("__lo_date"),
                pl.col("__metric").sort_by("__metric").first().alias("__lo_val"),
                pl.col("__pos").sort_by("__metric").last().alias("__hi_pos"),
                pl.col("__date").sort_by("__metric").last().alias("__hi_date"),
                pl.col("__metric").sort_by("__metric").last().alias("__hi_val"),
            )
            lo_lazy = extremes_lazy.select(
                pl.col("__lo_pos").alias("__pos"),
                pl.col("__lo_date").alias("__date"),
                pl.col("__lo_val").alias("__metric"),
            )
            hi_lazy = extremes_lazy.select(
                pl.col("__hi_pos").alias("__pos"),
                pl.col("__hi_date").alias("__date"),
                pl.col("__hi_val").alias("__metric"),
            )
            ends_lazy = sorted_lazy.filter(
                (pl.col("__pos") == 0) | (pl.col("__pos") == total_raw - 1)
            )
            raw_df = (
                pl.concat([lo_lazy, hi_lazy, ends_lazy])
                .unique(subset=["__pos"])
                .sort("__pos")
                .select("__date", "__metric")
                .collect()
            )
            _raw_sampling_info = {
                "downsampled": True,
                "original_points": int(total_raw),
                "displayed_points": int(raw_df.height),
            }
        else:
            raw_df = (
                valid_lazy
                .sort(["__date", dataset.row_id])
                .select("__date", "__metric")
                .collect()
            )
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
                    "line_style": (lambda _ls: _ls if _ls in {"solid", "dashed", "dotted"} else "solid")(
                        str((layout or {}).get("line_style", "solid") or "solid").lower()
                    ),
                    "markers": bool((layout or {}).get("show_markers", True)),
                    "marker_size": int((layout or {}).get("marker_size", 6)),
                    "line_shape": str((layout or {}).get("line_shape", "linear")),
                    "smooth": str((layout or {}).get("line_shape", "linear")) == "spline",
                    "line_fill": (layout or {}).get("line_fill", "none"),
                    "connect_nulls": bool((layout or {}).get("connect_nulls", False)),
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
                          typography: Optional[dict] = None,
                          data_model: Any = None) -> Optional[dict]:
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

    raw_dual = config.get("dual_y_cols", config.get("dual_y", config.get("dual_y_col")))
    if isinstance(raw_dual, str):
        _dual_candidates = [raw_dual] if raw_dual not in ("", "None") else []
    elif isinstance(raw_dual, (list, tuple)):
        _dual_candidates = list(dict.fromkeys(str(c) for c in raw_dual if c not in (None, "", "None")))
    else:
        _dual_candidates = []
    dual_metrics = [
        c for c in _dual_candidates
        if c in schema and c not in metrics and c != dataset.row_id
    ]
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
    sort_order = _resolve_category_sort_order(x_col, config, data_model=data_model)
    sort_rank = {cat: idx for idx, cat in enumerate(sort_order)} if sort_order else None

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
        categories = [str(v) for v in x_totals["__x"].to_list()]
        if sort_rank is not None and sort_mode in ("category_asc", "category_desc"):
            categories.sort(
                key=lambda c: (sort_rank.get(c, len(sort_rank)), c),
                reverse=(sort_mode == "category_desc"),
            )
        if top_n > 0:
            categories = categories[:top_n]
        cat_set = set(categories)
        grouped = grouped.filter(pl.col("__x").is_in(list(cat_set)))
        # Keep all series groups (no hardcoded Top 12 legend cap)
        top_groups = (
            grouped.group_by("__g")
            .agg(pl.col("__val").abs().sum().alias("__gtot"))
            .sort(["__gtot", "__g"], descending=[True, False], nulls_last=True)
            ["__g"].to_list()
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
        # Detect sparse 1:1 / N:1 hierarchy splits (e.g. country x city) where
        # each split series has <= 1 non-null X point and ECharts cannot draw
        # connecting lines; render primary split series as bars for readability.
        non_null_counts = [
            sum(1 for _, v in s["values"] if v is not None)
            for s in series_list
        ]
        sparse_split_notice = ""
        if (
            len(series_list) >= 2
            and sum(1 for c in non_null_counts if c <= 1) / len(series_list) >= 0.8
        ):
            for s in series_list:
                s["type"] = "bar"
            sparse_split_notice = (
                f"Each '{color_col}' maps to a single '{x_col}' — shown as bars for readability."
            )
        default_title = f"{agg_label} {primary_metric} by {x_col} (split by {color_col})"
        y_title = f"{agg_label} {primary_metric}"
    else:
        sparse_split_notice = ""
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
        if sort_rank is not None and sort_mode in ("category_asc", "category_desc"):
            _rows = grouped.to_dicts()
            _rows.sort(
                key=lambda r: (sort_rank.get(str(r["__x"]), len(sort_rank)), str(r["__x"])),
                reverse=(sort_mode == "category_desc"),
            )
            if top_n > 0:
                _rows = _rows[:top_n]
            categories = [str(r["__x"]) for r in _rows]
            for i, m in enumerate(metrics):
                series_list.append({
                    "id": m,
                    "name": f"{agg_label} {m}" if len(metrics) > 1 else m,
                    "type": "line",
                    "values": [[categories[idx], _json_scalar(_rows[idx][f"__m_{i}"])]
                               for idx in range(len(categories))],
                })
        else:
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
    if dual_metrics:
        sec_agg_exprs = [_agg_expr(dm, dual_agg).alias(f"__sec_{i}") for i, dm in enumerate(dual_metrics)]
        sec_df = (
            dataset.frame
            .select([x_expr] + [pl.col(dm) for dm in dual_metrics])
            .filter(pl.col("__x").is_in(categories))
            .group_by("__x")
            .agg(sec_agg_exprs)
            .collect()
        )
        dual_agg_lbl = {"mean": "Mean", "sum": "Sum", "median": "Median",
                        "count": "Count", "min": "Min", "max": "Max"}.get(dual_agg, dual_agg.title())
        sec_x_list = [str(v) for v in sec_df["__x"].to_list()]
        for i, dm in enumerate(dual_metrics):
            sec_vals = sec_df[f"__sec_{i}"].to_list()
            sec_map = {sec_x_list[idx]: _json_scalar(sec_vals[idx]) for idx in range(len(sec_x_list))}
            series_list.append({
                "id": f"{dm}-secondary",
                "name": f"{dual_agg_lbl} {dm}",
                "type": "line",
                "axis": 1,
                "values": [[cat, sec_map.get(cat)] for cat in categories],
                "style": {"dash": "dashed"},
            })
        has_dual = True
        sec_joined = ", ".join(dual_metrics[:2]) + (f" (+{len(dual_metrics) - 2})" if len(dual_metrics) > 2 else "")
        default_title += f" & {dual_agg_lbl} {sec_joined}"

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
        "y2_title": (
            layout.get("y2_label")
            or (", ".join(dual_metrics[:2]) + (f" (+{len(dual_metrics) - 2})" if len(dual_metrics) > 2 else ""))
        ) if has_dual else "",
        **({"adv_notice": sparse_split_notice} if sparse_split_notice else {}),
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
    dims = [x_col] + ([color_col] if color_col else []) + metrics + dual_metrics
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
        "line_style": (lambda _ls: _ls if _ls in {"solid", "dashed", "dotted"} else "dashed")(
            str((layout or {}).get("line_style", "dashed") or "dashed").lower()
        ),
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
