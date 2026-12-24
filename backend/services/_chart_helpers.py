"""Shared pure chart-helper utilities for Polars chart & map services.

Leaf module with ZERO imports from ``polars_chart_service`` or
``polars_map_chart_service`` so both services can share formatting, palette,
and numeric-coercion helpers without circular imports.
"""

from __future__ import annotations

from typing import Any, Optional

from services.polars_engine import pl


_AGGREGATIONS = {
    "avg": "mean", "average": "mean", "mean": "mean",
    "sum": "sum", "median": "median", "count": "count",
    "min": "min", "max": "max",
}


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


def _is_auto_palette(name: Any) -> bool:
    """True when no explicit named palette was chosen (follow Light/Dark theme)."""
    return name in (None, "", "Auto (Theme)", "auto", "Auto")


def _palette(name: Any, theme_mode: str = "light") -> list[str]:
    """Resolve a named palette or return the theme-synced default palette."""
    if isinstance(name, (list, tuple)) and name:
        return [str(c) for c in name if c]
    try:
        from modules.charts import PALETTES, theme_palette
        if _is_auto_palette(name):
            return theme_palette(theme_mode)
        found = PALETTES.get(str(name))
        return list(found) if found else theme_palette(theme_mode)
    except Exception:
        if str(theme_mode or "").strip().lower() == "dark":
            return ["#818cf8", "#38bdf8", "#34d399", "#fbbf24",
                    "#f87171", "#a78bfa", "#f472b6", "#2dd4bf"]
        return ["#4f46e5", "#0ea5e9", "#10b981", "#f59e0b",
                "#ef4444", "#8b5cf6", "#ec4899", "#14b8a6"]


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


def _typography_display(typography: Optional[dict]) -> dict:
    """Return normalized typography display dict for native chart models."""
    return dict(typography or {})


def _tooltip_display(layout: Optional[dict], typography: Optional[dict] = None) -> dict:
    """Return normalized tooltip display dict for native chart models."""
    layout = dict(layout or {})
    typo = dict(typography or {})
    return {
        "show": bool(layout.get("show_tooltip", True)),
        "font_size": int(typo.get("tooltip_size", layout.get("tooltip_size", 12)) or 12),
        "color": str(typo.get("tooltip_color", layout.get("tooltip_color", "auto")) or "auto"),
        "labels": dict(typo.get("tooltip_labels") or layout.get("tooltip_labels") or {}),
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


__all__ = [
    "_AGGREGATIONS",
    "_numeric_values_expr",
    "_is_auto_palette",
    "_palette",
    "_robust_colour_bounds",
    "_heatmap_palette",
    "_interp_hex_color",
    "_sample_colorscale_stops",
    "_typography_display",
    "_tooltip_display",
    "_number_format",
]
