"""Self-contained HTML export for validated semantic chart models (static snapshots + optional live slicer/KPI engine)."""

from __future__ import annotations

from typing import Optional

import base64
import json
import logging
import math
import re
import threading
from collections import OrderedDict
from html import escape

from modules.board_model import BOARD_VERSION, validate_board
from modules.chart_model import validate_chart_model
from modules.runtime_paths import assets_root

log = logging.getLogger(__name__)


# --- Process-local caches ----------------------------------------------------
# board_to_html is called for every preview rebuild; the bundled runtime and
# the serialized payload do not change between builds of the same session, so
# re-reading, re-escaping and re-dumping them each time was seconds of pure
# waste on the report path.
_ASSET_CACHE: dict = OrderedDict()
_ASSET_CACHE_MAX = 24
_SCRIPT_CACHE: dict = OrderedDict()
_SCRIPT_CACHE_MAX = 8
_PAYLOAD_JSON_CACHE: OrderedDict = OrderedDict()
_PAYLOAD_JSON_CACHE_MAX = 2
_NOTICES_CACHE: dict = {}
_GEOJSON_CACHE: dict = OrderedDict()
_GEOJSON_CACHE_MAX = 6
_CACHE_LOCK = threading.RLock()


def _cached_file_text(path):
    """Perform cached file text."""
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _CACHE_LOCK:
        hit = _ASSET_CACHE.get(key)
        if hit is not None:
            _ASSET_CACHE.move_to_end(key)
            return hit
    text = path.read_text(encoding="utf-8")
    with _CACHE_LOCK:
        _ASSET_CACHE[key] = text
        while len(_ASSET_CACHE) > _ASSET_CACHE_MAX:
            _ASSET_CACHE.popitem(last=False)
    return text


def _script_source(path):
    """A pinned JS asset with script-terminators escaped, cached."""
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _CACHE_LOCK:
        hit = _SCRIPT_CACHE.get(key)
        if hit is not None:
            _SCRIPT_CACHE.move_to_end(key)
            return hit
    text = _cached_file_text(path)
    if text is None:
        return None
    prepared = re.sub(r"</script", r"<\/script", text, flags=re.IGNORECASE)
    with _CACHE_LOCK:
        _SCRIPT_CACHE[key] = prepared
        while len(_SCRIPT_CACHE) > _SCRIPT_CACHE_MAX:
            _SCRIPT_CACHE.popitem(last=False)
    return prepared


def _dumps_payload_cached(payload):
    """Serialize the live-data payload once per payload object.

    The payload dict is produced by the inputs worker and shared by reference;
    nothing mutates it, so the serialized form can be reused verbatim. Falls
    back to a straight dump when called with an object we have not seen.
    """
    if not isinstance(payload, dict):
        return _script_safe(json.dumps(payload, ensure_ascii=False,
                                       separators=(",", ":"), allow_nan=False))
    key = id(payload)
    with _CACHE_LOCK:
        hit = _PAYLOAD_JSON_CACHE.get(key)
        if hit and hit[0] is payload:
            _PAYLOAD_JSON_CACHE.move_to_end(key)
            return hit[1]
    dumped = _script_safe(json.dumps(payload, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False))
    # Keep a strong reference so id() cannot be recycled while cached.
    max_slots = 1 if len(dumped) >= 8 * 1024 * 1024 else _PAYLOAD_JSON_CACHE_MAX
    with _CACHE_LOCK:
        if max_slots == 1:
            _PAYLOAD_JSON_CACHE.clear()
        _PAYLOAD_JSON_CACHE[key] = (payload, dumped)
        while len(_PAYLOAD_JSON_CACHE) > max_slots:
            _PAYLOAD_JSON_CACHE.popitem(last=False)
    return dumped


def clear_export_caches() -> None:
    """Clear large serialized payload and GeoJSON caches to free RAM."""
    with _CACHE_LOCK:
        _PAYLOAD_JSON_CACHE.clear()
        _GEOJSON_CACHE.clear()


def _notices_cached(source, map_notice):
    """Perform notices cached."""
    key = tuple(sorted(source)) + (hash(map_notice),)
    with _CACHE_LOCK:
        hit = _NOTICES_CACHE.get(key)
        if hit is not None:
            return hit
    notices = "\n\n".join(
        f"--- {name} ---\n{source[name]}"
        for name in ("LICENSE", "NOTICE", "LICENSE-d3"))
    notices += "\n\n--- Map boundary data ---\n" + map_notice
    with _CACHE_LOCK:
        _NOTICES_CACHE.clear()
        _NOTICES_CACHE[key] = notices
    return notices



# ---------------------------------------------------------------------------
# One image contract, shared by the picker, the validator and the messages.
#
# These three used to disagree, which is how the reported failure happened:
#   * the picker's filter offered *.bmp and accepted files up to 4 MiB,
#   * this validator accepted only png/jpeg/webp/gif,
#   * and its error message said "under 12 MiB" while the code checked 16.
# Choosing a BMP therefore aborted the ENTIRE export (and the live preview)
# with a message about megabytes that had nothing to do with the problem.
#
# The payload limit applies to the BASE64 text, because that is what is
# embedded; 12 MiB of base64 is ~9 MiB of image. It is stated once and used
# everywhere.
IMAGE_MAX_BASE64_BYTES = 12 * 1024 * 1024
IMAGE_FORMATS = ("png", "jpeg", "jpg", "webp", "gif", "bmp")
IMAGE_MAX_RAW_BYTES = 4 * 1024 * 1024


def _portable_image_uri(value: object) -> str:
    """Validate bounded base64 raster data for fully portable HTML exports.

    Raises ValueError with a message that names the ACTUAL problem (format vs
    size vs corrupt data) instead of blaming the size for everything.
    """
    if not isinstance(value, str):
        raise ValueError("Portable images must be embedded as data:image URIs")
    match = re.fullmatch(
        r"data:image/([A-Za-z0-9.+\-]+);base64,([A-Za-z0-9+/=]+)", value,
        re.I)
    if not match:
        raise ValueError(
            "Image must be embedded as a data:image URI (a file path or "
            "file:// URL cannot travel inside an exported report)")
    fmt = match.group(1).lower().split("+")[0]
    if fmt not in IMAGE_FORMATS:
        raise ValueError(
            f"Unsupported image format '{fmt}' (supported: "
            f"{', '.join(IMAGE_FORMATS)})")
    payload = match.group(2)
    if len(payload) > IMAGE_MAX_BASE64_BYTES:
        raise ValueError(
            f"Image is too large to embed: {len(payload) / (1024 * 1024):.1f} MB "
            f"of base64, limit {IMAGE_MAX_BASE64_BYTES // (1024 * 1024)} MB")
    try:
        base64.b64decode(payload, validate=True)
    except Exception as exc:
        raise ValueError("Image data is not valid base64") from exc
    return value


def _script_safe(value: str) -> str:
    """Keep serialized JSON from terminating its containing script element."""
    return (value.replace("<", "\\u003c")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"))


def _map_geojson_for_models(models) -> dict:
    """Load only allow-listed bundled map assets needed by exported models."""
    root = assets_root() / "echarts" / "maps" / "natural-earth"
    # Canonical assets plus lightweight 110m/50m variants (avoid loading 13 MB admin1-10m when 50m is requested).
    allowed = {"countries-50m": "countries-50m.geojson",
               "admin1-10m": "admin1-10m.geojson",
               "countries-110m": "countries-110m.geojson",
               "admin1-50m": "admin1-50m.geojson"}
    fallbacks = {"countries-110m": "countries-50m.geojson",
                 "admin1-50m": "admin1-10m.geojson"}
    requested = set()
    for model in models:
        map_data = (model.get("data") or {}).get("map") or {}
        asset = map_data.get("asset")
        if model.get("chart_type") in {"map_plot"} and asset in allowed:
            requested.add(asset)
    result = {}
    for asset in sorted(requested):
        path = root / allowed[asset]
        if not path.is_file() and asset in fallbacks:
            path = root / fallbacks[asset]
        if not path.is_file():
            continue
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        with _CACHE_LOCK:
            hit = _GEOJSON_CACHE.get(key)
            if hit is not None:
                _GEOJSON_CACHE.move_to_end(key)
        if hit is None:
            # Store compact raw JSON string rather than parsed Python dict to save ~5x RAM
            hit = _script_safe(path.read_text(encoding="utf-8"))
            with _CACHE_LOCK:
                _GEOJSON_CACHE[key] = hit
                while len(_GEOJSON_CACHE) > _GEOJSON_CACHE_MAX:
                    _GEOJSON_CACHE.popitem(last=False)
        result[asset] = hit
    return result


def _map_register_script(assets: dict) -> str:
    # Each asset registers under the current id AND the legacy id saved
    # models may reference, so old sessions render unchanged.
    """Map register script."""
    ids = {"countries-50m": ("lytrize_ne_countries_50m", "lytrize_ne_countries_110m"),
           "admin1-10m": ("lytrize_ne_admin1_10m", "lytrize_ne_admin1_50m"),
           "countries-110m": ("lytrize_ne_countries_50m", "lytrize_ne_countries_110m"),
           "admin1-50m": ("lytrize_ne_admin1_10m", "lytrize_ne_admin1_50m")}
    parts = []
    for asset, raw_or_obj in assets.items():
        raw_json = _script_safe(raw_or_obj) if isinstance(raw_or_obj, str) else _script_safe(
            json.dumps(raw_or_obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        )
        parts.append(json.dumps(asset) + ":" + raw_json)
    payload = "{" + ",".join(parts) + "}"
    return ("const lytrizeMapAssets=JSON.parse(" + _script_safe(json.dumps(payload)) + ");" +
            "Object.keys(lytrizeMapAssets).forEach(function(asset){" +
            "const ids=(" + json.dumps(ids) + ")[asset];" +
            "ids.forEach(function(id){echarts.registerMap(id,{geoJSON:lytrizeMapAssets[asset]});});"
            "});")


def _map_dataset_notice() -> str:
    """Map dataset notice."""
    metadata = assets_root() / "echarts" / "maps" / "natural-earth" / "metadata.json"
    try:
        details = json.loads(metadata.read_text(encoding="utf-8"))
        return (f"Natural Earth Vector {details.get('version', 'unknown')}; "
                f"{details.get('attribution', 'Public domain')}; generalized cartographic boundaries")
    except Exception:
        return "Natural Earth Vector; generalized cartographic boundaries; public domain"


def _smooth_svg_path(coords: list[tuple[float, float]]) -> str:
    """Smooth monotone-friendly cubic Bezier path across (x, y) coords."""
    if not coords:
        return ""
    if len(coords) == 1:
        return f"M {coords[0][0]:.1f} {coords[0][1]:.1f}"
    parts = [f"M {coords[0][0]:.1f} {coords[0][1]:.1f}"]
    for i in range(len(coords) - 1):
        x0, y0 = coords[i]
        x1, y1 = coords[i + 1]
        cx = (x0 + x1) * 0.5
        parts.append(f"C {cx:.1f} {y0:.1f}, {cx:.1f} {y1:.1f}, {x1:.1f} {y1:.1f}")
    return " ".join(parts)


def _kpi_trend_fragment(trend, direction, props):
    """Pre-render a KPI's trend sparkline and +/- delta for the static file.

    Honours ``props["sparkline"]`` (type: line/area/column, smooth, line_width,
    color_mode: auto/invert/custom, line_color, marker_high/low/last, enabled,
    show_delta) and KPI headline sign polarity.
    """
    try:
        spark_cfg = props.get("sparkline") if isinstance(props.get("sparkline"), dict) else {}
        if spark_cfg.get("enabled") is False:
            return "", "", "", "KPI trend hidden"

        values = []
        for pair in list(trend or []):
            try:
                v = float(pair[1])
            except (TypeError, ValueError, IndexError):
                continue
            if math.isfinite(v):
                values.append(v)

        raw_val_str = str(props.get("value") or "").strip()
        headline_neg = raw_val_str.startswith("-") or raw_val_str.startswith("\u2212")
        direction = str(direction or "").lower()
        color_mode = str(spark_cfg.get("color_mode") or "auto").strip().lower()
        show_delta = spark_cfg.get("show_delta", True) is not False

        if len(values) < 2:
            delta = str(props.get("delta") or "") if show_delta else ""
            is_down = headline_neg or direction == "down" or (delta and delta[0] in ("\u25bc", "-"))
            cls = "down" if is_down else ("up" if (direction == "up" or (delta and delta[0] == "\u25b2")) else "")
            return "", escape(delta), cls, "KPI trend"

        lo, hi = min(values), max(values)
        span = (hi - lo) or 1.0
        n = len(values)
        coords = [(4.0 + i * 112.0 / (n - 1), 27.0 - (v - lo) * 21.0 / span)
                  for i, v in enumerate(values)]

        pct = props.get("trend_change_pct")
        pct_num = None
        try:
            pct_num = float(pct) if pct is not None else None
        except (TypeError, ValueError):
            pct_num = None
        polarity = str(props.get("trend_polarity") or "").strip().lower()
        is_flat = (direction == "flat") or (polarity == "neutral")
        numeric_up = (pct_num > 0) if pct_num is not None else (values[-1] >= values[0])
        effective_up = numeric_up
        if color_mode == "invert" or spark_cfg.get("invert_polarity"):
            effective_up = not effective_up
        if polarity in {"good", "bad"}:
            effective_up = (polarity == "good")
        elif direction in {"up", "down"}:
            effective_up = (direction == "up")

        custom_col = _safe_color(spark_cfg.get("line_color"), "")
        if color_mode == "custom" and custom_col:
            color = custom_col
        elif is_flat:
            color = "#94a3b8"
        else:
            color = "#22c55e" if effective_up else "#ef4444"

        spark_type = str(spark_cfg.get("type") or "line").strip().lower()
        smooth = bool(spark_cfg.get("smooth", False))
        try:
            lw = max(1.0, min(5.0, float(spark_cfg.get("line_width", 2.3))))
        except (TypeError, ValueError):
            lw = 2.3

        svg_parts = []
        if spark_type == "column":
            bar_slot = 112.0 / max(1, n)
            bar_w = max(1.5, min(10.0, bar_slot * 0.72))
            hi_idx = values.index(hi)
            lo_idx = values.index(lo)
            for i, v in enumerate(values):
                bx = 4.0 + i * bar_slot + (bar_slot - bar_w) * 0.5
                bh = max(2.5, ((v - lo) / span) * 23.0) if hi != lo else 12.0
                by = 29.0 - bh
                bcol = color
                if spark_cfg.get("marker_high") and i == hi_idx:
                    bcol = "#22c55e"
                elif spark_cfg.get("marker_low") and i == lo_idx:
                    bcol = "#ef4444"
                svg_parts.append(
                    f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" '
                    f'height="{bh:.1f}" rx="1.2" fill="{bcol}" fill-opacity="0.88"/>'
                )
        else:
            if smooth:
                line_d = _smooth_svg_path(coords)
                if spark_type == "area":
                    area_d = f"{line_d} L {coords[-1][0]:.1f} 30.0 L {coords[0][0]:.1f} 30.0 Z"
                    svg_parts.append(f'<path d="{area_d}" fill="{color}" fill-opacity="0.20" stroke="none"/>')
                svg_parts.append(
                    f'<path d="{line_d}" fill="none" stroke="{color}" '
                    f'stroke-width="{lw:.1f}" stroke-linecap="round" stroke-linejoin="round"/>'
                )
            else:
                pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
                if spark_type == "area":
                    area_pts = f"{coords[0][0]:.1f},30.0 {pts} {coords[-1][0]:.1f},30.0"
                    svg_parts.append(f'<polygon points="{area_pts}" fill="{color}" fill-opacity="0.20" stroke="none"/>')
                svg_parts.append(
                    f'<polyline points="{pts}" fill="none" stroke="{color}" '
                    f'stroke-width="{lw:.1f}" stroke-linecap="round" stroke-linejoin="round"/>'
                )
            if spark_cfg.get("marker_high"):
                hi_i = values.index(hi)
                hx, hy = coords[hi_i]
                svg_parts.append(f'<circle cx="{hx:.1f}" cy="{hy:.1f}" r="2.8" fill="#22c55e" stroke="#0f172a" stroke-width="0.8"/>')
            if spark_cfg.get("marker_low"):
                lo_i = values.index(lo)
                lx, ly = coords[lo_i]
                svg_parts.append(f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="2.8" fill="#ef4444" stroke="#0f172a" stroke-width="0.8"/>')
            if spark_cfg.get("marker_last"):
                ex, ey = coords[-1]
                svg_parts.append(f'<circle cx="{ex:.1f}" cy="{ey:.1f}" r="2.8" fill="{color}" stroke="#ffffff" stroke-width="0.9"/>')

        spark = "".join(svg_parts)
        if not show_delta:
            delta_text = ""
        elif props.get("delta") not in (None, ""):
            delta_text = str(props.get("delta"))
        else:
            arrow = "\u25b2" if numeric_up else "\u25bc"
            pct_abs = abs(pct_num) if pct_num is not None else None
            delta_text = f"{arrow} {pct_abs:.1f}%" if pct_abs is not None else arrow
        aria = ("Positive trend" if effective_up else "Negative trend") + (
            f": {abs(pct_num):.1f} percent" if pct_num is not None else "")
        return spark, escape(delta_text), ("up" if effective_up else "down"), aria
    except Exception:
        return "", escape(str(props.get("delta") or "")), "", "KPI trend"


def _table_model_fragment(model: dict, *, key: Optional[str] = None) -> str:
    """Render a validated native table model as safe, scrollable HTML."""
    data = model.get("data") or {}
    headers = list(data.get("dimensions") or [])
    series = list(data.get("series") or [])
    rows = list(series[0].get("values") or []) if series else []
    display = model.get("display") or {}
    hierarchy = list(display.get("table_hierarchy") or [])

    theme_mode = str(display.get("theme_mode", "dark")).lower()

    def safe_color(key: str, default: str) -> str:
        value = str(display.get(key, default))
        if value.strip().lower() == "transparent":
            return "transparent"
        if value.lower() in {"", "auto", "none"}:
            return {"table_font_color": "#1f2937" if theme_mode == "light" else "#f1f5f9",
                    "text_color": "#1f2937" if theme_mode == "light" else "#e2e8f0",
                    "table_stripe_even_color": "#ffffff" if theme_mode == "light" else "#1e293b",
                    "table_stripe_odd_color": "#f8fafc" if theme_mode == "light" else "#0f172a"}.get(key, default)
        if theme_mode == "light":
            legacy = {"table_font_color": {"#f1f5f9", "#e2e8f0"},
                      "text_color": {"#f1f5f9", "#e2e8f0"},
                      "table_stripe_even_color": {"#1e293b"},
                      "table_stripe_odd_color": {"#0f172a"}}
            if value.lower() in legacy.get(key, set()):
                return {"table_font_color": "#1f2937", "text_color": "#1f2937",
                        "table_stripe_even_color": "#ffffff",
                        "table_stripe_odd_color": "#f8fafc"}[key]
        return value if re.fullmatch(r"#[0-9a-fA-F]{6}", value) else default

    def safe_size(key: str, default: int, low: int, high: int) -> int:
        try:
            return max(low, min(high, int(display.get(key, default))))
        except (TypeError, ValueError):
            return default

    number_format = str(display.get("table_number_format", ",.2f"))
    if number_format not in {"compact", ",.4f", ",.3f", ",.2f", ",.1f", ",.0f", ".2f", ".1f", ".0f"}:
        number_format = ",.2f"
    header_color = safe_color("table_header_color", "#6163df")
    font_color = safe_color("table_font_color", "#f1f5f9")
    even_color = safe_color("table_stripe_even_color", "#1e293b")
    odd_color = safe_color("table_stripe_odd_color", "#0f172a")
    header_size = safe_size("table_header_font_size", 12, 8, 24)
    font_size = safe_size("table_font_size", 11, 8, 24)
    typography = ((model.get("recipe") or {}).get("typography") or {})
    table_font = re.sub(r"[^A-Za-z0-9 _-]", "", str(
        display.get("table_font_family", typography.get("family", "Inter")))) or "Inter"
    table_header_font = re.sub(r"[^A-Za-z0-9 _-]", "", str(
        display.get("table_header_font_family", typography.get("header_family", table_font)))) or table_font
    row_height = safe_size("table_row_height", 26, 16, 60)
    header_height = safe_size("table_header_height", 28, 16, 60)
    align_first = display.get("table_index_align", "left")
    align_data = display.get("table_data_align", "right")
    align_first = str(align_first)
    align_data = str(align_data)
    if align_first not in {"left", "center", "right"}:
        align_first = "left"
    if align_data not in {"left", "center", "right"}:
        align_data = "right"

    nf_dict = display.get("number_format") if isinstance(display.get("number_format"), dict) else {}
    nf_units = str(nf_dict.get("units") or "").strip().lower()
    if nf_units not in {"auto", "none", "thousands", "millions", "billions", "trillions"}:
        nf_units = ""
    nf_dec = nf_dict.get("decimals", "auto")
    if nf_dec in (None, "", "auto"):
        nf_dec_int = None
        for _tok, _p in ((".4f", 4), (".3f", 3), (".2f", 2), (".1f", 1), (".0f", 0)):
            if _tok in number_format:
                nf_dec_int = _p
                break
        if nf_dec_int is None:
            nf_dec_int = 2
    else:
        try:
            nf_dec_int = max(0, min(6, int(nf_dec)))
        except (TypeError, ValueError):
            nf_dec_int = 2
    _comma = not number_format.startswith(".")

    def cell_text(value):
        if value is None:
            return "—"
        if isinstance(value, bool):
            return str(value)
        if isinstance(value, (int, float)):
            num = float(value)
            if not (num == num and abs(num) != float("inf")):
                return "—"
            av = abs(num)
            if nf_units in {"auto", "thousands", "millions", "billions", "trillions"}:
                div, suf = 1.0, ""
                if nf_units == "auto":
                    if av >= 1e12: div, suf = 1e12, "T"
                    elif av >= 1e9: div, suf = 1e9, "B"
                    elif av >= 1e6: div, suf = 1e6, "M"
                    elif av >= 1e3: div, suf = 1e3, "K"
                elif nf_units == "trillions" and av >= 1e10:
                    div, suf = 1e12, "T"
                elif nf_units == "billions":
                    if av >= 1e12: div, suf = 1e12, "T"
                    elif av >= 1e7: div, suf = 1e9, "B"
                elif nf_units == "millions":
                    if av >= 1e12: div, suf = 1e12, "T"
                    elif av >= 1e9: div, suf = 1e9, "B"
                    elif av >= 1e4: div, suf = 1e6, "M"
                elif nf_units == "thousands":
                    if av >= 1e12: div, suf = 1e12, "T"
                    elif av >= 1e9: div, suf = 1e9, "B"
                    elif av >= 1e6: div, suf = 1e6, "M"
                    elif av >= 1e1: div, suf = 1e3, "K"
                if suf:
                    sc = num / div
                    if abs(round(sc, nf_dec_int)) >= 1000:
                        if suf == "K": sc, suf = sc / 1e3, "M"
                        elif suf == "M": sc, suf = sc / 1e3, "B"
                        elif suf == "B": sc, suf = sc / 1e3, "T"
                    spec = f",.{nf_dec_int}f" if _comma else f".{nf_dec_int}f"
                    return f"{format(sc, spec)}{suf}"
                spec = f",.{nf_dec_int}f" if _comma else f".{nf_dec_int}f"
                return format(num, spec)
            if number_format == "compact" and nf_units != "none":
                if av >= 1e12:
                    return f"{num / 1e12:,.2f}T"
                if av >= 1e9:
                    return f"{num / 1e9:,.2f}B"
                if av >= 1e6:
                    return f"{num / 1e6:,.2f}M"
                if av >= 1e3:
                    return f"{num / 1e3:,.2f}K"
                if isinstance(value, int):
                    return format(value, ",")
                return format(num, ",.4f")
            if nf_dec not in (None, "", "auto"):
                spec = f",.{nf_dec_int}f" if _comma else f".{nf_dec_int}f"
                return format(num, spec)
            if isinstance(value, int):
                return format(value, ",")
            try:
                return format(value, number_format)
            except (TypeError, ValueError):
                pass
        return str(value)

    # Title typography (Typography tab: Header size/color/font/style/align).
    # Auto colors ride the text_color legacy remap so light/dark stays legible.
    _raw_title_color = str(display.get("title_color", "auto")).strip().lower()
    if _raw_title_color in {"", "auto", "none"}:
        title_color = safe_color("text_color", "#e2e8f0")
    else:
        title_color = safe_color("title_color", safe_color("text_color", "#e2e8f0"))
    _title_style = str(display.get("title_font_style",
                                   typography.get("header_font_style", "Bold"))).lower()
    title_weight = "700" if "bold" in _title_style else "600"
    title_font_style = "italic" if "italic" in _title_style else "normal"
    title_align = str(display.get("title_align", "left")).strip().lower()
    if title_align not in {"left", "center", "right"}:
        title_align = "left"
    # Executive Matrix Matrix options
    is_pivot = bool(display.get("table_is_pivot") or ((model.get("recipe") or {}).get("chart_type") == "matrix_table"))
    has_row_total = bool(is_pivot and display.get("table_has_row_total", True) and len(headers) >= 3)
    hide_row_total = bool(is_pivot and not display.get("table_has_row_total", True) and len(headers) >= 3)
    raw_col_totals = display.get("table_col_totals") if isinstance(display.get("table_col_totals"), list) else None
    if hide_row_total:
        headers = headers[:-1]
        rows = [list(r[:-1]) for r in rows]
        if raw_col_totals and len(raw_col_totals) == len(headers) + 1:
            raw_col_totals = list(raw_col_totals[:-1])
    has_col_total = bool(is_pivot and display.get("table_has_col_total", True) and raw_col_totals and len(raw_col_totals) == len(headers))
    style_mode = str(display.get("table_style_mode") or "").strip().lower()
    if style_mode not in {"clean", "heat", "data_bars"}:
        style_mode = "heat" if bool(display.get("table_heat_enabled", False)) else "clean"
    show_values_as = str(display.get("table_show_values_as", "actual") or "actual").strip().lower()
    if show_values_as not in {"actual", "pct_row", "pct_col", "pct_grand"}:
        show_values_as = "actual"
    accent_color = safe_color("table_heat_color", "#3b82f6")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent_color):
        accent_color = "#3b82f6"
    ar, ag, ab = int(accent_color[1:3], 16), int(accent_color[3:5], 16), int(accent_color[5:7], 16)
    sr, sg, sb = (15, 23, 42) if theme_mode == "dark" else (255, 255, 255)

    def _is_num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and (float(v) == float(v)) and abs(float(v)) != float("inf")

    body_end = len(headers) - 1 if has_row_total else len(headers)
    body_nums = []
    row_sums = []
    col_sums = [0.0] * len(headers)
    for _r in rows:
        _rs = 0.0
        for _ci in range(1, body_end):
            _v = _r[_ci] if _ci < len(_r) else None
            if _is_num(_v):
                _fv = float(_v)
                body_nums.append(_fv)
                _rs += _fv
                col_sums[_ci] += _fv
        row_sums.append(_rs)
    grand_sum = sum(row_sums)
    g_min = min(body_nums) if body_nums else 0.0
    g_max = max(body_nums) if body_nums else 0.0

    def _fmt_pct(v, d):
        if not _is_num(v) or not _is_num(d):
            return "—"
        return "0.0%" if abs(float(d)) < 1e-12 else f"{(float(v) / float(d)) * 100.0:.1f}%"

    def _display_val(v, ri, ci, is_tot_row=False, is_tot_col=False):
        if ci == 0 or not _is_num(v) or show_values_as == "actual":
            return cell_text(v)
        if show_values_as == "pct_row":
            return "100.0%" if is_tot_col else _fmt_pct(v, grand_sum if is_tot_row else row_sums[ri])
        if show_values_as == "pct_col":
            return "100.0%" if is_tot_row else _fmt_pct(v, grand_sum if is_tot_col else col_sums[ci])
        if show_values_as == "pct_grand":
            return "100.0%" if (is_tot_row and is_tot_col) else _fmt_pct(v, grand_sum)
        return cell_text(v)

    tip_cfg = display.get("tooltip") if isinstance(display.get("tooltip"), dict) else {}
    tip_labels = tip_cfg.get("labels") if isinstance(tip_cfg.get("labels"), dict) else {}
    tip_size = max(10, min(20, int(tip_cfg.get("font_size", 12) or 12)))
    _raw_tip_color = str(tip_cfg.get("color", "auto") or "auto").strip()
    _tip_fallback = "#0f172a" if theme_mode == "light" else "#f8fafc"
    if _raw_tip_color.lower() in {"", "auto", "none"}:
        tip_color = _tip_fallback
    elif re.fullmatch(r"#[0-9a-fA-F]{3,8}|rgba?\([0-9.,\s%]+\)|[a-zA-Z]{3,24}", _raw_tip_color):
        tip_color = _raw_tip_color
    else:
        tip_color = _tip_fallback
    row_lbl = str(tip_labels.get("__row__") or tip_labels.get("__header__") or display.get("table_row_label") or (headers[0] if headers else "Row")).strip()
    col_lbl = str(tip_labels.get("__col__") or display.get("table_col_label") or "Column").strip()
    metric_lbl = str(tip_labels.get("__value__") or "").strip()
    if not metric_lbl:
        for _tk, _tv in tip_labels.items():
            if not str(_tk).startswith("__") and str(_tv or "").strip():
                metric_lbl = str(_tv).strip()
                break
    if not metric_lbl:
        metric_lbl = str(display.get("table_metric_name") or "Value").strip()

    def _cell_tip(row_name, col_name, v, disp_v, ri, ci, is_tot_row=False, is_tot_col=False):
        parts = []
        if is_tot_row:
            parts.append(f"<b>{escape(row_name)} · {escape(col_name)}</b>")
        else:
            parts.append(f"<b>{escape(row_lbl)}: {escape(row_name)}</b>")
            parts.append(f"{escape(col_lbl)}: <b>{escape(col_name)}</b>")
        parts.append(f"{escape(metric_lbl)}: <b>{escape(disp_v)}</b>")
        if _is_num(v):
            exact = format(v, ",") if isinstance(v, int) else format(float(v), ",.4f")
            if exact != disp_v:
                parts.append(f"<span class=\'ly-tip-muted\'>Exact: {escape(exact)}</span>")
            sh = []
            if not is_tot_col and not is_tot_row and abs(row_sums[ri]) > 1e-12:
                sh.append(f"Row: <b>{_fmt_pct(v, row_sums[ri])}</b>")
            if not is_tot_row and abs(col_sums[ci]) > 1e-12:
                sh.append(f"Col: <b>{_fmt_pct(v, col_sums[ci])}</b>")
            if not is_tot_row and not is_tot_col and abs(grand_sum) > 1e-12:
                sh.append(f"Total: <b>{_fmt_pct(v, grand_sum)}</b>")
            if sh:
                parts.append(f"<span class=\'ly-tip-share\'>{' · '.join(sh)}</span>")
        return "<br>".join(parts)

    total_bg = "#f1f5f9" if theme_mode == "light" else "#1e293b"
    divider_c = "#cbd5e1" if theme_mode == "light" else "#334155"
    hover_bg = "rgba(99,102,241,0.10)" if theme_mode == "light" else "rgba(129,140,248,0.18)"

    title = escape(str(model.get("title") or "Table"))
    _hdr_label_map = display.get("table_header_labels")
    if not isinstance(_hdr_label_map, dict):
        _hdr_label_map = {}
    _custom_row_hdr = str(tip_labels.get("__row__") or tip_labels.get("__header__") or "").strip()
    head_cells = []
    for index, value in enumerate(headers):
        h_align = align_first if index == 0 else align_data
        cls_extra = " ly-idx-col" if index == 0 else (" ly-tot-col" if (has_row_total and index == len(headers) - 1) else "")
        _disp_hdr = str(_hdr_label_map.get(str(value)) or "")
        if not _disp_hdr and index == 0 and _custom_row_hdr:
            _disp_hdr = _custom_row_hdr
        if not _disp_hdr:
            _disp_hdr = str(value)
        head_cells.append(
            f'<th scope="col" class="{cls_extra.strip()}" tabindex="0" data-sort-column="{index}" '
            f'aria-sort="none" title="Click to sort" style="text-align:{h_align}">'
            f'{escape(_disp_hdr)}<span class="sort-indicator" aria-hidden="true"></span></th>'
        )
    head = "".join(head_cells)

    body_rows = []
    for index, row in enumerate(rows):
        bg = even_color if index % 2 == 0 else odd_color
        row_name = str(row[0]) if row else ""
        cells = []
        for column, value in enumerate(row):
            align = align_first if column == 0 else align_data
            is_tot_col = has_row_total and (column == len(headers) - 1)
            disp_v = _display_val(value, index, column, False, is_tot_col)
            content = escape(disp_v)
            cell_bg = total_bg if is_tot_col else bg
            cell_ink = font_color
            extra_style = ""
            extra_cls = []
            if column == 0:
                extra_cls.append("ly-idx-col")
            elif is_tot_col:
                extra_cls.append("ly-tot-col")
            else:
                extra_cls.append("ly-num")
                if _is_num(value):
                    if style_mode == "heat" and g_max > g_min:
                        ratio = max(0.0, min(1.0, (float(value) - g_min) / (g_max - g_min)))
                        alpha = 0.08 + ratio * 0.64
                        br = round(sr * (1.0 - alpha) + ar * alpha)
                        bg_c = round(sg * (1.0 - alpha) + ag * alpha)
                        bb = round(sb * (1.0 - alpha) + ab * alpha)
                        cell_bg = f"rgb({br},{bg_c},{bb})"
                        lum = (0.2126 * br + 0.7152 * bg_c + 0.0722 * bb) / 255.0
                        cell_ink = "#0f172a" if lum > 0.56 else "#f8fafc"
                    elif style_mode == "data_bars" and g_max > min(0.0, g_min):
                        base_lo = min(0.0, g_min)
                        pct_bar = max(0.0, min(100.0, ((float(value) - base_lo) / (g_max - base_lo)) * 100.0))
                        bar_alpha = 0.24 if theme_mode == "light" else 0.34
                        extra_style = f"background-image:linear-gradient(90deg,rgba({ar},{ag},{ab},{bar_alpha}) {pct_bar:.1f}%,transparent {pct_bar:.1f}%);"
            tip_attr = ""
            if column > 0:
                col_name = str(headers[column]) if column < len(headers) else ""
                tip_html = _cell_tip(row_name, col_name, value, disp_v, index, column, False, is_tot_col)
                tip_attr = f' data-tip="{escape(tip_html, quote=True)}"'
            if column == 0 and index < len(hierarchy):
                meta = hierarchy[index]
                depth = max(0, min(2, int(meta.get("depth", 0))))
                if meta.get("has_children"):
                    content = (f'<button type="button" class="tree-toggle" aria-expanded="false" '
                               f'data-row="{index}" aria-label="Expand {content}">▸</button>') + content
                extra_cls.append("tree-cell")
                cells.append(f'<td class="{" ".join(extra_cls)}" data-depth="{depth}" style="text-align:{align};background-color:{cell_bg};color:{cell_ink};{extra_style}">{content}</td>')
            else:
                cells.append(f'<td class="{" ".join(extra_cls)}"{tip_attr} style="text-align:{align};background-color:{cell_bg};color:{cell_ink};{extra_style}">{content}</td>')
        depth = int(hierarchy[index].get("depth", 0)) if index < len(hierarchy) else 0
        hidden = ' hidden' if hierarchy and depth > 0 else ''
        body_rows.append(f'<tr data-row="{index}" data-depth="{depth}"{hidden}>' + "".join(cells) + "</tr>")

    foot_html = ""
    if has_col_total and raw_col_totals:
        f_cells = []
        f_row_name = str(raw_col_totals[0]) if raw_col_totals else "Grand Total"
        for column, value in enumerate(raw_col_totals):
            align = align_first if column == 0 else align_data
            is_tot_col = has_row_total and (column == len(headers) - 1)
            disp_v = _display_val(value, -1, column, True, is_tot_col)
            cls = "ly-idx-col ly-tot-row" if column == 0 else ("ly-tot-col ly-tot-row ly-num" if is_tot_col else "ly-tot-row ly-num")
            tip_attr = ""
            if column > 0:
                col_name = str(headers[column]) if column < len(headers) else ""
                tip_html = _cell_tip(f_row_name, col_name, value, disp_v, -1, column, True, is_tot_col)
                tip_attr = f' data-tip="{escape(tip_html, quote=True)}"'
            f_cells.append(f'<td class="{cls}"{tip_attr} style="text-align:{align};background-color:{total_bg};color:{font_color}">{escape(disp_v)}</td>')
        foot_html = f'<tfoot><tr class="ly-grand-total">{"".join(f_cells)}</tr></tfoot>'

    table_id_attr = f' id="table-{escape(str(key))}"' if key is not None else ""
    num_fmt_attr = f' data-numfmt="{escape(number_format)}" data-numunits="{escape(nf_units)}" data-numdec="{escape(str(nf_dec))}"'
    stripe_attr = f' data-even="{even_color}" data-odd="{odd_color}" data-ialign="{align_first}" data-dalign="{align_data}" data-totbg="{total_bg}"'
    tip_bg = "#ffffff" if theme_mode == "light" else "#0f172a"
    tip_border = "#cbd5e1" if theme_mode == "light" else "#334155"
    show_border = bool(display.get("show_border", False))
    outer_border_c = "#475569" if theme_mode == "light" else "#94a3b8"
    scroll_border_css = f"2px solid {outer_border_c}" if show_border else "none"
    return (
        f'<div class="table-model"{table_id_attr}{num_fmt_attr}{stripe_attr} style="color:{font_color};font-size:{font_size}px;font-family:\'{table_font}\',sans-serif">'
        f'<h2 style="font-size:{safe_size("title_size", 20, 8, 48)}px;text-align:{title_align};color:{title_color};font-family:\'{table_header_font}\',sans-serif;font-weight:{title_weight};font-style:{title_font_style}">{title}</h2>'
        '<div class="table-scroll"><table aria-label="Sortable pivot table"><thead><tr>'
        f'{head}</tr></thead><tbody>{"".join(body_rows)}</tbody>{foot_html}</table></div>'
        '<div class="ly-tbl-tip" role="tooltip" hidden></div>'
        f'<style>.table-model{{position:relative;height:100%;display:flex;flex-direction:column;padding:8px;box-sizing:border-box;overflow:hidden}}'
        f'.table-model h2{{margin:0 0 8px;color:{safe_color("text_color", "#e2e8f0")};font-family:\'{table_header_font}\',sans-serif;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}'
        f'.table-scroll{{overflow:auto;flex:1;min-height:0;border:{scroll_border_css};border-radius:6px}}table{{border-collapse:separate;border-spacing:0;min-width:max-content;width:100%}}'
        f'th{{position:sticky;top:0;z-index:2;height:{header_height}px;padding:4px 10px;background:{header_color};color:{font_color if header_color == "transparent" else "white"};font-weight:700;font-size:{header_size}px;white-space:nowrap;cursor:pointer;user-select:none;border-bottom:2px solid {divider_c};border-right:1px solid rgba(255,255,255,0.16)}}'
        'th:first-child{left:0;z-index:3}th:focus-visible{outline:2px solid #fff;outline-offset:-2px}.sort-indicator{display:inline-block;min-width:1em;margin-left:4px;font-size:.85em}'
        f'td{{height:{row_height}px;padding:4px 10px;color:{font_color};white-space:nowrap;border-bottom:1px solid rgba(148,163,184,.22)}}'
        f'td.ly-num{{font-variant-numeric:tabular-nums}}td.ly-idx-col{{position:sticky;left:0;z-index:1;font-weight:500;border-right:1px solid {divider_c}}}'
        f'td.ly-tot-col{{font-weight:700;border-left:1px solid {divider_c}}}tfoot td.ly-tot-row{{position:sticky;bottom:0;z-index:2;font-weight:700;border-top:2px solid {divider_c}}}tfoot td.ly-idx-col{{z-index:3}}'
        f'tbody tr:hover td{{box-shadow:inset 0 0 0 9999px {hover_bg}}}'
        f'.ly-tbl-tip{{position:fixed;z-index:9999;pointer-events:none;background:{tip_bg};color:{tip_color};border:1px solid {tip_border};border-radius:8px;padding:8px 10px;font-size:{tip_size}px;line-height:1.45;box-shadow:0 8px 24px rgba(15,23,42,.18);max-width:300px}}'
        '.ly-tip-muted{opacity:.72;font-size:.9em}.ly-tip-share{display:inline-block;margin-top:4px;padding-top:4px;border-top:1px solid rgba(148,163,184,.3);opacity:.85;font-size:.9em}'
        '.tree-cell{padding-left:calc(10px + var(--depth,0)*16px)}.tree-cell[data-depth="1"]{padding-left:26px}.tree-cell[data-depth="2"]{padding-left:42px}'
        '.tree-toggle{border:0;background:transparent;color:inherit;cursor:pointer;margin-right:5px;font:inherit}.table-model tr[hidden]{display:none}'
        '</style></div>'
        '<script>(function(){var root=document.currentScript.previousElementSibling;'
        'var table=root&&root.querySelector("table"),tip=root&&root.querySelector(".ly-tbl-tip");if(!table)return;'
        'function sort(head){if(table.querySelector(".tree-toggle"))return;var col=Number(head.getAttribute("data-sort-column"));'
        'var dir=head.getAttribute("aria-sort")==="ascending"?"descending":"ascending";'
        'table.querySelectorAll("th[data-sort-column]").forEach(function(h){h.setAttribute("aria-sort","none");'
        'var mark=h.querySelector(".sort-indicator");if(mark)mark.textContent="";});'
        'head.setAttribute("aria-sort",dir);var mark=head.querySelector(".sort-indicator");'
        'if(mark)mark.textContent=dir==="ascending"?"▲":"▼";'
        'var body=table.tBodies[0];if(!body)return;var rows=Array.prototype.slice.call(body.rows);'
        'function _isEmpty(v){return v===""||v==="—";}'
        r'function _toNum(v){var s=v.replace(/^\((.*)\)$/,"-$1").replace(/[$€£¥₹₩₽\s%]/g,"");if(!s)return NaN;if(/^-?\d{1,3}(\.\d{3})+,\d+$/.test(s)||(/^-?\d+,\d{1,2}$/.test(s)&&s.indexOf(".")===-1)){s=s.replace(/\./g,"").replace(",",".");}else{s=s.replace(/,/g,"");}var n=Number(s);return Number.isFinite(n)?n:NaN;}'
        'rows.sort(function(a,b){var x=(a.cells[col]&&a.cells[col].textContent||"").trim();'
        'var y=(b.cells[col]&&b.cells[col].textContent||"").trim();'
        'var ex=_isEmpty(x),ey=_isEmpty(y);if(ex&&ey)return 0;if(ex)return 1;if(ey)return -1;'
        'var nx=_toNum(x),ny=_toNum(y);'
        'var cmp=Number.isFinite(nx)&&Number.isFinite(ny)?nx-ny:x.localeCompare(y,undefined,{numeric:true,sensitivity:"base"});'
        'return dir==="ascending"?cmp:-cmp;});rows.forEach(function(row){body.appendChild(row);});}'
        'table.addEventListener("click",function(ev){var h=ev.target&&ev.target.closest?ev.target.closest("th[data-sort-column]"):null;if(h&&table.contains(h))sort(h);});'
        'table.addEventListener("keydown",function(ev){if(ev.key==="Enter"||ev.key===" "){var h=ev.target&&ev.target.closest?ev.target.closest("th[data-sort-column]"):null;if(h&&table.contains(h)){ev.preventDefault();sort(h);}}});'
        'if(tip){table.addEventListener("mousemove",function(ev){var td=ev.target&&ev.target.closest?ev.target.closest("td[data-tip]"):null;'
        'if(!td||!table.contains(td)){tip.hidden=true;return;}tip.innerHTML=td.getAttribute("data-tip")||"";tip.hidden=false;'
        'var x=ev.clientX+14,y=ev.clientY+14,w=tip.offsetWidth||180,h=tip.offsetHeight||60;'
        'if(x+w>window.innerWidth-8)x=Math.max(8,ev.clientX-w-12);if(y+h>window.innerHeight-8)y=Math.max(8,ev.clientY-h-12);'
        'tip.style.left=x+"px";tip.style.top=y+"px";});table.addEventListener("mouseleave",function(){tip.hidden=true;});}'
        'var expanded=new Set();function refreshTree(){var rows=Array.prototype.slice.call(table.tBodies[0].rows),stack=[];'
        'rows.forEach(function(row,i){var depth=Number(row.getAttribute("data-depth")||0);stack=stack.slice(0,depth);'
        'row.hidden=!stack.every(function(parent){return expanded.has(parent);});var button=row.querySelector(".tree-toggle");'
        'if(button){button.setAttribute("aria-expanded",expanded.has(i)?"true":"false");button.textContent=expanded.has(i)?"▾":"▸";}stack[depth]=i;});}'
        'table.querySelectorAll(".tree-toggle").forEach(function(button){button.addEventListener("click",function(){var i=Number(button.getAttribute("data-row"));'
        'if(expanded.has(i))expanded.delete(i);else expanded.add(i);refreshTree();});});})();</script>')


try:                                    # pragma: no cover - import shim
    from modules.kpi_units import format_value as _kpi_format_value
except Exception:                       # pragma: no cover
    try:
        from kpi_units import format_value as _kpi_format_value
    except Exception:
        def _kpi_format_value(value, unit="auto", prefix="", suffix=""):
            return f"{prefix}{value}{suffix}", f"{prefix}{value}{suffix}"


def kpi_content_height(val_size=None, label_size=None, *, has_delta=False,
                       has_spark=False, pad=5, gap=0, border=2) -> float:
    """How tall a KPI card's CONTENT actually is, in px.

    The KPI floor (canvas_geometry.KPI_MIN_H) fits the DEFAULT type sizes. It
    does not fit a card whose value or label size the user raised, or one with a
    sparkline switched on -- and `.kpi` is `overflow:hidden`, so the number
    would be CLIPPED rather than the card growing.

    The live canvas measures the real DOM (``fitKpiCard``). The static export
    has no such pass, so it estimates against the same numbers: a line box is
    ~1.22em for the label and ~1.18em for the bold value, which is what the
    browser reported when this was measured at 13px and 32px (16px and 39px
    respectively, + 10px padding + 2px border = 66px floor as of batch 21; the
    padding was 8px a side until then and the floor was 76px).
    """
    def _size(v, default):
        try:
            return max(8.0, float(v))
        except (TypeError, ValueError):
            return float(default)

    val = _size(val_size, 32)
    lab = _size(label_size, 13)
    need = lab * 1.22 + val * 1.18
    if has_spark:
        need += 32.0          # the sparkline's own viewBox height
    if has_delta:
        need += lab * 1.15    # the delta line sits under the value
    try:
        need += 2.0 * max(0.0, float(pad))
        need += 2.0 * max(0.0, float(gap))
        need += max(0.0, float(border))
    except (TypeError, ValueError):
        pass
    return round(need, 1)


def _tile_style_attr(geom, width, z_index):
    """Absolute-position style for one tile. x/w are fractions of the board
    width; y/h are pixels (the free-canvas contract)."""
    return (
        f"left:{geom['x'] / width * 100:.6f}%;"
        f"top:{geom['y']:.2f}px;"
        f"width:{geom['w'] / width * 100:.6f}%;"
        f"height:{geom['h']:.2f}px;"
        f"z-index:{z_index};"
    )


def _optional_image_uri(value: object, what: str) -> str:
    """A DECORATIVE image that fails validation must not abort the export.

    A background or card image is a flourish. Aborting a whole report -- or a
    live board preview -- because one picture could not be embedded is a far
    worse outcome than exporting without it, which is what used to happen:
    `_portable_image_uri` raised and the exception escaped the export builder.
    The failure is recorded in ``_IMAGE_WARNINGS`` so the caller can tell the
    user plainly what was dropped, instead of silently losing it.
    """
    if not value:
        return ""
    try:
        return _portable_image_uri(value)
    except ValueError as exc:
        _get_image_warnings().append(f"{what}: {exc}")
        return ""


def _iso_day(value) -> str:
    """Epoch ms (or ISO text) -> the "YYYY-MM-DD" a <input type="date"> wants.

    A date box renders EMPTY unless its value is exactly that shape, and an
    empty box reads as "this end is unset" -- so the units matter as much as
    the number.
    """
    import datetime as _dt
    try:
        ms = int(value)
    except (TypeError, ValueError):
        ms = _iso_to_epoch_ms(value)
    if not ms:
        return ""
    try:
        return _dt.datetime.utcfromtimestamp(ms / 1000.0).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError, AttributeError):
        return ""


def _iso_to_epoch_ms(value) -> int:
    """ISO date/datetime -> epoch milliseconds (0 when unparseable)."""
    import datetime as _dt
    text = str(value or "").strip().replace("Z", "+00:00")
    if not text:
        return 0
    try:
        try:
            moment = _dt.datetime.fromisoformat(text)
        except ValueError:
            moment = _dt.datetime.strptime(text[:10], "%Y-%m-%d")
        if moment.tzinfo is not None:
            moment = moment.astimezone(_dt.timezone.utc).replace(tzinfo=None)
        return int(moment.replace(tzinfo=_dt.timezone.utc).timestamp() * 1000)
    except Exception:
        return 0


# Per-thread image warning list so concurrent preview & export threads never
# clear or steal each other's warnings.
_IMAGE_WARNINGS_TLS = threading.local()


def _get_image_warnings() -> list:
    """Return image warnings."""
    warnings = getattr(_IMAGE_WARNINGS_TLS, "items", None)
    if warnings is None:
        warnings = []
        _IMAGE_WARNINGS_TLS.items = warnings
    return warnings


def take_image_warnings() -> list:
    """Return and clear the images that could not be embedded."""
    items = _get_image_warnings()
    found = list(items)
    items.clear()
    return found


def _chart_image_config(override):
    """Resolve a chart-specific image override.

    Returns ``(image_style, True)`` when *override* is a dict, else
    ``(None, False)``. The family image needs no inline variables -- the card
    inherits them from the board's stylesheet -- but an override must win
    locally, hence the inline custom properties.
    """
    if not isinstance(override, dict):
        return None, False
    image = override.get("image") or ""
    try:
        opacity = max(0, min(100, int(override.get("opacity", 35)))) / 100
    except (TypeError, ValueError):
        opacity = 0.35
    blend = str(override.get("blend", "normal"))
    return {
        "image": _optional_image_uri(image, "Card background") if image else "",
        "opacity": opacity,
        "blend": blend if blend in {"normal", "multiply", "screen", "overlay",
                                    "soft-light", "luminosity", "darken",
                                    "lighten"} else "normal",
        "fit": override.get("fit") if override.get("fit") in {
            "cover", "contain", "tile"} else "cover",
        "position": override.get("position") if override.get("position") in {
            "center", "top", "bottom", "left", "right", "top-left",
            "top-right", "bottom-left", "bottom-right"} else "center",
    }, True


def _tile_image_css_vars(image_style):
    """Inline custom properties for a per-chart image override."""
    image_value = f"url('{image_style['image']}')" if image_style["image"] else "none"
    fit_value = "auto" if image_style["fit"] == "tile" else image_style["fit"]
    repeat_value = "repeat" if image_style["fit"] == "tile" else "no-repeat"
    return (f"--tile-image:{image_value};"
            f"--tile-image-opacity:{image_style['opacity']};"
            f"--tile-image-blend:{image_style['blend']};"
            f"--tile-image-fit:{fit_value};"
            f"--tile-image-repeat:{repeat_value};"
            f"--tile-image-position:{image_style['position'].replace('-', ' ')};")


def _hex_to_rgba(hex_color: str, alpha: float) -> str:
    """Convert a #RGB/#RRGGBB hex color + 0..1 alpha into a CSS rgba() string."""
    h = str(hex_color or "").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    if len(h) >= 6:
        try:
            r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
            a = max(0.0, min(1.0, float(alpha)))
            return f"rgba({r},{g},{b},{a:.3f})"
        except ValueError:
            pass
    return hex_color


def _story_card_render(obj_id: str, props: dict, style_attr: str,
                       text_color: str, color_fn,
                       card_bg: str = "#ffffff") -> tuple[str, str, str]:
    """Build style_attr additions, data attributes, and inner HTML for a story card."""
    title = str(props.get("title") or "").strip()
    body = str(props.get("text") or "")
    bg_color = str(props.get("bg_color") or "").strip()
    accent_color = str(props.get("accent_color") or "").strip()
    txt_color = str(props.get("text_color") or "").strip()
    title_color = str(props.get("title_color") or "").strip()
    show_border = props.get("show_border", False)
    show_shadow = props.get("show_shadow", True)
    scrim = str(props.get("overlay_scrim") or "none").strip().lower()
    raw_fit = str(props.get("image_fit") or "stretch").strip().lower()
    fit = {"stretch": "fill", "fill": "fill", "contain": "contain", "cover": "cover"}.get(raw_fit, "fill")
    _raw_bg_op = props.get("bg_opacity")
    if _raw_bg_op is None:
        bg_opacity = 0 if bg_color.lower() == "transparent" else 100
    else:
        try:
            bg_opacity = max(0, min(100, int(_raw_bg_op)))
        except (TypeError, ValueError):
            bg_opacity = 0 if bg_color.lower() == "transparent" else 100
    align = str(props.get("text_align") or "left").strip().lower()
    if align not in ("left", "center", "right"):
        align = "left"
    valign = str(props.get("valign") or "center").strip().lower()
    justify = {"top": "flex-start", "bottom": "flex-end"}.get(valign, "center")
    try:
        radius = max(0, min(40, int(props.get("border_radius", 12) or 0)))
    except (TypeError, ValueError):
        radius = 12
    try:
        pad = max(0, min(64, int(props.get("padding", 16) or 0)))
    except (TypeError, ValueError):
        pad = 16
    try:
        font_size = max(9, min(72, int(props.get("font_size", 14) or 14)))
    except (TypeError, ValueError):
        font_size = 14
    try:
        title_size = max(10, min(72, int(props.get("title_size", 18) or 18)))
    except (TypeError, ValueError):
        title_size = 18
    try:
        img_op = max(0, min(100, int(props.get("image_opacity", 85) if props.get("image_opacity") is not None else 85))) / 100.0
    except (TypeError, ValueError):
        img_op = 0.85

    extra_attrs = f' data-uid="{escape(str(obj_id))}" data-story="{escape(str(obj_id))}"'
    if bg_color.lower() == "transparent" or bg_opacity <= 0:
        style_attr += "background:transparent;"
        extra_attrs += ' data-ly-nostyle="1" data-ly-nostyle-bg="1"'
    elif bg_color and bg_color.lower() != "auto":
        safe_bg_col = _safe_color(bg_color, "")
        if safe_bg_col:
            bg_css = _hex_to_rgba(safe_bg_col, bg_opacity / 100.0) if bg_opacity < 100 else safe_bg_col
            style_attr += f"background:{escape(bg_css)};"
        extra_attrs += ' data-ly-nostyle="1" data-ly-nostyle-bg="1"'
    elif bg_opacity < 100:
        safe_theme_bg = _safe_color(card_bg, "#ffffff")
        style_attr += f"background:{escape(_hex_to_rgba(safe_theme_bg, bg_opacity / 100.0))};"
        extra_attrs += ' data-ly-nostyle="1" data-ly-nostyle-bg="1"'
    if not show_border:
        style_attr += "border:none;"
        extra_attrs += ' data-ly-nostyle-bd="1"'
    if accent_color and accent_color.lower() != "auto":
        safe_acc = color_fn(accent_color, accent_color)
        style_attr += f"border-top:4px solid {escape(safe_acc)};"
    style_attr += f"border-radius:{radius}px;"
    extra_attrs += ' data-ly-nostyle-radius="1"'
    if show_shadow:
        style_attr += "box-shadow:0 6px 22px rgba(15,23,42,.16);"
    else:
        style_attr += "box-shadow:none;"

    parts: list[str] = []
    raw_uri = props.get("image_uri") or props.get("data_uri") or ""
    if raw_uri:
        safe_uri = _optional_image_uri(raw_uri, "Story card background")
        if safe_uri:
            parts.append(
                f'<img class="story-bg" src="{safe_uri}" alt="" '
                f'style="object-fit:{fit};opacity:{img_op:.2f}">'
            )
    if scrim == "dark":
        parts.append('<div class="story-scrim" style="background:linear-gradient(180deg,rgba(15,23,42,.38),rgba(15,23,42,.62))"></div>')
    elif scrim == "light":
        parts.append('<div class="story-scrim" style="background:linear-gradient(180deg,rgba(255,255,255,.55),rgba(255,255,255,.78))"></div>')

    has_custom_fg = bool(txt_color and txt_color.lower() != "auto")
    fg_body = color_fn(txt_color, text_color) if has_custom_fg else text_color
    has_custom_title = bool(title_color and title_color.lower() != "auto")
    fg_title = color_fn(title_color, fg_body) if has_custom_title else fg_body
    text_fragments: list[str] = []
    if title:
        title_color_css = f";color:{escape(fg_title)}" if (has_custom_title or has_custom_fg) else ""
        text_fragments.append(
            f'<div class="story-heading" style="font-size:{title_size}px{title_color_css}">'
            f'{escape(title)}</div>'
        )
    if body.strip():
        body_html = escape(body).replace("\n", "<br>")
        body_color_css = f";color:{escape(fg_body)}" if has_custom_fg else ""
        text_fragments.append(
            f'<div class="story-body" style="font-size:{font_size}px{body_color_css}">'
            f'{body_html}</div>'
        )
    content_html = (
        f'<div class="story-content" style="justify-content:{justify};'
        f'text-align:{align};padding:{pad}px">'
        + "".join(text_fragments)
        + '</div>'
    )
    parts.append(content_html)
    return style_attr, extra_attrs, "".join(parts)


def story_tile_html(card: dict, geom: dict, *, width: float = 1600.0,
                    text_color: str = "#f5f7ff", z_index: int = 120,
                    card_bg: str = "#ffffff") -> str:
    """Render one standalone story/image card tile for live DOM patching."""
    cid = str(card.get("uid") or "")
    px_geom = {
        "x": float(geom.get("x", 0.0)) * width if abs(float(geom.get("x", 0.0))) <= 1.0 else float(geom.get("x", 0.0)),
        "y": float(geom.get("y", 0.0)),
        "w": float(geom.get("w", 0.48)) * width if abs(float(geom.get("w", 0.48))) <= 1.0 else float(geom.get("w", 0.48)),
        "h": float(geom.get("h", 180.0)),
    }
    style_attr = _tile_style_attr(px_geom, width, z_index)
    style_attr, story_attrs, content = _story_card_render(
        cid, card, style_attr, text_color,
        lambda v, fb: v if isinstance(v, str) and re.fullmatch(
            r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})", v
        ) else fb,
        card_bg=card_bg,
    )
    return f'<section class="tile story-card"{story_attrs} style="{style_attr}">{content}</section>'


def chart_tile_html(obj, key, width, z_index=None):
    """Render the ``<section class="tile chart-card">`` markup for ONE chart.

    Shared by ``board_to_html`` (full builds) and the in-app canvas injector
    (a chart generated while the board is on screen) so an injected card is
    structurally identical to a rebuilt one. ``key`` names the chart-model
    entry and the ``chart-<key>`` div -- callers pick whatever is unique in
    their document (an index for rebuilds, a uid-derived key for injections).

    Returns ``(tile_html, model_or_None)``; the model is ``None`` for table
    models, which must NOT be registered in ``chart-models``.
    """
    props, geom = obj["properties"], obj["geometry"]
    if z_index is None:
        try:
            z_index = int(props.get("z_index", 0))
        except (TypeError, ValueError):
            z_index = 0
    style_attr = _tile_style_attr(geom, width, z_index)
    # A per-chart override wins locally; an empty one hides even the family
    # image on this card.
    override = props.get("card_image_override")
    image_style, overridden = _chart_image_config(override)
    if overridden:
        style_attr += _tile_image_css_vars(image_style)
    model = validate_chart_model(props.get("chart_model"))
    if model.get("chart_type") == "data_table":
        content = _table_model_fragment(model, key=key)
        rendered = model
    else:
        content = (f'<div class="chart" id="chart-{key}" role="img" '
                   f'aria-label="{escape(model["title"])}"></div>')
        rendered = model
    note = str(props.get("notes") or "").strip()
    if note:
        # data-uid makes the note addressable on its own: notes styling used to
        # be one global pass over every .notes node, so styling one chart's note
        # restyled the whole board. The uid is what lets the per-card override
        # below find THIS note and nothing else.
        content += (f'<div class="notes" data-note-uid="{escape(str(obj["id"]))}">'
                    f'{escape(note)}</div>')
    ct = str(model.get("chart_type") or "").strip().lower()
    map_cls = " ly-map-card" if ct == "map_plot" else ""
    ct_attr = f' data-chart-type="{escape(ct)}"' if ct else ""
    override_attr = ' data-ly-image-override="true"' if overridden else ""
    return (f'<section class="tile chart-card{map_cls}" data-uid="{escape(str(obj["id"]))}"'
            f'{ct_attr}{override_attr} style="{style_attr}">{content}</section>'), rendered


def chart_fragments_for_injection(charts, geometry, *, notes=None, state=None,
                                  board_width=1600.0, z_index_base=100):
    """Build the pieces the live canvas needs to insert newly added charts.

    ``charts`` are the export tuples ``(uid, title, model, ...)`` for the
    ADDED charts only; ``geometry`` is the page's free-canvas tile map
    (``{uid: {x, y, w, h}}`` with x/w as fractions and y/h in pixels).
    ``state`` is the export style dict, used only for per-chart image
    overrides.

    Returns a list of ``{"uid", "key", "html", "model", "z_index"}`` dicts, or
    ``None`` when any chart cannot be injected (map charts need a full
    document load so their geography can be registered) -- the caller then
    falls back to rebuilding the board, exactly as before.
    """
    notes = notes or {}
    overrides = (state or {}).get("ex_chart_image_overrides") or {}
    fragment_list = []
    for index, chart in enumerate(charts):
        uid, title, model = chart[0], chart[1], chart[2]
        if not isinstance(model, dict) or                 str(model.get("chart_type") or "").lower() == "map_plot":
            return None
        raw = dict((geometry or {}).get(uid) or {})
        try:
            x = float(raw.get("x", 0) or 0)
            w = float(raw.get("w", 1) or 1)
            y = float(raw.get("y", 0) or 0)
            h = float(raw.get("h", 420) or 420)
        except (TypeError, ValueError):
            return None
        if abs(x) <= 1 and abs(w) <= 1:
            x, w = x * board_width, w * board_width
        z_index = int(z_index_base) + index
        key = "u_" + re.sub(r"[^0-9A-Za-z_-]", "_", str(uid))
        props = {"chart_model": model, "visible": True, "z_index": z_index}
        note = str((notes or {}).get(uid) or (chart[3] if len(chart) > 3 else "") or "").strip()
        if note:
            props["notes"] = note
        override = overrides.get(str(uid)) if isinstance(overrides, dict) else None
        if isinstance(override, dict):
            props["card_image_override"] = override
        obj = {"id": str(uid), "kind": "chart",
               "geometry": {"x": max(0.0, x), "y": max(0.0, y),
                            "w": max(1.0, w), "h": max(1.0, h)},
               "properties": props}
        html, rendered = chart_tile_html(obj, key, board_width, z_index)
        fragment_list.append({"uid": str(uid), "key": key, "html": html,
                              "model": rendered, "z_index": z_index})
    return fragment_list

def chart_model_to_html(model: dict) -> str:
    """Return an offline, one-chart HTML document with embedded runtime/data.

    This is the static share mode: it embeds only the materialized chart model,
    never the source dataframe or a Python connection. Slicers are not live in
    this first export slice.
    """
    normalized = validate_chart_model(model)
    online_imagery = (
        normalized.get("chart_type") in {"map_plot"} and
        (normalized.get("display") or {}).get("map_basemap") == "satellite")
    has_map_src = normalized.get("chart_type") == "map_plot"
    image_sources = "data: blob: https://services.arcgisonline.com" if (online_imagery or has_map_src) else "data: blob:"
    if normalized.get("chart_type") == "data_table":
        title = escape(str(normalized.get("title") or "Lytrize table"))
        return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'\">"
                f"<title>{title}</title><style>html,body{{height:100%;margin:0;background:{'#fff' if str((normalized.get('display') or {}).get('theme_mode','dark')).lower() == 'light' else '#0f172a'};font-family:Inter,'Noto Sans',sans-serif}}</style>"
                f"</head><body>{_table_model_fragment(normalized)}</body></html>")
    asset_dir = assets_root() / "echarts"
    echarts_path = asset_dir / "echarts.min.js"
    adapter_path = asset_dir / "lytrize_adapter.js"
    map3d_path = asset_dir / "lytrize_map_3d.js"
    license_path = asset_dir / "LICENSE"
    notice_path = asset_dir / "NOTICE"
    d3_license_path = asset_dir / "LICENSE-d3"
    if not all(path.is_file() for path in
               (echarts_path, adapter_path, map3d_path, license_path, notice_path,
                d3_license_path)):
        raise FileNotFoundError("The bundled ECharts runtime is incomplete")

    echarts_source = echarts_path.read_text(encoding="utf-8")
    adapter_source = adapter_path.read_text(encoding="utf-8")
    map3d_source = map3d_path.read_text(encoding="utf-8")
    # Script tags below contain only trusted, pinned application assets.
    echarts_source = re.sub(r"</script", r"<\/script", echarts_source, flags=re.IGNORECASE)
    adapter_source = re.sub(r"</script", r"<\/script", adapter_source, flags=re.IGNORECASE)
    map3d_source = re.sub(r"</script", r"<\/script", map3d_source, flags=re.IGNORECASE)
    payload = _script_safe(json.dumps(normalized, ensure_ascii=False,
                                      separators=(",", ":"), allow_nan=False))
    geojson = _map_geojson_for_models([normalized])
    map_register = _map_register_script(geojson)
    custom_gj = ((normalized.get("data") or {}).get("map") or {}).get("custom_geojson")
    custom_id = ((normalized.get("data") or {}).get("map") or {}).get("id")
    if custom_gj and custom_id:
        map_register += f"echarts.registerMap({_script_safe(json.dumps(str(custom_id)))},{{geoJSON:JSON.parse({json.dumps(_script_safe(json.dumps(custom_gj, separators=(',', ':'))))})}});"
    map_notice = escape(_map_dataset_notice())
    title = escape(str(normalized.get("title") or "Lytrize chart"))
    ml_dir = assets_root() / "maplibre"
    has_map = normalized.get("chart_type") == "map_plot"
    gl_css_block = ""
    gl_scripts_block = ""
    gl_license_notice = ""
    if has_map and (ml_dir / "maplibre-gl.js").is_file() and (asset_dir / "lytrize_map_gl.js").is_file():
        gl_css = (ml_dir / "maplibre-gl.css").read_text(encoding="utf-8") if (ml_dir / "maplibre-gl.css").is_file() else ""
        gl_js = re.sub(r"</script", r"<\/script", (ml_dir / "maplibre-gl.js").read_text(encoding="utf-8"), flags=re.IGNORECASE)
        lygl_js = re.sub(r"</script", r"<\/script", (asset_dir / "lytrize_map_gl.js").read_text(encoding="utf-8"), flags=re.IGNORECASE)
        gl_css_block = f"<style>{gl_css}</style>"
        gl_scripts_block = f"<script>{gl_js}</script><script>{lygl_js}</script>"
        if (ml_dir / "LICENSE.txt").is_file():
            gl_license_notice = "\n\n--- MapLibre GL JS License ---\n" + (ml_dir / "LICENSE.txt").read_text(encoding="utf-8")
    notices = "\n\n".join(
        f"--- {path.name} ---\n{path.read_text(encoding='utf-8')}"
        for path in (license_path, notice_path, d3_license_path)
    ) + gl_license_notice + "\n\n--- Map boundary data ---\n" + _map_dataset_notice()
    notices_html = escape(notices)
    connect_sources = "blob: data: https://services.arcgisonline.com" if (online_imagery or has_map) else "blob: data:"
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' blob: qrc:; worker-src blob:; connect-src {connect_sources}; style-src 'unsafe-inline'; img-src {image_sources}; font-src data: file:;">
<meta name="lytrize-online-imagery" content="{str(online_imagery).lower()}">
<meta name="generator" content="Lytrize static chart export">
<meta name="lytrize-map-data" content="{map_notice}">
<title>{title}</title>
<style>html,body,#chart{{width:100%;height:100%;margin:0;overflow:hidden;background:transparent}}body{{font-family:Inter,'Noto Sans',sans-serif}}</style>
{gl_css_block}
</head><body><div id="chart" role="img" aria-label="Interactive chart"></div>
<template id="open-source-notices"><pre>{notices_html}</pre></template>
<script>{echarts_source}</script><script>{adapter_source}</script><script>{map3d_source}</script>{gl_scripts_block}
<script>
(function(){{
  {map_register}
  const model=JSON.parse({json.dumps(payload)});
  const root=document.getElementById('chart');
  let chart=null, timer=0;
  function draw(){{
    const width=root.clientWidth, height=root.clientHeight;
    if(!width||!height) return;
    const mapView=String((model.display&&model.display.map_visualization)||'').toLowerCase();
    if(model.chart_type==='map_plot'&&window.LytrizeGLMap&&window.LytrizeGLMap.shouldUseGL(model)){{
      const reg=model.data&&model.data.map&&model.data.map.id?echarts.getMap(model.data.map.id):null;
      const geo=(reg&&(reg.geoJSON||reg.geoJson||reg))||(model.data&&model.data.map&&model.data.map.custom_geojson)||{{type:'FeatureCollection',features:[]}};
      if(chart){{chart.dispose();chart=null;}}
      if(window.LytrizeGLMap.render(root,model,geo)) return;
    }}
    if(window.LytrizeGLMap) window.LytrizeGLMap.dispose(root);
    if(mapView==='globe'||mapView==='extruded'){{
      if(chart){{chart.dispose();chart=null;}}
      const registered=echarts.getMap(model.data.map.id);
      if(!registered||!window.Lytrize3DMap){{root.textContent='3D map boundary data could not be loaded.';return;}}
      Lytrize3DMap.render(root,model,registered.geoJSON||registered.geoJson||registered);return;
    }}
    const renderer=model.display&&model.display.renderer==='svg'?'svg':'canvas';
    if(chart&&chart.__lytrizeRenderer!==renderer){{chart.dispose();chart=null;}}
    if(!chart){{chart=echarts.init(root,null,{{renderer:renderer}});chart.__lytrizeRenderer=renderer;}}
    chart.setOption(LytrizeEChartsAdapter.buildOption(model,width,height,root),{{notMerge:true}});
    chart.resize({{width:width,height:height}});
    LytrizeEChartsAdapter.applySatelliteBasemap(chart,model,root);
    if(!chart.__lytrizeMapRoamBound){{chart.__lytrizeMapRoamBound=true;
      chart.on('georoam',function(){{LytrizeEChartsAdapter.applySatelliteBasemap(chart,model,root);}});}}
  }}
  new ResizeObserver(function(){{clearTimeout(timer);timer=setTimeout(draw,80);}}).observe(root);
  window.addEventListener('beforeunload',function(){{if(chart) chart.dispose();}});
  document.fonts&&document.fonts.ready.then(draw);
}})();
</script></body></html>'''


def _live_update_script(livefilter_source: str) -> str:
    """Bind dashboard slicers to a local worker for filter and KPI work."""
    worker_code = livefilter_source + "\n" + _LIVE_FILTER_WORKER
    worker_literal = json.dumps(worker_code).replace("</", "<\\/")
    # The search-suggest popup is emitted FIRST and as its own script: it has
    # no dependency on the worker, and a page whose worker cannot start (a
    # saved report reopened from file://) still needs a working, themed
    # search dropdown. It was previously nested inside this IIFE and silently
    # never ran whenever the worker bootstrap bailed out.
    return (_SEARCH_SUGGEST_JS +
            _LIVE_UPDATE_JS.replace("__WORKER_SOURCE__", worker_literal))


_LIVE_FILTER_WORKER = r"""
var lyPayload=null,lyMeta=null,lyModels=null,lyPreThemeStyles=Object.create(null);
self.onmessage=function(event){
  var message=event.data||{};
  if(message.type==='init'){
    try{
      lyPayload=JSON.parse(message.payload);lyMeta=JSON.parse(message.meta);lyModels=JSON.parse(message.models);
      if(self.LytrizeLiveFilter&&self.LytrizeLiveFilter.hydratePayload)self.LytrizeLiveFilter.hydratePayload(lyPayload);
    }
    catch(error){self.postMessage({type:'error',message:'Dashboard data could not be read.'});return;}
    self.postMessage({type:'ready',total:lyPayload.total_rows||0});return;
  }
  if(message.type==='append-columns'&&lyPayload){
    var cols=Array.isArray(message.columns)?message.columns:[],rows=Array.isArray(message.rows)?message.rows:[],dtypes=message.dtypes||{};
    if(!Array.isArray(lyPayload.columns))lyPayload.columns=[];
    if(!Array.isArray(lyPayload.rows))lyPayload.rows=[];
    if(!lyPayload.dtypes)lyPayload.dtypes={};
    if(message.total_rows&&!lyPayload.total_rows)lyPayload.total_rows=message.total_rows;
    for(var ci=0;ci<cols.length;ci++){
      var cname=String(cols[ci]),crow=rows[ci]||[],pos=lyPayload.columns.indexOf(cname);
      if(pos>=0){lyPayload.rows[pos]=crow;}else{lyPayload.columns.push(cname);lyPayload.rows.push(crow);}
      if(dtypes[cname])lyPayload.dtypes[cname]=dtypes[cname];
    }
    var LFc=self.LytrizeLiveFilter,optsC=(lyMeta&&LFc&&LFc.cascadingSlicerOptions)?LFc.cascadingSlicerOptions(lyPayload,lyMeta.slicers||[],message.selection||{},5000):{};
    self.postMessage({type:'columns-ready',options:optsC,total:lyPayload.total_rows||0});return;
  }
  if(message.type==='kpis'&&lyMeta){lyMeta.kpis=Array.isArray(message.kpis)?message.kpis:[];self.postMessage({type:'kpis-ready'});return;}
  if(message.type==='models'&&lyModels){var extra=message.models||{};Object.keys(extra).forEach(function(key){delete lyPreThemeStyles[key];lyModels[key]=extra[key];});self.postMessage({type:'models-ready'});return;}
  if(message.type==='theme-profiles'&&lyModels){
    var LFt=self.LytrizeLiveFilter,profs=message.profiles||{},resSnaps=message.resetSnapshots||{};
    if(LFt&&LFt.applyThemeProfile){
      Object.keys(profs).forEach(function(key){
        var m=lyModels[key],prof=profs[key];if(!m)return;
        if(prof){
          if(!lyPreThemeStyles[key]&&LFt.snapshotThemeStyle)lyPreThemeStyles[key]=LFt.snapshotThemeStyle(m);
          LFt.applyThemeProfile(m,prof);
        }else{
          var snap=resSnaps[key]||lyPreThemeStyles[key];
          if(snap&&LFt.restoreThemeStyle)LFt.restoreThemeStyle(m,snap);
          delete lyPreThemeStyles[key];
        }
      });
    }
    return;
  }
  if(message.type==='remove-models'&&lyModels){(message.keys||[]).forEach(function(key){delete lyModels[key];});self.postMessage({type:'models-removed'});return;}
  if(message.type==='slicers'&&lyMeta&&lyPayload){
    lyMeta.slicers=Array.isArray(message.slicers)?message.slicers:[];
    var LF=self.LytrizeLiveFilter;
    var options=LF.cascadingSlicerOptions?LF.cascadingSlicerOptions(lyPayload,lyMeta.slicers,message.selection||{},5000):{};
    self.postMessage({type:'slicers-ready',revision:message.revision,options:options});return;
  }
  if(message.type!=='filter'||!lyPayload||!lyMeta||!lyModels)return;
  var LF=self.LytrizeLiveFilter,selection=message.selection||{},cross=Array.isArray(message.crossFilters)?message.crossFilters:[],cache=Object.create(null),charts={},kpis=[];
  var effSlicers=(lyMeta.slicers||[]).slice();
  var effSelection=Object.assign({},selection);
  cross.forEach(function(cf){
    if(!cf||!cf.column||!Array.isArray(cf.values)||!cf.values.length)return;
    var cfUid='__cf_'+String(cf.sourceUid||cf.column);
    var cfSlicer={uid:cfUid,column:cf.column,widget:cf.kind==='range'?'slider':'list',kind:cf.kind||'in',scope:'report',affect_kpis:true,_excludeUid:cf.sourceUid||''};
    if(cf.kind==='range'){
      cfSlicer.low=cf.low;cfSlicer.high=cf.high;
      effSelection[cfUid]={low:cf.low,high:cf.high};
    }else{
      effSelection[cfUid]=cf.values;
    }
    effSlicers.push(cfSlicer);
  });
  var anyActive=LF.hasActiveSlicers(effSlicers,effSelection);
  Object.keys(lyModels).forEach(function(key){
    var original=lyModels[key],uid=original.uid||('chart-'+key),indexes;
    var page=(lyMeta.pages||{})[uid]||null;
    var chartSlicers=effSlicers.filter(function(s){return !s._excludeUid||String(s._excludeUid)!==String(uid);});
    var chartActive=LF.activeSlicersForChart(chartSlicers,effSelection,uid,page).length>0;
    if(!anyActive){charts[key]=original;return;}
    if(!chartActive){charts[key]=original;return;}
    var chartTblName=(lyPayload.chart_tables&&lyPayload.chart_tables[uid])||lyPayload.default_table;
    var chartPay=(LF.resolveTablePayload?LF.resolveTablePayload(lyPayload,chartTblName):lyPayload);
    try{indexes=LF.filterRowIndexes(chartPay,chartSlicers,effSelection,uid,cache,page);}
    catch(error){indexes=[];}
    var chartIdxByTbl=null,chartNonDateIdx=null;
    var _isDateSl=function(s){if(!s)return false;var w=String(s.widget||'').toLowerCase();var c=String(s.column||'').toLowerCase();var t=String(s.table||'').toLowerCase();return w==='date_range'||w==='date'||t==='calendar'||c.indexOf('calendar.')===0||c==='date'||c==='year'||c==='quarter'||c==='month'||c==='monthshort'||c==='yearmonth';};
    if(lyPayload.semantic_metrics&&Object.keys(lyPayload.semantic_metrics).length){
      var cfgStr=JSON.stringify((original.recipe&&original.recipe.config)||{});
      if(cfgStr.indexOf('metric:')>=0){
        var ndSlicers=(chartSlicers||[]).filter(function(s){return !_isDateSl(s);});
        if(lyPayload.tables){
          chartIdxByTbl=Object.create(null);chartNonDateIdx=Object.create(null);
          Object.keys(lyPayload.tables).forEach(function(tn){
            chartIdxByTbl[tn]=LF.filterRowIndexes(lyPayload.tables[tn],chartSlicers,effSelection,uid,cache,page);
            chartNonDateIdx[tn]=LF.filterRowIndexes(lyPayload.tables[tn],ndSlicers,effSelection,uid,cache,page);
          });
        }else{
          chartNonDateIdx=LF.filterRowIndexes(chartPay,ndSlicers,effSelection,uid,cache,page);
        }
      }
    }
    try{charts[key]=LF.rebuildModel(original,chartPay,indexes,lyPayload,chartIdxByTbl,chartNonDateIdx)||original;}
    catch(error){charts[key]=original;}
  });
  (lyMeta.kpis||[]).forEach(function(kpi,index){
    var result=null;
    var kpiPage=kpi.page||null;
    var recipeObj=Object.assign({},kpi._recipe||kpi);
    if(kpi.sparkline&&!recipeObj.sparkline)recipeObj.sparkline=kpi.sparkline;
    if(LF.activeSlicersForChart(effSlicers,effSelection,'__kpi__',kpiPage).length){
      var kpiTblName=recipeObj.base_table||(lyPayload.kpi_tables&&lyPayload.kpi_tables[String(index)])||lyPayload.default_table;
      var kpiPay=(LF.resolveTablePayload?LF.resolveTablePayload(lyPayload,kpiTblName):lyPayload);
      try{
        var indexes=LF.filterRowIndexes(kpiPay,effSlicers,effSelection,'__kpi__',cache,kpiPage);
        var idxByTbl=null,kpiNonDateIdx=null;
        var _isDateSlK=function(s){if(!s)return false;var w=String(s.widget||'').toLowerCase();var c=String(s.column||'').toLowerCase();var t=String(s.table||'').toLowerCase();return w==='date_range'||w==='date'||t==='calendar'||c.indexOf('calendar.')===0||c==='date'||c==='year'||c==='quarter'||c==='month'||c==='monthshort'||c==='yearmonth';};
        if(recipeObj.kpi_type==='metric'||recipeObj.metric_id){
          var ndKpiSlicers=(effSlicers||[]).filter(function(s){return !_isDateSlK(s);});
          if(lyPayload.tables){
            idxByTbl=Object.create(null);kpiNonDateIdx=Object.create(null);
            Object.keys(lyPayload.tables).forEach(function(tn){
              idxByTbl[tn]=LF.filterRowIndexes(lyPayload.tables[tn],effSlicers,effSelection,'__kpi__',cache,kpiPage);
              kpiNonDateIdx[tn]=LF.filterRowIndexes(lyPayload.tables[tn],ndKpiSlicers,effSelection,'__kpi__',cache,kpiPage);
            });
          }else{
            kpiNonDateIdx=LF.filterRowIndexes(kpiPay,ndKpiSlicers,effSelection,'__kpi__',cache,kpiPage);
          }
        }
        result=LF.recomputeKpi(recipeObj,kpiPay,indexes,lyPayload,idxByTbl,kpiNonDateIdx);
      }
      catch(error){}
    }else result={value:kpi.value==null?'--':kpi.value,delta:kpi.delta==null?null:kpi.delta,
      trend:kpi.trend==null?null:kpi.trend,trend_direction:kpi.trend_direction||null,
      trend_change_pct:kpi.trend_change_pct==null?null:kpi.trend_change_pct};
    kpis.push({index:kpi.index!==undefined&&kpi.index!==null?String(kpi.index):String(index),
      value:result?result.value:'—',delta:result?result.delta:null,
      prefix:(result&&result.prefix!==undefined)?result.prefix:(kpi.prefix||''),
      suffix:(result&&result.suffix!==undefined)?result.suffix:(kpi.suffix||''),
      trend:result&&result.trend?result.trend:null,
      trend_direction:result?result.trend_direction||null:null,
      trend_change_pct:result&&result.trend_change_pct!=null?result.trend_change_pct:null,
      sparkline:kpi.sparkline||null});
  });
  var count=0;
  var defPay=(LF.resolveTablePayload?LF.resolveTablePayload(lyPayload,lyPayload.default_table):lyPayload);
  try{count=LF.filterRowIndexes(defPay,effSlicers,effSelection,'__any__',cache,null).length;}catch(error){}
  var slicerOptions=LF.cascadingSlicerOptions?LF.cascadingSlicerOptions(lyPayload,lyMeta.slicers,selection,5000,cache):null;
  self.postMessage({type:'result',request:message.request,charts:charts,kpis:kpis,
    slicerOptions:slicerOptions,selected:count,total:lyPayload.total_rows||0});
};
"""


_SEARCH_SUGGEST_JS = """<script>(function(){if(window.__lySearchSuggestInit)return;window.__lySearchSuggestInit=true;var box=document.createElement('div');box.className='ly-search-suggest';box.style.cssText='position:fixed;z-index:9999;display:none;max-height:200px;overflow-y:auto;font-size:12px;border-radius:8px;box-shadow:0 10px 24px rgba(2,6,23,.45);';document.addEventListener('DOMContentLoaded',function(){document.body.appendChild(box);});if(document.body)document.body.appendChild(box);function lyrgb(el,prop){try{var v=getComputedStyle(el)[prop];return v&&v!=='rgba(0, 0, 0, 0)'?v:'';}catch(e){return '';}}function applySuggestTheme(box){try{var host=box.__lyHost||document.getElementById('board')||document.body;var bg=lyrgb(host,'backgroundColor')||lyrgb(document.body,'backgroundColor');var fg=lyrgb(host,'color')||'#0f172a';box.style.background=bg||'#ffffff';box.style.color=fg;box.style.border='1px solid '+(lyrgb(host,'borderTopColor')||'rgba(148,163,184,.45)');var light=function(c){var nums=String(c||'').replace(/[^0-9.,]/g,'').split(',');if(nums.length<3)return true;return (0.299*(+nums[0])+0.587*(+nums[1])+0.114*(+nums[2]))>150;};var sep=light(box.style.background)?'rgba(15,23,42,.08)':'rgba(148,163,184,.18)';Array.prototype.forEach.call(box.children,function(it){it.style.borderBottom='1px solid '+sep;});}catch(e){}}var activeInp=null;function hide(){box.style.display='none';activeInp=null;}function showFor(inp){var uid=inp.getAttribute('data-ly-uid')||inp.dataset.lyUid;if(!uid)return hide();try{if(inp.hasAttribute('list'))inp.removeAttribute('list');}catch(e){}var dl=document.querySelector('datalist[data-ly-uid="'+uid+'"]');if(!dl)return hide();var raw=(inp.value||'').trim();var pool=[];Array.prototype.forEach.call(dl.options,function(o){if(o.value)pool.push(o.value);});var LF=window.LytrizeLiveFilter;var vals=(LF&&LF.matchSearchSuggestions)?LF.matchSearchSuggestions(pool,raw,14):pool.filter(function(v){return !raw||v.toLowerCase().indexOf(raw.toLowerCase())!==-1;}).slice(0,14);if(!vals.length)return hide();while(box.firstChild)box.removeChild(box.firstChild);vals.forEach(function(v){var item=document.createElement('div');item.className='ly-suggest-item';item.textContent=v;item.style.cssText='padding:6px 10px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;';item.addEventListener('mouseenter',function(){item.style.background='rgba(99,102,241,.28)';});item.addEventListener('mouseleave',function(){item.style.background='transparent';});item.addEventListener('pointerdown',function(ev){ev.preventDefault();ev.stopPropagation();inp.value=v;inp.dispatchEvent(new Event('input',{bubbles:true}));inp.dispatchEvent(new Event('change',{bubbles:true}));hide();});box.appendChild(item);});applySuggestTheme(box);var r=inp.getBoundingClientRect();box.style.left=r.left+'px';box.style.top=(r.bottom+3)+'px';box.style.width=Math.max(r.width,160)+'px';box.style.display='block';activeInp=inp;}window.__lyRefreshSearchSuggest=function(uid){if(activeInp&&(activeInp.getAttribute('data-ly-uid')||activeInp.dataset.lyUid)===uid&&document.activeElement===activeInp)showFor(activeInp);};document.addEventListener('input',function(ev){if(ev.target&&ev.target.classList&&ev.target.classList.contains('slicer-search'))showFor(ev.target);});document.addEventListener('focusin',function(ev){if(ev.target&&ev.target.classList&&ev.target.classList.contains('slicer-search'))showFor(ev.target);});document.addEventListener('keydown',function(ev){if(ev.key==='Escape'&&activeInp)hide();});document.addEventListener('pointerdown',function(ev){if(activeInp&&ev.target!==activeInp&&!box.contains(ev.target))hide();});})();</script>
"""


# The interactive payload is NOT parsed with the document.
#
# Measured on a 1.3 M-row / 4-column board -- the shape behind "genuine lag
# between chart generation & real-time render to canvas, like 4-5 sec": the
# payload is 51 MB of JSON. As an inline <script> text node the HTML parser
# must build a ~51 MB text token BEFORE the first chart can paint. First
# painted card: 2.0 s. Skipping the worker entirely still cost 1.8 s, so the
# cost is the document, not the filtering.
#
# The live canvas therefore builds the document WITHOUT the payload and hands
# the text to the loaded page afterwards (window.__lytrizeAttachPayload), so
# the cards are on screen first: first painted card 0.31 s, data attached
# ~0.9 s later, measured end to end in QtWebEngine.
#
# A saved export must stay one self-contained file, so it embeds as before.
_LIVE_UPDATE_JS = """<script>(function(){
var data=document.getElementById('lytrize-data'),meta=document.getElementById('lytrize-live-meta'),models=document.getElementById('chart-models');
if(!data||!meta||!models)return;
var banner=document.getElementById('ly-live-banner');
var metaData;try{metaData=JSON.parse(meta.textContent);}catch(error){return;}
var isPushdown=!!(metaData&&metaData.pushdown);
var worker=null;
if(!isPushdown){
  if(typeof Worker==='undefined'){if(banner)banner.textContent='Interactive filtering is unavailable in this browser.';return;}
  var source=__WORKER_SOURCE__;
  try{worker=new Worker(URL.createObjectURL(new Blob([source],{type:'text/javascript'})));}catch(error){if(banner)banner.textContent='Interactive filtering is unavailable in this browser.';return;}
}
var uidByIndex={},ready=false,request=0,timer=0,pendingSelection=null,pendingKpis=null,pendingSlicers=null,pendingModels=null,pendingThemeProfiles=null,pendingCols=[],slicerSyncRevision=0,hadActiveSelection=false;
function rebuildUidMap(){uidByIndex={};(metaData.slicers||[]).forEach(function(s,idx){var i=s.index!==undefined&&s.index!==null?s.index:idx;if(s.uid)uidByIndex[String(i)]=s.uid;});}
rebuildUidMap();
function selection(){var out={},groups={};document.querySelectorAll('[data-ly-slicer]').forEach(function(el){var idx=el.getAttribute('data-ly-slicer'),uid=el.getAttribute('data-ly-uid')||el.dataset.lyUid||uidByIndex[String(idx)]||('slicer-'+idx),g=groups[uid]||(groups[uid]={values:[],low:null,high:null,mode:'largest',n:5,value:''}),role=el.getAttribute('data-ly-role')||'values';if(el.type==='checkbox'){if(el.checked&&g.values.indexOf(el.value)<0)g.values.push(el.value);}else if(role==='values'){if(el.multiple){for(var i=0;i<el.options.length;i++)if(el.options[i].selected&&el.options[i].value!==''&&g.values.indexOf(el.options[i].value)<0)g.values.push(el.options[i].value);}else if(el.value!=='')g.values=[el.value];}else if(role==='low'||role==='high'){var rv=el.value===''?null:el.value;
      /* A temporal slider travels over EPOCH MILLISECONDS (range cannot hold a
         date) but the filter engine compares real timestamps: Date.parse() of
         "1567209600000" is NaN, so the window was silently ignored and every
         row stayed selected. Hand the engine an ISO timestamp. */
      if(rv!==null&&el.getAttribute('data-ly-epoch')==='1'){var dd=new Date(Number(rv));
        if(!isNaN(dd.getTime()))rv=dd.toISOString().slice(0,19).replace('T',' ');}
      g[role]=rv;}else if(role==='mode')g.mode=el.value;else if(role==='n')g.n=Math.max(1,parseInt(el.value,10)||5);else if(role==='value')g.value=el.value;});Object.keys(groups).forEach(function(uid){var s=(metaData.slicers||[]).filter(function(x){return String(x.uid)===String(uid);})[0]||{},w=String(s.widget||'dropdown').toLowerCase();if(w==='slider'||w==='date_range')out[uid]={low:groups[uid].low,high:groups[uid].high};else if(w==='search')out[uid]=groups[uid].value;else if(w==='top_n')out[uid]={mode:groups[uid].mode,n:groups[uid].n};else out[uid]=groups[uid].values;});return out;}
function update(delayMs){if(isPushdown)return;pendingSelection=selection();clearTimeout(timer);timer=setTimeout(function(){if(!ready||!worker)return;var active=(window.LytrizeLiveFilter&&window.LytrizeLiveFilter.hasActiveSlicers(metaData.slicers||[],pendingSelection))||(activeCrossFilters.length>0);if(!active&&!hadActiveSelection){var banner=document.getElementById('ly-live-banner');if(banner)banner.textContent='Interactive: '+(metaData.total_rows||0)+' / '+(metaData.total_rows||0)+' rows';return;}hadActiveSelection=!!active;request++;worker.postMessage({type:'filter',request:request,selection:pendingSelection,crossFilters:activeCrossFilters});},delayMs==null?70:delayMs);}
var activeCrossFilters=[];
function _renderCrossFilterPill(sourceKey,col,val){
  var root=document.getElementById('chart-'+sourceKey);if(!root)return;
  var card=root.closest?root.closest('.chart-card'):root.parentElement;if(!card)return;
  var old=card.querySelector('.ly-cross-filter-pill');if(old)old.remove();
  if(!val)return;
  var pill=document.createElement('button');pill.type='button';pill.className='ly-cross-filter-pill';
  pill.textContent='\u2715 Filter: '+String(col)+' = '+String(val);
  pill.style.cssText='position:absolute;top:8px;left:10px;z-index:25;padding:3px 9px;border-radius:999px;border:1px solid rgba(99,102,241,.55);background:rgba(15,23,42,.86);color:#f8fafc;font:600 11px Inter,sans-serif;cursor:pointer;';
  pill.onclick=function(ev){ev.preventDefault();ev.stopPropagation();window.__lyToggleMapCrossFilter(sourceKey,'',col,null);};
  card.appendChild(pill);
}
window.__lyToggleMapCrossFilter=function(sourceKey,sourceUid,column,value,opts){
  if(!column)return;
  var idx=-1;
  for(var i=0;i<activeCrossFilters.length;i++){if(activeCrossFilters[i].sourceKey===sourceKey){idx=i;break;}}
  var nextVal=value;
  if(idx>=0&&activeCrossFilters[idx].column===column&&activeCrossFilters[idx].values&&activeCrossFilters[idx].values[0]===String(value)){nextVal=null;}
  if(idx>=0)activeCrossFilters.splice(idx,1);
  var cfKind=(opts&&opts.kind)||'in';
  if(nextVal!==null&&nextVal!==undefined&&nextVal!==''){
    var cfEntry={sourceKey:sourceKey,sourceUid:sourceUid,column:column,values:[String(nextVal)],kind:cfKind};
    if(cfKind==='range'){cfEntry.low=opts.low||String(nextVal);cfEntry.high=opts.high||String(nextVal);}
    activeCrossFilters.push(cfEntry);
  }
  _renderCrossFilterPill(sourceKey,column,nextVal);
  if(isPushdown&&window.bridge&&window.bridge.actionRequested&&sourceUid){
    var cfMsg={col:column,values:nextVal?[String(nextVal)]:[],kind:cfKind};
    if(cfKind==='range'&&nextVal){cfMsg.low=opts.low||String(nextVal);cfMsg.high=opts.high||String(nextVal);}
    window.bridge.actionRequested(String(sourceUid),'map-cross-filter:'+JSON.stringify(cfMsg));
    return;
  }
  hadActiveSelection=true;update(10);
};
window.__lyToggleChartCrossFilter=window.__lyToggleMapCrossFilter;
function applySlicerOptions(options){var listsChanged=false;function _optSig(items){var parts=[];for(var i=0;i<items.length;i++){var it=items[i],v=it&&it.value!==undefined?it.value:it,l=it&&it.label!==undefined?it.label:v;parts.push(String(v)+'\x01'+String(l));}return parts.join('\x02');}Object.keys(options||{}).forEach(function(uid){var items=options[uid]||[],sig=_optSig(items);document.querySelectorAll('select[data-ly-uid]').forEach(function(select){if(select.getAttribute('data-ly-uid')!==uid)return;if(select.getAttribute('data-ly-opt-sig')===sig&&!select.hasAttribute('data-ly-selected'))return;if(document.activeElement===select&&select.options.length>1)return;var selected=[];try{selected=JSON.parse(select.getAttribute('data-ly-selected')||'[]');}catch(error){}if(select.multiple)Array.prototype.forEach.call(select.options,function(o){if(o.selected&&o.value!=='')selected.push(o.value);});else if(select.value)selected=[select.value];var allow=Object.create(null);selected.forEach(function(value){allow[String(value)]=true;});var firstOpt=select.options.length?select.options[0].cloneNode(true):null;var frag=document.createDocumentFragment();if(firstOpt)frag.appendChild(firstOpt);items.forEach(function(item){var value=item&&item.value!==undefined?item.value:item,option=document.createElement('option');option.value=String(value);option.textContent=String(item&&item.label!==undefined?item.label:value);option.selected=!!allow[String(value)];frag.appendChild(option);});select.innerHTML='';select.appendChild(frag);select.setAttribute('data-ly-opt-sig',sig);select.removeAttribute('data-ly-selected');});document.querySelectorAll('.slicer-list[data-ly-uid]').forEach(function(list){if(list.getAttribute('data-ly-uid')!==uid)return;if(list.getAttribute('data-ly-opt-sig')===sig)return;listsChanged=true;var sIdx=list.getAttribute('data-ly-slicer-idx')||'';if(!sIdx){var firstCb=list.querySelector('[data-ly-slicer]');if(firstCb)sIdx=firstCb.getAttribute('data-ly-slicer')||'';}var selected=[];list.querySelectorAll('input:checked').forEach(function(cb){selected.push(cb.value);});var allow=Object.create(null);selected.forEach(function(v){allow[String(v)]=true;});var frag=document.createDocumentFragment();items.forEach(function(item){var value=item&&item.value!==undefined?item.value:item,label=item&&item.label!==undefined?item.label:value,row=document.createElement('label'),cb=document.createElement('input'),text=document.createElement('span');cb.type='checkbox';cb.value=String(value);cb.setAttribute('data-ly-slicer',sIdx);cb.setAttribute('data-ly-uid',uid);cb.setAttribute('data-ly-role','value');cb.checked=!!allow[String(value)];text.textContent=String(label);row.appendChild(cb);row.appendChild(text);frag.appendChild(row);});list.innerHTML='';list.appendChild(frag);list.setAttribute('data-ly-opt-sig',sig);});document.querySelectorAll('datalist[data-ly-uid]').forEach(function(dl){if(dl.getAttribute('data-ly-uid')!==uid)return;if(dl.getAttribute('data-ly-opt-sig')===sig)return;var frag=document.createDocumentFragment();items.forEach(function(item){var value=item&&item.value!==undefined?item.value:item,opt=document.createElement('option');opt.value=String(value);frag.appendChild(opt);});dl.innerHTML='';dl.appendChild(frag);dl.setAttribute('data-ly-opt-sig',sig);});if(window.__lyRefreshSearchSuggest)window.__lyRefreshSearchSuggest(uid);});if(listsChanged&&window.__lytrizeWireSlicers)window.__lytrizeWireSlicers();}

function smoothSvgPath(coords){if(!coords.length)return '';var d='M '+coords[0][0].toFixed(1)+' '+coords[0][1].toFixed(1);for(var i=0;i<coords.length-1;i++){var x0=coords[i][0],y0=coords[i][1],x1=coords[i+1][0],y1=coords[i+1][1],cx=(x0+x1)*0.5;d+=' C '+cx.toFixed(1)+' '+y0.toFixed(1)+', '+cx.toFixed(1)+' '+y1.toFixed(1)+', '+x1.toFixed(1)+' '+y1.toFixed(1);}return d;}
function paintKpiTrend(card,trend,delta,direction,sparkCfg,valText){var svg=card.querySelector('.kpi-sparkline');if(!svg)return;while(svg.firstChild)svg.removeChild(svg.firstChild);var cfg=sparkCfg;if(!cfg){try{cfg=JSON.parse(svg.getAttribute('data-ly-sparkline')||'{}');}catch(e){cfg={};}}cfg=cfg||{};if(cfg.enabled===false||!Array.isArray(trend)||trend.length<2){svg.style.display='none';return;}svg.style.display='block';var vals=trend.map(function(p){return Number(p[1]);}).filter(function(n){return isFinite(n);});if(vals.length<2){svg.style.display='none';return;}var lo=Math.min.apply(null,vals),hi=Math.max.apply(null,vals),span=hi-lo||1,n=vals.length;var coords=vals.map(function(v,i){return [4+i*112/(n-1),27-(v-lo)*21/span];});var isFlat=(direction==='flat'||direction==='neutral');var numUp=(delta===null||delta===undefined)?vals[n-1]>=vals[0]:Number(delta)>=0;var effUp=(direction==='up'||direction==='down')?direction==='up':numUp;var cMode=String(cfg.color_mode||'auto').toLowerCase();var rootCs=typeof getComputedStyle==='function'&&document.documentElement?getComputedStyle(document.documentElement):null;var upCol=(rootCs&&rootCs.getPropertyValue('--ly-kpi-up').trim())||'#22c55e';var dnCol=(rootCs&&rootCs.getPropertyValue('--ly-kpi-down').trim())||'#ef4444';var cardIsLight=card&&card.getAttribute('data-ly-card-theme')==='light';var mStroke=cardIsLight?'#ffffff':'#0f172a';var color=(cMode==='custom'&&cfg.line_color)?String(cfg.line_color):(isFlat?'#94a3b8':(effUp?upCol:dnCol));var sType=String(cfg.type||'line').toLowerCase(),lw=Math.max(1,Math.min(5,Number(cfg.line_width||2.3)));var ns='http://www.w3.org/2000/svg';if(sType==='column'){var slot=112/Math.max(1,n),bw=Math.max(1.5,Math.min(10,slot*0.72)),hiI=vals.indexOf(hi),loI=vals.indexOf(lo);vals.forEach(function(v,i){var bx=4+i*slot+(slot-bw)*0.5,bh=hi!==lo?Math.max(2.5,((v-lo)/span)*23):12,by=29-bh,bc=color;if(cfg.marker_high&&i===hiI)bc='#22c55e';else if(cfg.marker_low&&i===loI)bc='#ef4444';var r=document.createElementNS(ns,'rect');r.setAttribute('x',bx.toFixed(1));r.setAttribute('y',by.toFixed(1));r.setAttribute('width',bw.toFixed(1));r.setAttribute('height',bh.toFixed(1));r.setAttribute('rx','1.2');r.setAttribute('fill',bc);r.setAttribute('fill-opacity','0.88');svg.appendChild(r);});}else{if(cfg.smooth){var d=smoothSvgPath(coords);if(sType==='area'){var ap=document.createElementNS(ns,'path');ap.setAttribute('d',d+' L '+coords[n-1][0].toFixed(1)+' 30.0 L '+coords[0][0].toFixed(1)+' 30.0 Z');ap.setAttribute('fill',color);ap.setAttribute('fill-opacity','0.20');svg.appendChild(ap);}var lp=document.createElementNS(ns,'path');lp.setAttribute('d',d);lp.setAttribute('fill','none');lp.setAttribute('stroke',color);lp.setAttribute('stroke-width',String(lw));lp.setAttribute('stroke-linecap','round');lp.setAttribute('stroke-linejoin','round');svg.appendChild(lp);}else{var pts=coords.map(function(c){return c[0].toFixed(1)+','+c[1].toFixed(1);}).join(' ');if(sType==='area'){var poly=document.createElementNS(ns,'polygon');poly.setAttribute('points',coords[0][0].toFixed(1)+',30.0 '+pts+' '+coords[n-1][0].toFixed(1)+',30.0');poly.setAttribute('fill',color);poly.setAttribute('fill-opacity','0.20');svg.appendChild(poly);}var line=document.createElementNS(ns,'polyline');line.setAttribute('points',pts);line.setAttribute('fill','none');line.setAttribute('stroke',color);line.setAttribute('stroke-width',String(lw));line.setAttribute('stroke-linecap','round');line.setAttribute('stroke-linejoin','round');svg.appendChild(line);}if(cfg.marker_high){var hiIdx=vals.indexOf(hi),hc=document.createElementNS(ns,'circle');hc.setAttribute('cx',coords[hiIdx][0].toFixed(1));hc.setAttribute('cy',coords[hiIdx][1].toFixed(1));hc.setAttribute('r','2.8');hc.setAttribute('fill',upCol);hc.setAttribute('stroke',mStroke);hc.setAttribute('stroke-width','0.8');svg.appendChild(hc);}if(cfg.marker_low){var loIdx=vals.indexOf(lo),lc=document.createElementNS(ns,'circle');lc.setAttribute('cx',coords[loIdx][0].toFixed(1));lc.setAttribute('cy',coords[loIdx][1].toFixed(1));lc.setAttribute('r','2.8');lc.setAttribute('fill',dnCol);lc.setAttribute('stroke',mStroke);lc.setAttribute('stroke-width','0.8');svg.appendChild(lc);}if(cfg.marker_last){var ec=document.createElementNS(ns,'circle');ec.setAttribute('cx',coords[n-1][0].toFixed(1));ec.setAttribute('cy',coords[n-1][1].toFixed(1));ec.setAttribute('r','2.8');ec.setAttribute('fill',color);ec.setAttribute('stroke',cardIsLight?'#0f172a':'#ffffff');ec.setAttribute('stroke-width','0.9');svg.appendChild(ec);}}svg.setAttribute('aria-label',(effUp?'Positive':'Negative')+' trend'+(delta==null?'':': '+Math.abs(Number(delta)).toFixed(1)+' percent'));}
window.__lytrizePaintKpiTrend=paintKpiTrend;
function fmtTableCell(v,fmt,units,rawDec){if(v===null||v===undefined)return '—';if(typeof v==='boolean')return String(v);if(typeof v==='number'&&isFinite(v)){var m=/(,)?\\.(\\d+)f/.exec(String(fmt||',.2f'));var dec=m?parseInt(m[2],10):2,comma=!!(m&&m[1]);if(rawDec!==undefined&&rawDec!==null&&rawDec!==''&&String(rawDec).toLowerCase()!=='auto'){var pd=parseInt(rawDec,10);if(isFinite(pd))dec=Math.max(0,Math.min(6,pd));}var u=String(units||'').toLowerCase();if(!u&&fmt==='compact')u='auto';if(u==='auto'||u==='thousands'||u==='millions'||u==='billions'||u==='trillions'){var av=Math.abs(v),div=1,suf='';if(u==='auto'){if(av>=1e12){div=1e12;suf='T';}else if(av>=1e9){div=1e9;suf='B';}else if(av>=1e6){div=1e6;suf='M';}else if(av>=1e3){div=1e3;suf='K';}}else if(u==='trillions'&&av>=1e10){div=1e12;suf='T';}else if(u==='billions'){if(av>=1e12){div=1e12;suf='T';}else if(av>=1e7){div=1e9;suf='B';}}else if(u==='millions'){if(av>=1e12){div=1e12;suf='T';}else if(av>=1e9){div=1e9;suf='B';}else if(av>=1e4){div=1e6;suf='M';}}else if(u==='thousands'){if(av>=1e12){div=1e12;suf='T';}else if(av>=1e9){div=1e9;suf='B';}else if(av>=1e6){div=1e6;suf='M';}else if(av>=1e1){div=1e3;suf='K';}}if(suf){var sc=v/div;if(Math.abs(Number(sc.toFixed(dec)))>=1000){if(suf==='K'){sc/=1e3;suf='M';}else if(suf==='M'){sc/=1e3;suf='B';}else if(suf==='B'){sc/=1e3;suf='T';}}return (comma?sc.toLocaleString('en-US',{minimumFractionDigits:dec,maximumFractionDigits:dec}):sc.toFixed(dec))+suf;}}if(Number.isInteger(v)&&String(fmt||'').indexOf('.0f')>=0)dec=0;return comma?v.toLocaleString('en-US',{minimumFractionDigits:dec,maximumFractionDigits:dec}):v.toFixed(dec);}return String(v);}
function paintTable(troot,model){var tbl=troot.querySelector('table');if(!tbl)return;var disp=model.display||{},headers=(model.data&&model.data.dimensions)||[],s0=(model.data&&model.data.series&&model.data.series[0])||{},rows=s0.values||[];var fmt=troot.getAttribute('data-numfmt')||',.2f',units=troot.getAttribute('data-numunits')||'',rawDec=troot.getAttribute('data-numdec')||'auto',even=troot.getAttribute('data-even')||'transparent',odd=troot.getAttribute('data-odd')||'transparent',totbg=troot.getAttribute('data-totbg')||odd,ia=troot.getAttribute('data-ialign')||'left',da=troot.getAttribute('data-dalign')||'right';var hasRowTot=disp.table_has_row_total!==false&&headers.length>=3;var thead=tbl.tHead||tbl.querySelector('thead'),tbody=tbl.tBodies[0]||tbl.querySelector('tbody');if(thead){var tr=thead.rows[0]||thead.appendChild(document.createElement('tr'));while(tr.firstChild)tr.removeChild(tr.firstChild);headers.forEach(function(h,i){var th=document.createElement('th');th.scope='col';th.tabIndex=0;th.style.textAlign=(i===0)?ia:da;if(i===0)th.className='ly-idx-col';else if(hasRowTot&&i===headers.length-1)th.className='ly-tot-col';th.setAttribute('data-sort-column',String(i));th.setAttribute('aria-sort','none');th.textContent=String(h);var sp=document.createElement('span');sp.className='sort-indicator';sp.setAttribute('aria-hidden','true');th.appendChild(sp);tr.appendChild(th);});}if(tbody){while(tbody.firstChild)tbody.removeChild(tbody.firstChild);rows.forEach(function(r,ri){var tr=document.createElement('tr');tr.setAttribute('data-row',String(ri));tr.setAttribute('data-depth','0');var bg=(ri%2===0)?even:odd;(r||[]).forEach(function(cell,ci){var td=document.createElement('td');var isTot=hasRowTot&&ci===headers.length-1;td.className=(ci===0)?'ly-idx-col':(isTot?'ly-tot-col ly-num':'ly-num');td.style.textAlign=(ci===0)?ia:da;td.style.backgroundColor=isTot?totbg:bg;td.textContent=fmtTableCell(cell,fmt,units,rawDec);tr.appendChild(td);});tbody.appendChild(tr);});}var tfoot=tbl.tFoot||tbl.querySelector('tfoot');var cTot=disp.table_col_totals;if(disp.table_has_col_total!==false&&Array.isArray(cTot)&&cTot.length===headers.length){if(!tfoot){tfoot=document.createElement('tfoot');tbl.appendChild(tfoot);}while(tfoot.firstChild)tfoot.removeChild(tfoot.firstChild);var ftr=document.createElement('tr');ftr.className='ly-grand-total';cTot.forEach(function(cell,ci){var td=document.createElement('td');var isTot=hasRowTot&&ci===headers.length-1;td.className=(ci===0)?'ly-idx-col ly-tot-row':(isTot?'ly-tot-col ly-tot-row ly-num':'ly-tot-row ly-num');td.style.textAlign=(ci===0)?ia:da;td.style.backgroundColor=totbg;td.textContent=fmtTableCell(cell,fmt,units,rawDec);ftr.appendChild(td);});tfoot.appendChild(ftr);}else if(tfoot){tfoot.remove();}}
function paint(result){if(result.slicerOptions)applySlicerOptions(result.slicerOptions);var keys=Object.keys(result.charts||{});requestAnimationFrame(function(){keys.forEach(function(key){var model=result.charts[key];if(model&&model.chart_type==='data_table'){var troot=document.getElementById('table-'+key);if(troot)paintTable(troot,model);return;}if(window.__lytrizeApplyModel){window.__lytrizeApplyModel(key,model);return;}var root=document.getElementById('chart-'+key);if(!root||!window.LytrizeEChartsAdapter)return;var view=String((model.display&&model.display.map_visualization)||'').toLowerCase();if(view==='globe'||view==='extruded'){root.__lytrize3dModel=model;var old=echarts.getInstanceByDom(root);if(old)old.dispose();var registered=echarts.getMap(model.data.map.id);if(registered&&window.Lytrize3DMap)Lytrize3DMap.render(root,model,registered.geoJSON||registered.geoJson||registered);return;}var oldCanvas=root.querySelector('canvas.lytrize-map-3d');if(oldCanvas){oldCanvas.remove();var oldTip=root.querySelector('.lytrize-map-3d-tip');if(oldTip)oldTip.remove();}var chart=echarts.getInstanceByDom(root);if(!chart){var renderer=model.display&&model.display.renderer==='svg'?'svg':'canvas';try{chart=echarts.init(root,null,{renderer:renderer});}catch(error){return;}}chart.__lytrizeModel=model;try{chart.setOption(window.LytrizeEChartsAdapter.buildOption(model,root.clientWidth||600,root.clientHeight||320,root),{notMerge:false,replaceMerge:['series','graphic'],lazyUpdate:true});window.LytrizeEChartsAdapter.applySatelliteBasemap(chart,model,root);}catch(error){}});(result.kpis||[]).forEach(function(kpi){var card=document.querySelector('[data-ly-kpi="'+kpi.index+'"]');if(!card)return;var value=card.querySelector('.kpi-value');var fullVal=kpi.prefix+kpi.value+kpi.suffix;if(value)value.textContent=fullVal;var sCfg=kpi.sparkline||null;var delta=card.querySelector('[data-ly-kpi-delta]');if(delta){var hideD=sCfg&&sCfg.show_delta===false;delta.textContent=hideD?'':(kpi.delta||'');var pol=String(kpi.trend_polarity||'').toLowerCase(),dir=String(kpi.trend_direction||'').toLowerCase();var isFlat=(pol==='neutral'||dir==='flat'),isBad=(pol==='bad'||dir==='down');delta.style.color=!delta.textContent?'':(isFlat?'#94a3b8':(isBad?'var(--ly-kpi-down,#f87171)':'var(--ly-kpi-up,#34d399)'));delta.title=isFlat?'Flat trend':(isBad?'Negative trend':'Positive trend');}paintKpiTrend(card,kpi.trend,kpi.trend_change_pct,kpi.trend_direction,sCfg,fullVal);});window.__lytrizeLastFilterResult=result;window.__lytrizeRefreshBanner=function(){var banner=document.getElementById('ly-live-banner');if(!banner||!window.__lytrizeLastFilterResult)return;var r=window.__lytrizeLastFilterResult;var activeTab=document.querySelector('#ly-tabs .ly-tab.on .ly-tab-label');var pfx=activeTab&&activeTab.textContent?(activeTab.textContent.trim()+' · '):'';banner.textContent=pfx+'Interactive: '+r.selected+' / '+r.total+' rows';};window.__lytrizeRefreshBanner();});}
if(worker){
worker.onmessage=function(event){var message=event.data||{};if(message.type==='ready'){ready=true;var hadPending=false;if(pendingCols.length){pendingCols.forEach(function(c){worker.postMessage({type:'append-columns',columns:c.columns,rows:c.rows,dtypes:c.dtypes,total_rows:c.total_rows,selection:selection()});});pendingCols=[];hadPending=true;}if(pendingModels){worker.postMessage({type:'models',models:pendingModels});pendingModels=null;}if(pendingThemeProfiles){worker.postMessage({type:'theme-profiles',profiles:pendingThemeProfiles.profiles,resetSnapshots:pendingThemeProfiles.resetSnapshots});pendingThemeProfiles=null;}if(pendingSlicers){worker.postMessage({type:'slicers',revision:pendingSlicers.revision,slicers:pendingSlicers.slicers,selection:selection()});pendingSlicers=null;hadPending=true;}if(pendingKpis){worker.postMessage({type:'kpis',kpis:pendingKpis});pendingKpis=null;hadPending=true;}if(!hadPending)update();}else if(message.type==='columns-ready'){if(message.total)metaData.total_rows=message.total;if(message.options)applySlicerOptions(message.options);hadActiveSelection=true;update(10);}else if(message.type==='slicers-ready'){if(message.revision===slicerSyncRevision){applySlicerOptions(message.options);hadActiveSelection=true;update(10);}}else if(message.type==='models-ready'){if(window.__lytrizeHasActiveSlicers&&window.__lytrizeHasActiveSlicers()){hadActiveSelection=true;update(10);}}else if(message.type==='kpis-ready'){hadActiveSelection=true;update(10);}else if(message.type==='result'&&message.request===request)paint(message);else if(message.type==='error'){var banner=document.getElementById('ly-live-banner');if(banner)banner.textContent=message.message;}};
worker.onerror=function(){var banner=document.getElementById('ly-live-banner');if(banner)banner.textContent='Interactive filtering is unavailable in this browser.';};
}
window.__lytrizeApplyPushdown=function(result){
  if(!result||typeof result!=='object')return false;
  var byUid=result.chartsByUid||{};
  var resolved=Object.assign({},result.charts||{});
  Object.keys(byUid).forEach(function(uid){
    document.querySelectorAll('.chart-card[data-uid]').forEach(function(card){
      if(card.getAttribute('data-uid')!==String(uid))return;
      var el=card.querySelector('.chart[id^="chart-"], .table-wrap[id^="table-"]');
      if(el&&el.id){var k=el.id.replace(/^(chart-|table-)/,'');if(k)resolved[k]=byUid[uid];}
    });
  });
  paint({charts:resolved,kpis:result.kpis||[],slicerOptions:result.slicerOptions||null,selected:result.selected||0,total:result.total||(metaData&&metaData.total_rows)||0});
  return true;
};
function syncSlicerWidgets(src){var uid=src.getAttribute('data-ly-uid');if(!uid)return;var srole=src.getAttribute('data-ly-role')||'values';var srcSel=null;if(src.tagName==='SELECT'&&src.multiple){srcSel=[];for(var i0=0;i0<src.options.length;i0++)if(src.options[i0].selected)srcSel.push(src.options[i0].value);}document.querySelectorAll('[data-ly-slicer]').forEach(function(el){if(el===src)return;if(el.getAttribute('data-ly-uid')!==uid)return;var role=el.getAttribute('data-ly-role')||'values';if(role!==srole)return;if(el.type==='checkbox'){if(el.value===src.value)el.checked=src.checked;return;}if(el.tagName==='SELECT'&&el.multiple&&srcSel){var want={};srcSel.forEach(function(v){want[v]=1;});for(var i=0;i<el.options.length;i++)el.options[i].selected=!!want[el.options[i].value];return;}el.value=src.value;});}
function clearSlicerCard(btn){
  var card=btn&&btn.closest?btn.closest('.slicer-card'):null;
  if(!card)return;
  var changedEl=null;
  card.querySelectorAll('input[type="text"],input.slicer-search').forEach(function(inp){
    if(inp.value!==''){inp.value='';changedEl=changedEl||inp;}
    syncSlicerWidgets(inp);
  });
  card.querySelectorAll('select').forEach(function(sel){
    if(sel.getAttribute('data-ly-role')==='mode')return;
    if(sel.multiple){Array.prototype.forEach.call(sel.options,function(o){o.selected=false;});}
    else{sel.selectedIndex=0;}
    sel.removeAttribute('data-ly-selected');
    changedEl=changedEl||sel;
    syncSlicerWidgets(sel);
  });
  card.querySelectorAll('input[type="checkbox"]').forEach(function(cb){
    if(cb.checked){cb.checked=false;changedEl=changedEl||cb;}
    syncSlicerWidgets(cb);
  });
  card.querySelectorAll('input[type="range"]').forEach(function(inp){
    var role=inp.getAttribute('data-ly-role');
    if(role==='low'&&inp.min!==''){inp.value=inp.min;changedEl=changedEl||inp;}
    else if(role==='high'&&inp.max!==''){inp.value=inp.max;changedEl=changedEl||inp;}
    lyClampRange(inp);
    syncSlicerWidgets(inp);
  });
  card.querySelectorAll('input[type="date"]').forEach(function(inp){
    var role=inp.getAttribute('data-ly-role');
    if(role==='low'||role==='low-date')inp.value=inp.min||'';
    else if(role==='high'||role==='high-date')inp.value=inp.max||'';
    else inp.value='';
    changedEl=changedEl||inp;
    if(inp.hasAttribute('data-ly-slicer'))syncSlicerWidgets(inp);
  });
  var uid=btn.getAttribute('data-ly-clear-uid')||'';
  var sIdx=btn.getAttribute('data-ly-clear-slicer')||'';
  if(isPushdown&&window.bridge&&window.bridge.actionRequested&&sIdx!==''){
    window.bridge.actionRequested('slicer:'+sIdx,'slicer-clear');
    return;
  }
  if(!isPushdown){hadActiveSelection=true;update(10);}
  else if(changedEl&&window.bridge&&window.bridge.slicerChanged&&sIdx!==''){
    window.bridge.slicerChanged(sIdx,JSON.stringify({uid:uid,role:'clear',value:''}));
  }
}
document.addEventListener('click',function(event){
  var btn=event.target&&event.target.closest?event.target.closest('.slicer-clear'):null;
  if(!btn)return;
  event.preventDefault();
  event.stopPropagation();
  clearSlicerCard(btn);
});
document.addEventListener('change',function(event){var el=event.target;if(!el||!el.matches||!el.matches('[data-ly-slicer]'))return;syncSlicerWidgets(el);update(80);});
/* The ONE definition of where the selected span sits. It is measured between
   the thumb CENTRES, not between the box edges: a native range thumb travels
   from inset to (width - inset), inset being half a thumb, so a percentage
   taken across the whole box stops short of both handles. Every caller goes
   through here so the initial paint and a drag can never disagree. */
function lyFillRange(box,low,high){
  if(!box)return;
  var fill=box.querySelector('.ly-range-fill');
  if(!fill)return;
  var lo0=Number(low.min), hi0=Number(low.max), span0=hi0-lo0;
  if(!(span0>0)||!isFinite(span0))return;
  var p1=(Number(low.value)-lo0)/span0, p2=(Number(high.value)-lo0)/span0;
  p1=Math.max(0,Math.min(1,p1)); p2=Math.max(0,Math.min(1,p2));
  if(p2<p1){var tp=p1;p1=p2;p2=tp;}
  var ins=(parseFloat(getComputedStyle(box).getPropertyValue('--ly-range-thumb'))||16)/2;
  fill.style.left='calc('+(p1*100)+'% + '+((0.5-p1)*2*ins)+'px)';
  fill.style.width='calc('+((p2-p1)*100)+'% - '+((p2-p1)*2*ins)+'px)';
  if(p1===p2){low.style.zIndex='4';high.style.zIndex='3';}
  else{low.style.zIndex='2';high.style.zIndex='3';}
}
/* A two-handle range must not let low pass high. The handles are independent
   inputs, so dragging one past the other used to produce an inverted window
   (low > high) that every downstream comparison then silently rejected. */
function lyClampRange(el){
  var uid=el.getAttribute('data-ly-uid');if(!uid)return;
  var scope=(el.closest&&el.closest('.slicer-card,.slicer'))||document;
  var low=scope.querySelector('[data-ly-uid="'+uid+'"][data-ly-role="low"]');
  var high=scope.querySelector('[data-ly-uid="'+uid+'"][data-ly-role="high"]');
  if(!low||!high)return;
  if(Number(low.value)>Number(high.value)){
    if(el===low){low.value=high.value;}else{high.value=low.value;}
  }
  /* ONE TRACK, TWO HANDLES: the visible track is drawn by .ly-range::before
     and the span between the thumbs by .ly-range-fill. Both inputs are
     transparent overlays, so without this the control would show a bare track
     with no indication of which part of the range is selected. */
  lyFillRange(scope.querySelector('[data-ly-range="'+uid+'"]'), low, high);
  /* Echo the window as readable dates for an epoch slider, so the user can
     see WHICH days they selected instead of raw milliseconds. */
  var dates=scope.querySelector('[data-ly-range-dates="'+uid+'"]');
  var epoch=low.getAttribute('data-ly-epoch')==='1';
  var fmt=function(ms){try{return new Date(Number(ms)).toISOString().slice(0,10);}catch(e){return String(ms);}};
  if(dates&&epoch){
    dates.textContent=fmt(low.value)+' \u2192 '+fmt(high.value);
  }
  /* ONE BOX PER END, above the track (the model-filter component). Each box is the
     date the handle under it represents, and is editable: typing a date moves
     that handle. Kept in step with the thumbs in both directions. */
  var ends=scope.querySelector('[data-ly-range-ends="'+uid+'"]');
  var loBox=scope.querySelector('[data-ly-range-date="'+uid+'"][data-ly-role="low-date"]');
  var hiBox=scope.querySelector('[data-ly-range-date="'+uid+'"][data-ly-role="high-date"]');
  var fmtVal=function(v){return epoch?fmt(v):String(v);};
  if(loBox&&document.activeElement!==loBox) loBox.value=fmtVal(low.value);
  if(hiBox&&document.activeElement!==hiBox) hiBox.value=fmtVal(high.value);
  if(ends) ends.style.display=(low.closest('.ly-range')?'flex':'none');
}
/* Typing into an end box moves the handle it belongs to. */
document.addEventListener('change',function(event){
  var box=event.target;
  if(!box||!box.matches||!box.matches('[data-ly-range-date]'))return;
  var uid=box.getAttribute('data-ly-range-date');
  var isLow=box.getAttribute('data-ly-role')==='low-date';
  var scope=(box.closest&&box.closest('.slicer-card,.slicer'))||document;
  var low=scope.querySelector('[data-ly-slicer][data-ly-uid="'+uid+'"][data-ly-role="low"]');
  var high=scope.querySelector('[data-ly-slicer][data-ly-uid="'+uid+'"][data-ly-role="high"]');
  if(!low||!high)return;
  var isEpoch=low.getAttribute('data-ly-epoch')==='1'||box.type==='date';
  var parsed=isEpoch?Date.parse(String(box.value)+'T00:00:00Z'):Number(box.value);
  if(isNaN(parsed)||!isFinite(parsed)){lyClampRange(low);return;}
  if(isLow){ low.value=String(Math.max(Number(low.min),Math.min(parsed,Number(high.value)))); }
  else { high.value=String(Math.min(Number(high.max),Math.max(parsed,Number(low.value)))); }
  lyClampRange(low); syncSlicerWidgets(low); update(60);
});
document.addEventListener('input',function(event){var el=event.target;if(!el||!el.matches||!el.matches('[data-ly-slicer]'))return;if(el.classList&&el.classList.contains('slicer-search')){syncSlicerWidgets(el);update(110);}else if(el.type==='range'){lyClampRange(el);syncSlicerWidgets(el);update(60);}});
/* Paint every range fill once at load, before the user touches anything.
   lyClampRange() only runs on input, so without this the track showed with no
   selected span until the first drag. */
function lyPaintAllRangeFills(){
  document.querySelectorAll('.ly-range[data-ly-range]').forEach(function(box){
    var uid=box.getAttribute('data-ly-range');
    var scope=(box.closest&&box.closest('.slicer-card,.slicer'))||document;
    var low=scope.querySelector('[data-ly-uid="'+uid+'"][data-ly-role="low"]');
    var high=scope.querySelector('[data-ly-uid="'+uid+'"][data-ly-role="high"]');
    if(!low||!high)return;
    lyClampRange(low);
    var endsEl=scope.querySelector('[data-ly-range-ends="'+uid+'"]');
    if(endsEl){
      endsEl.querySelectorAll('.ly-range-date').forEach(function(el){
        var w=el.getBoundingClientRect().width;
        if(w) el.classList.toggle('ly-range-date-tight', w < 88);
      });
    }
  });
}
if(document.readyState==='loading'){
  document.addEventListener('DOMContentLoaded',lyPaintAllRangeFills);
}else{lyPaintAllRangeFills();}
var _lyRangeRaf=0;window.addEventListener('resize',function(){if(_lyRangeRaf)return;_lyRangeRaf=requestAnimationFrame(function(){_lyRangeRaf=0;lyPaintAllRangeFills();});});
window.__lytrizeHasActiveSlicers=function(){return !!(window.LytrizeLiveFilter&&window.LytrizeLiveFilter.hasActiveSlicers(metaData.slicers||[],selection()));};
window.__lytrizeDrawAll=function(){hadActiveSelection=true;lyPaintAllRangeFills();update(20);};
window.__lytrizeSyncSelectionIfActive=function(){lyPaintAllRangeFills();if(window.__lytrizeHasActiveSlicers&&window.__lytrizeHasActiveSlicers()){hadActiveSelection=true;update(20);}};
window.__lytrizeUpdateKpis=function(kpis){if(isPushdown)return;if(ready&&worker)worker.postMessage({type:'kpis',kpis:kpis||[]});else pendingKpis=kpis||[];};
window.__lytrizeAddModel=function(key,model){if(isPushdown||!key||!model)return;var models={};models[key]=model;if(ready&&worker)worker.postMessage({type:'models',models:models});else{pendingModels=pendingModels||{};pendingModels[key]=model;}};
window.__lytrizeApplyWorkerThemeProfiles=function(keyProfiles,resetSnapshots){if(isPushdown||!keyProfiles)return;if(ready&&worker)worker.postMessage({type:'theme-profiles',profiles:keyProfiles,resetSnapshots:resetSnapshots||null});else pendingThemeProfiles={profiles:keyProfiles,resetSnapshots:resetSnapshots||null};};
window.__lytrizeRemoveWorkerModels=function(keys){if(isPushdown||!Array.isArray(keys)||!keys.length)return;if(ready&&worker)worker.postMessage({type:'remove-models',keys:keys});};
window.__lytrizeAppendPayloadColumns=function(colPayload){if(isPushdown||!colPayload||!Array.isArray(colPayload.columns)||!colPayload.columns.length)return;if(ready&&worker)worker.postMessage({type:'append-columns',columns:colPayload.columns,rows:colPayload.rows||[],dtypes:colPayload.dtypes||{},total_rows:colPayload.total_rows||0,selection:selection()});else pendingCols.push(colPayload);};
window.__lytrizeUpdateSlicers=function(slicers){slicerSyncRevision++;metaData.slicers=slicers||[];rebuildUidMap();if(isPushdown)return;var payload={revision:slicerSyncRevision,slicers:slicers||[]};if(ready&&worker)worker.postMessage({type:'slicers',revision:payload.revision,slicers:payload.slicers,selection:selection()});else pendingSlicers=payload;};
/* Entry point. A self-contained export calls it at the end of this script
   with the payload already in the DOM; the live canvas calls it later, off
   the paint path, through __lytrizeAttachPayload. Both funnel through the
   same init message so the worker sees one code path. */
window.__lytrizeBootLive=function(payloadText,metaText,modelsText){
  if(isPushdown||!worker)return;
  worker.postMessage({type:'init',payload:payloadText,meta:metaText,models:modelsText});
};
/* The canvas calls this once the board is painted. The payload is the JSON
   TEXT the widget was handed by the build; it is posted straight to the
   worker, which parses it off the UI thread. Nothing is parsed or stringified
   here, so attaching 51 MB does not stall a frame. Idempotent: a second call
   (a reloaded document, a re-render) just re-inits. */
window.__lytrizeAttachPayload=function(payloadText){
  if(typeof payloadText!=='string'||!payloadText)return false;
  try{window.__lytrizeBootLive(payloadText,meta.textContent,models.textContent);
      return true;}catch(error){return false;}
};
window.__lytrizeNeedsPayload=function(){
  return !!(data.getAttribute('data-ly-deferred'));
};
if(!isPushdown&&!data.getAttribute('data-ly-deferred'))window.__lytrizeBootLive(data.textContent,meta.textContent,models.textContent);
})();</script>
"""


_CHART_RUNTIME_JS = r"""<script>(function(){__MAP_REGISTER__
var modelsHolder=document.getElementById('chart-models');
var models=modelsHolder?JSON.parse(modelsHolder.textContent):{},charts=[],preThemeStyles=Object.create(null);
function structSigOf(model){
    var disp=(model&&model.display)||{};
    var data=(model&&model.data)||{};
    var map=(data.map)||{};
    var ser=(data.series||[]).map(function(s){return String(s.type||'')+':'+String(s.axis||0);}).join(',');
    return [model&&model.chart_type||'',disp.theme_mode||'',disp.orientation||'',disp.dual_axis?1:0,disp.dual_axis_orientation||'',disp.x_title||'',disp.y_title||'',disp.x2_title||'',disp.y2_title||'',disp.map_visualization||'',map.id||'',disp.map_basemap||'',disp.map_theme||'',disp.map_projection||'',disp.map_scope||'',disp.donut?1:0,disp.donut_center_total?1:0,disp.center_total_agg||'',disp.colorbar_position||'',disp.colorbar_orientation||'',disp.colorbar_title||'',ser].join('|');
}
function drawOne(key,nextModel,forceFresh){
    var root=document.getElementById('chart-'+key);if(!root)return;
    if(nextModel)models[key]=nextModel;
    var model=models[key];if(!model)return;
    if(model.chart_type==='map_plot'&&model.data&&model.data.map&&model.data.map.asset==='custom-geojson'&&model.data.map.custom_geojson&&model.data.map.id){
      if(!echarts.getMap(model.data.map.id))echarts.registerMap(model.data.map.id,{geoJSON:model.data.map.custom_geojson});
    }
    var view=String((model.display&&model.display.map_visualization)||'').toLowerCase();
    if(model.chart_type==='map_plot'&&window.LytrizeGLMap&&window.LytrizeGLMap.shouldUseGL(model)){
      var oldGl=charts[key];if(oldGl){if(oldGl.__lytrizeResizeObserver)oldGl.__lytrizeResizeObserver.disconnect();oldGl.dispose();charts[key]=null;}
      var regGl=model.data&&model.data.map&&model.data.map.id?echarts.getMap(model.data.map.id):null;
      var geoGl=(regGl&&(regGl.geoJSON||regGl.geoJson||regGl))||(model.data&&model.data.map&&model.data.map.custom_geojson)||{type:'FeatureCollection',features:[]};
      if(window.LytrizeGLMap.render(root,model,geoGl))return;
    }
    if(window.LytrizeGLMap)window.LytrizeGLMap.dispose(root);
    if(view==='globe'||view==='extruded'){
      root.__lytrize3dModel=model;
      var old=charts[key];if(old){if(old.__lytrizeResizeObserver)old.__lytrizeResizeObserver.disconnect();old.dispose();charts[key]=null;}
      var registered=echarts.getMap(model.data.map.id);
      if(registered&&window.Lytrize3DMap)Lytrize3DMap.render(root,model,registered.geoJSON||registered.geoJson||registered);
      if(!root.__lytrize3dObserver){root.__lytrize3dObserver=new ResizeObserver(function(){var current=root.__lytrize3dModel||models[key],map=echarts.getMap(current.data.map.id);if(map&&window.Lytrize3DMap)Lytrize3DMap.render(root,current,map.geoJSON||map.geoJson||map);});root.__lytrize3dObserver.observe(root);}
      return;
    }
    if(root.querySelector('canvas.lytrize-map-3d')){root.querySelector('canvas.lytrize-map-3d').remove();var tip=root.querySelector('.lytrize-map-3d-tip');if(tip)tip.remove();}
    var wanted=model.display&&model.display.renderer==='svg'?'svg':'canvas';
    var chart=charts[key];
    if(chart&&chart.__lytrizeRenderer!==wanted){
      if(chart.__lytrizeResizeObserver)chart.__lytrizeResizeObserver.disconnect();
      chart.dispose();chart=null;
    }
    if(!chart){
      chart=charts[key]=echarts.init(root,null,{renderer:wanted});
      chart.__lytrizeRenderer=wanted;
      chart.__lytrizeModel=model;
      chart.__lytrizeSize={width:0,height:0};
      var frame=0;
      chart.__lytrizeResizeObserver=new ResizeObserver(function(){
        if(frame)cancelAnimationFrame(frame);
        frame=requestAnimationFrame(function(){
          frame=0;
          var width=root.clientWidth,height=root.clientHeight;
          if(!width||!height)return;
          var previous=chart.__lytrizeSize||{};
          if(width===previous.width&&height===previous.height){return;}
          chart.__lytrizeSize={width:width,height:height};
          /* Keep the existing drawing responsive while a card is being
           * dragged, but rebuild size-sensitive margins/radii only once the
           * resize settles. The editor also calls chart.resize() on pointer
           * movement; rebuilding options on every ResizeObserver callback
           * made one resize gesture run dozens of full chart layouts. */
          chart.resize({width:width,height:height});
          clearTimeout(chart.__lytrizeFitTimer);
          chart.__lytrizeFitTimer=setTimeout(function(){
            var fitWidth=root.clientWidth,fitHeight=root.clientHeight;
            if(!fitWidth||!fitHeight)return;
            var model=chart.__lytrizeModel||models[key];
            try{chart.setOption(LytrizeEChartsAdapter.buildOption(model,fitWidth,fitHeight,root),
              {notMerge:false,replaceMerge:['series','graphic'],lazyUpdate:true});}catch(error){}
            LytrizeEChartsAdapter.applySatelliteBasemap(chart,model,root);
          },85);
        });
      });
      chart.__lytrizeResizeObserver.observe(root);
      chart.on('georoam',function(){
        if(chart.__lytrizeMapRaf)cancelAnimationFrame(chart.__lytrizeMapRaf);
        chart.__lytrizeMapRaf=requestAnimationFrame(function(){
          chart.__lytrizeMapRaf=0;
          clearTimeout(chart.__lytrizeMapTimer);
          chart.__lytrizeMapTimer=setTimeout(function(){
            LytrizeEChartsAdapter.applySatelliteBasemap(chart,chart.__lytrizeModel||models[key],root);
          },45);
        });
      });
      chart.on('click',function(params){
        var curM=chart.__lytrizeModel||models[key];
        var toggle=window.__lyToggleChartCrossFilter||window.__lyToggleMapCrossFilter;
        if(!curM||typeof toggle!=='function')return;
        var cfg=(curM.recipe&&curM.recipe.config)||{};
        var ct=curM.chart_type||'';
        var uid=curM.uid||('chart-'+key);
        var targetCol=null,val=null,cfOpts=null;
        if(ct==='map_plot'){
          var mMeta=(curM.data&&curM.data.map)||{};
          targetCol=(mMeta.mode==='choropleth'||mMeta.mode==='geojson')?(cfg.geo_col||cfg.location_col):(cfg.location_col||cfg.color_col);
          val=params&&(params.data&&(params.data.displayName||params.data.name)||params.name);
          if(val==='Location'||val==='Density')val=null;
        }else if(ct==='categorical'||ct==='pie_chart'||ct==='time_series'||ct==='nightingale_rose'||ct==='waterfall'||ct==='funnel'||ct==='line_area'){
          targetCol=Array.isArray(cfg.x)?cfg.x[0]:(cfg.x||(curM.data&&curM.data.dimensions&&curM.data.dimensions[0]));
          val=params&&(params.data&&params.data.name||params.name);
          if(val&&/^Other \(\d+\)$/.test(String(val)))val=null;
        }else if(ct==='calendar_heatmap'){
          targetCol=cfg.date_col||(curM.data&&curM.data.dimensions&&curM.data.dimensions[0]);
          val=params&&(Array.isArray(params.value)?params.value[0]:params.name);
          if(val){cfOpts={kind:'range',low:String(val),high:String(val)};}
        }else if(ct==='sankey'){
          var stCols=[cfg.source_col,cfg.target_col];
          if(cfg.stage3_col&&cfg.stage3_col!=='None')stCols.push(cfg.stage3_col);
          if(cfg.stage4_col&&cfg.stage4_col!=='None')stCols.push(cfg.stage4_col);
          stCols=stCols.filter(Boolean);
          if(params&&params.dataType==='edge'&&params.data){
            var sIdx=Math.max(0,(Number(params.data.stage||1)-1));
            targetCol=stCols[sIdx]||cfg.source_col;
            val=String(params.data.source||'').replace(/^\d+:\s*/,'');
          }else if(params&&params.name){
            var nm=String(params.name),pm=/^(\d+):\s*(.+)$/.exec(nm);
            if(pm){
              targetCol=stCols[Math.max(0,parseInt(pm[1],10)-1)]||cfg.source_col;
              val=pm[2];
            }else{
              var links=(curM.data&&curM.data.sankey&&curM.data.sankey.links)||[];
              var isSrc=links.some(function(lk){return lk.source===nm;});
              targetCol=isSrc?cfg.source_col:cfg.target_col;
              val=nm;
            }
          }
        }else if(ct==='sunburst'){
          var pCols=Array.isArray(cfg.path_cols)?cfg.path_cols:(curM.data&&curM.data.dimensions)||[];
          var sbDisp=(curM.display&&curM.display.sunburst_node_click)||'rootToNode';
          var ev=(params&&params.event&&params.event.event)||{};
          var isLeaf=!(params&&params.data&&Array.isArray(params.data.children)&&params.data.children.length);
          var tPath=(params&&params.treePathInfo)||[];
          var depth=tPath.length>1?(tPath.length-1):0;
          if(depth>=1&&(sbDisp==='false'||isLeaf||ev.ctrlKey||ev.metaKey||ev.shiftKey)){
            targetCol=pCols[depth-1];
            val=params&&params.name;
            if(!val||val==='All'||val==='Unknown'||(params.data&&params.data._is_other))val=null;
          }
        }
        if(targetCol&&val!==null&&val!==undefined&&String(val)!==''){
          toggle(key,uid,targetCol,val,cfOpts);
        }
      });
    }
    chart.__lytrizeModel=model;
    var w=root.clientWidth||600,h=root.clientHeight||320;
    var prev=chart.__lytrizeSize||{width:0,height:0};
    var nextSig=structSigOf(model);
    var canMerge=!forceFresh&&!!chart.__lytrizeHasPainted&&chart.__lytrizeStructSig===nextSig;
    try{chart.setOption(LytrizeEChartsAdapter.buildOption(model,w,h,root),
      canMerge?{notMerge:false,replaceMerge:['series','graphic'],lazyUpdate:true}:{notMerge:true,lazyUpdate:false});}
    catch(error){if(typeof console!=='undefined'&&console.warn)console.warn('Lytrize chart setOption failed',key,error);}
    if(!chart.__lytrizeHasPainted||prev.width!==w||prev.height!==h){
      chart.resize({width:w,height:h});
    }
    chart.__lytrizeStructSig=nextSig;
    chart.__lytrizeHasPainted=true;
    LytrizeEChartsAdapter.applySatelliteBasemap(chart,model,root);
    chart.__lytrizeSize={width:w,height:h};
}
function draw(){
  Object.keys(models).forEach(function(key){drawOne(key);});
}
window.__lytrizeApplyModel=function(key,model,forceFresh){
  if(!key||!model)return;
  try{drawOne(key,model,!!forceFresh);}catch(error){if(typeof console!=='undefined'&&console.warn)console.warn('Lytrize applyModel failed',key,error);}
};
/* The in-app canvas injector calls this after inserting a card for a chart
   generated while the board is on screen. The static document keeps
   exporting exactly the same thing as before. */
window.__lytrizeDrawChart=function(key){
  if(!key)return;
  try{drawOne(key);}catch(error){}
};
window.__lytrizeRegisterModel=function(key,model,deferCommit){
  if(!key||!model)return;
  delete preThemeStyles[key];
  models[key]=model;
  if(!deferCommit){
    try{
      if(modelsHolder)modelsHolder.textContent=JSON.stringify(models);
    }catch(error){}
  }
};
window.__lytrizeCommitModels=function(){
  try{
    if(modelsHolder)modelsHolder.textContent=JSON.stringify(models);
  }catch(error){}
};
window.__lytrizeApplyCanvasThemes=function(uidProfiles,resetSnapshots){
  if(!uidProfiles||typeof uidProfiles!=='object')return false;
  var LF=window.LytrizeLiveFilter;
  if(!LF||typeof LF.applyThemeProfile!=='function')return false;
  var uidToKey=Object.create(null);
  document.querySelectorAll('.chart-card[data-uid]').forEach(function(card){
    var u=card.getAttribute('data-uid');
    var el=card.querySelector('.chart[id^="chart-"]');
    if(u&&el&&el.id)uidToKey[String(u)]=el.id.replace(/^chart-/,'');
  });
  var uids=Object.keys(uidProfiles);
  for(var i=0;i<uids.length;i++){
    var uu=uids[i],kk=uidToKey[String(uu)];
    if(!kk||!models[kk])continue;
    if(!uidProfiles[uu]&&!preThemeStyles[kk]&&(!resetSnapshots||!resetSnapshots[uu]))return false;
  }
  var keyProfiles=Object.create(null),keyResetSnaps=Object.create(null);
  uids.forEach(function(uid){
    var k=uidToKey[String(uid)];if(!k||!models[k])return;
    var prof=uidProfiles[uid],m=models[k],ch=charts[k];
    if(prof){
      if(!preThemeStyles[k]&&LF.snapshotThemeStyle)preThemeStyles[k]=LF.snapshotThemeStyle(m);
      LF.applyThemeProfile(m,prof);
      if(ch&&ch.__lytrizeModel&&ch.__lytrizeModel!==m)LF.applyThemeProfile(ch.__lytrizeModel,prof);
      keyProfiles[k]=prof;
    }else{
      var snap=(resetSnapshots&&resetSnapshots[uid])||preThemeStyles[k];
      if(snap&&LF.restoreThemeStyle){
        LF.restoreThemeStyle(m,snap);
        if(ch&&ch.__lytrizeModel&&ch.__lytrizeModel!==m)LF.restoreThemeStyle(ch.__lytrizeModel,snap);
        keyResetSnaps[k]=snap;
      }
      delete preThemeStyles[k];
      keyProfiles[k]=null;
    }
    var renderModel=(ch&&ch.__lytrizeModel)?ch.__lytrizeModel:m;
    drawOne(k,renderModel,true);
  });
  if(window.__lytrizeApplyWorkerThemeProfiles)window.__lytrizeApplyWorkerThemeProfiles(keyProfiles,keyResetSnaps);
  if(window.__lytrizeCommitModels)window.__lytrizeCommitModels();
  return true;
};
window.__lytrizeRemoveChart=function(key){
  if(!key)return;
  var old=charts[key];
  if(old){
    try{if(old.__lytrizeResizeObserver)old.__lytrizeResizeObserver.disconnect();}catch(e){}
    try{clearTimeout(old.__lytrizeFitTimer);}catch(e){}
    try{old.dispose();}catch(e){}
    delete charts[key];
  }
  var root=document.getElementById('chart-'+key);
  if(root){
    try{if(window.LytrizeGLMap)window.LytrizeGLMap.dispose(root);}catch(e){}
    try{var inst=window.echarts&&window.echarts.getInstanceByDom(root);if(inst)inst.dispose();}catch(e){}
    try{if(root.__lytrize3dObserver)root.__lytrize3dObserver.disconnect();}catch(e){}
  }
  delete models[key];
  try{
    if(modelsHolder)modelsHolder.textContent=JSON.stringify(models);
  }catch(error){}
};
draw();
window.addEventListener('beforeunload',function(){Object.keys(charts).forEach(function(k){var chart=charts[k];if(chart){if(chart.__lytrizeResizeObserver)chart.__lytrizeResizeObserver.disconnect();chart.dispose();}});});
})();</script>"""


def _chart_runtime_script(map_register: str) -> str:
    """Perform chart runtime script."""
    return _CHART_RUNTIME_JS.replace("__MAP_REGISTER__", map_register)


_LIVE_STYLE_JS = """(function(){
function put(el,key,value){if(el&&value!==undefined&&value!==null){if(String(key).indexOf('--')===0)el.style.setProperty(key,String(value));else el.style[key]=String(value);}}
function lyHex(c){if(!c)return null;var s=String(c).trim().replace(/^#/,'');if(s.length===3||s.length===4){s=s.slice(0,3).replace(/(.)/g,'$1$1');}else if(s.length===8){s=s.slice(0,6);}else if(s.length!==6){return null;}var n=parseInt(s,16);return isFinite(n)?[(n>>16)&255,(n>>8)&255,n&255]:null;}
function lyLum(rgb){var ch=rgb.map(function(c){c=c/255;return c<=0.03928?c/12.92:Math.pow((c+0.055)/1.055,2.4);});return 0.2126*ch[0]+0.7152*ch[1]+0.0722*ch[2];}
function lyRatio(a,b){var x=lyLum(a),y=lyLum(b),hi=Math.max(x,y),lo=Math.min(x,y);return (hi+0.05)/(lo+0.05);}
function lyHexOut(rgb){return '#'+rgb.map(function(c){var v=Math.max(0,Math.min(255,Math.round(c))).toString(16);return v.length<2?'0'+v:v;}).join('');}
function lyContrastBorder(bd,bg){var b=lyHex(bd)||[212,219,231],g=lyHex(bg)||[255,255,255];if(lyRatio(b,g)>=1.35)return bd||'#d4dbe7';var target=[100,116,139];var blends=[0.25,0.4,0.55,0.7,0.85,1.0];for(var i=0;i<blends.length;i++){var t=blends[i];var mixed=[0,1,2].map(function(j){return b[j]+(target[j]-b[j])*t;});if(lyRatio(mixed,g)>=1.35)return lyHexOut(mixed);}return '#64748b';}
window.__lytrizeApplyDashboardStyle=function(s,changed){
  if(!s)return;
  var boards=document.querySelectorAll('.ly-canvas');
  put(document.body,'backgroundColor',s.ex_bg);put(document.body,'color',s.ex_text);
  if(s.ex_kpi_pos_color)put(document.documentElement,'--ly-kpi-up',s.ex_kpi_pos_color);
  else if(document.documentElement)document.documentElement.style.removeProperty('--ly-kpi-up');
  if(s.ex_kpi_neg_color)put(document.documentElement,'--ly-kpi-down',s.ex_kpi_neg_color);
  else if(document.documentElement)document.documentElement.style.removeProperty('--ly-kpi-down');
  if(s.ex_slicer_accent||s.ex_accent)put(document.documentElement,'--ly-range-accent',s.ex_slicer_accent||s.ex_accent);
  var bgRgb0=lyHex(s.ex_bg);var isLightBg0=bgRgb0?(lyLum(bgRgb0)>0.45):true;
  if(document.documentElement){
    document.documentElement.style.colorScheme=isLightBg0?'light':'dark';
    document.documentElement.setAttribute('data-ly-theme-mode',isLightBg0?'light':'dark');
  }
  if(s.__ly_force_theme){
    document.querySelectorAll('.kpi-card,.slicer-card,.kpi-label,.kpi-value,.slicer-title,.slicer-select,.slicer-search,.slicer-body,.text-card,.text-card .text-object,.timestamp-card,.ly-timestamp').forEach(function(el){
      el.removeAttribute('data-ly-nostyle');
      el.removeAttribute('data-ly-nostyle-bg');
      el.removeAttribute('data-ly-nostyle-bd');
      el.removeAttribute('data-ly-nostyle-color');
      el.style.removeProperty('background');
      el.style.removeProperty('background-color');
      el.style.removeProperty('border-color');
      el.style.removeProperty('color');
    });
  }
  if(document.documentElement){put(document.documentElement,'backgroundColor',s.ex_bg);}
  boards.forEach(function(board){put(board,'backgroundColor',s.ex_bg);put(board,'color',s.ex_text);});
  var radius=Math.max(0,Number(s.ex_radius||0));
  document.querySelectorAll('.tile').forEach(function(el){
    var bg=s.ex_card,bd=s.ex_border,ink=s.ex_text;
    if(el.classList.contains('kpi-card'))bg=s.ex_kpi;
    if(el.classList.contains('slicer-card')){bg=s.ex_slicer_bg||s.ex_kpi;bd=s.ex_slicer_bd||s.ex_border;ink=s.ex_slicer_text||s.ex_kpi_text_color||s.ex_text;}
    if(el.classList.contains('text-card')){bg=s.ex_not_bg||s.ex_card;bd=s.ex_not_bd||s.ex_border;ink=s.ex_notes_color||s.ex_text;}
    var isTitleTrans=el.classList.contains('title-card')&&!!s.ex_title_bg_transparent;
    if(el.classList.contains('title-card')){
      if(isTitleTrans){el.style.backgroundColor='transparent';el.style.borderColor='transparent';el.style.boxShadow='none';bg=null;}
      else{el.style.removeProperty('box-shadow');}
    }
    if(el.hasAttribute('data-ly-nostyle'))bg=null;
    if(el.hasAttribute('data-ly-nostyle-bg'))bg=null;
    if(!isTitleTrans&&!el.hasAttribute('data-ly-nostyle-bd'))put(el,'borderColor',lyContrastBorder(bd,s.ex_bg));
    if(!isTitleTrans)put(el,'backgroundColor',bg);
    var tileRgb=lyHex(bg||s.ex_card||s.ex_bg);
    if(tileRgb){el.setAttribute('data-ly-card-theme',lyLum(tileRgb)>0.45?'light':'dark');}
    if(!el.hasAttribute('data-ly-nostyle-color'))put(el,'color',ink);
    if(!el.hasAttribute('data-ly-nostyle-radius'))el.style.borderRadius=radius+'px';
  });
  document.querySelectorAll('.text-card .text-object').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-color'))put(el,'color',s.ex_notes_color||s.ex_text);});
  document.querySelectorAll('.timestamp-card .ly-timestamp').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-color'))put(el,'color',s.ex_text);});
  var kpiPad=Math.max(0,Number(s.ex_kpi_pad==null?5:s.ex_kpi_pad));
  var kpiGap=Math.max(0,Number(s.ex_kpi_gap||0));
  var kpiValAlign=['left','center','right'].indexOf(String(s.ex_kpi_val_align||'left'))>=0?String(s.ex_kpi_val_align||'left'):'left';
  var kpiLabelAlign=['left','center','right'].indexOf(String(s.ex_kpi_label_align||'left'))>=0?String(s.ex_kpi_label_align||'left'):'left';
  document.querySelectorAll('.kpi').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-pad'))el.style.padding=kpiPad+'px';if(!el.hasAttribute('data-ly-nostyle-gap'))el.style.rowGap=kpiGap+'px';});
  document.querySelectorAll('.kpi-label').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-color'))put(el,'color',s.ex_kpi_text_color||s.ex_text);if(!el.hasAttribute('data-ly-nostyle-size'))put(el,'fontSize',Number(s.ex_kpi_label_size||13)+'px');if(!el.hasAttribute('data-ly-nostyle-upper'))el.style.textTransform=s.ex_kpi_label_upper?'uppercase':'none';if(!el.hasAttribute('data-ly-nostyle-align'))put(el,'textAlign',kpiLabelAlign);});
  document.querySelectorAll('.kpi-value').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-color'))put(el,'color',s.ex_kpi_val_color||s.ex_accent);if(!el.hasAttribute('data-ly-nostyle-size'))put(el,'fontSize',Number(s.ex_kpi_val_size||32)+'px');if(!el.hasAttribute('data-ly-nostyle-font'))put(el,'fontFamily',s.ex_kpi_font||'');if(!el.hasAttribute('data-ly-nostyle-align'))put(el,'textAlign',kpiValAlign);});
  document.querySelectorAll('.kpi-delta').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-align'))put(el,'textAlign',kpiValAlign);});
  document.querySelectorAll('.kpi-sparkline').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-align')){el.style.marginLeft=kpiValAlign==='left'?'0':'auto';el.style.marginRight=kpiValAlign==='right'?'0':'auto';}});
  var slAcc=s.ex_slicer_accent||s.ex_accent;
  var bgRgb=lyHex(s.ex_bg);var isLightBg=bgRgb?(lyLum(bgRgb)>0.45):true;
  document.querySelectorAll('.slicer-title').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-color'))put(el,'color',s.ex_slicer_label_color||s.ex_slicer_text||s.ex_text);if(!el.hasAttribute('data-ly-nostyle-size'))put(el,'fontSize',Number(s.ex_slicer_label_size||13)+'px');});
  document.querySelectorAll('.slicer-select').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-color'))put(el,'color',s.ex_slicer_value_color||s.ex_slicer_text||s.ex_text);if(!el.hasAttribute('data-ly-nostyle-size'))put(el,'fontSize',Number(s.ex_slicer_value_size||13)+'px');el.style.accentColor=slAcc;el.style.colorScheme=isLightBg?'light':'dark';el.style.borderColor=s.ex_slicer_bd||s.ex_border;Array.prototype.forEach.call(el.options||[],function(opt){opt.style.backgroundColor=s.ex_slicer_bg||s.ex_card;opt.style.color=s.ex_slicer_text||s.ex_text;});});
  document.querySelectorAll('.slicer-search').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-color'))put(el,'color',s.ex_slicer_value_color||s.ex_slicer_text||s.ex_text);if(!el.hasAttribute('data-ly-nostyle-size'))put(el,'fontSize',Number(s.ex_slicer_value_size||13)+'px');el.style.accentColor=slAcc;el.style.borderColor=s.ex_slicer_bd||s.ex_border;});
  document.querySelectorAll('.slicer-body').forEach(function(el){if(!el.hasAttribute('data-ly-nostyle-size'))put(el,'fontSize',Number(s.ex_slicer_value_size||13)+'px');el.style.accentColor=slAcc;el.querySelectorAll('input,select').forEach(function(ctrl){ctrl.style.accentColor=slAcc;ctrl.style.colorScheme=isLightBg?'light':'dark';if(ctrl.tagName==='SELECT'||ctrl.classList.contains('ly-range-date')||ctrl.getAttribute('data-ly-role')==='n'){put(ctrl,'color',s.ex_slicer_value_color||s.ex_slicer_text||s.ex_text);ctrl.style.borderColor=s.ex_slicer_bd||s.ex_border;Array.prototype.forEach.call(ctrl.options||[],function(opt){opt.style.backgroundColor=s.ex_slicer_bg||s.ex_card;opt.style.color=s.ex_slicer_text||s.ex_text;});}});});
  var tabBar=document.getElementById('ly-tabs');
  if(tabBar){
    if(s.ex_border)tabBar.style.borderColor=s.ex_border;
    var tabInk=s.ex_tab_text||s.ex_text;
    var tabActBg=s.ex_tab_active_bg||s.ex_accent;
    var tabActInk=s.ex_tab_active_text||'#ffffff';
    tabBar.querySelectorAll('.ly-tab').forEach(function(tb){
      var isOn=tb.classList.contains('on');
      if(isOn){
        put(tb,'color',tabActInk);
        if(tabActBg){put(tb,'backgroundColor',tabActBg);put(tb,'borderColor',tabActBg);}
      }else{
        put(tb,'color',tabInk);
        tb.style.removeProperty('background-color');
        if(s.ex_border)put(tb,'borderColor',s.ex_border);
      }
    });
  }
  function noteBgWithOpacity(col,opVal){
    var op=opVal==null?100:Math.max(0,Math.min(100,Number(opVal)));
    if(isNaN(op))op=100;
    if(op<=0)return 'transparent';
    var raw=String(col||'').trim();
    if(!raw)return '';
    if(op>=100)return raw;
    var m=raw.match(/^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/);
    if(m){
      var h=m[1];if(h.length===3)h=h[0]+h[0]+h[1]+h[1]+h[2]+h[2];
      var r=parseInt(h.slice(0,2),16),g=parseInt(h.slice(2,4),16),b=parseInt(h.slice(4,6),16);
      return 'rgba('+r+','+g+','+b+','+(op/100).toFixed(3)+')';
    }
    return raw;
  }
  var resolvedNoteBg=noteBgWithOpacity(s.ex_not_bg,s.ex_not_bg_opacity);
  var resolvedNoteBd=String(s.ex_not_bd||'').trim();
  document.querySelectorAll('.notes').forEach(function(el){
    if(resolvedNoteBg==='transparent'){el.style.backgroundColor='transparent';}
    else if(resolvedNoteBg){el.style.backgroundColor=resolvedNoteBg;}
    else{el.style.removeProperty('background-color');}
    if(resolvedNoteBd&&resolvedNoteBd.toLowerCase()!=='transparent'&&resolvedNoteBd.toLowerCase()!=='none'){
      el.style.borderStyle='solid';el.style.borderWidth='1px';el.style.borderColor=resolvedNoteBd;
    }else{
      el.style.borderWidth='0';el.style.borderColor='transparent';
    }
    put(el,'color',s.ex_notes_color||s.ex_text);put(el,'fontSize',Number(s.ex_notes_size||12)+'px');put(el,'fontFamily',s.ex_notes_font);
    var st=String(s.ex_notes_style||'').toLowerCase();el.style.fontWeight=st.indexOf('bold')>=0?'700':'400';el.style.fontStyle=st.indexOf('italic')>=0?'italic':'normal';
  });
  /* Per-card note overrides run AFTER the global pass, by uid, so one card's
     note can differ (its own background, its own colour, or no background at
     all so the card/canvas shows through). Before this, every .notes node was
     restyled together and "style this chart's note" was impossible. */
  (function(){
    var overrides=s.chart_note_styles||{};
    Object.keys(overrides).forEach(function(uid){
      var cfg=overrides[uid]||{};
      /* Match by ATTRIBUTE VALUE, not by building a selector out of the uid:
         a uid containing a quote or backslash would make the selector throw and
         silently drop every override. */
      Array.prototype.slice.call(document.querySelectorAll('.notes'))
        .filter(function(el){return el.getAttribute('data-note-uid')===uid;})
        .forEach(function(el){
        var mode=String(cfg.background_mode||(cfg.bg? 'custom':'inherit')).toLowerCase();
        if(mode==='none'||mode==='transparent'){el.style.backgroundColor='transparent';el.style.borderWidth='0';el.style.borderColor='transparent';el.style.boxShadow='none';}
        else if(mode==='custom'){
          if(cfg.bg)el.style.backgroundColor=cfg.bg;
          if(cfg.border){el.style.borderStyle='solid';el.style.borderWidth='1px';el.style.borderColor=cfg.border;}
        }
        if(cfg.color)el.style.color=cfg.color;
        if(cfg.size)el.style.fontSize=Number(cfg.size)+'px';
        if(cfg.font)el.style.fontFamily=cfg.font;
        if(cfg.style){var st2=String(cfg.style).toLowerCase();el.style.fontWeight=st2.indexOf('bold')>=0?'700':'400';el.style.fontStyle=st2.indexOf('italic')>=0?'italic':'normal';}
      });
    });
  })();
  var titleGap=Math.max(0,Number(s.ex_title_gap||0));
  var titlePad=Math.max(0,Number(s.ex_title_pad==null?8:s.ex_title_pad));
  document.querySelectorAll('.title-card .text-object').forEach(function(el){put(el,'color',s.ex_title_color||s.ex_text);put(el,'fontSize',Number(s.ex_title_size||28)+'px');put(el,'fontFamily',s.ex_title_font);var st=String(s.ex_title_style||'').toLowerCase();el.style.fontWeight=st.indexOf('bold')>=0?'700':'600';el.style.fontStyle=st.indexOf('italic')>=0?'italic':'normal';el.style.display='flex';el.style.flexDirection='column';el.style.alignItems='center';el.style.justifyContent='center';el.style.textAlign='center';el.style.lineHeight=titleGap>0?('calc(1em + '+titleGap+'px)'):'1';el.style.padding=titlePad+'px';});
  var changedSet=Object.create(null);(changed||[]).forEach(function(k){changedSet[k]=true;});
  var chartOverrideIds=Object.create(null);(s.ex_chart_image_override_ids||[]).forEach(function(id){chartOverrideIds[String(id)]=true;});
  function cardImage(group,prefix){if(!boards.length)return; boards.forEach(function(board){var key=prefix+'_image',prop='--ly-'+group+'-tile-image';if(changedSet[key]){var uri=s[key]||'';board.style.setProperty(prop,uri?'url("'+uri+'")':'none');}key=prefix+'_image_opacity';if(changedSet[key])put(board,'--ly-'+group+'-tile-image-opacity',Number(s[key]||0)/100);key=prefix+'_blend';if(changedSet[key])put(board,'--ly-'+group+'-tile-image-blend',s[key]||'normal');key=prefix+'_image_fit';if(changedSet[key]){var rawFit=s[key]||(group==='title'?'stretch':'cover');var cssFit=rawFit==='stretch'?'100% 100%':(rawFit==='tile'?'auto':rawFit);put(board,'--ly-'+group+'-tile-image-fit',cssFit);put(board,'--ly-'+group+'-tile-image-repeat',rawFit==='tile'?'repeat':'no-repeat');}key=prefix+'_image_position';if(changedSet[key])put(board,'--ly-'+group+'-tile-image-position',String(s[key]||'center').replace(/-/g,' '));});}
  if(changedSet.ex_chart_image_overrides)document.querySelectorAll('.chart-card[data-ly-image-override]').forEach(function(el){var uid=String(el.getAttribute('data-uid')||'');if(chartOverrideIds[uid])return;['--tile-image','--tile-image-opacity','--tile-image-blend','--tile-image-fit','--tile-image-repeat','--tile-image-position'].forEach(function(key){el.style.removeProperty(key);});el.removeAttribute('data-ly-image-override');});
  cardImage('chart','ex_chart');cardImage('kpi','ex_kpi');cardImage('title','ex_title');
  if(changedSet.ex_chart_image_overrides||changedSet.ex_chart_image_override_appearance){var target=String(s.ex_chart_image_target||''),override=s.ex_chart_image_override||{};if(chartOverrideIds[target])document.querySelectorAll('.chart-card[data-uid]').forEach(function(el){if(String(el.getAttribute('data-uid'))!==target)return;el.setAttribute('data-ly-image-override','true');if(changedSet.ex_chart_image_overrides){var uri=override.image||'';el.style.setProperty('--tile-image',uri?'url("'+uri+'")':'none');}put(el,'--tile-image-opacity',Number(override.opacity==null?35:override.opacity)/100);put(el,'--tile-image-blend',override.blend||'normal');put(el,'--tile-image-fit',override.fit==='tile'?'auto':(override.fit||'cover'));put(el,'--tile-image-repeat',override.fit==='tile'?'repeat':'no-repeat');put(el,'--tile-image-position',String(override.position||'center').replace(/-/g,' '));});}
  document.querySelectorAll('.ly-bg-layer').forEach(function(bgLayer){
    if(changedSet.ex_bg_image){var bgi=s.ex_bg_image||'';bgLayer.style.backgroundImage=bgi?('url("'+bgi+'")'):'none';}
    if(changedSet.ex_bg_image_opacity)put(bgLayer,'opacity',Number(s.ex_bg_image_opacity||0)/100);
    if(changedSet.ex_bg_blend||changedSet.ex_bg_image_blend)put(bgLayer,'mixBlendMode',s.ex_bg_blend||'normal');
  });
  var banner=document.getElementById('ly-live-banner');if(banner){banner.hidden=!s.ex_meta;banner.style.display=s.ex_meta?'':'none';}
};
})();"""


# Print stylesheet: preserve the percentage-based multi-column dashboard canvas
# (2-4 charts per row in landscape) instead of collapsing tiles into a single
# stacked column, while breaking cleanly between dashboard pages.
_PRINT_CSS = (
    "@media print{"
    "@page{margin:8mm}"
    "html,body{margin:0 !important;padding:0 !important;overflow:visible !important;"
    "-webkit-print-color-adjust:exact;print-color-adjust:exact}"
    "#board,.ly-canvas{width:100% !important;overflow:visible !important}"
    "#ly-tabs{display:none !important}"
    ".ly-page{display:block !important;position:relative !important;width:100% !important;"
    "overflow:visible !important;box-sizing:border-box;page-break-inside:avoid;"
    "break-inside:avoid;page-break-after:always;break-after:page}"
    ".ly-page:last-of-type{page-break-after:auto;break-after:auto}"
    ".ly-bg-layer{display:none !important}"
    ".tile{page-break-inside:avoid;break-inside:avoid}"
    ".notes{max-height:none !important;overflow:visible !important}"
    "}"
)
# Synchronously rebuild responsive ECharts options and resize every canvas on
# beforeprint / print media entry so Chromium printToPdf never captures a stale
# half-width canvas buffer.
_PRINT_REFIT_JS = (
    "<script>(function(){"
    "function refitAll(){"
    "document.querySelectorAll('.chart').forEach(function(root){"
    "var chart=window.echarts&&window.echarts.getInstanceByDom(root);"
    "if(!chart)return;"
    "var w=root.clientWidth||0,h=root.clientHeight||0;"
    "if(!w||!h)return;"
    "try{"
    "if(chart.__lytrizeModel&&window.LytrizeEChartsAdapter){"
    "chart.setOption(window.LytrizeEChartsAdapter.buildOption(chart.__lytrizeModel,w,h,root),"
    "{notMerge:true,lazyUpdate:false});}"
    "chart.resize({width:w,height:h});"
    "}catch(err){}});"
    "}"
    "window.addEventListener('beforeprint',refitAll);"
    "var pm=window.matchMedia&&window.matchMedia('print');"
    "if(pm&&pm.addEventListener){pm.addEventListener('change',function(e){if(e.matches)refitAll();});}"
    "})();</script>"
)

# Container-query responsive squeeze rules for non-chart cards (KPI, Slicer,
# Title, Story, Timestamp). Tiles carry explicit width/height, so container-type:
# size lets each card progressively compress padding, sparkline height, and
# slicer controls without overriding user-chosen text sizes.
_CARD_RESPONSIVE_CSS = (
    ".kpi-card,.slicer-card,.title-card,.story-card,.timestamp-card{container-type:size}"
    ".kpi-delta{line-height:1.15}"
    ".slicer-body:has(> .slicer-select:not([multiple])){overflow:hidden;align-items:center}"
    "@container (max-height:112px),(max-width:210px){"
    ".kpi{padding:3px 6px !important}"
    ".kpi-sparkline{height:20px !important;margin-top:2px !important}"
    ".kpi-delta{margin-top:1px;line-height:1.1}"
    "}"
    "@container (max-height:88px){"
    ".kpi{padding:2px 6px !important}"
    ".kpi-sparkline{height:14px !important;margin-top:1px !important}"
    "}"
    "@container (max-height:70px){"
    ".kpi-sparkline{display:none !important}"
    "}"
    "@container (max-height:92px),(max-width:210px){"
    ".slicer{padding:5px 8px !important}"
    ".slicer-body{margin-top:3px !important}"
    ".slicer-select{min-height:22px !important;padding:2px 6px !important}"
    ".slicer-list{gap:2px !important}"
    ".slicer-list label{min-height:19px !important;gap:5px !important}"
    ".ly-range{--ly-range-h:18px;--ly-range-thumb:13px}"
    ".ly-range-ends .ly-range-date{height:19px;font-size:10px;padding:1px 4px}"
    "}"
    "@container (max-height:58px) and (min-width:150px){"
    ".slicer{flex-direction:row !important;align-items:center !important;gap:6px !important;padding:3px 8px !important}"
    ".slicer-head{flex:0 1 auto !important;max-width:45%}"
    ".slicer-body{margin-top:0 !important;flex:1 1 auto !important;align-items:center !important}"
    "}"
    "@container (max-height:64px),(max-width:210px){"
    ".story-card .story-content{padding:6px 8px !important;gap:3px !important}"
    ".ly-timestamp{padding:2px 6px !important}"
    "}"
)

def _hex_rgb(value):
    """Parse #rgb/#rgba/#rrggbb/#rrggbbaa to (r, g, b) 0-255, else None."""
    if not isinstance(value, str):
        return None
    s = value.strip().lstrip("#")
    if len(s) in (3, 4):
        s = "".join(ch * 2 for ch in s[:3])
    elif len(s) in (6, 8):
        s = s[:6]
    else:
        return None
    try:
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _rel_luminance(rgb):
    """Perform rel luminance."""
    def chan(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (chan(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _border_contrast_ratio(fg, bg):
    """Perform border contrast ratio."""
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def ensure_border_contrast(border, bg, *, minimum=1.35):
    """A resting card border must stay visible on any theme.

    Themes can ship a border that disappears into the canvas (pale mint on
    near-white, deep navy on near-black -- the "which card is which" report).
    Blend the chosen border toward a mid-slate until it clears ``minimum``
    contrast against ``bg``; a border that already passes is returned
    untouched, so a user's deliberate colour survives as-is.
    """
    fb = _hex_rgb(border) or _hex_rgb("#d4dbe7")
    bb = _hex_rgb(bg) or _hex_rgb("#ffffff")
    if _border_contrast_ratio(fb, bb) >= minimum:
        return border if isinstance(border, str) else "#d4dbe7"
    target = _hex_rgb("#64748b")
    for t in (0.25, 0.4, 0.55, 0.7, 0.85, 1.0):
        mixed = tuple(round(fb[i] + (target[i] - fb[i]) * t) for i in range(3))
        if _border_contrast_ratio(mixed, bb) >= minimum:
            return "#{:02x}{:02x}{:02x}".format(*mixed)
    return "#64748b"


def _safe_color(value, fallback):
    """Hex-colour sanitizer mirroring the inline one in board_to_html."""
    return value if isinstance(value, str) and re.fullmatch(
        r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})",
        value) else fallback


def _timestamp_board(timestamp: dict) -> dict:
    """Wrap the export-time timestamp card in a valid one-object board.

    ``validate_board`` needs a versioned document, not a bare object list, and
    the timestamp is not stored in the session at all -- it is stamped when the
    file is built -- so it has to be wrapped here rather than read from a page.
    """
    return validate_board({"version": BOARD_VERSION,
                           "objects": [dict(timestamp)]})


def _iter_payload_columns(report_payload):
    """Yield (col_name, values_list) across single-table or multi-table payloads."""
    rp = report_payload or {}
    cols = list(rp.get("columns") or [])
    data = rp.get("rows") or []
    dicts = rp.get("dicts") or {}
    if cols and data:
        for i, name in enumerate(cols):
            if i >= len(data):
                break
            vals = data[i]
            if not isinstance(vals, list):
                continue
            dmap = dicts.get(str(i)) or dicts.get(i)
            if isinstance(dmap, list):
                vals = [dmap[v] if isinstance(v, int) and 0 <= v < len(dmap) else v for v in vals]
            yield str(name), vals
    tables = rp.get("tables") or {}
    if isinstance(tables, dict):
        for tname, tpay in tables.items():
            if not isinstance(tpay, dict):
                continue
            tcols = list(tpay.get("columns") or [])
            tdata = tpay.get("rows") or []
            tdicts = tpay.get("dicts") or {}
            for i, name in enumerate(tcols):
                if i >= len(tdata):
                    break
                vals = tdata[i]
                if not isinstance(vals, list):
                    continue
                dmap = tdicts.get(str(i)) or tdicts.get(i)
                if isinstance(dmap, list):
                    vals = [dmap[v] if isinstance(v, int) and 0 <= v < len(dmap) else v for v in vals]
                yield str(name), vals
                if tname and "." not in str(name):
                    yield f"{tname}.{name}", vals


def _payload_temporal_bounds(report_payload, columns=None) -> dict:
    """min/max ISO day per column, read from the payload about to be embedded."""
    out = {}
    try:
        wanted = None if columns is None else {str(c) for c in columns if c}
        if wanted is not None and not wanted:
            return out
        for name, vals in _iter_payload_columns(report_payload):
            if wanted is not None and name not in wanted:
                continue
            if name in out or not vals:
                continue
            lo = hi = None
            for v in vals:
                if v in (None, ""):
                    continue
                key = str(v)[:10]
                # A temporal column is ISO-ish: "2019-04-22..." -> take the day.
                if len(key) == 10 and key[4] == "-" and key[7] == "-":
                    if lo is None or key < lo:
                        lo = key
                    if hi is None or key > hi:
                        hi = key
                else:
                    lo = hi = None
                    break
            if lo and hi:
                out[name] = (lo, hi)
    except Exception:
        log.debug("temporal bounds could not be derived from the payload",
                  exc_info=True)
    return out


_MAX_PAYLOAD_CHOICES = 500


def _payload_distinct_values(report_payload, columns=None) -> dict:
    """Distinct values per column, read from the payload about to be embedded."""
    out = {}
    try:
        wanted = None if columns is None else {str(c) for c in columns if c}
        if wanted is not None and not wanted:
            return out
        for name, vals in _iter_payload_columns(report_payload):
            if wanted is not None and name not in wanted:
                continue
            if name in out:
                continue
            seen, picked = set(), []
            for v in vals:
                if v is None:
                    continue
                key = str(v)
                if key in seen:
                    continue
                seen.add(key)
                picked.append(key)
                if len(picked) >= _MAX_PAYLOAD_CHOICES:
                    break
            if picked:
                out[name] = picked
    except Exception:
        log.debug("distinct values could not be derived from the payload",
                  exc_info=True)
    return out


def _page_tiles(board, *, width, text_color, index_offset=0, page_id=None,
                color=lambda v, fb: _safe_color(v, fb), live=False,
                temporal_bounds=None, payload_values=None,
                report_style=None):
    """Render one board's object list to tile markup.

    ``index_offset`` keeps the chart DOM ids unique across a multi-page export:
    every chart root is ``chart-<global index>``, where the global index runs
    across all pages in document order. ``page_id``, when set, switches
    KPI/slicer DOM indices to the compound ``"<pid>:<local>"`` spelling so two
    pages may both carry KPI 0 without the live engine and the JS paint
    selectors crossing the wires. ``color`` is board_to_html's sanitizer for
    the text objects; a module-level default keeps the helper callable from
    tests. ``live`` toggles the disabled state of static slicer widgets, exactly
    as the single-page path does.
    """
    # DOM order is the visual order (top to bottom, then left to right): a
    # static/print/reader rendering falls back to document flow, and it must
    # walk the board the way the user sees it, not in bridge order.
    _objects = list(board["objects"])

    def _visual_key(item):
        geom = item.get("geometry") or {}
        try:
            return (float(geom.get("y", 0) or 0), float(geom.get("x", 0) or 0))
        except (TypeError, ValueError):
            return (0.0, 0.0)

    _ordered = sorted(enumerate(_objects), key=lambda pair: _visual_key(pair[1]))

    charts, tiles = {}, []
    for local_index, obj in _ordered:
        index = index_offset + local_index
        props, geom = obj["properties"], obj["geometry"]
        if props.get("visible", True) is False:
            continue
        try:
            z_index = int(props.get("z_index", index))
        except (TypeError, ValueError):
            z_index = index
        # VISUAL ORDER is the baseline, not the kind of card. `props` only
        # carries a z_index when something wrote one, so a KPI or a slicer used
        # to fall back to 0 while every chart sat at 100+ -- once a filter card
        # was under a plot, no click could ever lift it back. `index` is the
        # position in visual order (see `_ordered`), so using it as the floor
        # keeps "later in the board paints later" AND leaves every tile with a
        # real, non-zero starting point to raise from. An explicit z_index that
        # was deliberately written is honoured on top of that floor.
        z_index = max(index + 1, z_index)
        kind = obj["kind"]
        if kind == "chart":
            # The same markup the in-app injector emits, so a rebuild and an
            # injection can never diverge.
            tile_html, rendered = chart_tile_html(obj, index, width, z_index)
            if rendered is not None:
                charts[str(index)] = rendered
            tiles.append(tile_html)
            continue

        def _idx():
            raw = props.get("index", local_index)
            return f"{page_id}:{raw}" if page_id is not None else raw

        # A KPI tile grows to hold its own content BEFORE style_attr is built:
        # style_attr is a plain string by the time the kpi branch runs, so
        # appending a height down there never reached the element. The floor
        # fits the DEFAULT type sizes only; .kpi is overflow:hidden, so a larger
        # value font would be clipped instead of the card growing. Only ever
        # grows -- a deliberate user resize wins.
        if kind == "kpi":
            _kpi_ov = props.get("style") if isinstance(props.get("style"), dict) else {}
            _need_h = kpi_content_height(
                _kpi_ov.get("val_size")
                if _kpi_ov.get("val_size") not in (None, "")
                else (report_style or {}).get("ex_kpi_val_size"),
                _kpi_ov.get("label_size")
                if _kpi_ov.get("label_size") not in (None, "")
                else (report_style or {}).get("ex_kpi_label_size"),
                has_delta=bool(props.get("delta") not in (None, "")
                               or props.get("trend_change_pct") not in (None, "")),
                has_spark=bool(isinstance(props.get("sparkline"), dict)
                               and props["sparkline"].get("enabled") is not False
                               and props.get("trend")),
                pad=(_kpi_ov.get("pad")
                     if _kpi_ov.get("pad") not in (None, "")
                     else (report_style or {}).get("ex_kpi_pad", 5)),
                gap=(_kpi_ov.get("gap")
                     if _kpi_ov.get("gap") not in (None, "")
                     else (report_style or {}).get("ex_kpi_gap", 0)),
            )
            try:
                _want_h = float(geom.get("h") or 0)
            except (TypeError, ValueError):
                _want_h = 0.0
            if _need_h > _want_h + 0.5:
                geom = dict(geom, h=_need_h)
        style_attr = _tile_style_attr(geom, width, z_index)
        kpi_style = props.get("style") if isinstance(props.get("style"), dict) else {}
        kpi_value_color = _safe_color(kpi_style.get("value_color"), "")
        kpi_label_color = _safe_color(kpi_style.get("label_color"), "")
        kpi_card_bg = _safe_color(kpi_style.get("card_bg"), "")
        kpi_border_color = _safe_color(kpi_style.get("border_color"), "")
        kpi_radius = kpi_style.get("border_radius")
        kpi_val_size = kpi_style.get("val_size")
        kpi_label_size = kpi_style.get("label_size")
        kpi_label_upper = kpi_style.get("label_upper")
        kpi_val_align = str(kpi_style.get("val_align") or "").strip().lower()
        kpi_label_align = str(kpi_style.get("label_align") or "").strip().lower()
        kpi_gap = kpi_style.get("gap")
        kpi_pad = kpi_style.get("pad")
        kpi_font = str(kpi_style.get("font_family") or "").strip()

        kpi_nostyle = ""
        if kpi_card_bg:
            style_attr += f"background:{escape(kpi_card_bg)};"
            kpi_nostyle += ' data-ly-nostyle="1" data-ly-nostyle-bg="1"'
        if kpi_border_color:
            style_attr += f"border-color:{escape(kpi_border_color)};"
            kpi_nostyle += ' data-ly-nostyle-bd="1"'
        if kpi_radius not in (None, ""):
            try:
                style_attr += f"border-radius:{max(0, int(float(kpi_radius)))}px;"
                kpi_nostyle += ' data-ly-nostyle-radius="1"'
            except (TypeError, ValueError):
                pass

        # Slicer per-card appearance: isolated per slicer card.
        slicer_style = props.get("style") if isinstance(props.get("style"), dict) else {}
        slicer_label_color = _safe_color(slicer_style.get("label_color"), "")
        slicer_value_color = _safe_color(slicer_style.get("value_color"), "")
        slicer_card_bg = _safe_color(slicer_style.get("card_bg"), "")
        slicer_border_color = _safe_color(slicer_style.get("border_color"), "")
        slicer_label_size = slicer_style.get("label_size")
        slicer_value_size = slicer_style.get("value_size")
        slicer_radius = slicer_style.get("border_radius")
        slicer_label_font = str(slicer_style.get("label_font") or "").strip()
        slicer_label_style = str(slicer_style.get("label_font_style") or "").strip().lower()
        slicer_label_align = str(slicer_style.get("label_align") or "").strip().lower()
        slicer_value_font = str(slicer_style.get("value_font") or "").strip()
        slicer_value_style = str(slicer_style.get("value_font_style") or "").strip().lower()
        slicer_list_orient = str(slicer_style.get("list_orientation") or "").strip().lower()
        slicer_bg_image = _optional_image_uri(slicer_style.get("bg_image"), "slicer background")
        _raw_bg_op = slicer_style.get("bg_image_opacity")
        try:
            slicer_bg_opacity = max(0.0, min(1.0, float(_raw_bg_op) / 100.0)) if _raw_bg_op not in (None, "") else 1.0
        except (TypeError, ValueError):
            slicer_bg_opacity = 1.0

        slicer_nostyle = ""
        if slicer_card_bg:
            style_attr += f"background-color:{escape(slicer_card_bg)};"
            slicer_nostyle += ' data-ly-nostyle="1" data-ly-nostyle-bg="1"'
        if slicer_bg_image:
            safe_bg = escape(slicer_bg_image).replace("'", "%27")
            style_attr += (
                f"--tile-image:url('{safe_bg}');"
                "--tile-image-fit:100% 100%;--tile-image-repeat:no-repeat;"
                f"--tile-image-position:center;--tile-image-opacity:{slicer_bg_opacity:.2f};"
            )
        if slicer_border_color:
            style_attr += f"border-color:{escape(slicer_border_color)};"
            slicer_nostyle += ' data-ly-nostyle-bd="1"'
        if slicer_radius not in (None, ""):
            try:
                style_attr += f"border-radius:{max(0, int(float(slicer_radius)))}px;"
                slicer_nostyle += ' data-ly-nostyle-radius="1"'
            except (TypeError, ValueError):
                pass
        if slicer_value_color:
            style_attr += f"color:{escape(slicer_value_color)};"
            slicer_nostyle += ' data-ly-nostyle-color="1"'

        st_css, st_flags = [], ""
        if slicer_label_color:
            st_css.append(f"color:{escape(slicer_label_color)}")
            st_flags += ' data-ly-nostyle-color="1"'
        if slicer_label_size not in (None, ""):
            try:
                st_css.append(f"font-size:{max(7, int(float(slicer_label_size)))}px")
                st_flags += ' data-ly-nostyle-size="1"'
            except (TypeError, ValueError):
                pass
        if slicer_label_font:
            safe_lf = re.sub(r"[^A-Za-z0-9 _,-]", "", slicer_label_font).strip()
            if safe_lf:
                st_css.append(f"font-family:'{escape(safe_lf)}',sans-serif")
        if slicer_label_style:
            st_css.append(f"font-weight:{'700' if 'bold' in slicer_label_style else '400'}")
            st_css.append(f"font-style:{'italic' if 'italic' in slicer_label_style else 'normal'}")
        if slicer_label_align in ("left", "center", "right"):
            st_css.append(f"text-align:{slicer_label_align}")
        slicer_title_attrs = (f' style="{";".join(st_css)}"' if st_css else "") + st_flags

        sc_css, sc_flags = [], ""
        sb_css, sb_flags = [], ""
        if slicer_value_color:
            sc_css.append(f"color:{escape(slicer_value_color)}")
            sb_css.append(f"color:{escape(slicer_value_color)}")
            sc_flags += ' data-ly-nostyle-color="1"'
            sb_flags += ' data-ly-nostyle-color="1"'
        if slicer_value_size not in (None, ""):
            try:
                vsz = max(7, int(float(slicer_value_size)))
                sc_css.append(f"font-size:{vsz}px")
                sb_css.append(f"font-size:{vsz}px")
                sc_flags += ' data-ly-nostyle-size="1"'
                sb_flags += ' data-ly-nostyle-size="1"'
            except (TypeError, ValueError):
                pass
        if slicer_value_font:
            safe_vf = re.sub(r"[^A-Za-z0-9 _,-]", "", slicer_value_font).strip()
            _vf = f"font-family:'{escape(safe_vf)}',sans-serif" if safe_vf else ""
        if slicer_value_font and _vf:
            sc_css.append(_vf)
            sb_css.append(_vf)
        if slicer_value_style:
            _vw = f"font-weight:{'700' if 'bold' in slicer_value_style else '400'}"
            _vi = f"font-style:{'italic' if 'italic' in slicer_value_style else 'normal'}"
            sc_css.extend((_vw, _vi))
            sb_css.extend((_vw, _vi))
        slicer_ctrl_attrs = (f' style="{";".join(sc_css)}"' if sc_css else "") + sc_flags
        slicer_body_attrs = (f' style="{";".join(sb_css)}"' if sb_css else "") + sb_flags
        slicer_title_open = '<b class="slicer-title"' + slicer_title_attrs + '>'
        slicer_body_open = '<div class="slicer-body"' + slicer_body_attrs + '>'

        kv_css, kv_flags = [], ""
        if kpi_value_color:
            kv_css.append(f"color:{escape(kpi_value_color)}")
            kv_flags += ' data-ly-nostyle-color="1"'
        if kpi_val_size not in (None, ""):
            try:
                kv_css.append(f"font-size:{max(10, int(float(kpi_val_size)))}px")
                kv_flags += ' data-ly-nostyle-size="1"'
            except (TypeError, ValueError):
                pass
        if kpi_val_align in ("left", "center", "right"):
            kv_css.append(f"text-align:{kpi_val_align}")
            kv_flags += ' data-ly-nostyle-align="1"'
        if kpi_font:
            # SINGLE quotes around the family: the whole declaration goes into
            # style="...", so a double quote here ends the attribute early and
            # the rule silently never applies (it looked fine in the source).
            fam = "'" + escape(kpi_font.replace("'", "").replace('"', "")) + "'"
            kv_css.append(f"font-family:{fam}")
            kv_flags += ' data-ly-nostyle-font="1"'
        value_attrs = (f' style="{";".join(kv_css)}"' if kv_css else "") + kv_flags

        kl_css, kl_flags = [], ""
        if kpi_label_color:
            kl_css.append(f"color:{escape(kpi_label_color)}")
            kl_flags += ' data-ly-nostyle-color="1"'
        if kpi_label_size not in (None, ""):
            try:
                kl_css.append(f"font-size:{max(7, int(float(kpi_label_size)))}px")
                kl_flags += ' data-ly-nostyle-size="1"'
            except (TypeError, ValueError):
                pass
        if kpi_label_upper in (True, False, "uppercase", "none", "true", "false"):
            up_on = kpi_label_upper in (True, "uppercase", "true")
            kl_css.append(f"text-transform:{'uppercase' if up_on else 'none'}")
            kl_flags += ' data-ly-nostyle-upper="1"'
        if kpi_label_align in ("left", "center", "right"):
            kl_css.append(f"text-align:{kpi_label_align}")
            kl_flags += ' data-ly-nostyle-align="1"'
        if kpi_font:
            fam = "'" + escape(kpi_font.replace("'", "").replace('"', "")) + "'"
            kl_css.append(f"font-family:{fam}")
            kl_flags += ' data-ly-nostyle-font="1"'
        label_attrs = (f' style="{";".join(kl_css)}"' if kl_css else "") + kl_flags

        kpi_box_css, kpi_box_flags = [], ""
        if kpi_pad not in (None, ""):
            try:
                kpi_box_css.append(f"padding:{max(0, int(float(kpi_pad)))}px")
                kpi_box_flags += ' data-ly-nostyle-pad="1"'
            except (TypeError, ValueError):
                pass
        if kpi_gap not in (None, ""):
            try:
                kpi_box_css.append(f"row-gap:{max(0, int(float(kpi_gap)))}px")
                kpi_box_flags += ' data-ly-nostyle-gap="1"'
            except (TypeError, ValueError):
                pass
        kpi_box_attrs = (f' style="{";".join(kpi_box_css)}"' if kpi_box_css else "") + kpi_box_flags

        delta_attrs = (f' style="text-align:{kpi_val_align}" data-ly-nostyle-align="1"'
                       if kpi_val_align in ("left", "center", "right") else "")
        spark_align_css = ""
        spark_align_flag = ""
        if kpi_val_align in ("left", "center", "right"):
            ml = "0" if kpi_val_align == "left" else "auto"
            mr = "0" if kpi_val_align == "right" else "auto"
            spark_align_css = f"margin-left:{ml};margin-right:{mr};"
            spark_align_flag = ' data-ly-nostyle-align="1"'

        edit_attrs = (f' data-uid="{escape(str(obj["id"]))}"'
                      if kind == "chart" else
                      f' data-kpi="{escape(str(_idx()))}"' + kpi_nostyle
                      if kind == "kpi" else
                      f' data-slicer="{escape(str(_idx()))}"' + slicer_nostyle
                      if kind == "slicer" else
                      f' data-uid="{escape(str(obj["id"]))}"'
                      if (kind == "text" and props.get("role") == "title") or kind == "timestamp" else "")
        if kind == "kpi":
            kpi_idx = escape(str(_idx()))
            trend = props.get("trend")
            direction = str(props.get("trend_direction") or "")
            spark_inner, delta_html, delta_cls, aria = _kpi_trend_fragment(trend, direction, props)
            spark_cfg_obj = props.get("sparkline") if isinstance(props.get("sparkline"), dict) else {}
            spark_json_attr = (f' data-ly-sparkline="{escape(json.dumps(spark_cfg_obj, separators=(",", ":")))}"'
                               if spark_cfg_obj else "")
            spark_disp = "display:none;" if (not spark_inner or spark_cfg_obj.get("enabled") is False) else ""
            spark_style = f' style="{spark_disp}{spark_align_css}"' if (spark_disp or spark_align_css) else ""
            # The unit is applied HERE, at the render edge, so the live canvas
            # and the export show one identical number from one saved model.
            # The exact value stays on the element for hover/aria, because a
            # shortened number is approximate by definition.
            _raw_value = str(props.get("value", "--"))
            _unit = (kpi_style.get("unit") or props.get("unit") or "auto")
            _short, _exact = _kpi_format_value(_raw_value, _unit,
                                               str(props.get("prefix", "")),
                                               str(props.get("suffix", "")))
            kpi_short_value = _short
            kpi_exact_attr = (f' title="{escape(_exact)}"'
                              if _exact != _short else "")
            content = (f'<div class="kpi" data-ly-kpi="{kpi_idx}"{kpi_box_attrs}>'
                       f'<div class="kpi-label"{label_attrs}>{escape(str(props.get("label", "")))}</div>'
                       f'<strong class="kpi-value"{value_attrs}{kpi_exact_attr}>'
                       f'{escape(str(props.get("prefix", "")))}'
                       f'{escape(kpi_short_value)}'
                       f'{escape(str(props.get("suffix", "")))}</strong>'
                       f'<svg class="kpi-sparkline" viewBox="0 0 120 32" preserveAspectRatio="none" role="img" aria-label="{escape(aria)}"'
                       f'{spark_json_attr}{spark_align_flag}{spark_style}>{spark_inner}</svg>'
                       f'<div class="kpi-delta {delta_cls}" data-ly-kpi-delta="{kpi_idx}"{delta_attrs}>{delta_html}</div></div>')
            class_name = "kpi-card"
        elif kind == "slicer":
            selected = props.get("selected", [])
            if not isinstance(selected, list):
                selected = [selected]
            label = escape(str(props.get("label", props.get("column", "Filter"))))
            idx = escape(str(_idx()))
            widget = str(props.get("widget", "dropdown") or "dropdown").lower()
            slicer_uid = escape(str(props.get("uid", "slicer-" + str(props.get("index", local_index)))))
            spec = props.get("spec") or {}
            raw_choices = spec.get("options") or props.get("values") or []
            if not isinstance(raw_choices, list):
                raw_choices = []
            choices = [c.get("value", "") if isinstance(c, dict) else c for c in raw_choices]
            if not choices and payload_values:
                # Never render a titled but empty control: the embedded rows
                # know the values even when the spec was never enriched.
                choices = list(payload_values.get(str(props.get("column") or ""), []))
            clear_btn_html = (
                f'<button type="button" class="slicer-clear" '
                f'data-ly-clear-slicer="{idx}" data-ly-clear-uid="{slicer_uid}" '
                f'data-ly-role="clear" title="Clear selection" '
                f'aria-label="Clear {label} filter">&#8634;</button>'
                if live else ""
            )
            slicer_header_html = (
                '<div class="slicer-head">'
                + slicer_title_open + label + '</b>'
                + clear_btn_html + '</div>'
            )
            static_dis = ' disabled aria-disabled="true"' if not live else ''
            if widget == "list":
                selected_set = {str(v) for v in selected}
                options = "".join(
                    '<label><input type="checkbox" data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="value" value="' + escape(str(value)) + '"' + (' checked' if str(value) in selected_set else '') + static_dis + '><span>' + escape(str(value)) + '</span></label>'
                    for value in choices)
                list_cls = 'slicer-list slicer-list-horizontal' if slicer_list_orient == 'horizontal' else 'slicer-list'
                content = ('<div class="slicer">' + slicer_header_html
                           + slicer_body_open + '<div class="' + list_cls + '" data-ly-slicer-idx="' + idx + '" data-ly-uid="' + slicer_uid + '">' + options + '</div>'
                           + '</div></div>')
                class_name = "slicer-card"
            elif widget == "dropdown":
                options = "".join(
                    f'<option value="{escape(str(value))}"'
                    f'{" selected" if str(value) in {str(v) for v in selected} else ""}>'
                    f'{escape(str(value))}</option>' for value in choices)
                content = ('<div class="slicer">' + slicer_header_html
                           + slicer_body_open + '<select class="slicer-select"' + slicer_ctrl_attrs + ' data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="values"'
                           + (' disabled aria-disabled="true"' if not live else '') + '>' + '<option value="">All</option>' + options + '</select>'
                           + '</div></div>')
                class_name = "slicer-card"
            elif widget == "slider":
                low = spec.get("low", selected[0] if isinstance(selected, list) and len(selected) > 0 else spec.get("min", ""))
                high = spec.get("high", selected[1] if isinstance(selected, list) and len(selected) > 1 else spec.get("max", ""))
                temporal = str(spec.get("bounds_kind", "")).lower() == "datetime"
                if temporal:
                    # A TEMPORAL slider is a real draggable two-handle range.
                    # The old code emitted type="date" here, i.e. two date
                    # pickers -- which is not a slider and cannot be dragged.
                    # The range travels over epoch milliseconds (the only
                    # thing <input type="range"> can do) and the chosen window
                    # is echoed as readable dates beside it.
                    # BOUNDS MUST NEVER BE None.
                    #
                    # min_ms/max_ms are only filled in by the live editor's
                    # _sync_slicers_live_inner. A board that was never opened
                    # there carries the ISO min/max and nothing else, so this
                    # emitted min="None" max="None" -- an <input type="range">
                    # with no numeric range at all, which renders as one inert
                    # track with a thumb stuck at the far left and cannot be
                    # dragged. Derive the epochs from the ISO bounds we already
                    # have, and fall back to the payload's own temporal range.
                    lo_ms = spec.get("min_ms")
                    hi_ms = spec.get("max_ms")
                    if lo_ms in (None, "") or hi_ms in (None, ""):
                        _iso_lo = _iso_to_epoch_ms(spec.get("min"))
                        _iso_hi = _iso_to_epoch_ms(spec.get("max"))
                        if _iso_lo and _iso_hi:
                            lo_ms = lo_ms if lo_ms not in (None, "") else _iso_lo
                            hi_ms = hi_ms if hi_ms not in (None, "") else _iso_hi
                    if (lo_ms in (None, "") or hi_ms in (None, "")) and temporal_bounds:
                        _pb = (temporal_bounds or {}).get(str(props.get("column") or ""))
                        if _pb:
                            _p_lo = _iso_to_epoch_ms(_pb[0])
                            _p_hi = _iso_to_epoch_ms(_pb[1])
                            if lo_ms in (None, ""):
                                lo_ms = _p_lo or None
                            if hi_ms in (None, ""):
                                hi_ms = _p_hi or None
                    # A range with no span is not a control: if even now we have
                    # nothing usable, give it a one-day window rather than the
                    # literal string "None".
                    if lo_ms in (None, "") or not isinstance(lo_ms, (int, float)):
                        lo_ms = 0
                    if hi_ms in (None, "") or not isinstance(hi_ms, (int, float)):
                        hi_ms = lo_ms + 86400000
                    if hi_ms <= lo_ms:
                        hi_ms = lo_ms + 86400000
                    low_ms = _iso_to_epoch_ms(low) if low not in (None, "") else lo_ms
                    high_ms = _iso_to_epoch_ms(high) if high not in (None, "") else hi_ms
                    # Clamp the initial thumb positions into the range, and make
                    # sure "unset" never becomes 0 (epoch 1970).
                    if not low_ms or low_ms < lo_ms:
                        low_ms = lo_ms
                    if not high_ms or high_ms > hi_ms:
                        high_ms = hi_ms
                    if high_ms < low_ms:
                        high_ms = low_ms
                    # The range body must STACK (boxes above track). The shared
                    # .slicer-body is display:flex in ROW, which put the two
                    # date boxes BESIDE the track instead of above it -- and the
                    # boxes then wrapped their own text to 90px tall.
                    _range_body_open = slicer_body_open.replace(
                        'class="slicer-body"', 'class="slicer-body ly-range-body"', 1)
                    content = ('<div class="slicer">' + slicer_header_html
                               + _range_body_open
                               + '<div class="ly-range-ends">'
                               + '<input type="date" class="ly-range-date" data-ly-range-date="' + slicer_uid + '" data-ly-role="low-date" value="' + escape(_iso_day(low_ms)) + '"' + static_dis + '>'
                               + '<input type="date" class="ly-range-date" data-ly-range-date="' + slicer_uid + '" data-ly-role="high-date" value="' + escape(_iso_day(high_ms)) + '"' + static_dis + '>'
                               + '</div>'
                               + '<div class="ly-range" data-ly-range="' + slicer_uid + '">'
                               + '<div class="ly-range-fill"></div>'
                               + '<input class="slicer-select" ' + slicer_ctrl_attrs + ' data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="low" data-ly-epoch="1" type="range" min="' + escape(str(lo_ms)) + '" max="' + escape(str(hi_ms)) + '" step="' + escape(str(spec.get("step", 86400000))) + '" value="' + escape(str(low_ms)) + '"' + static_dis + '>'
                               + '<input class="slicer-select" ' + slicer_ctrl_attrs + ' data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="high" data-ly-epoch="1" type="range" min="' + escape(str(lo_ms)) + '" max="' + escape(str(hi_ms)) + '" step="' + escape(str(spec.get("step", 86400000))) + '" value="' + escape(str(high_ms)) + '"' + static_dis + '>'
                               + '</div>'
                               + '</div></div>')
                else:
                    _n_min = spec.get("min", 0)
                    _n_max = spec.get("max", 100)
                    if _n_min in (None, ""): _n_min = 0
                    if _n_max in (None, ""): _n_max = 100
                    _n_step = spec.get("step", 1)
                    if _n_step in (None, "", 0): _n_step = 1
                    _n_lo = low if low not in (None, "") else _n_min
                    _n_hi = high if high not in (None, "") else _n_max
                    _range_body_open = slicer_body_open.replace(
                        'class="slicer-body"', 'class="slicer-body ly-range-body"', 1)
                    content = ('<div class="slicer">' + slicer_header_html
                               + _range_body_open
                               + '<div class="ly-range-ends" data-ly-range-ends="' + slicer_uid + '">'
                               + '<input type="number" class="ly-range-date" data-ly-range-date="' + slicer_uid + '" data-ly-role="low-date" value="' + escape(str(_n_lo)) + '"' + static_dis + '>'
                               + '<input type="number" class="ly-range-date" data-ly-range-date="' + slicer_uid + '" data-ly-role="high-date" value="' + escape(str(_n_hi)) + '"' + static_dis + '>'
                               + '</div>'
                               + '<div class="ly-range" data-ly-range="' + slicer_uid + '">'
                               + '<div class="ly-range-fill"></div>'
                               + '<input class="slicer-select"' + slicer_ctrl_attrs + ' data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="low" type="range" min="' + escape(str(_n_min)) + '" max="' + escape(str(_n_max)) + '" step="' + escape(str(_n_step)) + '" value="' + escape(str(_n_lo)) + '"' + static_dis + '>'
                               + '<input class="slicer-select"' + slicer_ctrl_attrs + ' data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="high" type="range" min="' + escape(str(_n_min)) + '" max="' + escape(str(_n_max)) + '" step="' + escape(str(_n_step)) + '" value="' + escape(str(_n_hi)) + '"' + static_dis + '>'
                               + '</div>'
                               + '</div></div>')
                class_name = "slicer-card"
            elif widget == "date_range":
                _dr_min = str(spec.get("min", "") or "")
                _dr_max = str(spec.get("max", "") or "")
                if not (_dr_min and _dr_max) and temporal_bounds:
                    _b = (temporal_bounds or {}).get(str(props.get("column") or ""))
                    if _b:
                        _dr_min = _dr_min or str(_b[0])
                        _dr_max = _dr_max or str(_b[1])
                low = spec.get("low", selected[0] if isinstance(selected, list) and len(selected) > 0 else _dr_min)
                high = spec.get("high", selected[1] if isinstance(selected, list) and len(selected) > 1 else _dr_max)
                content = ('<div class="slicer">' + slicer_header_html
                           + slicer_body_open + '<div class="ly-daterange">'
                           + '<input class="slicer-select" ' + slicer_ctrl_attrs + ' data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="low" type="date" min="' + escape(_dr_min[:10]) + '" max="' + escape(_dr_max[:10]) + '" value="' + escape(str(low if low not in (None, "") else _dr_min)[:10]) + '"' + static_dis + '>'
                           + '<span class="ly-daterange-sep">\u2192</span>'
                           + '<input class="slicer-select" ' + slicer_ctrl_attrs + ' data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="high" type="date" min="' + escape(_dr_min[:10]) + '" max="' + escape(_dr_max[:10]) + '" value="' + escape(str(high if high not in (None, "") else _dr_max)[:10]) + '"' + static_dis + '>'
                           + '</div></div></div>')
                class_name = "slicer-card"
            elif widget == "search":
                value = spec.get("value") if spec.get("value") not in (None, "") else (
                    selected[0] if isinstance(selected, list) and len(selected) > 0 else "")
                dl_id = "ly-dl-" + slicer_uid + (("-" + str(page_id)) if page_id else "")
                dl_opts = "".join(f'<option value="{escape(str(v))}">' for v in choices)
                content = ('<div class="slicer">' + slicer_header_html
                           + slicer_body_open + '<input class="slicer-search"' + slicer_ctrl_attrs + ' list="' + dl_id + '" placeholder="Search text, /regex/, or >100…" autocomplete="off" data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="value" type="text" value="' + escape(str(value)) + '"' + static_dis + '>'
                           + '<datalist id="' + dl_id + '" data-ly-uid="' + slicer_uid + '">' + dl_opts + '</datalist>'
                           + '</div></div>')
                class_name = "slicer-card"
            elif widget == "top_n":
                mode = ""
                n = 5
                if isinstance(selected, list):
                    if len(selected) > 0: mode = str(selected[0])
                    if len(selected) > 1: n = str(selected[1])
                content = ('<div class="slicer">' + slicer_header_html
                           + slicer_body_open + '<select data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="mode" style="color:inherit"' + static_dis + '>'
                           + '<option value="largest"' + (' selected' if mode == 'largest' else '') + '>Largest</option>'
                           + '<option value="smallest"' + (' selected' if mode == 'smallest' or spec.get('least') else '') + '>Smallest</option>'
                           + '</select><input data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="n" type="number" min="1" value="' + escape(str(spec.get("n", n))) + '"' + static_dis + '>'
                           + '</div></div>')
                class_name = "slicer-card"
            else:
                options = "".join(
                    f'<option value="{escape(str(value))}"'
                    f'{" selected" if str(value) in {str(v) for v in selected} else ""}>'
                    f'{escape(str(value))}</option>' for value in choices)
                content = ('<div class="slicer">' + slicer_header_html
                           + slicer_body_open + '<select class="slicer-select"' + slicer_ctrl_attrs + ' data-ly-slicer="' + idx + '" data-ly-uid="' + slicer_uid + '" data-ly-role="values"'
                           + (' disabled aria-disabled="true"' if not live else '') + '>' + '<option value="">All</option>' + options + '</select>'
                           + '</div></div>')
                class_name = "slicer-card"
        elif kind == "story":
            style_attr, story_attrs, content = _story_card_render(
                str(obj["id"]), props, style_attr, text_color, color,
                card_bg=card_bg,
            )
            edit_attrs = story_attrs
            class_name = "story-card"
        elif kind == "text":
            try:
                size = max(8, min(96, int(props.get("font_size", 16) or 16)))
            except (TypeError, ValueError):
                size = 16
            foreground = color(props.get("color"), text_color)
            raw_text = str(props.get("text", ""))
            if raw_text != "" and raw_text.strip() == "":
                body = "&nbsp;"
            else:
                body = escape(raw_text).replace("\n", "<br>")
            content = f'<div class="text-object" style="font-size:{size}px;color:{foreground}">{body}</div>'
            class_name = "title-card" if props.get("role") == "title" else "text-card"
        elif kind == "timestamp":
            # The report timestamp is a CARD, not a corner badge. It used to be
            # a position:fixed chip showing a ROW COUNT and nothing else, so
            # "Show timestamp" was mislabelled, could not be dragged, and had
            # no placement at all. As a tile it participates in auto-place,
            # drag/drop and Tidy Layout like every other card.
            content = ('<div class="ly-timestamp text-object">'
                       + escape(str(props.get("text") or "")) + '</div>')
            class_name = "timestamp-card"
        else:
            uri = props.get("data_uri") or props.get("src")
            uri = _optional_image_uri(uri, "Image card")
            fit = "contain" if props.get("fit") == "contain" else "cover"
            content = (f'<img class="image" src="{uri}" alt="'
                       f'{escape(str(props.get("alt", "Dashboard image")))}" '
                       f'style="object-fit:{fit}">')
            class_name = "image-card"
        tiles.append(f'<section class="tile {class_name}"{edit_attrs} '
                     f'style="{style_attr}">{content}</section>')

    page_height = max(1, int(float(board["metadata"].get("height", 900) or 900)))
    return tiles, charts, page_height, len(_objects)


# --- Tab bar (multi-page export) --------------------------------------------
_TAB_STYLES = ("pills", "underline", "segmented")
_TAB_POSITIONS = (
    "top", "bottom",
    "top-left", "top-center", "top-right",
    "bottom-left", "bottom-center", "bottom-right",
)

_PAGE_TABS_JS = """<script>(function(){
var bar=document.getElementById('ly-tabs');if(!bar)return;
function reflow(host){
  host.querySelectorAll('.chart').forEach(function(root){
    var w=root.clientWidth||0,h=root.clientHeight||0;
    if(root.__lytrize3dModel&&window.Lytrize3DMap&&window.echarts&&w>0&&h>0){
      try{
        var m3d=root.__lytrize3dModel;
        var mapId=m3d&&m3d.data&&m3d.data.map&&m3d.data.map.id;
        var reg=mapId?echarts.getMap(mapId):null;
        if(reg)window.Lytrize3DMap.render(root,m3d,reg.geoJSON||reg.geoJson||reg);
      }catch(e){}
    }
    var ml=root.__lytrizeMaplibre||root._maplibreMap;
    if(ml&&typeof ml.resize==='function'){try{ml.resize();}catch(e){}}
    var chart=window.echarts&&echarts.getInstanceByDom(root);
    if(chart){
      try{
        chart.resize();
        if(chart.__lytrizeModel&&window.LytrizeEChartsAdapter&&window.LytrizeEChartsAdapter.applySatelliteBasemap){
          window.LytrizeEChartsAdapter.applySatelliteBasemap(chart,chart.__lytrizeModel,root);
        }
      }catch(e){}
    }
  });
  host.querySelectorAll('.maplibregl-map').forEach(function(el){
    var ml=el.__lytrizeMaplibre||el._maplibreMap;
    if(ml&&typeof ml.resize==='function'){try{ml.resize();}catch(e){}}
  });
}
function readHashPage(){
  try{
    var h=String(window.location.hash||'').replace(/^#/,'');
    var m=h.match(/(?:^|&)page=([^&]+)/);
    return m?decodeURIComponent(m[1]):'';
  }catch(e){return '';}
}
function writeHashPage(pid){
  try{
    var next='#page='+encodeURIComponent(pid);
    if(window.location.hash!==next){
      if(window.history&&window.history.replaceState)window.history.replaceState(null,'',next);
      else window.location.hash=next;
    }
  }catch(e){}
}
function activate(pid,skipHash){
  pid=String(pid);
  document.querySelectorAll('.ly-canvas').forEach(function(m){m.classList.toggle('on',m.getAttribute('data-ly-page')===pid);});
  bar.querySelectorAll('.ly-tab').forEach(function(b){
    var on=b.getAttribute('data-ly-page')===pid;
    b.classList.toggle('on',on);b.setAttribute('aria-selected',on?'true':'false');
  });
  var target=document.querySelector('.ly-canvas[data-ly-page="'+pid+'"]');
  if(target){reflow(target);setTimeout(function(){reflow(target);},90);}
  if(!skipHash)writeHashPage(pid);
  if(window.__lytrizeRefreshBanner){try{window.__lytrizeRefreshBanner();}catch(e){}}
}
bar.addEventListener('click',function(ev){
  var b=ev.target.closest?ev.target.closest('.ly-tab'):null;if(!b)return;
  var pid=b.getAttribute('data-ly-page');if(pid)activate(pid);
});
window.addEventListener('hashchange',function(){
  var hp=readHashPage();
  if(hp&&bar.querySelector('.ly-tab[data-ly-page="'+hp+'"]'))activate(hp,true);
});
window.__lytrizeSetPage=activate;
var initial=readHashPage();
if(initial&&bar.querySelector('.ly-tab[data-ly-page="'+initial+'"]')){activate(initial,true);return;}
var first=bar.querySelector('.ly-tab');if(first)activate(first.getAttribute('data-ly-page'),true);
})();</script>"""


def _hex_luminance(col: str) -> float:
    s = str(col or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        return 0.0
    try:
        r, g, b = int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    except ValueError:
        return 0.0


def _tab_ui(raw_style, board_style, board_background):
    """Resolve the tab-bar look from the ex_* state, with safe defaults."""
    raw = raw_style if isinstance(raw_style, dict) else {}
    accent = _safe_color(board_style.get("accent"), "#4f46e5")
    text = _safe_color(board_style.get("text"), "#263247")
    border = _safe_color(board_style.get("border"), "#d4dbe7")
    card = _safe_color(board_style.get("card"), "#ffffff")
    style = str(raw.get("ex_tab_style") or "pills").lower()
    if style not in _TAB_STYLES:
        style = "pills"
    position = str(raw.get("ex_tab_position") or "top-left").strip().lower()
    if position == "top":
        position = "top-left"
    elif position == "bottom":
        position = "bottom-left"
    if position not in _TAB_POSITIONS:
        position = "top-left"
    vpos, hpos = position.split("-", 1)
    justify = {"left": "flex-start", "center": "center", "right": "flex-end"}.get(hpos, "flex-start")

    font_raw = re.sub(r"[\"'`;{}<>\\]", "", str(raw.get("ex_tab_font") or "").strip())
    font_css = f"'{font_raw}',Inter,'Noto Sans',sans-serif" if font_raw else "Inter,'Noto Sans',sans-serif"

    fstyle = str(raw.get("ex_tab_font_style") or "Bold").strip().lower()
    font_weight = "700" if "bold" in fstyle else "500"
    font_style = "italic" if "italic" in fstyle else "normal"

    align = str(raw.get("ex_tab_align") or "center").strip().lower()
    if align not in ("left", "center", "right"):
        align = "center"
    text_justify = {"left": "flex-start", "center": "center", "right": "flex-end"}.get(align, "center")

    valign = str(raw.get("ex_tab_valign") or "middle").strip().lower()
    if valign not in ("top", "middle", "bottom"):
        valign = "middle"
    v_align_css = {"top": "flex-start", "middle": "center", "bottom": "flex-end"}.get(valign, "center")

    def _int(key, default, lo, hi):
        try:
            value = int(raw.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(lo, min(hi, value))

    tab_w = _int("ex_tab_width", 0, 0, 320)
    tab_h = _int("ex_tab_height", 0, 0, 200)
    width_css = f"{tab_w}px" if tab_w >= 40 else "auto"
    height_css = f"{tab_h}px" if tab_h >= 24 else "auto"

    tab_image = _optional_image_uri(raw.get("ex_tab_image"), "tab background image")
    tab_image_opacity = round(_int("ex_tab_image_opacity", 45, 0, 100) / 100.0, 3)

    ui = {
        "style": style,
        "position": position,
        "vpos": vpos,
        "hpos": hpos,
        "justify": justify,
        "font_css": font_css,
        "font_weight": font_weight,
        "font_style": font_style,
        "align": align,
        "text_justify": text_justify,
        "valign": valign,
        "v_align_css": v_align_css,
        "width_css": width_css,
        "height_css": height_css,
        "size": _int("ex_tab_size", 13, 8, 28),
        "radius": _int("ex_tab_radius", 999, 0, 999),
        "active_bg": _safe_color(raw.get("ex_tab_active_bg"), accent),
        "active_text": _safe_color(
            raw.get("ex_tab_active_text"),
            text if (style == "underline" or _hex_luminance(_safe_color(raw.get("ex_tab_active_bg"), accent)) > 0.62) else "#ffffff",
        ),
        "text": _safe_color(raw.get("ex_tab_text"), text),
        "bar_bg": _safe_color(raw.get("ex_tab_bar_bg"), "transparent"),
        "border": _safe_color(raw.get("ex_tab_border"), border),
        "image": tab_image,
        "image_opacity": tab_image_opacity,
        "card": card,
        "accent": accent,
    }
    return ui


def _tabs_css(ui):
    """The tab-bar stylesheet, chosen preset first then knob substitution.

    Uses %-substitution rather than str.format so the literal CSS braces
    never have to be doubled -- a stray single brace cannot become a KeyError.
    """
    base = (
        "#ly-tabs{display:flex;flex-wrap:wrap;gap:6px;align-items:center;"
        "justify-content:%(justify)s;padding:10px 12px;"
        "background:%(bar_bg)s;box-sizing:border-box;width:100%%;}"
        ".ly-tab{position:relative;overflow:hidden;appearance:none;cursor:pointer;"
        "white-space:nowrap;user-select:none;display:inline-flex;"
        "align-items:%(v_align_css)s;justify-content:%(text_justify)s;"
        "width:%(width_css)s;height:%(height_css)s;min-width:48px;"
        + ("min-height:32px;" if ui.get("height_css") == "auto" else "") +
        "box-sizing:border-box;"
        "font-family:%(font_css)s;font-weight:%(font_weight)s;font-style:%(font_style)s;"
        "text-align:%(align)s;font-size:%(size)spx;"
        "transition:background-color .18s ease,color .18s ease,border-color .18s ease,box-shadow .18s ease,transform .18s ease;}"
        ".ly-tab-label{position:relative;z-index:1;display:block;width:100%%;text-align:%(align)s;}"
    ) % ui
    img_css = ""
    if ui.get("image"):
        img_css = (
            '.ly-tab::before{content:"";position:absolute;inset:0;z-index:0;pointer-events:none;'
            'background-image:url("%(image)s");background-size:cover;background-position:center;'
            'background-repeat:no-repeat;opacity:%(image_opacity)s;}'
        ) % ui
    if ui["style"] == "underline":
        body = (
            ".ly-tab{background:transparent;color:%(text)s;border:1px solid transparent;"
            "border-bottom:2px solid transparent;border-radius:0;padding:10px 16px;"
            "margin-bottom:-1px;}"
            ".ly-tab:hover{color:%(active_bg)s;}"
            ".ly-tab.on{color:%(active_bg)s;border-bottom-color:%(active_bg)s;}"
        ) % ui
        bar = ("#ly-tabs{border-bottom:1px solid %(border)s;}" % ui
               if ui["vpos"] == "top" else
               "#ly-tabs{border-top:1px solid %(border)s;}" % ui)
    elif ui["style"] == "segmented":
        on_bg = "transparent" if ui.get("image") else ui["active_bg"]
        on_bd = f"2px solid {ui['active_bg']}" if ui.get("image") else "none"
        body = (
            ".ly-tab{background:transparent;color:%(text)s;border:none;"
            "border-radius:%(radius)spx;padding:9px 18px;opacity:.85;}"
            ".ly-tab:hover{opacity:1;}"
            f".ly-tab.on{{background:{on_bg};border:{on_bd};color:%(active_text)s;opacity:1;"
            "box-shadow:0 2px 10px rgba(0,0,0,.28);}"
            "#ly-tabs{background:rgba(127,127,127,.12);padding:6px 8px;border-radius:14px;"
            "margin:10px 12px 0;width:calc(100%% - 24px);position:relative;}"
        ) % ui
        bar = ""
    else:  # pills
        on_bg = "transparent" if ui.get("image") else ui["active_bg"]
        on_bd_w = "2px" if ui.get("image") else "1px"
        body = (
            ".ly-tab{background:transparent;color:%(text)s;border:1px solid %(border)s;"
            "border-radius:%(radius)spx;padding:8px 18px;}"
            ".ly-tab:hover{border-color:%(active_bg)s;color:%(active_bg)s;transform:translateY(-1px);}"
            f".ly-tab.on{{background:{on_bg};border:{on_bd_w} solid %(active_bg)s;color:%(active_text)s;"
            "box-shadow:0 4px 14px rgba(0,0,0,.28);}"
        ) % ui
        bar = ""
    pages_css = (
        ".ly-page{display:none;overflow:hidden;position:relative;}"
        ".ly-page.on{display:block;}"
        ".ly-bg-layer{content:'';position:absolute;inset:0;z-index:0;pointer-events:none;"
        "background-image:var(--ly-bg-image);background-size:cover;background-position:center;"
        "opacity:var(--ly-bg-opacity,1);mix-blend-mode:var(--ly-bg-blend,normal);}"
    )
    return "<style>" + base + img_css + body + bar + pages_css + "</style>"


def _paged_boards_html(per_page, background_layer_css, *, raw_style, board_style, board_background):
    """Assemble the multi-page document body: tab bar + one ``.ly-page`` per page.

    The first page keeps ``id=\"board\"`` (the export document's historic
    anchor, matched by the print rules and any downstream tooling); the rest
    get ``ly-page-<pid>``. Every page carries ``data-ly-page=<pid>``, which is
    what the tab JS and the print rules key off.
    """
    ui = _tab_ui(raw_style, board_style, board_background)
    css = _tabs_css(ui)
    # The shared background-layer rule targets #ly-bg-layer; every page gets its
    # own layer, so it is restyled onto the class form for the paged document.
    if background_layer_css:
        css += "<style>" + background_layer_css.replace("#ly-bg-layer", ".ly-bg-layer") + "</style>"
    css += ("<style>.ly-canvas{position:relative;width:100%;overflow:hidden;}"
            ".ly-page{display:none;overflow:hidden;}.ly-page.on{display:block;}</style>")
    per_tab_css = []
    tabs = []
    for i, _pg in enumerate(per_page):
        raw_pid = str(_pg.get("id") or "page" + str(i + 1))
        pid = escape(raw_pid)
        ptheme = _pg.get("theme") if isinstance(_pg.get("theme"), dict) else {}
        if ptheme:
            p_acc = str(ptheme.get("ex_accent") or "").strip()
            p_txt = str(ptheme.get("ex_tab_text") or "").strip()
            p_atxt = str(ptheme.get("ex_tab_active_text") or "").strip()
            p_abg = str(ptheme.get("ex_tab_active_bg") or p_acc).strip()
            sel = f'#ly-tabs .ly-tab[data-ly-page="{pid}"]'
            if p_txt:
                per_tab_css.append(f'{sel}{{color:{escape(p_txt)};}}')
            if p_acc:
                per_tab_css.append(f'{sel}:hover{{border-color:{escape(p_acc)};color:{escape(p_acc)};}}')
            on_rules = []
            if p_abg:
                on_rules.append(f'border-color:{escape(p_abg)};')
                if ui.get("style") != "underline":
                    on_rules.append(f'background:{escape(p_abg)};')
            if p_atxt:
                on_rules.append(f'color:{escape(p_atxt)};')
            if on_rules:
                per_tab_css.append(f'{sel}.on{{' + ''.join(on_rules) + '}')
            if "ex_tab_image" in ptheme:
                p_img = _optional_image_uri(ptheme.get("ex_tab_image"), "tab background image")
                try:
                    p_img_op = max(0, min(100, int(ptheme.get("ex_tab_image_opacity") if ptheme.get("ex_tab_image_opacity") is not None else 45))) / 100.0
                except (TypeError, ValueError):
                    p_img_op = 0.45
                if p_img:
                    safe_p_img = p_img.replace('"', "").replace("'", "").replace(")", "")
                    per_tab_css.append(
                        f'{sel}::before{{content:"";position:absolute;inset:0;z-index:0;pointer-events:none;'
                        f'background-image:url("{safe_p_img}");background-size:cover;'
                        f'background-position:center;opacity:{round(p_img_op, 3)};}}'
                    )
                else:
                    per_tab_css.append(f'{sel}::before{{background-image:none !important;opacity:0;}}')
        raw_name = _pg.get("name")
        if raw_name is None or str(raw_name) == "":
            label_html = escape("Page " + str(i + 1))
            aria_name = escape("Page " + str(i + 1))
        elif str(raw_name).strip() == "":
            label_html = "&nbsp;"
            aria_name = escape("Page " + str(i + 1))
        else:
            label_html = escape(str(raw_name))
            aria_name = label_html
        on = " on" if i == 0 else ""
        tabs.append(f'<button type="button" class="ly-tab{on}" role="tab" data-ly-page="{pid}" aria-label="{aria_name}" aria-selected="{"true" if i == 0 else "false"}"><span class="ly-tab-label">{label_html}</span></button>')
    if per_tab_css:
        css += "<style>" + "".join(per_tab_css) + "</style>"
    bar_html = f'<div id="ly-tabs" data-ly-tab-pos="{escape(ui["position"])}" role="tablist" aria-label="Report pages">{"".join(tabs)}</div>'
    mains = []
    for i, _pg in enumerate(per_page):
        pid = str(_pg.get("id") or "page" + str(i + 1))
        on = " on" if i == 0 else ""
        main_id = "board" if i == 0 else f"ly-page-{escape(pid)}"
        height = int(_pg.get("height") or 900)
        bg = '<div class="ly-bg-layer" aria-hidden="true"></div>' if background_layer_css else ''
        page_name = escape(str(_pg.get("name") or ("Page " + str(i + 1))))
        mains.append(
            f'<main id="{main_id}" class="ly-canvas ly-page{on}" data-ly-page="{escape(pid)}" '
            f'data-min-height="{height}" style="height:max(100vh,{height}px)" aria-label="Lytrize dashboard page {page_name}">'
            f'{bg}{"".join(_pg.get("tiles") or [])}</main>')
    ordered = (mains + [bar_html]) if ui["vpos"] == "bottom" else ([bar_html] + mains)
    return css + "".join(ordered) + _PAGE_TABS_JS



def board_to_html(document: dict = None, *, editor: bool = False,
                  grid_cols_n: int = 2, extra_css: str = "",
                  report_payload: dict = None,
                  report_slicers: list = None,
                  report_kpis: list = None,
                  report_specs: dict = None,
                  report_style: dict = None,
                  report_pages: dict = None,
                  pages: list = None,
                  timestamp: dict = None,
                  defer_payload: bool = False) -> str:
    """Export chart and non-chart dashboard objects as an HTML board.

    Without ``report_payload`` the file renders materialized snapshots
    statically. With a payload (full column-pruned dataset from
    ``modules.report_data``) plus ``report_slicers``/``report_kpis``/
    ``report_specs``, the file embeds the data and a live in-browser
    engine: slicers filter charts and recompute KPIs fully offline.
    Image objects require embedded data URIs so the document travels as one
    file and cannot reach a local filesystem path or remote URL.

    ``defer_payload`` builds the document with the interactive engine and the
    chart models but WITHOUT the data, for a caller that will hand the payload
    to the loaded page (``window.__lytrizeAttachPayload``). The live dashboard
    canvas sets it: parsing a 51 MB inline literal before the first card can
    paint was the measured 2 s of the "lag between chart generation and
    real-time render" report. A saved export leaves it False so the file stays
    self-contained and works with no help from the app.
    """
    # The slicers render from the payload that is about to be embedded, so the
    # temporal range a date picker offers is derived from the embedded rows --
    # never from the hope that some earlier code enriched the spec. Computed
    # once, for every branch below.
    _slicer_cols_temporal: set[str] = set()
    _slicer_cols_choices: set[str] = set()
    for _slist in ([report_slicers or []] +
                   [list(p.get("slicers") or []) for p in (pages or []) if isinstance(p, dict)]):
        for _s in _slist:
            if not isinstance(_s, dict):
                continue
            _col = str(_s.get("column") or "")
            if not _col:
                continue
            _w = str(_s.get("widget") or _s.get("widget_kind") or "").lower()
            if _w in ("slider", "date_range", "range", ""):
                _slicer_cols_temporal.add(_col)
            if _w in ("list", "dropdown", "search", ""):
                _slicer_cols_choices.add(_col)
    _temporal_bounds = _payload_temporal_bounds(report_payload, columns=_slicer_cols_temporal)
    _payload_values = _payload_distinct_values(report_payload, columns=_slicer_cols_choices)

    # Decorative images that fail validation are dropped, not fatal; start
    # each build with a clean warning list so nothing leaks between exports.
    _get_image_warnings().clear()
    if pages and editor:
        raise ValueError("paged export is a static artifact; the editor overlay is single-page only")
    if pages:
        if not isinstance(pages, list) or not pages:
            raise ValueError("pages must be a non-empty list of {id, name, document}")
        document = pages[0]["document"]
    elif document is None:
        raise ValueError("board_to_html requires a document (or pages)")
    board = validate_board(document)
    asset_dir = assets_root() / "echarts"
    required = ("echarts.min.js", "lytrize_adapter.js", "lytrize_live_filter.js",
                "LICENSE", "NOTICE", "LICENSE-d3")
    required = (*required, "lytrize_map_3d.js")
    files = {name: asset_dir / name for name in required}
    missing = [name for name, path in files.items() if not path.is_file()]
    if missing:
        raise FileNotFoundError(
            "The bundled ECharts runtime or notices are incomplete: "
            + ", ".join(sorted(missing)))
    source = {}
    for name, path in files.items():
        source[name] = _cached_file_text(path)
    live = bool(report_payload and (report_payload.get("columns") or report_payload.get("tables")
                                     or report_payload.get("pushdown")
                                     or report_slicers
                                     or (editor and report_payload.get("total_rows"))))
    width = float(board["metadata"].get("width", 1600) or 1600)
    height = float(board["metadata"].get("height", 900) or 900)
    if width <= 0 or height <= 0:
        raise ValueError("Board width and height must be positive")
    style = board["style"]
    background = board["background"]

    def color(value, fallback):
        return value if isinstance(value, str) and re.fullmatch(
            r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})",
            value) else fallback

    raw_style = dict(report_style or {})
    _op = raw_style.get("ex_bg_image_opacity", 35)
    if _op is None:
        _op = 35
    try:
        bg_opacity = max(0, min(100, int(_op))) / 100.0
    except (TypeError, ValueError):
        bg_opacity = 0.35
    bg_blend = str(raw_style.get("ex_bg_blend", "normal") or "normal")
    if bg_blend not in {"normal", "multiply", "screen", "overlay", "soft-light",
                        "luminosity", "darken", "lighten"}:
        bg_blend = "normal"
    page_bg = color(background.get("color") or style.get("background"), "#ffffff")
    card_bg = color(style.get("card"), "#ffffff")
    border = ensure_border_contrast(
        color(style.get("border"), "#d4dbe7"), page_bg)
    text_color = color(style.get("text"), "#263247")
    accent = color(style.get("accent"), "#4f46e5")
    bg_uri = background.get("image_data_uri")
    if bg_uri:
        bg_uri = _optional_image_uri(bg_uri, "Background image")
    card_images = style.get("card_images") or {}
    # Older sessions have one shared image plus a group list. New sessions
    # carry an independent image/opacity/blend tuple per card kind.
    legacy_card_uri = style.get("card_image") or ""
    if legacy_card_uri:
        legacy_card_uri = _optional_image_uri(legacy_card_uri, "Card background")
    card_image_groups = set(str(style.get("card_image_groups", "charts,kpi,title")).split(","))
    prepared_card_images = {}
    for group in ("charts", "kpi", "title"):
        config = card_images.get(group) or {}
        image = config.get("image") or ""
        opacity = config.get("opacity", style.get("card_image_opacity", 35))
        blend = str(config.get("blend", style.get("card_blend", "normal")))
        if not image and legacy_card_uri and group in card_image_groups:
            image, opacity = legacy_card_uri, style.get("card_image_opacity", 35)
            blend = str(style.get("card_blend", "normal"))
        try:
            opacity = max(0, min(100, int(opacity))) / 100
        except (TypeError, ValueError):
            opacity = 0.35
        if blend not in {"normal", "multiply", "screen", "overlay", "soft-light",
                         "luminosity", "darken", "lighten"}:
            blend = "normal"
        default_fit = "stretch" if group == "title" else "cover"
        raw_fit = config.get("fit", default_fit)
        prepared_card_images[group] = {
            "image": _optional_image_uri(image, f"{group} card background") if image else "",
            "opacity": opacity,
            "blend": blend,
            "fit": raw_fit if raw_fit in {"cover", "contain", "tile", "stretch"} else default_fit,
            "position": config.get("position", "center") if config.get("position") in {
                "center", "top", "bottom", "left", "right", "top-left",
                "top-right", "bottom-left", "bottom-right"} else "center",
        }

    # Store each card-family image once on the board. Cards inherit these
    # variables, so dynamically added KPI cards receive the selected image and
    # a dashboard with many charts does not duplicate a multi-megabyte data URI
    # into every tile's inline style.
    board_card_image_css = []
    for group, css_group in (("charts", "chart"), ("kpi", "kpi"),
                             ("title", "title")):
        config = prepared_card_images[group]
        # An image at zero opacity paints nothing; suppressing the URL keeps
        # its bytes out of the file entirely (same rule as the page layer).
        image_value = (f"url('{config['image']}')"
                       if config["image"] and config["opacity"] > 0 else "none")
        fit_value = ("100% 100%" if config["fit"] == "stretch"
                     else ("auto" if config["fit"] == "tile" else config["fit"]))
        repeat_value = "repeat" if config["fit"] == "tile" else "no-repeat"
        board_card_image_css.extend((
            f"--ly-{css_group}-tile-image:{image_value};",
            f"--ly-{css_group}-tile-image-opacity:{config['opacity']};",
            f"--ly-{css_group}-tile-image-blend:{config['blend']};",
            f"--ly-{css_group}-tile-image-fit:{fit_value};",
            f"--ly-{css_group}-tile-image-repeat:{repeat_value};",
            f"--ly-{css_group}-tile-image-position:{config['position'].replace('-', ' ')};",
        ))
    board_card_image_css = "".join(board_card_image_css)

    title_bg_transparent = bool(
        raw_style.get("ex_title_bg_transparent", style.get("title_bg_transparent", False))
    )
    try:
        _t_pad = max(0, int(raw_style.get("ex_title_pad", style.get("title_pad", 8))))
    except (TypeError, ValueError):
        _t_pad = 8
    try:
        _t_gap = max(0, int(raw_style.get("ex_title_gap", style.get("title_gap", 0))))
    except (TypeError, ValueError):
        _t_gap = 0
    title_line_height = f"calc(1em + {_t_gap}px)" if _t_gap > 0 else "1"
    title_transparent_css = (
        ".title-card{background:transparent;border-color:transparent;box-shadow:none}"
        if title_bg_transparent else ""
    )

    has_bg_layer = bool(bg_uri) and bg_opacity > 0
    background_css = ""
    background_layer_css = (
        f"#ly-bg-layer{{content:'';position:absolute;inset:0;z-index:0;"
        f"pointer-events:none;background-image:url('{bg_uri}');"
        f"background-size:cover;background-position:center;"
        f"opacity:{bg_opacity:.3f};mix-blend-mode:{bg_blend}}}"
        if has_bg_layer else "")

    if pages:
        per_page = []
        charts = {}
        gi_offset = 0
        for _pg in pages:
            _pdoc = validate_board(_pg["document"])
            _tiles, _charts, _height, _count = _page_tiles(
                _pdoc, width=width, text_color=text_color, index_offset=gi_offset,
                page_id=_pg.get("id"), color=color, live=live,
                temporal_bounds=_temporal_bounds,
                payload_values=_payload_values,
                report_style=report_style)
            _pg_out = dict(_pg)
            # The report timestamp is a CARD. It arrives as its own page key
            # (not inside the board document) because it is not a chart, KPI,
            # slicer or free text object; render it through the same tile
            # builder so it inherits geometry, styling and drag behaviour.
            # Per-page key first (the dashboard and export_service both place
            # one there), then the document-level argument: a caller that
            # passes only `timestamp=` still gets the card on every page
            # instead of silently losing it.
            stamp = _pg.get("timestamp") or timestamp
            # Accept either spelling: the dashboard emits "props" (board_model
            # normalises it to "properties"), and a caller may hand over an
            # already-validated object. Reading only one of them silently
            # dropped the card from every paged export.
            _stamp_props = (stamp.get("properties") or stamp.get("props") or {}
                            ) if isinstance(stamp, dict) else {}
            if isinstance(stamp, dict) and str(_stamp_props.get("text") or "").strip():
                _stamp_tiles, _stamp_charts, _stamp_h, _stamp_n = _page_tiles(
                    _timestamp_board(stamp), width=width,
                    text_color=text_color, index_offset=gi_offset,
                    page_id=_pg.get("id"), color=color, live=live,
                    temporal_bounds=_temporal_bounds,
                payload_values=_payload_values,
                report_style=report_style)
                _tiles = list(_stamp_tiles) + list(_tiles)
                _charts = dict(_charts)
                _charts.update(_stamp_charts)
                _height = max(int(_height or 0), int(_stamp_h or 0))
                gi_offset += _stamp_n
            _pg_out["tiles"] = _tiles
            _pg_out["height"] = _height
            per_page.append(_pg_out)
            charts.update(_charts)
            gi_offset += _count
        canvas_height = max([b["height"] for b in per_page] + [900])
        body_boards = _paged_boards_html(per_page, background_layer_css,
                                          raw_style=raw_style, board_style=style,
                                          board_background=background)
    else:
        tiles, charts, canvas_height, _count = _page_tiles(
            board, width=width, text_color=text_color, index_offset=0,
            page_id=None, color=color, live=live,
            temporal_bounds=_temporal_bounds,
                payload_values=_payload_values,
                report_style=report_style)
        # The report timestamp is a CARD emitted outside the board document
        # (it is stamped at export time, not stored as an object).
        if isinstance(timestamp, dict):
            _st, _sc, _sh, _sn = _page_tiles(
                _timestamp_board(timestamp), width=width,
                text_color=text_color, index_offset=_count, page_id=None,
                color=color, live=live, temporal_bounds=_temporal_bounds,
                payload_values=_payload_values,
                report_style=report_style)
            tiles = list(_st) + list(tiles)
            charts.update(_sc)
            canvas_height = max(int(canvas_height or 0), int(_sh or 0))
            _count += _sn
        body_boards = (
            f'<main id="board" class="ly-canvas" data-min-height="{canvas_height}" aria-label="Lytrize dashboard">'
            + (f'<div id="ly-bg-layer" class="ly-bg-layer" aria-hidden="true"></div>' if background_layer_css else '')
            + ''.join(tiles) + '</main>')
    map_geojson = _map_geojson_for_models(charts.values())
    map_register = _map_register_script(map_geojson)
    chart_runtime_script = _chart_runtime_script(map_register)
    online_imagery = any(
        model.get("chart_type") in {"map_plot"} and
        (model.get("display") or {}).get("map_basemap") == "satellite"
        for model in charts.values())
    allow_satellite = bool(online_imagery or (editor and any(
        isinstance(m, dict) and m.get("chart_type") == "map_plot" for m in charts.values()
    )))
    image_sources = "data: blob: https://services.arcgisonline.com" if allow_satellite else "data: blob:"
    # The live canvas has its page FETCH the dataset from a sibling file after
    # the board is painted (see report_canvas._attach_payload). `default-src
    # 'none'` refuses that request before it is even attempted, and the symptom
    # is a board that renders perfectly and never reacts to a slicer.
    # MapLibre GL raster tiles also fetch via Worker XHR/fetch governed by connect-src!
    connect_base = ("'self' file: blob: data:" if defer_payload else "blob: data:")
    connect_sources = f"{connect_base} https://services.arcgisonline.com" if allow_satellite else connect_base
    map_notice = escape(_map_dataset_notice())

    notices = _notices_cached(source, _map_dataset_notice())
    model_json = _script_safe(json.dumps(charts, ensure_ascii=False,
                                         separators=(",", ":"), allow_nan=False))
    echarts_js = _script_source(asset_dir / "echarts.min.js")
    adapter_js = _script_source(asset_dir / "lytrize_adapter.js")
    map3d_js = _script_source(asset_dir / "lytrize_map_3d.js")
    livefilter_js = _script_source(asset_dir / "lytrize_live_filter.js")
    ml_dir = assets_root() / "maplibre"
    needs_mapgl = bool(editor) or any(
        isinstance(m, dict) and m.get("chart_type") == "map_plot"
        for m in charts.values()
    )
    mapgl_css = ""
    mapgl_scripts = ""
    if needs_mapgl and (ml_dir / "maplibre-gl.js").is_file() and (asset_dir / "lytrize_map_gl.js").is_file():
        if (ml_dir / "maplibre-gl.css").is_file():
            mapgl_css = f"<style>{_cached_file_text(ml_dir / 'maplibre-gl.css')}</style>"
        mapgl_scripts = (
            f"<script>{_script_source(ml_dir / 'maplibre-gl.js')}</script>"
            f"<script>{_script_source(asset_dir / 'lytrize_map_gl.js')}</script>"
        )
        if (ml_dir / "LICENSE.txt").is_file():
            notices += "\n\n--- MapLibre GL JS License ---\n" + _cached_file_text(ml_dir / "LICENSE.txt")
    live = bool(report_payload and (report_payload.get("columns") or report_payload.get("tables")
                                     or report_payload.get("pushdown")
                                     or report_slicers
                                     or (editor and report_payload.get("total_rows"))))
    data_json = ""
    live_meta = ""
    live_script = ""
    if live:
        if defer_payload:
            # An empty element the engine reads from; the canvas hands the
            # bytes over after the cards are painted. Nothing is serialised
            # here at all -- that skips the 0.6 s json.dumps as well as the
            # 1.8 s of HTML tokenising measured at 1.3 M rows.
            data_json = ""
        else:
            data_json = _dumps_payload_cached(report_payload)
        live_meta = _script_safe(json.dumps({
            "slicers": report_slicers or [],
            "kpis": report_kpis or [],
            "specs": report_specs or {},
            "pages": dict(report_pages or {}),
            "total_rows": int(report_payload.get("total_rows") or 0),
            "n_columns": len(report_payload.get("columns") or []),
            "pushdown": bool(report_payload.get("pushdown")),
        }, ensure_ascii=False, separators=(",", ":")))
        live_script = _live_update_script(source["lytrize_live_filter.js"])
    generator = ("Lytrize interactive board export (full embedded dataset)"
                 if live else "Lytrize static board export")
    banner_rows = str(int((report_payload or {}).get('total_rows') or 0))
    # 3a: say what is actually embedded. The payload carries only the columns the
    # board reads (services/payload_columns prunes them), so a board using 4 of
    # 15 columns embeds 4. Telling the user just the row count made a pruned
    # file look like a full one, and made it impossible to see that pruning is
    # doing its job.
    _payload_cols = list((report_payload or {}).get('columns') or [])
    banner_cols = len(_payload_cols)
    if live:
        # This element has never been a timestamp: it reports how many rows were
        # embedded for the interactive filter engine. It used to be switched by
        # a control labelled "Show timestamp", which is why a row count
        # appeared where a date was expected. It keeps its own switch
        # (`ex_meta`, the "Show row counter" box) and is labelled for what it
        # is; the real timestamp is a card (see the `timestamp` tile).
        # Omit column count from banner text to keep the header concise.
        # asked "why this dimension showing stil?" -- a constant column count
        # is metadata about the build, not a dimension of their selection, and
        # it competed with the row count they actually read. The fact that the
        # file was pruned is still discoverable: it is in this tooltip, and
        # visible in the file size.
        # `ex_meta` ("show the row counter") was WRITTEN by export_service as
        # show_meta and then never READ here, so unticking it did nothing and
        # the chip always sat in the top-right corner. The user, pointing at it:
        # "didn't told you purge timestamp & this dimension of data rows???".
        # It is now honoured -- and it defaults to OFF.
        _show_meta = raw_style.get("show_meta")
        if _show_meta is None:
            _show_meta = raw_style.get("ex_meta")
        if _show_meta is None:
            _show_meta = False
        if _show_meta:
            live_banner = ("<div id=\"ly-live-banner\" role=\"status\" title=\"Only the "
                           + (f"{banner_cols} columns this " if banner_cols else "columns this ")
                           + "dashboard reads are embedded, so the file stays small; "
                           "slicers filter these rows offline.\" "
                           "style=\"position:fixed;top:8px;right:8px;z-index:50;\">"
                           + "Interactive: " + banner_rows + " rows"
                           + " embedded</div>")
        else:
            # The element is still emitted, empty and unseen, because the live
            # engine's paint() writes its text on every filter pass and must not
            # have to null-check it. It carries no visible content.
            live_banner = ('<div id="ly-live-banner" role="status" '
                           'style="display:none"></div>')
        # data-ly-deferred tells the engine there IS a payload, so slicers stay
        # enabled and are queued until the canvas attaches the rows, instead of
        # the document concluding it is a static board.
        _deferred_attr = (' data-ly-deferred="1"' if defer_payload else '')
        data_block = ('<script type="application/json" id="lytrize-data"'
                      + _deferred_attr + '>' + data_json + '</script>')
        meta_block = ("<script type=\"application/json\" id=\"lytrize-live-meta\">" + live_meta + "</script>")
    else:
        live_banner = ("<div class=\"ly-static-status\">Static export — slicers are disabled</div>"
                       if report_slicers else "")
        data_block = ""
        meta_block = ""
    editor_css_block = ""
    editor_script = ""
    body_class = ""
    if editor:
        from modules.report_editor import editor_css, editor_js
        editor_css_block = editor_css(accent)
        editor_script = editor_js(grid_cols_n, 24, mode="free")
        body_class = ' class="ly-editing ly-free"'
    initial_style = dict(report_style or {})
    # Image bytes are already embedded once per card in its initial inline CSS.
    # Excluding them here keeps a large photo from being duplicated in script
    # payload just to apply the remaining appearance values on first load.
    for prefix in ("ex_chart", "ex_kpi", "ex_title"):
        initial_style.pop(f"{prefix}_image", None)
        initial_style.pop(f"{prefix}_image_name", None)
    for key in ("ex_bg_image", "ex_bg_image_name", "ex_card_image",
                "ex_card_image_name"):
        initial_style.pop(key, None)
    overrides = initial_style.pop("ex_chart_image_overrides", {})
    initial_style["ex_chart_image_override_ids"] = (
        list(overrides) if isinstance(overrides, dict) else [])
    initial_changed = [key for key in initial_style if key.endswith((
        "_image_opacity", "_blend", "_image_fit", "_image_position"))]
    initial_style_script = ""
    if initial_style:
        initial_style_script = (
            "window.__lytrizeApplyDashboardStyle&&"
            f"window.__lytrizeApplyDashboardStyle({_script_safe(json.dumps(initial_style, ensure_ascii=False, separators=(',', ':')))},"
            f"{json.dumps(initial_changed)});"
        )
    style_patch_script = "<script>" + _LIVE_STYLE_JS + initial_style_script + "</script>"
    _raw_not_bd = str((report_style or {}).get("ex_not_bd") or "").strip()
    notes_border_css = _raw_not_bd if _raw_not_bd else border
    _raw_not_bg = str((report_style or {}).get("ex_not_bg") or "").strip()
    _raw_not_op = (report_style or {}).get("ex_not_bg_opacity")
    try:
        _not_op = 100 if _raw_not_op is None else max(0, min(100, int(_raw_not_op)))
    except (TypeError, ValueError):
        _not_op = 100
    if _not_op <= 0:
        notes_bg_css = "background:transparent;"
    elif _raw_not_bg and _not_op < 100:
        notes_bg_css = f"background:{_hex_to_rgba(_raw_not_bg, _not_op / 100.0)};"
    elif _raw_not_bg:
        notes_bg_css = f"background:{_raw_not_bg};"
    else:
        notes_bg_css = ""
    print_css = _PRINT_CSS
    print_script = _PRINT_REFIT_JS
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' blob: qrc:; worker-src blob:; connect-src {connect_sources}; style-src 'unsafe-inline'; img-src {image_sources}; font-src data: file:;">
<meta name="lytrize-online-imagery" content="{str(online_imagery).lower()}">
<meta name="generator" content="{generator}"><title>Lytrize dashboard</title>
<meta name="lytrize-map-data" content="{map_notice}">
<meta name="lytrize-interactive" content="{str(live).lower()}">
<style>{extra_css}*{{box-sizing:border-box}}html,body{{width:100%;min-height:100%;margin:0;overflow:auto;background:{page_bg};color:{text_color};font-family:Inter,'Noto Sans',sans-serif;transition:background-color 160ms ease,color 160ms ease}}
#board{{position:relative;width:100%;height:max(100vh,{canvas_height}px);overflow:hidden;{background_css}{board_card_image_css}transition:background-color 160ms ease,color 160ms ease}}
.ly-canvas{{{board_card_image_css}transition:background-color 160ms ease,color 160ms ease}}
{background_layer_css}
.tile{{position:absolute;overflow:hidden;border:1px solid {border};border-radius:10px;background:{card_bg};color:{text_color};box-shadow:0 1px 3px rgba(15,23,42,0.08);transition:background-color 160ms ease,border-color 160ms ease,color 160ms ease}}.tile::before{{content:'';position:absolute;inset:0;z-index:0;pointer-events:none;background-image:var(--tile-image);background-size:var(--tile-image-fit,cover);background-position:var(--tile-image-position,center);background-repeat:var(--tile-image-repeat,no-repeat);opacity:var(--tile-image-opacity,0);mix-blend-mode:var(--tile-image-blend,normal)}}.tile>*{{position:relative;z-index:1}}.tile.ly-focus-tile{{z-index:900!important}}.ly-focus-card{{z-index:900!important}}
.chart-card{{--tile-image:var(--ly-chart-tile-image,none);--tile-image-opacity:var(--ly-chart-tile-image-opacity,0);--tile-image-blend:var(--ly-chart-tile-image-blend,normal);--tile-image-fit:var(--ly-chart-tile-image-fit,cover);--tile-image-repeat:var(--ly-chart-tile-image-repeat,no-repeat);--tile-image-position:var(--ly-chart-tile-image-position,center)}}.kpi-card{{--tile-image:var(--ly-kpi-tile-image,none);--tile-image-opacity:var(--ly-kpi-tile-image-opacity,0);--tile-image-blend:var(--ly-kpi-tile-image-blend,normal);--tile-image-fit:var(--ly-kpi-tile-image-fit,cover);--tile-image-repeat:var(--ly-kpi-tile-image-repeat,no-repeat);--tile-image-position:var(--ly-kpi-tile-image-position,center)}}.title-card{{--tile-image:var(--ly-title-tile-image,none);--tile-image-opacity:var(--ly-title-tile-image-opacity,0);--tile-image-blend:var(--ly-title-tile-image-blend,normal);--tile-image-fit:var(--ly-title-tile-image-fit,100% 100%);--tile-image-repeat:var(--ly-title-tile-image-repeat,no-repeat);--tile-image-position:var(--ly-title-tile-image-position,center)}}{title_transparent_css}
.chart{{width:100%;height:100%;min-height:0}}.chart-card{{display:flex;flex-direction:column;padding:8px}}.chart-card.ly-map-card{{padding:10px}}.chart-card .chart{{flex:1;min-height:0}}.notes{{max-height:24%;overflow:auto;padding:4px 8px;font-size:12px;border:1px solid {notes_border_css};border-radius:6px;{notes_bg_css}}}
.slicer,.text-object{{height:100%;width:100%;padding:14px;display:flex;flex-direction:column;justify-content:center;overflow:hidden;min-width:0;min-height:0}}.ly-range{{position:relative;--ly-range-h:24px;--ly-range-thumb:16px;height:var(--ly-range-h);display:block;margin:2px 0;flex:0 0 auto;min-height:var(--ly-range-h);width:100%;max-width:100%;box-sizing:border-box}}.ly-range-ends{{flex:0 0 auto}}.ly-range::before{{content:'';position:absolute;left:0;right:0;top:50%;height:3px;margin-top:-1.5px;border-radius:3px;background:rgba(148,163,184,.45)}}.ly-range-fill{{position:absolute;top:50%;height:4px;margin-top:-2px;border-radius:4px;background:var(--ly-range-accent,{accent});pointer-events:none}}.ly-range input[type=range]{{position:absolute;left:0;top:0;width:100%;height:var(--ly-range-h);margin:0;padding:0;border:0;min-height:0;box-sizing:border-box;background:transparent;-webkit-appearance:none;appearance:none;pointer-events:none}}.ly-range input[type=range]::-webkit-slider-runnable-track{{background:transparent;border:none;height:var(--ly-range-h)}}.ly-range input[type=range]::-moz-range-track{{background:transparent;border:none;height:var(--ly-range-h)}}.ly-range input[type=range]::-webkit-slider-thumb{{-webkit-appearance:none;appearance:none;pointer-events:auto;width:var(--ly-range-thumb);height:var(--ly-range-thumb);border-radius:50%;margin-top:calc((var(--ly-range-h) - var(--ly-range-thumb))/2);background:var(--ly-range-accent,{accent});border:2px solid #fff;box-shadow:0 1px 3px rgba(15,23,42,.35);cursor:grab}}.ly-range input[type=range]::-moz-range-thumb{{pointer-events:auto;width:var(--ly-range-thumb);height:var(--ly-range-thumb);border-radius:50%;background:var(--ly-range-accent,{accent});border:2px solid #fff;box-shadow:0 1px 3px rgba(15,23,42,.35);cursor:grab}}.ly-range input[type=range][data-ly-role=low]{{z-index:2}}.ly-range input[type=range][data-ly-role=high]{{z-index:3}}.ly-range-body{{flex-direction:column;align-items:stretch;overflow:visible;min-width:0;max-width:100%}}.ly-range-ends{{display:flex;gap:8px;margin:0 0 2px;flex:0 0 auto}}.ly-range-ends .ly-range-date{{flex:1 1 0;min-width:0;font:inherit;font-size:11px;font-variant-numeric:tabular-nums;padding:2px 5px;border-radius:5px;border:1px solid var(--ly-range-border,rgba(148,163,184,.55));background:var(--ly-range-box,transparent);color:inherit;text-align:center;box-sizing:border-box;height:22px}}.ly-range-ends .ly-range-date:focus{{outline:none;border-color:var(--ly-range-accent,#6163df)}}.ly-range-ends .ly-range-date.ly-range-date-tight{{padding:2px 2px;font-size:10px}}.ly-range-ends .ly-range-date.ly-range-date-tight::-webkit-calendar-picker-indicator{{display:none}}.ly-range-dates{{display:none}}.kpi{{height:100%;width:100%;padding:5px;row-gap:0;display:flex;flex-direction:column;justify-content:flex-start;overflow:hidden;min-width:0;min-height:0}}.title-card .text-object{{padding:{_t_pad}px;font-weight:600;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;line-height:{title_line_height}}}.timestamp-card{{display:flex;align-items:center;justify-content:center}}.ly-timestamp{{width:100%;height:100%;display:flex;align-items:center;justify-content:center;text-align:center;font-variant-numeric:tabular-nums;letter-spacing:.01em;opacity:.92;padding:4px 10px;box-sizing:border-box}}
.kpi strong{{font-size:clamp(20px,4vw,52px);color:{accent};overflow-wrap:anywhere}}.slicer{{justify-content:flex-start;padding:10px 12px}}.slicer-head{{display:flex;align-items:center;justify-content:space-between;gap:6px;flex:0 0 auto;min-width:0}}.slicer-title{{display:block;flex:1 1 auto;min-width:0;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}.slicer-clear{{appearance:none;border:none;background:rgba(148,163,184,.18);color:inherit;border-radius:4px;width:20px;height:20px;display:inline-flex;align-items:center;justify-content:center;cursor:pointer;font-size:12px;line-height:1;padding:0;flex:0 0 auto;opacity:.75;transition:opacity .15s,background-color .15s}}.slicer-clear:hover{{opacity:1;background:rgba(148,163,184,.34)}}body.ly-editing .slicer-clear{{display:none}}.slicer-body{{display:flex;flex:1 1 auto;min-height:0;min-width:0;margin-top:6px;overflow:auto}}.slicer-select{{display:block;width:100%;min-width:0;min-height:30px;max-height:100%;border:1px solid {border};border-radius:5px;padding:5px 8px;background:transparent;color:inherit;font:inherit;color-scheme:{"light" if _hex_luminance(page_bg) > 0.5 else "dark"}}}.slicer-select option{{background:{card_bg};color:{text_color}}}.slicer-select[multiple]{{height:100%;overflow:auto}}.ly-static-status{{position:fixed;left:8px;bottom:8px;z-index:50;padding:4px 8px;border-radius:4px;background:{card_bg};color:{text_color};font-size:11px;opacity:.8}}.image{{display:block;width:100%;height:100%}}.story-card{{display:flex;flex-direction:column;overflow:hidden}}.story-card .story-bg{{position:absolute;inset:0;width:100%;height:100%;z-index:0;pointer-events:none}}.story-card .story-scrim{{position:absolute;inset:0;z-index:0;pointer-events:none}}.story-card .story-content{{position:relative;z-index:1;width:100%;height:100%;display:flex;flex-direction:column;gap:6px;overflow:auto;min-width:0;min-height:0;box-sizing:border-box}}.story-card .story-heading{{font-weight:700;line-height:1.25;word-break:break-word}}.story-card .story-body{{line-height:1.45;word-break:break-word;opacity:.94}}</style>
{f'<style>{editor_css_block}</style>' if editor_css_block else ''}{mapgl_css}<style>.kpi-sparkline{{display:block;width:100%;max-width:100%;height:32px;margin-top:5px;overflow:visible}}.kpi-delta{{font-size:13px;font-weight:700}}.kpi-delta.up{{color:#059669}}.kpi-delta.down{{color:#dc2626}}html[style*="--ly-kpi-up"] .kpi-delta.up{{color:var(--ly-kpi-up)}}html[style*="--ly-kpi-down"] .kpi-delta.down{{color:var(--ly-kpi-down)}}.slicer-search{{width:100%;box-sizing:border-box;padding:5px 8px;border:1px solid {border};border-radius:6px;background:transparent;color:inherit;outline:none}}.slicer-search:focus{{border-color:{accent};box-shadow:0 0 0 2px rgba(99,102,241,0.22)}}input[type="range"]:focus-visible{{outline:2px solid {accent};outline-offset:2px}}.slicer-list{{display:flex;flex-direction:column;gap:4px;overflow:auto;width:100%}}.slicer-list.slicer-list-horizontal{{flex-direction:row;flex-wrap:wrap;column-gap:12px;row-gap:4px;align-content:flex-start}}.slicer-list.slicer-list-horizontal label{{white-space:nowrap;flex:0 0 auto}}.slicer-list label{{display:flex;gap:7px;align-items:center;min-height:24px;cursor:pointer}}.slicer-list input{{accent-color:{accent}}}</style><style>{_CARD_RESPONSIVE_CSS}</style><style>{print_css}</style></head>
<body{body_class}>{body_boards}
{live_banner}<template id="open-source-notices"><pre>{escape(notices)}</pre></template>
<script>{echarts_js}</script><script>{adapter_js}</script><script>{map3d_js}</script>{mapgl_scripts}
<script>{livefilter_js}</script>
{data_block}<script type="application/json" id="chart-models">{model_json}</script>
{chart_runtime_script}
{meta_block}{live_script}{style_patch_script}{print_script}
{editor_script}</body></html>'''
