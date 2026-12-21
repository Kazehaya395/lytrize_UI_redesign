"""backend/chart_display.py -- ECharts-native Layout + Typography applier.

Replaces the Plotly-specific layout/typography logic with ECharts-native
equivalents. All styling is expressed through the ChartModel ``display``
dict, which the ECharts JavaScript adapter (``lytrize_adapter.js``) reads
at render time.

Public API is intentionally kept compatible with the old Plotly module so
existing callers (analysis settings widgets, theme, tests) continue to work.
"""
from __future__ import annotations

import re
import sys

import logging
from typing import Iterable, Optional

log = logging.getLogger(__name__)

FONT_STACKS = {"Inter": "Inter, system-ui, sans-serif", "Arial": "Arial, Helvetica, sans-serif", "Georgia": "Georgia, serif"}
FONT_FAMILIES = ["Inter", "Arial", "Georgia", "Times New Roman", "Verdana", "Courier New"]
FONT_STYLES = ["Normal", "Bold", "Italic", "Bold Italic", "Underline"]
LABEL_POSITIONS = ["outside", "inside", "auto"]
BAR_MODES = ["group", "stack", "relative", "overlay"]
LEGEND_POSITIONS = ["Top Right", "Top Left", "Top Center", "Bottom Right", "Bottom Left", "Bottom Center", "Left", "Right"]
LEGEND_ORIENTATIONS = ["Auto", "Vertical", "Horizontal"]
LEGEND_ORDERS = ["Normal", "Reversed"]
COLORBAR_POSITIONS = ["Right", "Left", "Top", "Bottom"]

# The curated universe the picker may offer beyond the bundled files: the
# bundled families are always offered (the app itself ships them); on top of
# that, fontconfig-visible families from this list may appear on machines
# that happen to have them. Bundled families that ship under 8.3 file names
# are spelled with their real family name here.
_FONT_CHOICES = [
    ("Inter", "sans-serif"), ("Source Sans 3", "sans-serif"),
    ("Open Sans", "sans-serif"), ("Roboto", "sans-serif"),
    ("Noto Sans", "sans-serif"), ("DejaVu Sans", "sans-serif"),
    ("Lato", "sans-serif"), ("Ubuntu", "sans-serif"),
    ("Arial", "sans-serif"), ("Calibri", "sans-serif"),
    ("Verdana", "sans-serif"), ("Oswald", "sans-serif"),
    ("Barlow Condensed", "sans-serif"),
    ("Noto Serif", "serif"), ("DejaVu Serif", "serif"),
    ("EB Garamond", "serif"), ("Georgia", "serif"),
    ("Times New Roman", "serif"), ("Caladea", "serif"), ("Carlito", "sans-serif"),
    ("Fira Code", "monospace"), ("DejaVu Sans Mono", "monospace"),
    ("JetBrains Mono", "monospace"), ("Liberation Mono", "monospace"),
    ("Courier New", "monospace"), ("Comic Sans MS", "cursive"),
    ("Impact", "sans-serif"), ("Trebuchet MS", "sans-serif"),
    ("Helvetica", "sans-serif"), ("Palatino Linotype", "serif"),
    ("Candara", "sans-serif"), ("Corbel", "sans-serif"),
    ("Constantia", "serif"), ("Lucida Console", "monospace"),
    ("Consolas", "monospace"), ("Sora", "sans-serif"),
    ("Cambria", "serif"), ("Tahoma", "sans-serif"),
    ("Andale Mono", "monospace"), ("Arial Black", "sans-serif"),
]
_FONT_FALLBACKS = [
    ("Liberation Sans", "sans-serif"), ("DejaVu Sans", "sans-serif"),
    ("Liberation Serif", "serif"), ("DejaVu Serif", "serif"),
    ("Liberation Mono", "monospace"), ("DejaVu Sans Mono", "monospace"),
]

_installed_families_cache: Optional[set] = None

# Non-text symbol/dingbat/emoji faces excluded from text font pickers
_PICKER_SYMBOL_EXCLUDES = {
    "webdings", "wingdings", "wingdings 2", "wingdings 3", "symbol",
    "marlett", "mt extra", "ms outlook", "ms reference specialty",
    "noto emoji", "noto color emoji", "segoe ui emoji", "segoe ui symbol",
    "segoe mdl2 assets", "segoe fluent icons", "hololens mdl2 assets",
    "opensymbol", "standard symbols ps", "d050000l", "dingbats",
}


def invalidate_font_cache() -> None:
    """Clear the cached installed-font set (call after registering new fonts)."""
    global _installed_families_cache
    _installed_families_cache = None


def _windows_registry_font_families() -> set:
    """Fallback Windows font family discovery from HKLM/HKCU Fonts registry keys."""
    found: set = set()
    if sys.platform != "win32":
        return found
    try:
        import winreg
        subkey = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    idx = 0
                    while True:
                        try:
                            val_name, _val_data, _val_type = winreg.EnumValue(key, idx)
                        except OSError:
                            break
                        idx += 1
                        cleaned = re.sub(r"\s*\((?:TrueType|OpenType|All res)\)\s*$", "", str(val_name or ""), flags=re.I).strip()
                        cleaned = re.sub(r"\s+(?:Regular|Bold|Italic|Bold Italic|Light|Medium|SemiBold|Black|Thin)$", "", cleaned, flags=re.I).strip()
                        if cleaned and not cleaned.startswith("@"):
                            found.add(cleaned)
            except OSError:
                continue
    except Exception:
        pass
    return found


def installed_font_families() -> set:
    """Family names resolvable on this machine (Qt QFontDatabase + OS font registry/fontconfig + user-installed fonts)."""
    global _installed_families_cache
    if _installed_families_cache is not None:
        return _installed_families_cache

    families: set = set()
    qt_ready = False

    # 1. Qt's live font database (covers system + bundled + user-registered proprietary fonts on Windows & Linux)
    try:
        from PySide6.QtGui import QFontDatabase
        from PySide6.QtWidgets import QApplication
        if QApplication.instance() is not None:
            qt_ready = True
            for name in QFontDatabase.families():
                cleaned = str(name or "").strip()
                if cleaned and not cleaned.startswith("@"):
                    families.add(cleaned)
    except Exception:
        pass

    # 2. Explicitly registered user-installed proprietary fonts from font_bundle
    try:
        import font_bundle as _fb
    except Exception:
        try:
            from backend import font_bundle as _fb
        except Exception:
            _fb = None
    if _fb is not None and hasattr(_fb, "user_registered_families"):
        try:
            for name in _fb.user_registered_families():
                cleaned = str(name or "").strip()
                if cleaned:
                    families.add(cleaned)
        except Exception:
            pass

    # 3. OS-native discovery (Windows registry fallback when Qt isn't up yet; Linux fontconfig)
    if sys.platform == "win32":
        if not qt_ready:
            families.update(_windows_registry_font_families())
    else:
        try:
            import subprocess
            out = subprocess.run(
                ["fc-list", "--format", "%{family}\n"],
                capture_output=True, timeout=10,
            ).stdout.decode("utf-8", "replace")
            for line in out.splitlines():
                for part in line.split(","):
                    name = part.strip()
                    if name and not name.startswith("@"):
                        families.add(name)
        except Exception:
            pass

    # Only lock the cache once we have a non-empty discovery or Qt is initialized
    if families or qt_ready:
        _installed_families_cache = families
    return families


def font_is_available(name: str) -> bool:
    """True when *name* resolves on this machine (QFontDatabase / fontconfig)."""
    target = str(name or "").strip().lower()
    if not target:
        return False
    return any(fam.lower() == target for fam in installed_font_families())


def _bundled_family_choices() -> list:
    """Families shipped inside the app, ordered by the bundled preference list.

    Chromium in QWebEngineView cannot see fontconfig, so for the chart shell
    the bundled files are the ONLY guarantee that an offered family actually
    renders. Importing lazily keeps chart_display usable even if the font
    bundle module were ever missing from a stripped build.
    """
    try:
        import font_bundle
        return [(name, _generic_for(name)) for name in font_bundle.bundled_families()]
    except Exception:
        try:
            from backend import font_bundle  # package-style fallback
            return [(name, _generic_for(name)) for name in font_bundle.bundled_families()]
        except Exception:
            return []


def available_fonts(prefer: Optional[Iterable[str]] = None) -> list:
    """Picker choices: everything the app bundles, then fontconfig-visible
    curated extras.

    The old implementation intersected the curated list with fontconfig,
    which (a) hid every bundled font on machines where fc-list is absent
    (the frozen Windows build) and (b) hid the bundled Microsoft core fonts
    everywhere, since those live in the app's asset directory, not in a
    system font path. Bundled families now always make the list; the
    fontconfig union only adds whatever else the machine happens to have.
    """
    prefer = list(prefer or [])
    out: list = []
    seen: set = set()
    for family, generic in _bundled_family_choices():
        if family.lower() in seen:
            continue
        seen.add(family.lower())
        out.append({"family": family, "generic": generic})
    for family, generic in _FONT_CHOICES + _FONT_FALLBACKS:
        if family.lower() in seen:
            continue
        seen.add(family.lower())
        if font_is_available(family):
            out.append({"family": family, "generic": generic})
    # Also surface all other user-installed system & proprietary fonts
    # (e.g. Segoe UI, Aptos, Helvetica Neue, Gotham, corporate brand fonts)
    # so every installed font is immediately selectable in pickers.
    for family in sorted(installed_font_families(), key=lambda s: s.lower()):
        low = family.lower()
        if low in seen or low in _PICKER_SYMBOL_EXCLUDES or family.startswith("@"):
            continue
        if any(tok in low for tok in ("emoji", "dingbat", "wingding", "webding", "mdl2", "symbol")):
            continue
        seen.add(low)
        out.append({"family": family, "generic": _generic_for(family)})
    # Prefer requested fonts first, keeping the bundled preference order
    # for the rest.
    if prefer:
        want = {str(p).lower() for p in prefer}
        pref_out = [f for f in out if f["family"].lower() in want]
        rest = [f for f in out if f["family"].lower() not in want]
        out = pref_out + rest
    return out


def _generic_for(name: str) -> str:
    """Perform generic for."""
    for family, generic in _FONT_CHOICES + _FONT_FALLBACKS:
        if family == name:
            return generic
    return "sans-serif"


# ── ECharts layout constants (replacing Plotly-specific ones) ──────────────

LEGEND_STRIP = 0.26
LEGEND_STRIP_MIN = 0.20
LEGEND_STRIP_MAX = 0.50
LEGEND_STRIP_MAX_DOMAIN = 0.62
LEGEND_AXIS_MARGIN = 72
LEGEND_AXIS_MARGIN_DOMAIN = 12
LEGEND_COLUMN_MAX_SHARE = 0.34
LEGEND_BAND_MAX_SHARE = 0.30


# executive type scaling: full-size at 640px and above (and for the
# headless export path, which passes no width), floored at 0.72 at 300px and
# below, linear between. The on-screen ECharts renderer does not consume this
# yet -- see apply_display_options for where it is applied -- so the anchors
# are fixed here where both the tests and the future wiring can read them.
_TYPE_SCALE_FULL_PX = 640
_TYPE_SCALE_MIN_PX = 300
_TYPE_SCALE_MIN = 0.72


def _type_scale(width_px=None, height_px=None):
    """Return the type scale factor for a canvas width in pixels."""
    if not width_px:
        return 1.0
    w = float(width_px)
    if w >= _TYPE_SCALE_FULL_PX:
        return 1.0
    if w <= _TYPE_SCALE_MIN_PX:
        return _TYPE_SCALE_MIN
    frac = (w - _TYPE_SCALE_MIN_PX) / (_TYPE_SCALE_FULL_PX - _TYPE_SCALE_MIN_PX)
    return _TYPE_SCALE_MIN + (1.0 - _TYPE_SCALE_MIN) * frac


def _scale_size(size, factor):
    """Perform scale size."""
    return max(7, int(size * factor))


# ── Default options (API-compatible with old module) ───────────────────────

def default_layout_opts() -> dict:
    """Return default layout options for an ECharts chart model."""
    return {
        "title": "",
        "x_label": "",
        "y_label": "",
        "y2_label": "",
        "legend_title": "",
        "legend_position": "Top Right",
        "legend_orientation": "Auto",
        "legend_order": "Normal",
        "legend_itemclick": "toggle",
        "show_value_labels": True,
        "label_position": "outside",
        "bar_mode": "group",
        "bar_gap": 0.28,
        "line_width": 2,
        "show_grid": True,
        "show_border": False,
        "border_color": "#1e293b",
        "border_width": 1,
        "border_radius": 10,
        "padding": 12,
        "title_align": "left",
        "title_position": "top",
        "title_gap": 16,
        "show_legend": True,
        "show_colorbar": True,
        "colorbar_position": "right",
        "x_axes": "bottom",
        "y_axes": "left",
        "grid_left": "10%",
        "grid_right": "10%",
        "grid_top": "15%",
        "grid_bottom": "15%",
    }


def default_typo_opts() -> dict:
    """Return default typography options for an ECharts chart model."""
    return {
        "family": "Inter",
        "header_family": "Inter",
        "header_size": 20,
        "header_font_style": "Bold",
        "header_color": "auto",
        "header_align": "left",
        "font_size": 12,
        "font_style": "Normal",
        "font_color": "auto",
        "axis_title_size": 14,
        "axis_title_color": "auto",
        "axis_tick_size": 11,
        "axis_tick_color": "auto",
        "legend_item_size": 11,
        "legend_item_color": "auto",
        "legend_title_size": 11,
        "legend_title_color": "auto",
        # Legacy value-label ink/size: no longer exposed in the Typography
        # tab (the dedicated per-chart controls own value labels: Layout
        # "Show value labels" / "Label pos", Pie "Value size"/"Value color",
        # Heatmap "Annotation size"/"Annotation color"). Kept so saved
        # recipes that carry explicit values keep rendering exactly as
        # before -- the adapter still reads these as fallbacks.
        "value_label_size": 11,
        "value_label_color": "auto",
        "tooltip_size": 12,
        "tooltip_color": "auto",
        "tooltip_label": "",
        "tooltip_labels": {},
        # Legacy aliases
        "header_font_family": "Inter",
        "header_font_size": 20,
        "header_font_color": "auto",
        "font_family": "Inter",
        "axis_label_font_size": 11,
        "tick_label_font_size": 11,
        "legend_font_size": 11,
        "data_label_font_size": 11,
    }


def _clamp_halign(value, default: str = "left") -> str:
    """The three alignments ECharts honours; anything else falls back."""
    a = str(value or "").strip().lower()
    return a if a in ("left", "center", "right") else default


def _title_band_px(header_size, default: int = 20) -> int:
    """Pixels of canvas height reserved for the chart title band.

    Mirrors the ECharts adapter (client-side source of truth): at least
    34px so a default 20px header is never clipped, and the band grows one
    pixel per point of header size beyond that (``size + 16``). Unknown or
    bogus sizes fall back to *default* -- never NaN, never zero.
    """
    try:
        size = float(header_size)
    except (TypeError, ValueError):
        size = float(default)
    if size != size or size in (float("inf"), float("-inf")):
        size = float(default)
    return int(max(34, int(size) + 16))


# ── Font helpers ───────────────────────────────────────────────────────────

def _resolve_family(name: str) -> str:
    """Map a requested family to a bundled, system-installed, or substitute face.

    Bundled open fonts and system-installed fonts (via DirectWrite on Windows
    or fontconfig on Linux) are kept as-is. Missing proprietary names fall back
    to their metric-compatible bundled substitute from ``font_bundle``.
    """
    key = str(name or "").strip() or "Inter"
    try:
        from font_bundle import resolve as _resolve
        return _resolve(key) or key
    except Exception:
        return key


def _font_stack(name: str) -> str:
    """Perform font stack."""
    key = str(name or "").strip()
    resolved = _resolve_family(key)
    if key in FONT_STACKS and key == resolved:
        return FONT_STACKS[key]
    return f"{resolved}, {_generic_for(resolved)}"


def _style_dict(family, font_style):
    """Style dict."""
    return {"family": family, "style": font_style}


def header_font_css(typo_opts):
    """Perform header font css."""
    family = _resolve_family(typo_opts.get("header_font_family", "Inter"))
    size = typo_opts.get("header_font_size", 20)
    style = typo_opts.get("header_font_style", "Normal")
    weight = "700" if "Bold" in style else "400"
    italic = "italic" if "Italic" in style else "normal"
    return f"'{family}', {_generic_for(family)}; font-size: {size}px; font-weight: {weight}; font-style: {italic};"


def _font_kwargs(size=None, color=None):
    """Perform font kwargs."""
    d = {}
    if size is not None:
        d["fontSize"] = size
    if color is not None:
        d["color"] = color
    return d


def _weight_style(font_style):
    """Perform weight style."""
    weight = "bold" if "Bold" in font_style else "normal"
    style = "italic" if "Italic" in font_style else "normal"
    return weight, style


# ── Theme (ECharts-native) ─────────────────────────────────────────────────

CHART_THEME = {
    "dark": {
        "canvas": "#151517",
        "text": "#e4e4e7",
        "tick_text": "#a1a1aa",
        "card": "#1a1a1d",
        "border": "#34343a",
        "accent": "#3d8ca8",
    },
    "light": {
        "canvas": "#f8fafc",
        "text": "#1e293b",
        "tick_text": "#526071",
        "card": "#f8fafc",
        "border": "#d4dde6",
        "accent": "#2563eb",
    },
}


def chart_canvas_color(mode=None):
    """Return the canvas background color for *mode*."""
    return CHART_THEME[_theme_key(mode)]["canvas"]


# ── apply_display_options (ECharts-native) ─────────────────────────────────

def apply_display_options(model: dict, layout_opts: dict, typo_opts: dict,
                          width_px: Optional[int] = None,
                          height_px: Optional[int] = None) -> dict:
    """Apply layout + typography to an ECharts ChartModel's ``display`` dict.

    This replaces the old Plotly ``apply_display_options(fig, ...)``.
    The result is stored in ``model["display"]`` and consumed by the
    ECharts JavaScript adapter at render time.
    """
    display = dict(model.get("display") or {})

    # Layout
    display.update({
        "show_border": bool(layout_opts.get("show_border", True)),
        "border_color": layout_opts.get("border_color", "#1e293b"),
        "border_width": int(layout_opts.get("border_width", 1)),
        "border_radius": int(layout_opts.get("border_radius", 10)),
        "padding": int(layout_opts.get("padding", 12)),
        "title_align": _clamp_halign(typo_opts.get(
            "header_align", layout_opts.get("title_align", "left"))),
        "title_position": layout_opts.get("title_position", "top"),
        "title_gap": int(layout_opts.get("title_gap", 16)),
        "show_legend": bool(layout_opts.get("show_legend", True)),
        "legend_position": layout_opts.get("legend_position", "right"),
        "legend_orientation": layout_opts.get("legend_orientation", "vertical"),
        "legend_order": layout_opts.get("legend_order", "normal"),
        "show_colorbar": bool(layout_opts.get("show_colorbar", False)),
        "colorbar_position": layout_opts.get("colorbar_position", "right"),
        "grid_left": str(layout_opts.get("grid_left", "10%")),
        "grid_right": str(layout_opts.get("grid_right", "10%")),
        "grid_top": str(layout_opts.get("grid_top", "15%")),
        "grid_bottom": str(layout_opts.get("grid_bottom", "15%")),
    })

    # Typography
    display.update({
        "header_font_family": typo_opts.get("header_font_family", "Inter"),
        "header_font_size": int(typo_opts.get("header_font_size", 20)),
        # The adapter reads `typography.header_size || display.title_size`;
        # keep display.title_size in step so models that pass through this
        # function alone still size their header.
        "title_size": int(typo_opts.get(
            "header_font_size", typo_opts.get("header_size", 20))),
        "header_font_style": typo_opts.get("header_font_style", "Bold"),
        "header_font_color": typo_opts.get("header_font_color", "#f8fafc"),
        "font_family": typo_opts.get("font_family", "Inter"),
        "font_size": int(typo_opts.get("font_size", 12)),
        "font_style": typo_opts.get("font_style", "Normal"),
        "font_color": typo_opts.get("font_color", "#cbd5e1"),
        "axis_title_font_size": int(typo_opts.get("axis_title_font_size", 12)),
        "axis_label_font_size": int(typo_opts.get("axis_label_font_size", 11)),
        "tick_label_font_size": int(typo_opts.get("tick_label_font_size", 11)),
        "legend_font_size": int(typo_opts.get("legend_font_size", 11)),
        "data_label_font_size": int(typo_opts.get("data_label_font_size", 11)),
    })

    if width_px:
        # A card below the full-size anchor gets proportionally smaller
        # type (the "Lytrize scales the type with the visual" rule). The
        # on-screen renderer does not call this yet -- it is wired here so
        # the contract holds for every caller and the tests can pin it.
        factor = _type_scale(width_px)
        for key in ("header_font_size", "font_size", "axis_title_font_size",
                    "axis_label_font_size", "tick_label_font_size",
                    "legend_font_size", "data_label_font_size"):
            if key in display:
                display[key] = _scale_size(display[key], factor)
        display["width_px"] = width_px
    if height_px:
        display["height_px"] = height_px

    model["display"] = display
    return model


# ── theme_figure (ECharts-native) ──────────────────────────────────────────

def _theme_key(mode) -> str:
    """Normalise a theme mode string to a CHART_THEME key.

    desktop.theme exposes THEMES under the lowercase mode names; accept any
    case/whitespace, fall back to the app's current mode, then to dark.
    """
    key = str(mode or "").strip().lower()
    if key in CHART_THEME:
        return key
    try:
        from desktop.theme import current_mode
        key = str(current_mode() or "").strip().lower()
        if key in CHART_THEME:
            return key
    except Exception:
        pass
    return "dark"


def theme_figure(model: dict, mode: str = "dark") -> dict:
    """Apply theme colors to a ChartModel's display dict."""
    key = _theme_key(mode)
    theme = CHART_THEME.get(key, CHART_THEME["dark"])

    display = dict(model.get("display") or {})
    display["canvas_color"] = theme["canvas"]
    display["text_color"] = theme["text"]
    display["tick_text_color"] = theme["tick_text"]
    display["card_color"] = theme["card"]
    display["border_color"] = theme["border"]
    display["accent_color"] = theme["accent"]
    display["theme_mode"] = key
    model["display"] = display
    return model


# ── Legacy-compatible function stubs (for callers that import them) ──────────

def _legend_need_px(names, legend_title="", side="left", axis_px=None):
    """ECharts legend sizing is handled client-side; return a sensible default."""
    return 120


def _legend_plate_px(names, legend_title=""):
    """Perform legend plate px."""
    return 100


def _legend_side_margin(fig, default=LEGEND_AXIS_MARGIN):
    """Perform legend side margin."""
    return default


def _legend_strip(names, legend_title="", side="left", width_px=None,
                  axis_px=None, scale=1.0):
    """Perform legend strip."""
    return LEGEND_STRIP


def _legend_axis_title_px(fig, side):
    """Perform legend axis title px."""
    return 0


def legend_anchor(legend_position):
    """Perform legend anchor."""
    return {"right": "end", "left": "start", "top": "start", "bottom": "end"}.get(
        str(legend_position).lower(), "end")


def _legend_wrap_rows(names, legend_title, fig, width_px, type_scale=1.0):
    """Perform legend wrap rows."""
    return 1


def plan_legend_layout(fig, legend_position, names=None, legend_title="",
                       width_px=None, height_px=None):
    """Perform plan legend layout."""
    return {"mode": "column", "side": legend_position, "need_px": 120,
            "axis_px": 0, "strip": None}


def reserve_legend_band(fig, legend_position, band_px, height_px=None):
    """Perform reserve legend band."""
    return None


def _margin_px(margins, side):
    """Perform margin px."""
    return 40


def _plot_area_width(margin, width_px):
    """Perform plot area width."""
    return int(width_px * 0.8) if width_px else 400


def _domain_edge_paper(fig, side, strip, width_px, axis_px=None):
    """Perform domain edge paper."""
    return 0.0


def _domain_traces(fig) -> list:
    """Perform domain traces."""
    return []


def _domain_square_frac(fig, width_px, height_px=None):
    """Perform domain square frac."""
    return 1.0


def reserve_legend_column(fig, legend_position, strip=None,
                          width_px=None, height_px=None):
    """Perform reserve legend column."""
    return None


def infer_legend_position(fig):
    """Infer legend position."""
    return "right"


def legend_layout_mode(fig):
    """Perform legend layout mode."""
    return "column"


def _record_legend_layout(fig, position, mode, orientation="Auto"):
    """Perform record legend layout."""
    pass


def infer_legend_orientation(fig):
    """Infer legend orientation."""
    return "vertical"


def _restore_legend_reservation(fig):
    """Restore legend reservation."""
    pass


def apply_legend_layout(fig, legend_position, names=None, legend_title="",
                        width_px=None, height_px=None):
    """Apply legend layout."""
    return None


def _reapply_type_scale(fig, width_px, height_px=None):
    """Perform reapply type scale."""
    pass


def refit_legend_width(fig, width_px, height_px=None):
    """Perform refit legend width."""
    pass


LEGEND_BORDER_COLOR = "rgba(148, 163, 184, 0.35)"


def _shows_scale(container_json):
    """Perform shows scale."""
    return False


def real_colorbars(fig):
    """Perform real colorbars."""
    return []


def colorbar_json(fig) -> list:
    """Perform colorbar json."""
    return []


def _remap_discrete_map_colours(fig, cs):
    """Perform remap discrete map colours."""
    pass


def _apply_heatmap_options(fig, lo, typo, width_px=None):
    """Apply heatmap options."""
    pass


COLORBAR_THICKNESS_PX = 30
COLORBAR_GAP_PX = 8


def _axis_label_need_px(fig, side="left"):
    """Perform axis label need px."""
    return 40


def _legend_axis_need_px(fig, side):
    """Perform legend axis need px."""
    return 40


def reserve_colorbar_strip(fig, side, traces=(), width_px=None):
    """Perform reserve colorbar strip."""
    return None


def _legend_names(fig):
    """Perform legend names."""
    return []


def _figure_has_legend(fig):
    """Perform figure has legend."""
    return bool(fig.get("display", {}).get("show_legend", True))


def _apply_pie_options(fig, lo, type_scale=1.0):
    """Apply pie options."""
    pass


def _line_mode_with_markers(mode, want):
    """Perform line mode with markers."""
    return mode


def _fmt_cell(v, prec):
    """Format cell."""
    return str(v)


def _retext_at_precision(text, z, prec):
    """Perform retext at precision."""
    return text


def _apply_line_options(fig, lo):
    """Apply line options."""
    pass


def _format_table_number(v, spec):
    """Format table number."""
    return str(v)


def _contrast_on(bg):
    """Perform contrast on."""
    return "#ffffff"


def _apply_table_options(fig, lo, t):
    """Apply table options."""
    pass


def _apply_colorbar_border(fig, show_border):
    """Apply colorbar border."""
    pass


# ── Real colorbars (stub for ECharts) ──────────────────────────────────────

def real_colorbars_v2(fig):
    """Perform real colorbars v2."""
    return []


# ── Aliases for callers ────────────────────────────────────────────────────

theme_figure_alias = theme_figure
apply_display_options_alias = apply_display_options

# Export commonly-used names for test compatibility


_TABLE_QUALIFIER_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\.\s*(?=[A-Za-z_])")


def clean_tooltip_col_label(raw: object) -> str:
    """Strip TableName. qualifiers while preserving aggregation prefixes."""
    s = str(raw or "").strip()
    if not s:
        return ""
    return _TABLE_QUALIFIER_RE.sub("", s)


def extract_tooltip_fields(chart_model: dict | None = None, config: dict | None = None) -> list[dict[str, str]]:
    """Return an ordered list of dynamic tooltip label slots for a chart.

    Each item has keys ``{"key", "role", "default"}`` where ``key`` is the
    stable lookup key stored in ``typography["tooltip_labels"]``, ``role`` is
    a short human caption shown beside the text box, and ``default`` is the
    auto-cleaned display label used as the input placeholder.
    """
    fields: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    def _add(key: str, role: str, default: str) -> None:
        k = str(key or "").strip()
        if not k or k in seen_keys:
            return
        seen_keys.add(k)
        fields.append({
            "key": k,
            "role": str(role or "Field"),
            "default": clean_tooltip_col_label(default or k) or k,
        })

    model = chart_model if isinstance(chart_model, dict) else {}
    if isinstance(config, dict) and config:
        cfg = config
    else:
        _rec = model.get("recipe") if isinstance(model.get("recipe"), dict) else {}
        cfg = _rec.get("config") if isinstance(_rec.get("config"), dict) else {}
    ctype = str(model.get("chart_type") or "").strip().lower()
    data = model.get("data") if isinstance(model.get("data"), dict) else {}
    display = model.get("display") if isinstance(model.get("display"), dict) else {}

    def _cfg_str(*keys: str) -> str:
        for k in keys:
            v = cfg.get(k)
            if isinstance(v, str) and v.strip() and v.strip().lower() != "none":
                return v.strip()
        return ""

    def _cfg_list(*keys: str) -> list[str]:
        out: list[str] = []
        for k in keys:
            v = cfg.get(k)
            if isinstance(v, (list, tuple)):
                for item in v:
                    s = str(item or "").strip()
                    if s and s.lower() != "none" and s not in out:
                        out.append(s)
        return out

    is_map = ctype in ("map_plot", "choropleth", "scatter_geo", "map", "globe_extruded_map", "geo")
    is_heatmap = ctype in ("heatmap", "matrix_heatmap")
    is_scatter = ctype in ("scatter_plot", "scatter", "bubble")
    is_special_single = ctype in ("calendar", "calendar_heatmap", "sunburst", "sankey", "funnel", "waterfall")

    if model and data:
        if is_map:
            loc_def = display.get("location_title") or _cfg_str("location_col", "geo_col", "country_col", "region_col") or "Location"
            _add("__header__", "Location", loc_def)
            vtitle = str(display.get("map_value_title") or _cfg_str("value_col", "metric", "y") or "Value")
            _add(vtitle, "Metric", vtitle)
            detail_keys: list[str] = []
            map_blob = data.get("map") if isinstance(data.get("map"), dict) else {}
            for src_dict in (data, map_blob):
                for container_key in ("series", "points", "regions", "items"):
                    arr = src_dict.get(container_key)
                    if not isinstance(arr, list):
                        continue
                    for entry in arr:
                        if not isinstance(entry, dict):
                            continue
                        sub_items = entry.get("data") if isinstance(entry.get("data"), list) else [entry]
                        for pt in sub_items:
                            if isinstance(pt, dict) and isinstance(pt.get("details"), dict):
                                for dk in pt["details"].keys():
                                    dks = str(dk or "").strip()
                                    if dks and dks not in detail_keys:
                                        detail_keys.append(dks)
                                if detail_keys:
                                    break
                        if detail_keys:
                            break
                if detail_keys:
                    break
            for idx, dk in enumerate(detail_keys, start=1):
                _add(dk, f"Detail {idx}", dk)
            for dk in _cfg_list("tooltip_cols", "hover_cols", "extra_cols", "detail_cols"):
                _add(dk, "Detail", dk)
        elif is_heatmap:
            _add("__x__", "X Dim", display.get("x_title") or _cfg_str("x", "col_col", "x_col") or "X")
            _add("__y__", "Y Dim", display.get("y_title") or _cfg_str("y", "row_col", "y_col") or "Y")
            _add("__value__", "Value", display.get("value_title") or _cfg_str("value_col", "metric", "z") or "Value")
        elif is_scatter:
            _add("__x__", "X Metric", display.get("x_title") or _cfg_str("x", "x_col") or "X")
            _add("__y__", "Y Metric", display.get("y_title") or _cfg_str("y", "y_col") or "Y")
            series_list = data.get("series") if isinstance(data.get("series"), list) else []
            for idx, s in enumerate(series_list, start=1):
                sname = str((s or {}).get("name") or "").strip() if isinstance(s, dict) else ""
                if sname and sname.lower() not in ("series", "data", "points"):
                    _add(sname, f"Series {idx}" if len(series_list) > 1 else "Series", sname)
            sz = _cfg_str("size_col", "size")
            if sz:
                _add(sz, "Size", sz)
        elif ctype == "radial_gauge":
            gmeta = data.get("gauge") if isinstance(data.get("gauge"), dict) else {}
            mname = str(gmeta.get("metric_name") or display.get("value_title") or _cfg_str("value_col") or "Value")
            _add("__header__", "Header", mname)
            _add("__value__", "Metric", mname)
            if gmeta.get("target") is not None or _cfg_str("target_col", "target_value"):
                tname = str(gmeta.get("target_label") or "Target")
                _add("__target__", "Target", tname)
        elif ctype == "data_table":
            recipe_ct = str((model.get("recipe") or {}).get("chart_type") or "").strip().lower()
            dims = data.get("dimensions") if isinstance(data.get("dimensions"), list) else []
            is_pivot = bool(display.get("table_is_pivot") or recipe_ct == "matrix_table" or _cfg_str("index_col", "columns_col"))
            if is_pivot:
                row_def = display.get("table_row_label") or _cfg_str("index_col", "row_col") or (str(dims[0]) if dims else "Row")
                col_def = display.get("table_col_label") or _cfg_str("columns_col", "col_col") or "Column"
                val_def = display.get("table_metric_name") or _cfg_str("values_col", "value_col", "metric") or "Value"
                _add("__row__", "Row", row_def)
                _add("__col__", "Column", col_def)
                _add("__value__", "Metric", val_def)
            else:
                row_def = str(dims[0]) if dims else "Row"
                _add("__row__", "Row", row_def)
                _add("__value__", "Value", "Value")
        elif is_special_single:
            hdr_role = "Date" if ctype == "calendar" else ("Stage" if ctype == "funnel" else "Category")
            _add("__header__", hdr_role, display.get("x_title") or _cfg_str("x", "date_col", "stage_col", "source_col", "dim_col") or hdr_role)
            val_def = display.get("value_title") or _cfg_str("value_col", "metric", "y") or ("Flow" if ctype == "sankey" else "Value")
            _add("__value__", "Metric", val_def)
        else:
            dim_def = display.get("x_title") or _cfg_str("x", "dim_col", "date_col", "category_col", "group_by", "col") or "Category"
            _add("__header__", "Dimension", dim_def)
            recipe_cfg = (model.get("recipe") or {}).get("config") if isinstance(model.get("recipe"), dict) else {}
            if not isinstance(recipe_cfg, dict):
                recipe_cfg = {}
            split_col = (
                _cfg_str("color_col", "split_by", "hue")
                or str(recipe_cfg.get("color_col") or recipe_cfg.get("split_by") or recipe_cfg.get("hue") or "").strip()
            )
            is_categorical_split = bool(split_col and split_col.lower() != "none")
            is_pie_like = ctype in ("pie_chart", "pie", "donut", "nightingale_rose", "rose")
            series_list = data.get("series") if isinstance(data.get("series"), list) else []
            real_series = [
                s for s in series_list
                if isinstance(s, dict) and str(s.get("name") or "").strip() not in ("", "__connectors", "Base")
            ]
            # Skip raw categorical split values (e.g. Country/Product/City names, which can be
            # renamed in Data Studio); expose aggregated metrics & secondary-axis metrics for renaming.
            if is_categorical_split:
                agg_series = [s for s in real_series if int(s.get("axis") or 0) == 1]
            elif is_pie_like:
                agg_series = []
            else:
                agg_series = real_series
            for idx, s in enumerate(agg_series, start=1):
                sname = str(s.get("name") or "").strip()
                role = f"Legend / Metric {idx}" if len(agg_series) > 1 else "Legend / Metric"
                _add(sname, role, sname)
            if not agg_series:
                _add("__value__", "Metric", display.get("y_title") or _cfg_str("y", "metric", "value_col") or "Value")
    elif cfg:
        # Pre-generation fallback directly from builder config selections
        dim_x = _cfg_str("x", "dim_col", "date_col", "category_col", "location_col", "geo_col", "col_col", "source_col", "stage_col")
        if dim_x:
            _add("__header__", "Dimension", dim_x)
        dim_y = _cfg_str("row_col", "target_col", "color_col", "group_by", "hue", "split_by")
        if dim_y and dim_y != dim_x:
            _add(dim_y, "Group / Dim", dim_y)
        primary_metrics = _cfg_list("y_cols", "metrics", "value_cols")
        if not primary_metrics:
            m1 = _cfg_str("y", "metric", "value_col", "col")
            if m1 and m1 != dim_x:
                primary_metrics.append(m1)
        m2 = _cfg_str("y2_col", "secondary_metric", "y2", "metric2")
        if m2 and m2 not in primary_metrics:
            primary_metrics.append(m2)
        for idx, m in enumerate(primary_metrics, start=1):
            _add(m, f"Metric {idx}" if len(primary_metrics) > 1 else "Metric", m)
        for idx, dk in enumerate(_cfg_list("tooltip_cols", "hover_cols", "extra_cols", "detail_cols"), start=1):
            _add(dk, f"Detail {idx}", dk)

    if not fields:
        _add("__header__", "Dimension", "Category")
        _add("__value__", "Metric", "Value")

    return fields


__all__ = [
    "FONT_STACKS", "FONT_FAMILIES", "FONT_STYLES", "LABEL_POSITIONS",
    "BAR_MODES", "LEGEND_POSITIONS", "LEGEND_ORIENTATIONS", "LEGEND_ORDERS",
    "COLORBAR_POSITIONS", "CHART_THEME", "installed_font_families",
    "font_is_available", "available_fonts", "default_layout_opts",
    "_title_band_px", "_clamp_halign",
    "default_typo_opts", "clean_tooltip_col_label", "extract_tooltip_fields",
    "apply_display_options", "theme_figure",
    "chart_canvas_color", "_font_stack", "_style_dict", "header_font_css",
    "_font_kwargs", "_weight_style", "_type_scale", "_scale_size",
    "LEGEND_STRIP", "LEGEND_STRIP_MIN", "LEGEND_STRIP_MAX",
    "LEGEND_COLUMN_MAX_SHARE", "LEGEND_BAND_MAX_SHARE",
    "_legend_need_px", "_legend_plate_px", "_legend_side_margin",
    "_legend_strip", "_legend_axis_title_px", "legend_anchor",
    "_legend_wrap_rows", "plan_legend_layout", "reserve_legend_band",
    "_margin_px", "_plot_area_width", "_domain_edge_paper",
    "_domain_traces", "_domain_square_frac", "reserve_legend_column",
    "infer_legend_position", "legend_layout_mode", "_record_legend_layout",
    "infer_legend_orientation", "_restore_legend_reservation",
    "apply_legend_layout", "_reapply_type_scale", "refit_legend_width",
    "LEGEND_BORDER_COLOR", "_shows_scale", "real_colorbars", "colorbar_json",
    "_remap_discrete_map_colours", "_apply_heatmap_options",
    "COLORBAR_THICKNESS_PX", "COLORBAR_GAP_PX", "_axis_label_need_px",
    "_legend_axis_need_px", "reserve_colorbar_strip", "_legend_names",
    "_figure_has_legend", "_apply_pie_options", "_line_mode_with_markers",
    "_fmt_cell", "_retext_at_precision", "_apply_line_options",
    "_format_table_number", "_contrast_on", "_apply_table_options",
    "_apply_colorbar_border",
]
