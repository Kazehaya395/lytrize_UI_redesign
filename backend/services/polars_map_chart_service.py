"""Map & Choropleth chart builders extracted from ``polars_chart_service``.

Contains Natural Earth boundary lookups, place/country/Admin-1 resolution,
choropleth builders, extended GeoJSON/point/cluster/heatmap layers, and
``build_map_plot_chart``. Re-exported by ``services.polars_chart_service`` for
full backward compatibility.
"""

from __future__ import annotations

from functools import lru_cache
import json
import logging
import math
from pathlib import Path
import re
from typing import Any, Iterable, Optional
import unicodedata
import uuid

import numpy as np

from modules.chart_model import make_chart_model, validate_chart_model
from modules.runtime_paths import assets_root as _assets_root_fn
from services.polars_engine import PolarsDataset, _json_scalar, pl
from services._chart_helpers import (
    _AGGREGATIONS,
    _heatmap_palette,
    _number_format,
    _numeric_values_expr,
    _palette,
    _robust_colour_bounds,
    _sample_colorscale_stops,
    _tooltip_display,
    _typography_display,
)

_ASSETS_ROOT = _assets_root_fn()

log = logging.getLogger(__name__)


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
                display["colorbar_title_size"] = int(layout.get("colorbar_title_size", 11))
                display["colorbar_title_color"] = str(layout.get("colorbar_title_color", "auto"))
                display["colorbar_tick_size"] = int(layout.get("colorbar_tick_size", 10))
                display["colorbar_tick_color"] = str(layout.get("colorbar_tick_color", "auto"))
                display["colorbar_position"] = str(layout.get("colorbar_position", "right")).lower()
                display["colorbar_orientation"] = str(layout.get("colorbar_orientation", "auto")).lower()
                display["colorbar_border"] = bool(layout.get("show_border", False))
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
        "typography": _typography_display(typography),
        "tooltip": _tooltip_display(layout, typography),
        "number_format": _number_format(layout),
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
        "map_marker_opacity": float(layout.get("marker_opacity", config.get("marker_opacity", 0.82))),
        "typography": _typography_display(typography),
        "tooltip": _tooltip_display(layout, typography),
        "number_format": _number_format(layout),
    }

    hover_dims = [
        c for c in (config.get("hover_dims") or [config.get("hover_dim1"), config.get("hover_dim2")])
        if c in schema and c != dataset.row_id
    ]
    hover_vals: list[tuple[str, str, str]] = []  # (col, agg_name, display_label)
    for key in ("hover_val1", "hover_val2"):
        hcol = config.get(key)
        if hcol not in schema or hcol == dataset.row_id:
            continue
        hagg = str(config.get(f"{key}_agg") or "sum").strip().lower()
        hagg = {"avg": "mean", "average": "mean"}.get(hagg, hagg)
        if hagg not in {"sum", "mean", "median", "count", "min", "max"}:
            hagg = "sum"
        if not schema[hcol].is_numeric():
            hagg = "count"
        hlbl = f"{'AVG' if hagg == 'mean' else hagg.upper()}({hcol})"
        hover_vals.append((hcol, hagg, hlbl))

    def _safe_float(v):
        if v is None:
            return None
        try:
            fv = float(v)
            return fv if math.isfinite(fv) else None
        except (TypeError, ValueError):
            return None

    def _agg_py(nums: list[float], agg_name: str) -> float | None:
        if not nums:
            return None
        if agg_name == "mean":
            return sum(nums) / len(nums)
        if agg_name == "median":
            sn = sorted(nums)
            m = len(sn) // 2
            return sn[m] if len(sn) % 2 else (sn[m - 1] + sn[m]) / 2.0
        if agg_name == "min":
            return min(nums)
        if agg_name == "max":
            return max(nums)
        if agg_name == "count":
            return float(len(nums))
        return sum(nums)

    def _append_hover_aggs(sel_cols: list[str], agg_list: list, exclude: set[str]) -> list[tuple[str, str]]:
        extras: list[tuple[str, str]] = []
        for idx_d, dc in enumerate(hover_dims):
            if dc in exclude:
                continue
            if dc not in sel_cols:
                sel_cols.append(dc)
            al = f"__ly_hdim_{idx_d}"
            agg_list.append(pl.col(dc).drop_nulls().first().alias(al))
            extras.append((al, str(dc)))
        for idx_v, (vc, va, vlbl) in enumerate(hover_vals):
            if vc in exclude:
                continue
            if vc not in sel_cols:
                sel_cols.append(vc)
            al = f"__ly_hval_{idx_v}"
            agg_list.append(_map_agg_expr(vc, va, schema).alias(al))
            extras.append((al, vlbl))
        return extras

    if map_mode.startswith("flow"):
        olat, olon = config.get("origin_lat_col"), config.get("origin_lon_col")
        dlat, dlon = config.get("dest_lat_col"), config.get("dest_lon_col")
        ocol, dcol = config.get("origin_col"), config.get("dest_col")
        has_coord_cols = bool(olat in schema and olon in schema and dlat in schema and dlon in schema)
        if has_coord_cols:
            sel = [olat, olon, dlat, dlon]
            if ocol in schema and ocol not in sel:
                sel.append(ocol)
            if dcol in schema and dcol not in sel:
                sel.append(dcol)
            if value_col and value_col not in sel:
                sel.append(value_col)
            flow_hover_aggs: list = []
            flow_extras = _append_hover_aggs(sel, flow_hover_aggs, {olat, olon, dlat, dlon})
            lf = dataset.frame.select(list(dict.fromkeys(sel))).with_columns(
                parse_coordinate_expr(olat, schema.get(olat)).alias("__olat"),
                parse_coordinate_expr(olon, schema.get(olon)).alias("__olon"),
                parse_coordinate_expr(dlat, schema.get(dlat)).alias("__dlat"),
                parse_coordinate_expr(dlon, schema.get(dlon)).alias("__dlon"),
            ).filter(
                pl.col("__olat").is_between(-90, 90) & pl.col("__olon").is_between(-180, 180)
                & pl.col("__dlat").is_between(-90, 90) & pl.col("__dlon").is_between(-180, 180)
                & ~((pl.col("__olat") == 0.0) & (pl.col("__olon") == 0.0))
                & ~((pl.col("__dlat") == 0.0) & (pl.col("__dlon") == 0.0))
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
            aggs.extend(flow_hover_aggs)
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
            flow_extras = _append_hover_aggs(sel, aggs, {ocol, dcol})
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
                    rec = {
                        ocol: row[ocol], dcol: row[dcol],
                        "__olon": oc[0], "__olat": oc[1], "__dlon": dc[0], "__dlat": dc[1],
                        "__ly_count": row["__ly_count"], "__ly_metric": row.get("__ly_metric"),
                    }
                    for _al, _lbl in flow_extras:
                        rec[_al] = row.get(_al)
                    grouped.append(rec)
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
                "details": {
                    "Origin": o_lbl,
                    "Destination": d_lbl,
                    "Trips": int(row.get("__ly_count") or 0),
                    "Distance (km)": round(dist, 1),
                    **{_lbl: row.get(_al) for _al, _lbl in flow_extras if row.get(_al) is not None},
                },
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
        for c in (route_col, time_col, value_col, *hover_dims, *(vc for vc, _va, _vl in hover_vals)):
            if c and c not in sel:
                sel.append(c)
        lf = dataset.frame.select(sel).with_columns(
            parse_coordinate_expr(lat, schema.get(lat)).alias("__ly_lat"),
            parse_coordinate_expr(lon, schema.get(lon)).alias("__ly_lon"),
        ).filter(
            pl.col("__ly_lat").is_between(-90, 90)
            & pl.col("__ly_lon").is_between(-180, 180)
            & ~((pl.col("__ly_lat") == 0.0) & (pl.col("__ly_lon") == 0.0))
        )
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
                nums = [fv for p in pts if (fv := _safe_float(p.get(value_col))) is not None]
                agg_res = _agg_py(nums, agg)
                if agg_res is not None:
                    val = agg_res
            rt_details = {"Route": rk, "Waypoints": len(coords), "Distance (km)": round(dist, 2)}
            for dc in hover_dims:
                dv = next((p.get(dc) for p in pts if p.get(dc) is not None), None)
                if dv is not None:
                    rt_details[str(dc)] = dv
            for vc, va, vlbl in hover_vals:
                if va == "count":
                    cnt = sum(1 for p in pts if p.get(vc) is not None)
                    rt_details[vlbl] = cnt
                else:
                    vnums = [fv for p in pts if (fv := _safe_float(p.get(vc))) is not None]
                    vres = _agg_py(vnums, va)
                    if vres is not None:
                        rt_details[vlbl] = round(vres, 4)
            items.append({
                "name": rk, "coords": coords, "value": val,
                "details": rt_details,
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
        sel = [geom_col] + ([loc_col] if loc_col else []) + ([value_col] if value_col else []) + hover_dims + [vc for vc, _va, _vl in hover_vals]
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
            props = {"name": fname, "value": val if val is not None else 1.0}
            for dc in hover_dims:
                if row.get(dc) is not None:
                    props[str(dc)] = row.get(dc)
            for vc, _va, vlbl in hover_vals:
                if row.get(vc) is not None:
                    props[vlbl] = row.get(vc)
            features.append({
                "type": "Feature",
                "id": fname,
                "properties": props,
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
                          "values": [[f["properties"]["name"], f["properties"].get("value", 1.0), f["properties"]["name"], {k: v for k, v in f["properties"].items() if k not in ("name", "value")}] for f in features]}]},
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
        "map_marker_opacity": (float(layout.get("marker_opacity", config.get("marker_opacity", 0.82)))
                               if not color_only_mode else
                               float(layout.get("marker_opacity", config.get("marker_opacity", 0.45))) * 0.5),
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
        "typography": _typography_display(typography),
        "tooltip": _tooltip_display(layout, typography),
        "number_format": _number_format(layout),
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
