"""modules/charts.py -- Shared chart utilities and palettes.

Headless module: no Streamlit dependency. Chart serialisation/session
concerns live in ``services/chart_service.py`` and
``services/session_service.py`` respectively -- this module only holds
pure helpers (palettes, layout defaults, formatting, column-type
detection) that are shared across the analysis runners.
"""
import logging


import pandas as pd


# ---------------------------------------------------------------------------
# JSON-safe key sanitizer
# ---------------------------------------------------------------------------
def _json_safe(obj):
    """Recursively normalize data into JSON-safe primitives."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if not isinstance(k, (str, int, float, bool)):
                k = str(k)
            out[k] = _json_safe(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_json_safe(i) for i in obj]
    # Primitive types (str, int, float, bool, None) are safe as-is.
    # Everything else is converted to a string repr for safety.
    if obj is not None and not isinstance(obj, (str, int, float, bool)):
        return str(obj)
    return obj


# NOTE: chart <-> JSON (de)serialisation used to live here, keyed off
# ``st.session_state``. It has been fully replaced by the headless,
# explicit-argument versions in ``services/chart_service.py``
# (``charts_to_json`` / ``charts_from_json`` / ``serialize_chart``).
# Nothing in this module should read or write global session state.


# ---------------------------------------------------------------------------
# Existing utilities (unchanged)
# ---------------------------------------------------------------------------
COLORS = ["#6163df", "#8566fc", "#3390c8", "#f59e0b",
          "#ef4444", "#10b981", "#ec4899", "#f97316"]


DANGER = ["#bbf7d0", "#fbbf24", "#ef4444"]

AUTO_THEME_PALETTE_KEY = "Auto (Theme)"
THEME_LIGHT_COLORS = [
    "#4f46e5", "#0ea5e9", "#10b981", "#f59e0b",
    "#ef4444", "#8b5cf6", "#ec4899", "#14b8a6",
]
THEME_DARK_COLORS = [
    "#818cf8", "#38bdf8", "#34d399", "#fbbf24",
    "#f87171", "#a78bfa", "#f472b6", "#2dd4bf",
]


def theme_palette(theme_mode: str = "light") -> list[str]:
    """Return a crisp theme-aware default chart palette for light or dark mode."""
    return list(THEME_DARK_COLORS if str(theme_mode or "").strip().lower() == "dark" else THEME_LIGHT_COLORS)


PALETTES = {
    "🔵 Default Blue-Purple": [
        "#6163df", "#8566fc", "#3390c8", "#f59e0b",
        "#ef4444", "#10b981", "#ec4899", "#f97316"
    ],
    "🌈 Vibrant": [
        "#e63946", "#f4a261", "#2a9d8f", "#457b9d",
        "#e9c46a", "#264653", "#a8dadc", "#f1faee"
    ],
    "🍃 Nature Green": [
        "#2d6a4f", "#40916c", "#52b788", "#74c69d",
        "#95d5b2", "#b7e4c7", "#d8f3dc", "#1b4332"
    ],
    "🌅 Warm Sunset": [
        "#e76f51", "#f4a261", "#e9c46a", "#264653",
        "#2a9d8f", "#e63946", "#f1faee", "#457b9d"
    ],
    "🩷 Pink & Coral": [
        "#ff6b6b", "#feca57", "#48dbfb", "#ff9ff3",
        "#54a0ff", "#5f27cd", "#01abc6", "#ff9f43"
    ],
    "🌊 Ocean Blues": [
        "#03045e", "#0077b6", "#00b4d8", "#90e0ef",
        "#caf0f8", "#023e8a", "#0096c7", "#ade8f4"
    ],
    "🟣 Monochrome Purple": [
        "#3c096c", "#5a189a", "#7b2fbe", "#9d4edd",
        "#c77dff", "#e0aaff", "#240046", "#10002b"
    ],
    "🔆 Pastel Light": [
        "#ffadad", "#ffd6a5", "#fdffb6", "#caffbf",
        "#9bf6ff", "#a0c4ff", "#bdb2ff", "#ffc6ff"
    ],
    "✨ Neo Mint": [
        "#14b8a6", "#06b6d4", "#22c55e", "#a3e635",
        "#f59e0b", "#fb7185", "#818cf8", "#0f766e"
    ],
    "⚡ Tech Neon": [
        "#00d1ff", "#7c3aed", "#22c55e", "#f97316",
        "#eab308", "#ec4899", "#38bdf8", "#1d4ed8"
    ],
    "🏙️ Urban Slate": [
        "#0f172a", "#334155", "#475569", "#14b8a6",
        "#3b82f6", "#8b5cf6", "#f59e0b", "#f43f5e"
    ],
    "🌇 Sunset Pro": [
        "#f97316", "#fb7185", "#f59e0b", "#7c3aed",
        "#2563eb", "#14b8a6", "#e11d48", "#0f172a"
    ],
    "🌌 Aurora Glow": [
        "#22c55e", "#06b6d4", "#3b82f6", "#8b5cf6",
        "#ec4899", "#f43f5e", "#f59e0b", "#14b8a6"
    ],
    "💼 Luxe Indigo": [
        "#1e3a8a", "#4338ca", "#6366f1", "#0f766e",
        "#14b8a6", "#d97706", "#db2777", "#334155"
    ],
    "🍊 Tropical Punch": [
        "#f97316", "#f43f5e", "#22c55e", "#06b6d4",
        "#3b82f6", "#a855f7", "#eab308", "#14b8a6"
    ],
    "🎯 Executive Accent": [
        "#1d4ed8", "#0f766e", "#7c3aed", "#d97706",
        "#be123c", "#2563eb", "#059669", "#334155"
    ],
    # --- Dual-Axis High-Contrast Pairs (Slot 0 vs Slot 1 maximized for Y1/Y2) ---
    "⚡ Blue & Amber": [
        "#2563eb", "#f59e0b", "#0d9488", "#e11d48",
        "#7c3aed", "#22c55e", "#0284c7", "#f97316"
    ],
    "🌿 Indigo & Emerald": [
        "#4f46e5", "#10b981", "#f43f5e", "#f59e0b",
        "#06b6d4", "#a855f7", "#3b82f6", "#84cc16"
    ],
    "🪸 Teal & Coral": [
        "#0d9488", "#f43f5e", "#3b82f6", "#f59e0b",
        "#8b5cf6", "#22c55e", "#0ea5e9", "#ec4899"
    ],
    "🥇 Navy & Gold": [
        "#1e3a8a", "#eab308", "#0f766e", "#dc2626",
        "#6366f1", "#14b8a6", "#f97316", "#64748b"
    ],
    "🔥 Crimson & Cyan": [
        "#dc2626", "#06b6d4", "#f59e0b", "#4f46e5",
        "#16a34a", "#ec4899", "#0284c7", "#a855f7"
    ],
    "🍋 Violet & Lime": [
        "#7c3aed", "#84cc16", "#06b6d4", "#f43f5e",
        "#f59e0b", "#2563eb", "#14b8a6", "#ec4899"
    ],
    "🧡 Slate & Tangerine": [
        "#475569", "#f97316", "#0ea5e9", "#10b981",
        "#8b5cf6", "#e11d48", "#eab308", "#1e293b"
    ],
    "💎 Magenta & Sky": [
        "#db2777", "#38bdf8", "#22c55e", "#f59e0b",
        "#6366f1", "#14b8a6", "#ef4444", "#a855f7"
    ],
    "🌲 Forest & Rose": [
        "#15803d", "#fb7185", "#2563eb", "#eab308",
        "#0891b2", "#9333ea", "#f97316", "#334155"
    ],
    "🥉 Cobalt & Copper": [
        "#1d4ed8", "#ea580c", "#14b8a6", "#be123c",
        "#7c3aed", "#65a30d", "#0284c7", "#ca8a04"
    ],
    # --- Accessibility & Scientific Palettes (Colorblind-Safe) ---
    "♿ Okabe-Ito (Colorblind Safe)": [
        "#0072b2", "#e69f00", "#009e73", "#d55e00",
        "#cc79a7", "#56b4e9", "#f0e442", "#333333"
    ],
    "♿ Paul Tol Bright": [
        "#4477aa", "#ee6677", "#228833", "#ccbb44",
        "#66ccee", "#aa3377", "#bbbbbb", "#1e293b"
    ],
    "♿ Paul Tol Muted": [
        "#332288", "#88ccee", "#44aa99", "#117733",
        "#999933", "#ddcc77", "#cc6677", "#aa4499"
    ],
    "📊 Classic 10": [
        "#4e79a7", "#f28e2b", "#e15759", "#76b7b2",
        "#59a14f", "#edc948", "#b07aa1", "#ff9da7"
    ],
    "❄️ Nordic Ice": [
        "#0284c7", "#94a3b8", "#38bdf8", "#0f766e",
        "#6366f1", "#e2e8f0", "#0369a1", "#475569"
    ],
    # --- Executive, Semantic & Dark-Canvas Palettes ---
    "📈 Finance Growth & Risk": [
        "#16a34a", "#e11d48", "#2563eb", "#64748b",
        "#f59e0b", "#0d9488", "#7c3aed", "#0f172a"
    ],
    "🚦 Traffic Light (RAG)": [
        "#22c55e", "#f59e0b", "#ef4444", "#3b82f6",
        "#14b8a6", "#a855f7", "#64748b", "#0f172a"
    ],
    "🏛️ Corporate Neutral": [
        "#334155", "#0284c7", "#d97706", "#059669",
        "#64748b", "#4f46e5", "#b91c1c", "#0f172a"
    ],
    "🏜️ Warm Earth": [
        "#b45309", "#0f766e", "#9a3412", "#4d7c0f",
        "#d97706", "#57534e", "#a16207", "#1c1917"
    ],
    "🔮 Midnight Jewel": [
        "#818cf8", "#34d399", "#fb7185", "#fbbf24",
        "#22d3ee", "#c084fc", "#fb923c", "#a3e635"
    ],
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def chart_layout(height: int | None = None) -> dict:
    """Return legacy layout defaults for compatibility callers."""
    layout = dict(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(l=20, r=20, t=48, b=20),
        bargap=0.28,
        bargroupgap=0.1,
        xaxis=dict(showgrid=False, zeroline=False, showticklabels=True),
        yaxis=dict(showgrid=False, zeroline=False, showticklabels=True),
        hovermode="closest",
        hoverlabel=dict(
            bgcolor="rgba(18, 26, 45, 0.96)",
            bordercolor="rgba(133, 102, 252, 0.30)",
            font=dict(size=13, color="#f5f7ff", family="Inter, system-ui, sans-serif"),
            namelength=-1,
        ),
    )
    if height is not None:
        layout["height"] = int(height)
    return layout


def apply_hover_format(fig) -> None:
    """Compatibility no-op; ECharts hover formatters live in the adapter."""
    return None


def num_cols(df: pd.DataFrame) -> list:
    """Return the list of numeric column names in *df*. Pure; no session state."""
    if df is None:
        return []
    return df.select_dtypes(include="number").columns.tolist()


def cat_cols(df: pd.DataFrame) -> list:
    """Return the list of categorical (object) column names in *df*. Pure; no session state."""
    if df is None:
        return []
    return df.select_dtypes(include="object").columns.tolist()


def dt_cols(df: pd.DataFrame) -> list:
    """Return the list of datetime column names in *df*. Pure; no session state."""
    if df is None:
        return []
    return df.select_dtypes(include="datetime").columns.tolist()


def _fmt_num(value) -> str:
    """Format a numeric value with K/M/B suffixes and thousand separators."""
    try:
        v = float(value)
    except Exception:
        return str(value)
    if pd.isna(v):
        return "n/a"
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1_000_000_000: return f"{sign}{av / 1_000_000_000:.1f}B"
    if av >= 1_000_000:     return f"{sign}{av / 1_000_000:.1f}M"
    if av >= 1_000:         return f"{sign}{av / 1_000:.1f}K"
    if av == int(av):       return f"{int(v):,}"
    return f"{v:,.2f}"


def _fmt_pct(value) -> str:
    """Format a value as a signed percentage string."""
    try:
        return f"{float(value):+.1f}%"
    except Exception:
        return "n/a"


def _plural(count, singular: str, plural: str = None) -> str:
    """Return singular or plural form based on count."""
    return singular if int(count) == 1 else (plural or f"{singular}s")


def _fmt_label(value) -> str:
    """Format a value as a human-readable date/time label if possible."""
    try:
        ts = pd.to_datetime(value, errors="coerce")
        if pd.notna(ts):
            if ts.hour or ts.minute or ts.second:
                return ts.strftime("%d %b %Y %H:%M")
            return ts.strftime("%d %b %Y")
    except Exception as exc:
        logging.getLogger(__name__).debug("Suppressed error: %s", exc, exc_info=True)
        pass
    return str(value)


def _as_number_series(values) -> pd.Series:
    """Convert values to a numeric Series, coercing errors to NaN and dropping them."""
    return pd.to_numeric(pd.Series(values), errors="coerce").dropna()


def _as_list(values) -> list:
    """Convert any iterable to a list, returning an empty list on failure."""
    if values is None:
        return []
    try:
        return list(values)
    except Exception:
        return []


