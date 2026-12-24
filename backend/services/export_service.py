"""Headless dashboard assembly and ECharts HTML export service."""

from __future__ import annotations

import copy
import logging
from typing import Any, Optional


from services.chart_service import safe_filename

log = logging.getLogger(__name__)


# -- Export chart builder (headless, no session state) ----------------------

def _derive_chart_spec_from_tuple(chart) -> Optional[dict]:
    """Derive a ``chart_spec`` dict from an export chart tuple of any arity."""
    try:
        from modules.chartspec import chart_spec
        uid = chart[0]
        meta = chart[5] if len(chart) > 5 and isinstance(chart[5], dict) else {}
        fig = chart[2] if len(chart) > 2 and isinstance(chart[2], dict) else {}
        fig_recipe = fig.get("recipe") if isinstance(fig.get("recipe"), dict) else {}
        recipe = dict(fig_recipe)
        recipe.update({k: v for k, v in (meta or {}).items() if v is not None})
        recipe.setdefault("uid", uid)
        if not recipe.get("chart_type"):
            ct = (chart[4] if len(chart) > 4 and isinstance(chart[4], str) and chart[4]
                  else fig_recipe.get("chart_type") or fig.get("chart_type") or "")
            if ct:
                recipe["chart_type"] = ct
        return chart_spec(recipe)
    except Exception:
        log.debug("export spec derivation failed", exc_info=True)
        return None


def build_export_charts(
    charts: list,
    meta_map: Optional[dict] = None,
    notes: Optional[dict] = None,
    full_width: Optional[dict] = None,
    chart_themes: Optional[dict] = None,
) -> list:
    """Build (uid, title, fig, notes, chart_type, meta) tuples for export.

    Each input chart may be a 3-tuple ``(uid, title, fig)`` or a longer
    tuple that includes desc/chart_type/meta.

    Parameters
    ----------
    charts : list
        List of ``(uid, title, fig)`` tuples.
    meta_map : dict, optional
        Map of ``{uid: meta_dict}``.
    notes : dict, optional
        Map of ``{uid: note_text}``.
    full_width : dict, optional
        Map of ``{uid: bool}`` for full-width spans.
    chart_themes : dict, optional
        Map of ``{uid: preset_name}`` for non-destructive canvas theme sync.
    """
    meta_map = meta_map or {}
    notes = notes or {}
    full_width = full_width or {}
    chart_themes = chart_themes if isinstance(chart_themes, dict) else {}

    out = []
    for chart in charts:
        uid = chart[0]
        title = chart[1]
        fig = chart[2]
        preset_name = chart_themes.get(str(uid))
        if preset_name and isinstance(fig, dict):
            fig = apply_theme_to_chart_model(fig, str(preset_name))
        meta = dict(chart[5]) if len(chart) > 5 else dict(meta_map.get(uid, {}))
        if full_width.get(uid):
            meta["full_width"] = True
        desc = chart[3] if len(chart) > 3 else notes.get(uid, "")
        chart_type = chart[4] if len(chart) > 4 else ""
        out.append((uid, title, fig, desc, chart_type, meta))
    return out


# -- Theme builder (headless, no session state) -------------------------------

# Default export theme values (same as the dashboard's _EX_DEFAULTS)
EXPORT_DEFAULTS = {
    "ex_bg": "#0f0f10", "ex_card": "#1a1a1d", "ex_kpi": "#1a1a1d",
    "ex_accent": "#3d8ca8", "ex_border": "#34343a", "ex_text": "#e4e4e7",
    "ex_not_bg": "#1e1e22", "ex_not_bd": "#3d8ca8",
    "ex_density": "Comfortable", "ex_radius": 12, "ex_chart_h": 400,
    "ex_width": "Auto",
    # `ex_meta` shows/hides the live "Interactive: N / N rows" chip.
    #
    # Default off: live row-count debug chip is opt-in so it does not overlay
    # the top-right corner of exported dashboards while slicers still filter.
    #
    "ex_meta": False,
    # `ex_timestamp` owns
    # the report-timestamp CARD. They were the same switch, which meant the
    # timestamp card could never be a date.
    #
    # DEFAULT OFF (user request): the card overlapped the live banner in the
    # top-right corner and, because toggling it triggered a full document
    # regeneration, ticking the box reset every card on the canvas. It stays
    # available for anyone who wants it; it is just no longer forced on.
    "ex_timestamp": False,
    "ex_kpi_text_color": "#e4e4e7", "ex_kpi_val_size": 26,
    # KPI customisation. ``ex_kpi_val_color`` empty means "use the accent",
    # which is what every report looked like before these existed.
    "ex_kpi_val_color": "", "ex_kpi_label_size": 12,
    "ex_kpi_label_upper": True,
    "ex_kpi_pos_color": "", "ex_kpi_neg_color": "",
    # KPI layout: separate horizontal alignment for the value and the label,
    # the row gap between them (0 = line break only), and the card's inner
    # padding. Empty/0 here matches the pre-settings rendering as closely as
    # the old fixed 14px padding is reduced to a tidier 8px default.
    "ex_kpi_val_align": "left", "ex_kpi_label_align": "left",
    "ex_kpi_gap": 0, "ex_kpi_pad": 5,
    # Slicer theming (note 3: a slicer has its own design section). Empty
    # means "inherit the KPI chrome", which is what every slicer looked like
    # before these existed -- so a report without slicer colours is unchanged.
    "ex_slicer_bg": "", "ex_slicer_bd": "", "ex_slicer_text": "",
    "ex_slicer_accent": "",
    # Slicer typography (the "label & value font size/colour options" the
    # dashboard slicer section was missing). Empty colour = inherit the
    # existing slicer text colour, so a report that never set these is
    # pixel-identical to before. label = the slicer card title, value =
    # the option/list text inside the body.
    "ex_slicer_label_size": 13, "ex_slicer_label_color": "",
    "ex_slicer_value_size": 13, "ex_slicer_value_color": "",
    # Background image. The picker stores a DATA URI here (see
    # ``desktop.pages.dashboard_page._image_to_data_uri``) rather than a path,
    # so the saved HTML is self-contained and the same document renders on a
    # machine that has never seen the file the user chose.
    "ex_bg_image": "", "ex_bg_image_opacity": 35, "ex_bg_blend": "normal",
    # Per-kind card imagery. Each value is an embedded data URI so exports
    # travel without local paths. The legacy shared image remains readable for
    # sessions saved by earlier versions.
    "ex_chart_image": "", "ex_chart_image_opacity": 35,
    "ex_chart_blend": "normal",
    "ex_chart_image_fit": "cover", "ex_chart_image_position": "center",
    "ex_chart_image_overrides": {},
    "ex_chart_themes": {},
    "ex_theme_prev_items": {},
    "ex_kpi_image": "", "ex_kpi_image_opacity": 35,
    "ex_kpi_blend": "normal",
    "ex_kpi_image_fit": "cover", "ex_kpi_image_position": "center",
    "ex_title_image": "", "ex_title_image_opacity": 35,
    "ex_title_blend": "normal",
    "ex_title_image_fit": "stretch", "ex_title_image_position": "center",
    "ex_card_image": "", "ex_card_image_opacity": 35, "ex_card_blend": "normal",
    "ex_card_image_groups": "charts,kpi,title",
    "ex_title_font": "Inter", "ex_title_style": "Normal",
    "ex_title_size": 28, "ex_title_color": "#e4e4e7",
    # Title card layout, same model as the KPI: separate text alignment, a
    # line gap (0 = single line-height for multi-line titles), and the
    # card's inner padding.
    "ex_title_align": "center", "ex_title_gap": 0, "ex_title_pad": 8,
    "ex_title_bg_transparent": False,
    "ex_notes_font": "Inter", "ex_notes_style": "Italic",
    "ex_notes_size": 14, "ex_notes_color": "#e4e4e7",
    "ex_not_bg_opacity": 100,
    # Page tab button appearance & export placement (multi-page HTML export).
    "ex_tab_position": "top-left",
    "ex_tab_style": "pills",
    "ex_tab_font": "Inter",
    "ex_tab_font_style": "Bold",
    "ex_tab_size": 13,
    "ex_tab_text": "",
    "ex_tab_active_text": "#ffffff",
    "ex_tab_active_bg": "",
    "ex_tab_align": "center",
    "ex_tab_valign": "middle",
    "ex_tab_width": 0,
    "ex_tab_height": 0,
    "ex_tab_image": "",
    "ex_tab_image_opacity": 45,
}


# Light-mode export defaults. Same keys, light values: an UNSTYLED board must
# follow the app's theme (an always-dark board on a light app was the
# "permanent dark canvas" report, 2026-11-24). Only the colour/text keys differ;
# behaviour knobs are shared verbatim. Explicit user choices and quick-theme
# presets are stored, so they always win over these defaults.
EXPORT_DEFAULTS_LIGHT = {
    **EXPORT_DEFAULTS,
    "ex_bg": "#e6edf3", "ex_card": "#f8fafc", "ex_kpi": "#f8fafc",
    "ex_accent": "#2563eb", "ex_border": "#d4dde6", "ex_text": "#1e293b",
    "ex_not_bg": "#fffbeb", "ex_not_bd": "#f59e0b",
    "ex_kpi_text_color": "#1e293b",
    "ex_title_color": "#2563eb",
    "ex_notes_color": "#1e293b",
    "ex_tab_text": "#334155",
    "ex_tab_active_text": "#0f172a",
}


def export_defaults_for(mode: Optional[str] = None) -> dict:
    """Theme-appropriate export defaults (dark stays the historical look)."""
    try:
        if mode is None:
            from desktop.theme import current_mode
            mode = current_mode()
    except Exception:
        mode = "dark"
    return dict(EXPORT_DEFAULTS_LIGHT if str(mode or "").lower() == "light"
                else EXPORT_DEFAULTS)


_DENSITY = {
    "Compact": {"gap": 14, "padding": 20},
    "Comfortable": {"gap": 24, "padding": 32},
    "Spacious": {"gap": 34, "padding": 44},
}

_WIDTHS = {
    "Auto": "",
    "Narrow": "960px",
    "Wide": "1440px",
    "Full": "100%",
}


# -- Quick theme presets ----------------------------------------------------
# Ported from the old dashboard's ``_PRESETS`` (modules/pages/dashboard.py:1203),
# which the Qt rewrite dropped entirely -- the report could only be styled one
# colour-picker at a time. Every preset sets the SAME set of keys, so applying
# one is a straight merge over the current style rather than a partial look that
# leaves, say, the notes box on the previous theme's colour.
#
# Keys are the export style keys only. Anything the preset does not mention
# (density, radius, chart height, fonts) is deliberately left as the user has it:
# a colour theme should not silently reset the layout they arranged.
EXPORT_PRESETS: dict[str, dict[str, str]] = {
    "\u26a1 Midnight Pulse": {
        "ex_bg": "#08111f", "ex_card": "#101a35", "ex_kpi": "#0c1530",
        "ex_accent": "#7c3aed", "ex_border": "#31406e", "ex_text": "#f8fbff",
        "ex_not_bg": "#1b1736", "ex_not_bd": "#f472b6",
        "ex_title_color": "#8b5cf6", "ex_notes_color": "#f8fbff",
        "ex_kpi_text_color": "#f8fbff",
    },
    "\U0001f30a Electric Lagoon": {
        "ex_bg": "#061a24", "ex_card": "#0f2437", "ex_kpi": "#0b1f30",
        "ex_accent": "#38bdf8", "ex_border": "#0ea5e9", "ex_text": "#ecfeff",
        "ex_not_bg": "#102a43", "ex_not_bd": "#a855f7",
        "ex_title_color": "#38bdf8", "ex_notes_color": "#ecfeff",
        "ex_kpi_text_color": "#ecfeff",
    },
    "\U0001f496 Prism Pop": {
        "ex_bg": "#1b1030", "ex_card": "#251544", "ex_kpi": "#22113f",
        "ex_accent": "#ec4899", "ex_border": "#8b5cf6", "ex_text": "#fff7ff",
        "ex_not_bg": "#211638", "ex_not_bd": "#60a5fa",
        "ex_title_color": "#ec4899", "ex_notes_color": "#fff7ff",
        "ex_kpi_text_color": "#fff7ff",
    },
    "\u2600\ufe0f Solar Flare": {
        "ex_bg": "#20130a", "ex_card": "#322012", "ex_kpi": "#2f180f",
        "ex_accent": "#f97316", "ex_border": "#f59e0b", "ex_text": "#fff7ed",
        "ex_not_bg": "#2d1e0b", "ex_not_bd": "#fb7185",
        "ex_title_color": "#f97316", "ex_notes_color": "#fff7ed",
        "ex_kpi_text_color": "#fff7ed",
    },
    "\u2744\ufe0f Arctic Neon": {
        "ex_bg": "#07131f", "ex_card": "#0f2235", "ex_kpi": "#0b1b2d",
        "ex_accent": "#60a5fa", "ex_border": "#22d3ee", "ex_text": "#eff6ff",
        "ex_not_bg": "#14213d", "ex_not_bd": "#34d399",
        "ex_title_color": "#60a5fa", "ex_notes_color": "#eff6ff",
        "ex_kpi_text_color": "#eff6ff",
    },
    "\U0001f33f Forest Electric": {
        "ex_bg": "#071a12", "ex_card": "#0f281b", "ex_kpi": "#0b2217",
        "ex_accent": "#22c55e", "ex_border": "#34d399", "ex_text": "#effaf3",
        "ex_not_bg": "#182817", "ex_not_bd": "#f59e0b",
        "ex_title_color": "#22c55e", "ex_notes_color": "#effaf3",
        "ex_kpi_text_color": "#effaf3",
    },
    "\u2728 Aurora Bright": {
        "ex_bg": "#f7fbff", "ex_card": "#ffffff", "ex_kpi": "#eefcf8",
        "ex_accent": "#14b8a6", "ex_border": "#b7e4d3", "ex_text": "#0f172a",
        "ex_not_bg": "#fff7e6", "ex_not_bd": "#f59e0b",
        "ex_title_color": "#14b8a6", "ex_notes_color": "#0f172a",
        "ex_kpi_text_color": "#0f172a",
    },
    "\U0001f305 Sunset Bloom": {
        "ex_bg": "#fff7fb", "ex_card": "#ffffff", "ex_kpi": "#fff0f5",
        "ex_accent": "#ec4899", "ex_border": "#f6b3d4", "ex_text": "#3f1634",
        "ex_not_bg": "#fff6ea", "ex_not_bd": "#fb923c",
        "ex_title_color": "#ec4899", "ex_notes_color": "#3f1634",
        "ex_kpi_text_color": "#3f1634",
    },
    "\U0001f30a Ocean Breeze": {
        "ex_bg": "#f4fbff", "ex_card": "#ffffff", "ex_kpi": "#e6f5ff",
        "ex_accent": "#0369a1", "ex_border": "#9fd7f5", "ex_text": "#0c4a6e",
        "ex_not_bg": "#effcf8", "ex_not_bd": "#14b8a6",
        "ex_title_color": "#0284c7", "ex_notes_color": "#0c4a6e",
        "ex_kpi_text_color": "#0c4a6e",
    },
    "\U0001f34b Citrus Glow": {
        "ex_bg": "#fffdf3", "ex_card": "#ffffff", "ex_kpi": "#fff4cc",
        "ex_accent": "#f59e0b", "ex_border": "#f7d46b", "ex_text": "#713f12",
        "ex_not_bg": "#fff7e8", "ex_not_bd": "#ef4444",
        "ex_title_color": "#f59e0b", "ex_notes_color": "#713f12",
        "ex_kpi_text_color": "#713f12",
    },
    "\U0001f338 Blossom Pop": {
        "ex_bg": "#fff7fb", "ex_card": "#ffffff", "ex_kpi": "#ffeaf3",
        "ex_accent": "#db2777", "ex_border": "#f3b0cf", "ex_text": "#7a1f55",
        "ex_not_bg": "#f4f0ff", "ex_not_bd": "#8b5cf6",
        "ex_title_color": "#db2777", "ex_notes_color": "#7a1f55",
        "ex_kpi_text_color": "#7a1f55",
    },
    "\U0001fab4 Mint Fresh": {
        "ex_bg": "#f4fff7", "ex_card": "#ffffff", "ex_kpi": "#e3fcef",
        "ex_accent": "#16a34a", "ex_border": "#a7e6b8", "ex_text": "#14532d",
        "ex_not_bg": "#eefcf4", "ex_not_bd": "#10b981",
        "ex_title_color": "#16a34a", "ex_notes_color": "#14532d",
        "ex_kpi_text_color": "#14532d",
    },
    "\U0001fa99 Obsidian Gold": {
        "ex_bg": "#0f1115", "ex_card": "#181b22", "ex_kpi": "#14171d",
        "ex_accent": "#d4af37", "ex_border": "#3b3526", "ex_text": "#f7f3e8",
        "ex_not_bg": "#1e1a12", "ex_not_bd": "#d4af37",
        "ex_title_color": "#e5c158", "ex_notes_color": "#f7f3e8",
        "ex_kpi_text_color": "#f7f3e8",
    },
    "\u2615 Espresso Roast": {
        "ex_bg": "#1a1412", "ex_card": "#261e1a", "ex_kpi": "#211916",
        "ex_accent": "#d99b66", "ex_border": "#4a382e", "ex_text": "#f7eee7",
        "ex_not_bg": "#2b211c", "ex_not_bd": "#c9854f",
        "ex_title_color": "#e0a976", "ex_notes_color": "#f7eee7",
        "ex_kpi_text_color": "#f7eee7",
    },
    "\U0001f3d4\ufe0f Nordic Slate": {
        "ex_bg": "#131820", "ex_card": "#1d2530", "ex_kpi": "#18202a",
        "ex_accent": "#7da2ce", "ex_border": "#324052", "ex_text": "#eef3f8",
        "ex_not_bg": "#1a222d", "ex_not_bd": "#7da2ce",
        "ex_title_color": "#93b5dc", "ex_notes_color": "#eef3f8",
        "ex_kpi_text_color": "#eef3f8",
    },
    "\U0001f347 Velvet Plum": {
        "ex_bg": "#18121e", "ex_card": "#241b2d", "ex_kpi": "#1f1727",
        "ex_accent": "#c77dba", "ex_border": "#463457", "ex_text": "#f8eff7",
        "ex_not_bg": "#281d33", "ex_not_bd": "#c77dba",
        "ex_title_color": "#d692ca", "ex_notes_color": "#f8eff7",
        "ex_kpi_text_color": "#f8eff7",
    },
    "\U0001faa8 Jade Abyss": {
        "ex_bg": "#0d1b1a", "ex_card": "#142826", "ex_kpi": "#112220",
        "ex_accent": "#4fc3a1", "ex_border": "#244743", "ex_text": "#eafaf5",
        "ex_not_bg": "#122624", "ex_not_bd": "#4fc3a1",
        "ex_title_color": "#64d1b0", "ex_notes_color": "#eafaf5",
        "ex_kpi_text_color": "#eafaf5",
    },
    "\U0001f48e Crimson Ink": {
        "ex_bg": "#141214", "ex_card": "#1f1b1e", "ex_kpi": "#1a1719",
        "ex_accent": "#e05263", "ex_border": "#473035", "ex_text": "#faf0f2",
        "ex_not_bg": "#231a1d", "ex_not_bd": "#e05263",
        "ex_title_color": "#eb6a79", "ex_notes_color": "#faf0f2",
        "ex_kpi_text_color": "#faf0f2",
    },
    "\U0001f375 Matcha Latte": {
        "ex_bg": "#f6f7f2", "ex_card": "#ffffff", "ex_kpi": "#edf1e6",
        "ex_accent": "#5f7f4f", "ex_border": "#c9d4ba", "ex_text": "#25321f",
        "ex_not_bg": "#f0f4ea", "ex_not_bd": "#6f8f5f",
        "ex_title_color": "#4f6d41", "ex_notes_color": "#25321f",
        "ex_kpi_text_color": "#25321f",
    },
    "\U0001f3fa Terracotta Sand": {
        "ex_bg": "#fbf6f1", "ex_card": "#ffffff", "ex_kpi": "#f5ebe1",
        "ex_accent": "#c86d51", "ex_border": "#e4cbb8", "ex_text": "#3f2419",
        "ex_not_bg": "#f7eee5", "ex_not_bd": "#c86d51",
        "ex_title_color": "#b4593d", "ex_notes_color": "#3f2419",
        "ex_kpi_text_color": "#3f2419",
    },
    "\U0001f49c Lavender Mist": {
        "ex_bg": "#f6f4fa", "ex_card": "#ffffff", "ex_kpi": "#eeeaf7",
        "ex_accent": "#6f60d9", "ex_border": "#d2c8eb", "ex_text": "#2c234d",
        "ex_not_bg": "#f1edf9", "ex_not_bd": "#7c6ee6",
        "ex_title_color": "#5d4ec7", "ex_notes_color": "#2c234d",
        "ex_kpi_text_color": "#2c234d",
    },
    "\U0001f4f0 Paper & Ink": {
        "ex_bg": "#f5f5f2", "ex_card": "#ffffff", "ex_kpi": "#ebebea",
        "ex_accent": "#2b50aa", "ex_border": "#cfd1d6", "ex_text": "#181d27",
        "ex_not_bg": "#eff0ec", "ex_not_bd": "#2b50aa",
        "ex_title_color": "#234494", "ex_notes_color": "#181d27",
        "ex_kpi_text_color": "#181d27",
    },
    "\U0001f33f Coastal Sage": {
        "ex_bg": "#f2f6f5", "ex_card": "#ffffff", "ex_kpi": "#e6efed",
        "ex_accent": "#346e78", "ex_border": "#bfd2cf", "ex_text": "#1d3538",
        "ex_not_bg": "#e9f2f0", "ex_not_bd": "#3e7c87",
        "ex_title_color": "#2c616a", "ex_notes_color": "#1d3538",
        "ex_kpi_text_color": "#1d3538",
    },
    "\U0001f36f Honey Oat": {
        "ex_bg": "#fcf9f2", "ex_card": "#ffffff", "ex_kpi": "#f6efdf",
        "ex_accent": "#ad761f", "ex_border": "#e5d5b5", "ex_text": "#3f2e10",
        "ex_not_bg": "#f8f2e4", "ex_not_bd": "#c2882a",
        "ex_title_color": "#966416", "ex_notes_color": "#3f2e10",
        "ex_kpi_text_color": "#3f2e10",
    },
}

# The swatches the preset gallery paints, in the order they are shown.
PRESET_SWATCH_KEYS = ("ex_bg", "ex_card", "ex_accent", "ex_kpi")


# Curated full-dashboard theme profiles matched to each entry in EXPORT_PRESETS.
# Applied non-destructively to chart models (via apply_theme_to_chart_model),
# KPI cards, and slicer cards whenever a Quick Theme is clicked, while keeping
# Visual Lab's underlying manual chart colors untouched.
EXPORT_PRESET_THEMES: dict[str, dict[str, Any]] = {
    "\u26a1 Midnight Pulse": {
        "theme_mode": "dark", "text": "#f8fbff", "muted": "#b8c6e6",
        "grid": "rgba(148,163,218,0.16)", "accent": "#7c3aed",
        "series_palette": ["#8b5cf6", "#38bdf8", "#f472b6", "#34d399", "#fbbf24", "#a78bfa", "#22d3ee", "#fb7185"],
        "heatmap_colors": ["#1e1b4b", "#4c1d95", "#8b5cf6", "#f472b6", "#fde047"],
        "table_header_bg": "#2e1065", "table_even_bg": "#101a35", "table_odd_bg": "#162347",
        "table_text": "#f8fbff", "table_accent": "#8b5cf6",
        "kpi_pos": "#4ade80", "kpi_neg": "#fb7185",
        "slicer_bg": "#0c1530", "slicer_bd": "#31406e", "slicer_text": "#f8fbff", "slicer_accent": "#7c3aed",
        "tab_text": "#f8fbff", "tab_active_text": "#ffffff",
    },
    "\U0001f30a Electric Lagoon": {
        "theme_mode": "dark", "text": "#ecfeff", "muted": "#a5d8e8",
        "grid": "rgba(56,189,248,0.15)", "accent": "#38bdf8",
        "series_palette": ["#38bdf8", "#2dd4bf", "#a855f7", "#fbbf24", "#fb7185", "#0ea5e9", "#34d399", "#c084fc"],
        "heatmap_colors": ["#082f49", "#0369a1", "#0ea5e9", "#2dd4bf", "#fef08a"],
        "table_header_bg": "#0c4a6e", "table_even_bg": "#0f2437", "table_odd_bg": "#133049",
        "table_text": "#ecfeff", "table_accent": "#38bdf8",
        "kpi_pos": "#34d399", "kpi_neg": "#fb7185",
        "slicer_bg": "#0b1f30", "slicer_bd": "#0ea5e9", "slicer_text": "#ecfeff", "slicer_accent": "#38bdf8",
        "tab_text": "#ecfeff", "tab_active_text": "#061a24",
    },
    "\U0001f496 Prism Pop": {
        "theme_mode": "dark", "text": "#fff7ff", "muted": "#d8b4fe",
        "grid": "rgba(192,132,252,0.16)", "accent": "#ec4899",
        "series_palette": ["#ec4899", "#8b5cf6", "#60a5fa", "#34d399", "#facc15", "#fb7185", "#22d3ee", "#f97316"],
        "heatmap_colors": ["#2e1065", "#7e22ce", "#ec4899", "#fb7185", "#fef08a"],
        "table_header_bg": "#4a1d6e", "table_even_bg": "#251544", "table_odd_bg": "#301c58",
        "table_text": "#fff7ff", "table_accent": "#ec4899",
        "kpi_pos": "#4ade80", "kpi_neg": "#fca5a5",
        "slicer_bg": "#22113f", "slicer_bd": "#8b5cf6", "slicer_text": "#fff7ff", "slicer_accent": "#ec4899",
        "tab_text": "#fff7ff", "tab_active_text": "#0f172a",
    },
    "\u2600\ufe0f Solar Flare": {
        "theme_mode": "dark", "text": "#fff7ed", "muted": "#fed7aa",
        "grid": "rgba(251,146,60,0.16)", "accent": "#f97316",
        "series_palette": ["#f97316", "#f59e0b", "#fb7185", "#fde047", "#38bdf8", "#34d399", "#fb923c", "#f472b6"],
        "heatmap_colors": ["#431407", "#9a3412", "#ea580c", "#f59e0b", "#fef08a"],
        "table_header_bg": "#7c2d12", "table_even_bg": "#322012", "table_odd_bg": "#3f2917",
        "table_text": "#fff7ed", "table_accent": "#f97316",
        "kpi_pos": "#4ade80", "kpi_neg": "#fca5a5",
        "slicer_bg": "#2f180f", "slicer_bd": "#f59e0b", "slicer_text": "#fff7ed", "slicer_accent": "#f97316",
        "tab_text": "#fff7ed", "tab_active_text": "#20130a",
    },
    "\u2744\ufe0f Arctic Neon": {
        "theme_mode": "dark", "text": "#eff6ff", "muted": "#bfdbfe",
        "grid": "rgba(96,165,250,0.16)", "accent": "#60a5fa",
        "series_palette": ["#60a5fa", "#22d3ee", "#34d399", "#818cf8", "#f472b6", "#fbbf24", "#38bdf8", "#a78bfa"],
        "heatmap_colors": ["#0c2d48", "#1d4ed8", "#38bdf8", "#22d3ee", "#a7f3d0"],
        "table_header_bg": "#1e3a5f", "table_even_bg": "#0f2235", "table_odd_bg": "#152c44",
        "table_text": "#eff6ff", "table_accent": "#38bdf8",
        "kpi_pos": "#34d399", "kpi_neg": "#fb7185",
        "slicer_bg": "#0b1b2d", "slicer_bd": "#22d3ee", "slicer_text": "#eff6ff", "slicer_accent": "#60a5fa",
        "tab_text": "#eff6ff", "tab_active_text": "#07131f",
    },
    "\U0001f33f Forest Electric": {
        "theme_mode": "dark", "text": "#effaf3", "muted": "#bbf7d0",
        "grid": "rgba(52,211,153,0.15)", "accent": "#22c55e",
        "series_palette": ["#22c55e", "#34d399", "#f59e0b", "#38bdf8", "#a3e635", "#fb7185", "#2dd4bf", "#facc15"],
        "heatmap_colors": ["#052e16", "#166534", "#22c55e", "#a3e635", "#fef08a"],
        "table_header_bg": "#14532d", "table_even_bg": "#0f281b", "table_odd_bg": "#153625",
        "table_text": "#effaf3", "table_accent": "#22c55e",
        "kpi_pos": "#4ade80", "kpi_neg": "#fca5a5",
        "slicer_bg": "#0b2217", "slicer_bd": "#34d399", "slicer_text": "#effaf3", "slicer_accent": "#22c55e",
        "tab_text": "#effaf3", "tab_active_text": "#071a12",
    },
    "\u2728 Aurora Bright": {
        "theme_mode": "light", "text": "#0f172a", "muted": "#475569",
        "grid": "rgba(15,23,42,0.10)", "accent": "#0f766e",
        "series_palette": ["#0d9488", "#0284c7", "#6366f1", "#f59e0b", "#ec4899", "#10b981", "#8b5cf6", "#ef4444"],
        "heatmap_colors": ["#e6fffa", "#99f6e4", "#2dd4bf", "#0d9488", "#115e59"],
        "table_header_bg": "#0f766e", "table_even_bg": "#ffffff", "table_odd_bg": "#f0fdfa",
        "table_text": "#0f172a", "table_accent": "#0d9488",
        "kpi_pos": "#059669", "kpi_neg": "#dc2626",
        "slicer_bg": "#eefcf8", "slicer_bd": "#b7e4d3", "slicer_text": "#0f172a", "slicer_accent": "#0f766e",
        "tab_text": "#0f172a", "tab_active_text": "#ffffff",
    },
    "\U0001f305 Sunset Bloom": {
        "theme_mode": "light", "text": "#3f1634", "muted": "#7c3a67",
        "grid": "rgba(63,22,52,0.10)", "accent": "#ec4899",
        "series_palette": ["#db2777", "#f97316", "#8b5cf6", "#ec4899", "#f59e0b", "#0ea5e9", "#10b981", "#e11d48"],
        "heatmap_colors": ["#fff1f2", "#fbcfe8", "#f472b6", "#db2777", "#831843"],
        "table_header_bg": "#be185d", "table_even_bg": "#ffffff", "table_odd_bg": "#fff1f7",
        "table_text": "#3f1634", "table_accent": "#db2777",
        "kpi_pos": "#059669", "kpi_neg": "#dc2626",
        "slicer_bg": "#fff0f5", "slicer_bd": "#f6b3d4", "slicer_text": "#3f1634", "slicer_accent": "#ec4899",
        "tab_text": "#3f1634", "tab_active_text": "#0f172a",
    },
    "\U0001f30a Ocean Breeze": {
        "theme_mode": "light", "text": "#0c4a6e", "muted": "#3b6e8f",
        "grid": "rgba(12,74,110,0.10)", "accent": "#0369a1",
        "series_palette": ["#0284c7", "#0d9488", "#2563eb", "#06b6d4", "#6366f1", "#10b981", "#f59e0b", "#ec4899"],
        "heatmap_colors": ["#f0f9ff", "#bae6fd", "#38bdf8", "#0284c7", "#0c4a6e"],
        "table_header_bg": "#0369a1", "table_even_bg": "#ffffff", "table_odd_bg": "#f0f9ff",
        "table_text": "#0c4a6e", "table_accent": "#0284c7",
        "kpi_pos": "#059669", "kpi_neg": "#dc2626",
        "slicer_bg": "#e6f5ff", "slicer_bd": "#9fd7f5", "slicer_text": "#0c4a6e", "slicer_accent": "#0369a1",
        "tab_text": "#0c4a6e", "tab_active_text": "#ffffff",
    },
    "\U0001f34b Citrus Glow": {
        "theme_mode": "light", "text": "#713f12", "muted": "#92400e",
        "grid": "rgba(113,63,18,0.10)", "accent": "#b45309",
        "series_palette": ["#d97706", "#ea580c", "#65a30d", "#0284c7", "#dc2626", "#ca8a04", "#0d9488", "#9333ea"],
        "heatmap_colors": ["#fefce8", "#fde68a", "#fbbf24", "#d97706", "#78350f"],
        "table_header_bg": "#b45309", "table_even_bg": "#ffffff", "table_odd_bg": "#fffbeb",
        "table_text": "#713f12", "table_accent": "#d97706",
        "kpi_pos": "#047857", "kpi_neg": "#dc2626",
        "slicer_bg": "#fff4cc", "slicer_bd": "#f7d46b", "slicer_text": "#713f12", "slicer_accent": "#b45309",
        "tab_text": "#713f12", "tab_active_text": "#ffffff",
    },
    "\U0001f338 Blossom Pop": {
        "theme_mode": "light", "text": "#7a1f55", "muted": "#9d4176",
        "grid": "rgba(122,31,85,0.10)", "accent": "#db2777",
        "series_palette": ["#db2777", "#8b5cf6", "#ec4899", "#6366f1", "#f43f5e", "#0ea5e9", "#14b8a6", "#f59e0b"],
        "heatmap_colors": ["#fdf2f8", "#f9a8d4", "#ec4899", "#be185d", "#701a75"],
        "table_header_bg": "#9d174d", "table_even_bg": "#ffffff", "table_odd_bg": "#fdf2f8",
        "table_text": "#7a1f55", "table_accent": "#db2777",
        "kpi_pos": "#059669", "kpi_neg": "#dc2626",
        "slicer_bg": "#ffeaf3", "slicer_bd": "#f3b0cf", "slicer_text": "#7a1f55", "slicer_accent": "#db2777",
        "tab_text": "#7a1f55", "tab_active_text": "#ffffff",
    },
    "\U0001fab4 Mint Fresh": {
        "theme_mode": "light", "text": "#14532d", "muted": "#2f6f47",
        "grid": "rgba(20,83,45,0.10)", "accent": "#16a34a",
        "series_palette": ["#16a34a", "#0d9488", "#65a30d", "#0284c7", "#f59e0b", "#10b981", "#6366f1", "#ef4444"],
        "heatmap_colors": ["#f0fdf4", "#bbf7d0", "#4ade80", "#16a34a", "#14532d"],
        "table_header_bg": "#15803d", "table_even_bg": "#ffffff", "table_odd_bg": "#f0fdf4",
        "table_text": "#14532d", "table_accent": "#16a34a",
        "kpi_pos": "#15803d", "kpi_neg": "#dc2626",
        "slicer_bg": "#e3fcef", "slicer_bd": "#a7e6b8", "slicer_text": "#14532d", "slicer_accent": "#16a34a",
        "tab_text": "#14532d", "tab_active_text": "#0f172a",
    },
    "\U0001fa99 Obsidian Gold": {
        "theme_mode": "dark", "text": "#f7f3e8", "muted": "#c2b79b",
        "grid": "rgba(212,175,55,0.14)", "accent": "#d4af37",
        "series_palette": ["#d4af37", "#60a5fa", "#4ade80", "#f472b6", "#f59e0b", "#a78bfa", "#38bdf8", "#fb7185"],
        "heatmap_colors": ["#1c1917", "#422006", "#a16207", "#d4af37", "#fef08a"],
        "table_header_bg": "#292318", "table_even_bg": "#181b22", "table_odd_bg": "#1f232c",
        "table_text": "#f7f3e8", "table_accent": "#d4af37",
        "kpi_pos": "#4ade80", "kpi_neg": "#fb7185",
        "slicer_bg": "#14171d", "slicer_bd": "#3b3526", "slicer_text": "#f7f3e8", "slicer_accent": "#d4af37",
        "tab_text": "#f7f3e8", "tab_active_text": "#0f1115",
    },
    "\u2615 Espresso Roast": {
        "theme_mode": "dark", "text": "#f7eee7", "muted": "#cbb5a4",
        "grid": "rgba(217,155,102,0.14)", "accent": "#d99b66",
        "series_palette": ["#d99b66", "#84cc16", "#38bdf8", "#f472b6", "#fbbf24", "#c084fc", "#2dd4bf", "#fb7185"],
        "heatmap_colors": ["#261e1a", "#5c3d28", "#9a5b32", "#d99b66", "#fde68a"],
        "table_header_bg": "#3a2a22", "table_even_bg": "#261e1a", "table_odd_bg": "#2f2520",
        "table_text": "#f7eee7", "table_accent": "#d99b66",
        "kpi_pos": "#4ade80", "kpi_neg": "#fb7185",
        "slicer_bg": "#211916", "slicer_bd": "#4a382e", "slicer_text": "#f7eee7", "slicer_accent": "#d99b66",
        "tab_text": "#f7eee7", "tab_active_text": "#1a1412",
    },
    "\U0001f3d4\ufe0f Nordic Slate": {
        "theme_mode": "dark", "text": "#eef3f8", "muted": "#a9bacd",
        "grid": "rgba(125,162,206,0.15)", "accent": "#7da2ce",
        "series_palette": ["#7da2ce", "#5eead4", "#a78bfa", "#fbbf24", "#fb7185", "#38bdf8", "#86efac", "#f472b6"],
        "heatmap_colors": ["#131820", "#1e3a5f", "#3b6ea5", "#7da2ce", "#e0f2fe"],
        "table_header_bg": "#233041", "table_even_bg": "#1d2530", "table_odd_bg": "#242e3c",
        "table_text": "#eef3f8", "table_accent": "#7da2ce",
        "kpi_pos": "#4ade80", "kpi_neg": "#fb7185",
        "slicer_bg": "#18202a", "slicer_bd": "#324052", "slicer_text": "#eef3f8", "slicer_accent": "#7da2ce",
        "tab_text": "#eef3f8", "tab_active_text": "#131820",
    },
    "\U0001f347 Velvet Plum": {
        "theme_mode": "dark", "text": "#f8eff7", "muted": "#cdb0ca",
        "grid": "rgba(199,125,186,0.15)", "accent": "#c77dba",
        "series_palette": ["#c77dba", "#60a5fa", "#34d399", "#fbbf24", "#f472b6", "#a78bfa", "#22d3ee", "#fb7185"],
        "heatmap_colors": ["#18121e", "#4a2545", "#8f4485", "#c77dba", "#fce7f3"],
        "table_header_bg": "#382442", "table_even_bg": "#241b2d", "table_odd_bg": "#2d2238",
        "table_text": "#f8eff7", "table_accent": "#c77dba",
        "kpi_pos": "#4ade80", "kpi_neg": "#fda4af",
        "slicer_bg": "#1f1727", "slicer_bd": "#463457", "slicer_text": "#f8eff7", "slicer_accent": "#c77dba",
        "tab_text": "#f8eff7", "tab_active_text": "#18121e",
    },
    "\U0001faa8 Jade Abyss": {
        "theme_mode": "dark", "text": "#eafaf5", "muted": "#9dccc0",
        "grid": "rgba(79,195,161,0.14)", "accent": "#4fc3a1",
        "series_palette": ["#4fc3a1", "#38bdf8", "#fbbf24", "#a78bfa", "#fb7185", "#2dd4bf", "#86efac", "#f472b6"],
        "heatmap_colors": ["#0d1b1a", "#115e59", "#0f766e", "#4fc3a1", "#ccfbf1"],
        "table_header_bg": "#193a36", "table_even_bg": "#142826", "table_odd_bg": "#193330",
        "table_text": "#eafaf5", "table_accent": "#4fc3a1",
        "kpi_pos": "#4ade80", "kpi_neg": "#fb7185",
        "slicer_bg": "#112220", "slicer_bd": "#244743", "slicer_text": "#eafaf5", "slicer_accent": "#4fc3a1",
        "tab_text": "#eafaf5", "tab_active_text": "#0d1b1a",
    },
    "\U0001f48e Crimson Ink": {
        "theme_mode": "dark", "text": "#faf0f2", "muted": "#cfaeb4",
        "grid": "rgba(224,82,99,0.15)", "accent": "#e05263",
        "series_palette": ["#e05263", "#38bdf8", "#fbbf24", "#4ade80", "#a78bfa", "#fb7185", "#22d3ee", "#f97316"],
        "heatmap_colors": ["#1f1b1e", "#7f1d1d", "#be123c", "#e05263", "#ffe4e6"],
        "table_header_bg": "#3b1f25", "table_even_bg": "#1f1b1e", "table_odd_bg": "#282126",
        "table_text": "#faf0f2", "table_accent": "#e05263",
        "kpi_pos": "#4ade80", "kpi_neg": "#fda4af",
        "slicer_bg": "#1a1719", "slicer_bd": "#473035", "slicer_text": "#faf0f2", "slicer_accent": "#e05263",
        "tab_text": "#faf0f2", "tab_active_text": "#0f172a",
    },
    "\U0001f375 Matcha Latte": {
        "theme_mode": "light", "text": "#25321f", "muted": "#51634a",
        "grid": "rgba(37,50,31,0.10)", "accent": "#5f7f4f",
        "series_palette": ["#5f7f4f", "#3e7c87", "#c86d51", "#8c6bb1", "#d49a2a", "#4d7c0f", "#2563eb", "#dc2626"],
        "heatmap_colors": ["#f6f7f2", "#dce5cf", "#a6bd8c", "#5f7f4f", "#25321f"],
        "table_header_bg": "#4f6d41", "table_even_bg": "#ffffff", "table_odd_bg": "#f2f5ed",
        "table_text": "#25321f", "table_accent": "#5f7f4f",
        "kpi_pos": "#3f6212", "kpi_neg": "#b91c1c",
        "slicer_bg": "#edf1e6", "slicer_bd": "#c9d4ba", "slicer_text": "#25321f", "slicer_accent": "#5f7f4f",
        "tab_text": "#25321f", "tab_active_text": "#ffffff",
    },
    "\U0001f3fa Terracotta Sand": {
        "theme_mode": "light", "text": "#3f2419", "muted": "#754f3e",
        "grid": "rgba(63,36,25,0.10)", "accent": "#c86d51",
        "series_palette": ["#c86d51", "#3e7c87", "#c2882a", "#5f7f4f", "#6f60d9", "#d97706", "#2563eb", "#be123c"],
        "heatmap_colors": ["#fbf6f1", "#f0d6c7", "#df9d84", "#c86d51", "#5c2718"],
        "table_header_bg": "#9f4b32", "table_even_bg": "#ffffff", "table_odd_bg": "#f9f1ea",
        "table_text": "#3f2419", "table_accent": "#c86d51",
        "kpi_pos": "#15803d", "kpi_neg": "#b91c1c",
        "slicer_bg": "#f5ebe1", "slicer_bd": "#e4cbb8", "slicer_text": "#3f2419", "slicer_accent": "#c86d51",
        "tab_text": "#3f2419", "tab_active_text": "#0f172a",
    },
    "\U0001f49c Lavender Mist": {
        "theme_mode": "light", "text": "#2c234d", "muted": "#5d5285",
        "grid": "rgba(44,35,77,0.10)", "accent": "#6f60d9",
        "series_palette": ["#6f60d9", "#2563eb", "#0d9488", "#c86d51", "#d97706", "#c026d3", "#16a34a", "#dc2626"],
        "heatmap_colors": ["#f6f4fa", "#dfd9f5", "#a99be8", "#6f60d9", "#2c234d"],
        "table_header_bg": "#5344b8", "table_even_bg": "#ffffff", "table_odd_bg": "#f3f0fa",
        "table_text": "#2c234d", "table_accent": "#6f60d9",
        "kpi_pos": "#15803d", "kpi_neg": "#be123c",
        "slicer_bg": "#eeeaf7", "slicer_bd": "#d2c8eb", "slicer_text": "#2c234d", "slicer_accent": "#6f60d9",
        "tab_text": "#2c234d", "tab_active_text": "#ffffff",
    },
    "\U0001f4f0 Paper & Ink": {
        "theme_mode": "light", "text": "#181d27", "muted": "#4b5563",
        "grid": "rgba(24,29,39,0.10)", "accent": "#2b50aa",
        "series_palette": ["#2b50aa", "#334155", "#0f766e", "#b45309", "#be123c", "#6d28d9", "#0284c7", "#4d7c0f"],
        "heatmap_colors": ["#f5f5f2", "#d8e1f5", "#8ea7e0", "#2b50aa", "#111e3f"],
        "table_header_bg": "#1e3a8a", "table_even_bg": "#ffffff", "table_odd_bg": "#f4f4f1",
        "table_text": "#181d27", "table_accent": "#2b50aa",
        "kpi_pos": "#15803d", "kpi_neg": "#b91c1c",
        "slicer_bg": "#ebebea", "slicer_bd": "#cfd1d6", "slicer_text": "#181d27", "slicer_accent": "#2b50aa",
        "tab_text": "#181d27", "tab_active_text": "#ffffff",
    },
    "\U0001f33f Coastal Sage": {
        "theme_mode": "light", "text": "#1d3538", "muted": "#4a666a",
        "grid": "rgba(29,53,56,0.10)", "accent": "#346e78",
        "series_palette": ["#346e78", "#5f7f4f", "#c86d51", "#2b50aa", "#b45309", "#0d9488", "#7c3aed", "#be123c"],
        "heatmap_colors": ["#f2f6f5", "#cde0dd", "#7fb0ad", "#346e78", "#1d3538"],
        "table_header_bg": "#285860", "table_even_bg": "#ffffff", "table_odd_bg": "#edf3f2",
        "table_text": "#1d3538", "table_accent": "#346e78",
        "kpi_pos": "#15803d", "kpi_neg": "#b91c1c",
        "slicer_bg": "#e6efed", "slicer_bd": "#bfd2cf", "slicer_text": "#1d3538", "slicer_accent": "#346e78",
        "tab_text": "#1d3538", "tab_active_text": "#ffffff",
    },
    "\U0001f36f Honey Oat": {
        "theme_mode": "light", "text": "#3f2e10", "muted": "#6e5629",
        "grid": "rgba(63,46,16,0.10)", "accent": "#ad761f",
        "series_palette": ["#ad761f", "#3e7c87", "#c86d51", "#5f7f4f", "#6f60d9", "#d97706", "#2b50aa", "#b91c1c"],
        "heatmap_colors": ["#fcf9f2", "#f5e3ba", "#dfb55b", "#ad761f", "#4a3208"],
        "table_header_bg": "#8a5c14", "table_even_bg": "#ffffff", "table_odd_bg": "#f9f3e6",
        "table_text": "#3f2e10", "table_accent": "#ad761f",
        "kpi_pos": "#3f6212", "kpi_neg": "#b91c1c",
        "slicer_bg": "#f6efdf", "slicer_bd": "#e5d5b5", "slicer_text": "#3f2e10", "slicer_accent": "#ad761f",
        "tab_text": "#3f2e10", "tab_active_text": "#0f172a",
    },
}


def apply_theme_to_chart_model(model: dict, preset_name: str) -> dict:
    """Return a copy of *model* styled with *preset_name* without mutating the source."""
    profile = EXPORT_PRESET_THEMES.get(str(preset_name or ""))
    if not profile or not isinstance(model, dict):
        return model

    out = dict(model)
    disp = dict(model.get("display") or {})
    typo = dict(disp.get("typography") or {})
    labels = dict(disp.get("labels") or {})
    legend = dict(disp.get("legend") or {})
    tooltip = dict(disp.get("tooltip") or {})
    pal = list(profile["series_palette"])
    mode = str(profile["theme_mode"])
    text = str(profile["text"])
    muted = str(profile["muted"])
    accent = str(profile["accent"])

    typo.update({
        "header_color": text,
        "axis_tick_color": muted,
        "axis_title_color": text,
        "legend_color": text,
        "legend_item_color": text,
        "legend_title_color": text,
        "value_label_color": text,
        "tooltip_color": text,
        "donut_center_color": text,
    })
    labels["color"] = text
    legend["color"] = text
    legend["item_color"] = text
    legend["title_color"] = text
    tooltip["color"] = text

    disp.update({
        "theme_mode": mode,
        "map_theme": mode,
        "chart_background": "transparent",
        "text_color": text,
        "title_color": text,
        "grid_color": str(profile["grid"]),
        "palette": pal,
        "colors": pal,
        "heatmap_colors": list(profile["heatmap_colors"]),
        "colorbar_tick_color": muted,
        "colorbar_title_color": text,
        "gauge_value_color": accent,
        "gauge_target_color": pal[2] if len(pal) > 2 else accent,
        "typography": typo,
        "labels": labels,
        "legend": legend,
        "tooltip": tooltip,
        "table_header_color": str(profile["table_header_bg"]),
        "table_font_color": str(profile["table_text"]),
        "table_stripe_even_color": str(profile["table_even_bg"]),
        "table_stripe_odd_color": str(profile["table_odd_bg"]),
        "table_heat_color": str(profile["table_accent"]),
    })
    out["display"] = disp

    # Also copy recipe.typography so lytrize_adapter.js's Object.assign({},
    # display.typography, recipe.typography) does not override theme ink with
    # stale Visual Lab colours.
    if isinstance(model.get("recipe"), dict):
        recipe = dict(model["recipe"])
        r_typo = dict(recipe.get("typography") or {})
        r_typo.update({
            "header_color": text,
            "axis_tick_color": muted,
            "axis_title_color": text,
            "legend_color": text,
            "value_label_color": text,
            "tooltip_color": text,
            "donut_center_color": text,
        })
        recipe["typography"] = r_typo
        out["recipe"] = recipe

    # Tint series colours non-destructively (skip dashed trend overlays).
    data = model.get("data")
    if isinstance(data, dict) and isinstance(data.get("series"), list):
        new_data = dict(data)
        new_series = []
        color_idx = 0
        for s in data["series"]:
            if not isinstance(s, dict):
                new_series.append(s)
                continue
            s_copy = dict(s)
            is_trend = str(s_copy.get("role") or "").lower() == "trend" or str(s_copy.get("id") or "").lower().endswith("-trend")
            if not is_trend:
                style = dict(s_copy.get("style") or {})
                if s_copy.get("type") not in ("pie", "table", "heatmap"):
                    style["color"] = pal[color_idx % len(pal)]
                    s_copy["style"] = style
                color_idx += 1
            new_series.append(s_copy)
        new_data["series"] = new_series
        out["data"] = new_data

    return out


def apply_preset(state: dict, preset_name: str) -> dict:
    """Return *state* with *preset_name* merged over it.

    Unknown names return the state untouched rather than raising: a saved
    session can name a preset from a build that had one and this one does not,
    and losing the whole style because of a name would be a far worse outcome
    than keeping the colours the user can see.
    """
    preset = EXPORT_PRESETS.get(str(preset_name or ""))
    if not preset:
        return dict(state or {})
    out = dict(state or {})
    out.update(preset)
    profile = EXPORT_PRESET_THEMES.get(str(preset_name or ""))
    if profile:
        out["ex_kpi_val_color"] = str(profile["accent"])
        out["ex_kpi_pos_color"] = str(profile["kpi_pos"])
        out["ex_kpi_neg_color"] = str(profile["kpi_neg"])
        out["ex_slicer_bg"] = str(profile["slicer_bg"])
        out["ex_slicer_bd"] = str(profile["slicer_bd"])
        out["ex_slicer_text"] = str(profile["slicer_text"])
        out["ex_slicer_accent"] = str(profile["slicer_accent"])
        out["ex_slicer_label_color"] = str(profile["slicer_text"])
        out["ex_slicer_value_color"] = str(profile["slicer_text"])
        out["ex_tab_text"] = str(profile.get("tab_text") or profile["text"])
        out["ex_tab_active_text"] = str(profile.get("tab_active_text") or "#ffffff")
        out["ex_tab_active_bg"] = str(profile["accent"])
    return out



def build_export_theme(state: dict) -> dict:
    """Build the export theme dict from a state mapping.

    Parameters
    ----------
    state : dict
        Mapping of keys like ``ex_bg``, ``ex_card``, etc. Missing keys
        use defaults from ``EXPORT_DEFAULTS``.
    """
    def g(key: str, default: Any = None) -> Any:
        return state.get(key, default if default is not None else EXPORT_DEFAULTS[key])

    density = _DENSITY.get(g("ex_density"), {"gap": 24, "padding": 32})
    width = _WIDTHS.get(g("ex_width"), "")

    return {
        "bg_color":       g("ex_bg"),
        "card_bg":        g("ex_card"),
        "kpi_bg":         g("ex_kpi"),
        "accent_color":   g("ex_accent"),
        "card_border":    g("ex_border"),
        "text_color":     g("ex_text"),
        "notes_bg":       g("ex_not_bg"),
        "notes_bg_opacity": g("ex_not_bg_opacity"),
        "notes_border":   g("ex_not_bd"),
        "card_radius":    g("ex_radius"),
        "gap":            density["gap"],
        "body_padding":   density["padding"],
        "chart_height":   g("ex_chart_h"),
        "max_width":      width,
        "show_meta":      g("ex_meta"),
        "show_timestamp": g("ex_timestamp"),
        "kpi_text_color": g("ex_kpi_text_color"),
        "kpi_val_size":   g("ex_kpi_val_size"),
        "kpi_val_color":  g("ex_kpi_val_color"),
        "kpi_label_size": g("ex_kpi_label_size"),
        "kpi_label_upper": g("ex_kpi_label_upper"),
        "slicer_bg":      g("ex_slicer_bg"),
        "slicer_bd":      g("ex_slicer_bd"),
        "slicer_text":    g("ex_slicer_text"),
        "slicer_accent":  g("ex_slicer_accent"),
        "slicer_label_size": g("ex_slicer_label_size"),
        "slicer_label_color": g("ex_slicer_label_color"),
        "slicer_value_size": g("ex_slicer_value_size"),
        "slicer_value_color": g("ex_slicer_value_color"),
        "bg_image":       g("ex_bg_image"),
        "bg_image_opacity": g("ex_bg_image_opacity"),
        "bg_blend":       g("ex_bg_blend"),
        "card_image":       g("ex_card_image"),
        "card_image_opacity": g("ex_card_image_opacity"),
        "card_blend":       g("ex_card_blend"),
        "card_image_groups": g("ex_card_image_groups"),
        "card_images": {
            "charts": {"image": g("ex_chart_image"),
                       "opacity": g("ex_chart_image_opacity"),
                       "blend": g("ex_chart_blend"),
                       "fit": g("ex_chart_image_fit"),
                       "position": g("ex_chart_image_position")},
            "kpi": {"image": g("ex_kpi_image"),
                    "opacity": g("ex_kpi_image_opacity"),
                    "blend": g("ex_kpi_blend"),
                    "fit": g("ex_kpi_image_fit"),
                    "position": g("ex_kpi_image_position")},
            "title": {"image": g("ex_title_image"),
                      "opacity": g("ex_title_image_opacity"),
                      "blend": g("ex_title_blend"),
                      "fit": g("ex_title_image_fit"),
                      "position": g("ex_title_image_position")},
        },
        "title_font":     g("ex_title_font"),
        "title_style":    g("ex_title_style"),
        "title_size":     g("ex_title_size"),
        "title_color":    g("ex_title_color"),
        "title_gap":      g("ex_title_gap"),
        "title_pad":      g("ex_title_pad"),
        "title_bg_transparent": bool(g("ex_title_bg_transparent")),
        "notes_font":     g("ex_notes_font"),
        "notes_style":    g("ex_notes_style"),
        "notes_size":     g("ex_notes_size"),
        "notes_color":    g("ex_notes_color"),
    }




def _native_board(*, charts, kpis, slicers, slicer_values,
                  tile_geometry, kpi_geometry, slicer_geometry,
                  state, orientation, grid_cols_n, dash_title, geometry_mode,
                  story_cards=None, show_title: bool = True):
    """Build one page's semantic board.

    Exactly the assembly the old single-board path ran inline, extracted so a
    multi-page export can run it per page and produce one board per page. A
    one-page export is identical to calling it once and wrapping.
    """
    board_w, board_h = 1600.0, 900.0
    from modules.canvas_geometry import (
        TITLE_UID, GAP_PX, DEFAULT_H, MIN_W, DEFAULT_W, MIN_H, SLICER_MIN_H,
        KPI_DEFAULT_H, KPI_MIN_H, KPI_MIN_W, STORY_MIN_H, STORY_MIN_W,
        SLICER_DEFAULT_W, auto_place, canvas_height, clamp_all, ensure_title_band,
        from_grid, is_grid_shaped, title_band_height)
    from modules.board_model import make_board

    gap = GAP_PX

    def _num(value, default):
        try:
            f = float(value)
        except (TypeError, ValueError):
            return float(default)
        return f if f == f else float(default)  # NaN -> default

    # Free-canvas units: x/w as fractions of the board width, y/h in
    # logical pixels. Older captures may carry anything; everything is
    # coerced here and clamped once through clamp_all, so nothing invalid
    # ever reaches the document.
    def _placement(raw):
        raw = dict(raw or {})
        x = _num(raw.get("x"), 0.0)
        w = _num(raw.get("w"), DEFAULT_W)
        y = _num(raw.get("y"), 0.0)
        h = _num(raw.get("h"), DEFAULT_H)
        if abs(x) > 1.0 or abs(w) > 1.0:
            # stored as pixels rather than fractions: pull back into range
            x, w = x / board_w, w / board_w
        return {"x": x, "y": max(0.0, y), "w": w, "h": h}

    def _collect(source, prefix=None):
        out = {}
        for uid, geom in (source or {}).items():
            if not isinstance(geom, dict):
                continue
            g = _placement(geom)
            if g is None:
                continue
            out[str(prefix) + str(uid) if prefix is not None else str(uid)] = g
        return out

    tile_geom = _collect(tile_geometry)
    kpi_geom = _collect(kpi_geometry, "kpi-")
    slicer_geom = _collect(slicer_geometry, "slicer-")
    # Sessions saved before the free canvas hold grid cells, not free
    # units. Convert once here, exactly as the live canvas converts on
    # load, rather than dropping the board on the floor.
    if tile_geom and (geometry_mode == "grid"
                      or is_grid_shaped(tile_geom, grid_cols_n)):
        tile_geom = from_grid(tile_geom, cols=grid_cols_n)

    theme = dict(state or {})
    title_size = int((state or {}).get("ex_title_size", 28) or 28)
    band = title_band_height(title_size, True)
    merged = {}
    merged.update(tile_geom)
    merged.update(kpi_geom)
    merged.update(slicer_geom)
    # The title band: an existing saved one is kept exactly where the user
    # put it; a board without one shifts its cards down by one band, once.
    if show_title:
        merged, title_geom = ensure_title_band(merged, height=band, gap_px=gap)
    else:
        merged.pop(TITLE_UID, None)
        title_geom = None
    # Auto-place anything with no saved geometry yet: below whatever is
    # already placed, two across, never on top of the title band.
    slicer_uids = [f"slicer-{i}" for i in range(len(slicers or []))]
    kpi_uids = [f"kpi-{i}" for i in range(len(kpis or []))]
    chart_uids = [str(chart[0]) for chart in charts]
    merged = auto_place([u for u in slicer_uids if u not in merged],
                        existing=merged, gap_px=gap, w=SLICER_DEFAULT_W,
                        h=max(SLICER_MIN_H, 100.0),
                        floor_px=canvas_height(merged, gap))
    # A KPI starts at the KPI floor, not the chart floor: 120px of card around
    # ~55px of label + value is dead space above and below the number. `min_h`
    # MUST be passed as well as `h` -- auto_place defaults its floor to MIN_H
    # (120), which silently overrode `h` and is why the first attempt at this
    # fix changed nothing.
    merged = auto_place([u for u in kpi_uids if u not in merged],
                        existing=merged, gap_px=gap, h=KPI_DEFAULT_H,
                        min_h=KPI_MIN_H, min_w=KPI_MIN_W,
                        floor_px=canvas_height(merged, gap))
    merged = auto_place([u for u in chart_uids if u not in merged],
                        existing=merged, gap_px=gap, h=DEFAULT_H,
                        floor_px=canvas_height(merged, gap))
    story_uids = [str(c.get("uid")) for c in (story_cards or [])
                  if isinstance(c, dict) and c.get("uid")]
    merged = auto_place([u for u in story_uids if u not in merged],
                        existing=merged, gap_px=gap, w=0.48, h=180.0,
                        min_h=STORY_MIN_H, min_w=STORY_MIN_W,
                        floor_px=canvas_height(merged, gap))
    merged = clamp_all(merged)

    def final(uid):
        g = merged[uid]
        # fraction x/w -> board pixels for the board model
        return {"x": g["x"] * board_w, "y": g["y"],
                "w": g["w"] * board_w, "h": g["h"]}

    objects = []
    if show_title:
        objects.append({"id": TITLE_UID, "kind": "text",
                        "geometry": final(TITLE_UID),
                        "properties": {"text": dash_title, "role": "title",
                                       "font_size": title_size,
                                       "color": (state or {}).get("ex_title_color", "#6163df"),
                                       "visible": True}})
    for index, chart in enumerate(charts):
        uid, title, model = chart[:3]
        props = {"chart_model": model, "visible": True, "z_index": index + 1}
        chart_image_overrides = theme.get("ex_chart_image_overrides") or {}
        if isinstance(chart_image_overrides, dict):
            image_override = chart_image_overrides.get(str(uid))
            if isinstance(image_override, dict):
                props["card_image_override"] = image_override
        note = chart[3] if len(chart) > 3 else ""
        if note:
            props["notes"] = str(note)
        objects.append({"id": str(uid), "kind": "chart",
                        "geometry": final(str(uid)),
                        "properties": props})

    for index, kpi in enumerate(kpis or []):
        if not isinstance(kpi, dict):
            continue
        label = str(kpi.get("label", kpi.get("name", "KPI")))
        objects.append({"id": f"kpi-{index}", "kind": "kpi",
                        "geometry": final(f"kpi-{index}"),
                        "properties": {**kpi, "index": index, "label": label,
                                       "visible": True}})

    for index, slicer in enumerate(slicers or []):
        if not isinstance(slicer, dict):
            continue
        props = dict(slicer)
        props["index"] = index
        props["values"] = [str(value) for value in
                            (slicer_values or {}).get(str(index), [])]
        spec = props.get("spec") if isinstance(props.get("spec"), dict) else {}
        selected = props.get(
            "selected", props.get("value", spec.get("values", [])))
        props["selected"] = ([str(value) for value in selected]
                             if isinstance(selected, list) else
                             [str(selected)] if selected not in (None, "") else [])
        objects.append({"id": f"slicer-{index}", "kind": "slicer",
                        "geometry": final(f"slicer-{index}"),
                        "properties": props})

    for card in (story_cards or []):
        if not isinstance(card, dict) or not card.get("uid"):
            continue
        cid = str(card["uid"])
        if cid not in merged:
            continue
        objects.append({"id": cid, "kind": "story",
                        "geometry": final(cid),
                        "properties": dict(card)})

    board_h = max([900.0] + [obj["geometry"]["y"] + obj["geometry"]["h"]
                             for obj in objects]) + 32.0
    board = make_board(objects,
        style={"background": theme.get("ex_bg", "#121a2e"),
               "card": theme.get("ex_card", "#1b2245"),
               "border": theme.get("ex_border", "#2c3564"),
               "text": theme.get("ex_text", "#f5f7ff"),
               "accent": theme.get("ex_accent", "#6163df"),
               "card_image": theme.get("ex_card_image", ""),
               "card_image_opacity": theme.get("ex_card_image_opacity", 35),
               "card_image_groups": theme.get("ex_card_image_groups", "charts,kpi,title"),
               # Dashboard style state uses one explicit family of keys
               # per card type. The HTML board model uses a compact
               # ``card_images`` mapping. Passing only an unrelated
               # legacy ``card_images`` key here silently dropped every
               # newly selected card image on first render and restore.
               "card_images": {
                   "charts": {
                       "image": theme.get("ex_chart_image", ""),
                       "opacity": theme.get("ex_chart_image_opacity", 35),
                       "blend": theme.get("ex_chart_blend", "normal"),
                       "fit": theme.get("ex_chart_image_fit", "cover"),
                       "position": theme.get("ex_chart_image_position", "center"),
                   },
                   "kpi": {
                       "image": theme.get("ex_kpi_image", ""),
                       "opacity": theme.get("ex_kpi_image_opacity", 35),
                       "blend": theme.get("ex_kpi_blend", "normal"),
                       "fit": theme.get("ex_kpi_image_fit", "cover"),
                       "position": theme.get("ex_kpi_image_position", "center"),
                   },
                   "title": {
                       "image": theme.get("ex_title_image", ""),
                       "opacity": theme.get("ex_title_image_opacity", 35),
                       "blend": theme.get("ex_title_blend", "normal"),
                       "fit": theme.get("ex_title_image_fit", "stretch"),
                       "position": theme.get("ex_title_image_position", "center"),
                   },
               },
               "title_bg_transparent": bool(theme.get("ex_title_bg_transparent", False)),
               "title_gap": int(theme.get("ex_title_gap", 0) or 0),
               "title_pad": int(theme.get("ex_title_pad", 8) if theme.get("ex_title_pad") is not None else 8),
               "card_blend": theme.get("ex_card_blend", "normal")},
        background={"color": theme.get("ex_bg", "#121a2e"),
                    "image_data_uri": theme.get("ex_bg_image") or ""},
        metadata={"width": board_w, "height": board_h,
                  "title": dash_title, "orientation": orientation})
    return board


def _paged_report(*, pages, state, orientation, dash_title, grid_cols_n,
                  extra_css, report_payload, report_specs, geometry_mode,
                  timestamp=None, file_title: Optional[str] = None):
    """Assemble the multi-page (tabbed) report as one document.

    ``pages`` is the snapshot payload built by the dashboard::

        [{"id": pid, "name": display,
          "charts": [...export tuples for this page...],
          "kpis": [...page-local KPI dicts...],
          "slicers": [...effective slicers: globals + page-locals...],
          "slicer_values": {"<local index>": [str, ...]},
          "tile_geometry": {...}, "kpi_geometry": {...},
          "slicer_geometry": {...}}, ...]

    Page-local slicer uids are rewritten to ``<pid>:<uid>`` here so the
    selection, the option refresh and the delta painting never conflate the
    two copies of, say, "slicer-0" that two pages legitimately carry. Global
    slicers (no ``page`` or ``page == "__global__"``) keep their bare uid --
    they are one shared control rendered on every page, and the export's tab
    bootstrap keeps the copies visually in step.

    KPI meta entries get compound ``<pid>:<local index>`` ``index`` values to
    match the ``data-ly-kpi`` attributes the tiles emit, plus ``page`` so the
    in-browser engine scopes the recompute to the page's own filters.
    """
    safe_file = safe_filename(file_title or (dash_title if str(dash_title or "").strip() else "Lytrize Report"))

    report_kpis = []
    slicers_meta = []
    seen_slicer_uids = set()
    report_pages = {}
    page_doms = []
    for index, spec in enumerate(pages):
        pid = str(spec.get("id") or f"page{index + 1}")
        page_charts = list(spec.get("charts") or [])
        page_kpis = [dict(k) for k in (spec.get("kpis") or [])
                     if isinstance(k, dict)]
        eff_slicers = []
        for raw in spec.get("slicers") or []:
            if not isinstance(raw, dict):
                continue
            s = dict(raw)
            page = str(s.get("page") or "").strip()
            if page in ("", "__global__"):
                s["page"] = "__global__"
            else:
                s["page"] = page
                s["uid"] = f"{pid}:{s.get('uid') or ('slicer-' + str(len(eff_slicers)))}"
            eff_slicers.append(s)

        for chart in page_charts:
            if chart:
                report_pages[str(chart[0])] = pid
        for i, kpi in enumerate(page_kpis):
            meta = dict(kpi)
            meta["index"] = f"{pid}:{i}"
            meta["page"] = pid
            report_kpis.append(meta)
        for s in eff_slicers:
            uid = str(s.get("uid") or "")
            if uid and uid not in seen_slicer_uids:
                seen_slicer_uids.add(uid)
                slicers_meta.append(s)

        raw_pname = spec.get("name")
        pname = str(raw_pname) if (raw_pname is not None and str(raw_pname) != "") else pid
        page_doms.append({"id": pid, "name": pname,
                          "_show_title": bool(spec.get("show_title", True)),
                          "_theme": dict(spec.get("theme") or {}) if isinstance(spec.get("theme"), dict) else {},
                          "_charts": page_charts, "_kpis": page_kpis,
                          "_slicers": eff_slicers,
                          "_cards": [dict(c) for c in (spec.get("cards") or []) if isinstance(c, dict)],
                          "_slicer_values": spec.get("slicer_values") or {},
                          "_tile": spec.get("tile_geometry") or {},
                          "_kpi_geom": spec.get("kpi_geometry") or {},
                          "_slicer_geom": spec.get("slicer_geometry") or {}})

    from modules.echarts_export import board_to_html

    per_page = []
    for dom in page_doms:
        page_state_dict = dict(state or {})
        if dom["_theme"]:
            page_state_dict.update(dom["_theme"])
        board = _native_board(
            charts=dom["_charts"], kpis=dom["_kpis"],
            slicers=dom["_slicers"],
            slicer_values=dom["_slicer_values"],
            tile_geometry=dom["_tile"], kpi_geometry=dom["_kpi_geom"],
            slicer_geometry=dom["_slicer_geom"],
            state=page_state_dict, orientation=orientation, grid_cols_n=grid_cols_n,
            dash_title=dash_title, geometry_mode=geometry_mode,
            story_cards=dom["_cards"],
            show_title=dom["_show_title"])
        per_page.append({"id": dom["id"], "name": dom["name"],
                         "document": board,
                         "theme": dom["_theme"],
                         # The timestamp is report-wide, so every page carries
                         # its own copy of the card (same uid: geometry is
                         # per-page, so each page remembers its own position).
                         "timestamp": dict(timestamp) if timestamp else None})

    html = board_to_html(
        None, editor=False, grid_cols_n=grid_cols_n,
        extra_css=extra_css,
        report_payload=report_payload,
        report_slicers=slicers_meta,
        report_kpis=report_kpis,
        report_specs=report_specs or {},
        report_style=dict(state or {}),
        report_pages=report_pages,
        pages=per_page)
    return html, safe_file


def build_export_report(
    charts,
    session_name: str,
    state: dict,
    *,
    orientation: str = "portrait",
    kpis: Optional[list] = None,
    dashboard_title: str = "",
    grid_cols_n: int = 2,
    tile_geometry: Optional[dict] = None,
    kpi_geometry: Optional[dict] = None,
    slicers: Optional[list] = None,
    slicer_geometry: Optional[dict] = None,
    slicer_values: Optional[dict] = None,
    geometry_mode: str = "free",
    extra_css: str = "",
    editor: bool = False,
    report_specs: Optional[dict] = None,
    report_payload: Optional[dict] = None,
    pages: Optional[list] = None,
    timestamp: Optional[dict] = None,
    defer_payload: bool = False,
    story_cards: Optional[list] = None,
    show_title: bool = True,
) -> tuple[str, str]:
    """Generate an export-ready HTML report and a safe file name.

    Parameters
    ----------
    charts : list
        List of ``(uid, title, ChartModel)`` tuples.
    session_name : str
        Session name used as the report title fallback.
    state : dict
        Mapping of export theme settings (``ex_bg``, ``ex_density``, etc.).
    orientation : str
        ``"portrait"`` or ``"landscape"``.
    kpis : list, optional
        KPI dicts.
    dashboard_title : str, optional
        Override title.
    grid_cols_n : int
        Number of grid columns.
    tile_geometry : dict, optional
        Free-form dashboard arrangement, ``{uid: {x, y, w, h}}`` with ``x``/``w``
        as fractions of the canvas width and ``y``/``h`` in pixels, as held by
        the live canvas. Pass it so the exported HTML reproduces the board the
        user arranged.
    kpi_geometry : dict, optional
        The same, for the KPI cards: ``{index: {x, y, w, h}}``.
    slicers : list, optional
        Slicer definitions (see ``services.slicer_service``). Rendered as
        cards on the board exactly like KPIs.
    slicer_geometry : dict, optional
        Placement for those cards, keyed by BARE index (``{"0": {...}}``) --
        the same spelling ``kpi_geometry`` uses. ``generate_html_report``
        namespaces them internally as it merges them into the board's map, so
        handing it ``"slicer:0"`` here would make both of its lookups miss and
        the stored placement would be silently discarded.
    slicer_values : dict, optional
        ``{index: [values]}`` -- the candidate values each list/dropdown slicer
        offers. Computed by the caller from the dataset rather than here: the
        export path is deliberately headless and receives no DataFrame.
    geometry_mode : str
        ``"free"`` (default) for the absolutely-positioned canvas the app edits
        in; ``"grid"`` for the older cell-based placement, used only to render a
        session saved before the free canvas existed.
    extra_css : str
        Extra CSS injected before ``</style>``. The canvas uses it to offer the
        app's bundled fonts to Chromium, which cannot see Qt's font database.
    editor : bool
        Append the in-app drag/resize/notes overlay. Off for the saved file.
    report_specs : dict, optional
        ``{uid: spec}`` from ``modules.chartspec.chart_spec`` -- one JSON spec
        per chart, so the in-browser engine knows each chart's columns and
        aggregation. When omitted and the chart tuples carry meta (6-tuples),
        ``generate_html_report`` derives them itself.
    report_payload : dict, optional
        The FULL column-pruned dataset from ``modules.report_data`` (no row cap),
        embedded as ``lytrize-data`` JSON alongside the slicers. Slicers then
        filter charts and recompute KPIs fully offline via LytrizeLiveFilter.
        Omitted (or empty) means a static file: snapshots render, slicers do not.

    Returns
    -------
    (html, safe_file_name)
    """
    raw_title = str(dashboard_title) if dashboard_title is not None else ""
    if raw_title == "":
        dash_title = session_name
        file_title = session_name
    elif raw_title.strip() == "":
        # Intentional blank-space title (e.g. " "): render empty text on the
        # title card so it works as a pure image/banner card, while keeping a
        # clean filename from session_name.
        dash_title = raw_title
        file_title = session_name
    else:
        dash_title = raw_title
        file_title = raw_title
    safe_file = safe_filename(file_title)

    # New dashboards are exported from the same semantic models shown by the
    # desktop ECharts canvas. This avoids rebuilding Plotly figures just to
    # serialize a report and keeps charts, KPIs and slicers in one document.
    native = all(isinstance(chart[2], dict)
                 and chart[2].get("schema_version") == 1
                 and chart[2].get("kind") == "chart" for chart in charts)
    if native:
        from modules.board_model import make_board
        from modules.echarts_export import board_to_html

        # The QWebEngine dashboard preview and the exported HTML both use the
        # same family selections. Embed only the selected font families so the
        # portable file stays small and does not depend on repo-local paths.
        families = {"Inter"}
        for chart in charts:
            model = chart[2]
            typo = ((model.get("recipe") or {}).get("typography") or {})
            for key in ("family", "header_family"):
                if typo.get(key):
                    families.add(str(typo[key]))
        for key in ("ex_title_font", "ex_notes_font", "ex_kpi_font", "ex_tab_font"):
            if (state or {}).get(key):
                families.add(str(state[key]))
        # A per-card family lives on the card's own style, so the document has
        # to embed it too -- otherwise the export silently falls back to the
        # default typeface and the card no longer matches the canvas.
        for kpi in (kpis or []):
            ov = (kpi or {}).get("style") if isinstance((kpi or {}).get("style"), dict) else {}
            if ov.get("font_family"):
                families.add(str(ov["font_family"]))
        caller_css = extra_css or ""
        if not editor:
            for _fk in ("ex_tab_font", "ex_kpi_font", "ex_title_font", "ex_notes_font"):
                if (state or {}).get(_fk):
                    families.add(str(state[_fk]))
            try:
                from font_bundle import font_face_css
                extra_css = caller_css + font_face_css(embed=True, families=families)
            except Exception:
                log.debug("selected chart fonts could not be embedded", exc_info=True)
                extra_css = caller_css
        else:
            extra_css = caller_css

        if pages:
            return _paged_report(
                pages=pages, state=state, orientation=orientation,
                dash_title=dash_title, grid_cols_n=grid_cols_n,
                extra_css=extra_css, report_payload=report_payload,
                report_specs=report_specs, geometry_mode=geometry_mode,
                timestamp=timestamp, file_title=file_title)

        board = _native_board(
            charts=charts, kpis=kpis, slicers=slicers,
            slicer_values=slicer_values, tile_geometry=tile_geometry,
            kpi_geometry=kpi_geometry, slicer_geometry=slicer_geometry,
            state=state, orientation=orientation, grid_cols_n=grid_cols_n,
            dash_title=dash_title, geometry_mode=geometry_mode,
            story_cards=story_cards, show_title=show_title)
        specs = dict(report_specs or {})
        if not specs:
            try:
                from modules.chartspec import chart_spec
                for chart in charts:
                    uid = chart[0]
                    meta = chart[5] if len(chart) > 5 else {}
                    recipe = dict(meta or {})
                    recipe.setdefault('uid', uid)
                    specs[str(uid)] = chart_spec(recipe)
            except Exception:
                log.debug("export specs not derived", exc_info=True)
        kpi_defs = list(kpis or [])
        slicer_defs = [dict(s) for s in (slicers or []) if isinstance(s, dict)]
        for pos, s in enumerate(slicer_defs):
            s.setdefault('index', pos)
            if not s.get('uid'):
                s['uid'] = 'slicer-' + str(pos)
        # report_style carries the RAW ex_* state, not the compact theme
        # dict: board_to_html uses it exclusively to build the initial
        # __lytrizeApplyDashboardStyle() call that applies appearance settings
        # (KPI value/label size and colour, card radius, slicer typography,
        # title font...) when the document loads. The compact theme has none
        # of those keys, so passing it made every full rebuild silently reset
        # those settings to the selector defaults -- which is why "Value size"
        # and "Value color" looked like dead options.
        # EMBED THE FONTS THIS DOCUMENT ASKS FOR -- but only for the saved
        # file. A per-card family is useless in an offline export if the reader
        # does not have that typeface installed, and the whole promise of the
        # file is that it looks the same anywhere. The live editor canvas is
        # deliberately excluded: it is setHtml()'d into the preview, which
        # fails outright above ~2 MB, and it can reach the app's fonts anyway.
        return board_to_html(board, editor=editor,
                             grid_cols_n=grid_cols_n,
                             extra_css=extra_css,
                             report_payload=report_payload,
                             report_slicers=slicer_defs,
                             report_kpis=kpi_defs,
                             report_specs=specs,
                             report_style=dict(state or {}),
                             timestamp=dict(timestamp) if timestamp else None,
                             # Live canvas only: build the board without the
                             # payload so the first card paints in 0.31 s
                             # instead of 2.0 s; the canvas hands the rows to
                             # window.__lytrizeAttachPayload once the document
                             # is up. Saved exports keep False and stay
                             # self-contained.
                             defer_payload=bool(defer_payload)), safe_file

    raise ValueError("Dashboard export requires ECharts ChartModels")


def generate_html_report(charts, session_name: str, state: Optional[dict] = None,
                         **kwargs) -> str:
    """Compatibility API that exports only native ECharts dashboard models."""
    html, _safe_name = build_export_report(
        charts, session_name, state or {}, **kwargs)
    return html
