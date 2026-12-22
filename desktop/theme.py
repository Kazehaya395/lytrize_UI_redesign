"""desktop/theme.py -- Lytrize design language + global theming (dark / light).

Single source of truth for the app's colour tokens, fonts and the reusable
Qt stylesheet fragments that give tables (header row, row-index gutter),
inputs, cards and the whole window shell their consistent, Lytrize-brand
look in BOTH a dark and a light palette.

Two theme modes are supported: "dark" (default, the historical Lytrize
look) and "light".  Every colour used by the app should come from one
of the token dicts in THEMES so that switching modes re-colours every
widget.  The recommended usage:

1. apply_theme(app, mode) once at startup (see desktop.app.main).
2. To switch modes at runtime (toolbar toggle), just call
   apply_theme(QApplication.instance(), new_mode) again.  The stylesheet
   is re-applied (Qt caches palette() references resolved at polish
   time, so a palette-only change leaves colors stale); the setStyle/
   setFont calls run only on the first apply.  The toolbar button swaps
   its glyph synchronously so the click feels instant; the ~0.8s
   re-polish happens on the next event-loop iteration.
3. Widgets that need a bespoke shape (rounded cards, accent headers,
   button kinds) are styled by object-name / dynamic-property selectors
   in the global QSS instead of per-widget setStyleSheet() calls, so
   nothing hard-codes a single palette into the widgets themselves.

The dark palette is the historical Lytrize look (indigo accent, deep
slate surfaces).  The light palette is a clean near-white alternative
with the same indigo accent and role structure.

Only QSS + QPalette are used -- no extra runtime dependency (in
particular we deliberately do NOT pull in qdarktheme/qfluentwidgets
since they are not in requirements.txt).
"""

from __future__ import annotations

from PySide6.QtGui import QColor, QFont, QPalette


# Brand tokens (matched to Lytrize logo cerulean-teal, desaturated for eye comfort)
ACCENT = "#3d8ca8"
ACCENT_HOVER = "#4ea0bd"
ACCENT_LIGHT = "#7ec2d8"

# Page-level layout margins (left, top, right, bottom) shared by all five
# pages so the content area starts at a consistent, compact rhythm below
# the toolbar. Inner card/panel margins intentionally stay 16px.
PAGE_MARGINS = (16, 12, 16, 16)

# Semi-transparent accent/danger/warning fills used in QSS. These work on both
# dark and light backgrounds, so they can be hardcoded (same value for both
# modes) and the QSS never needs to change between themes.
ACCENT_RGBA_FILL = "rgba(61,140,168,0.14)"
ACCENT_RGBA_HOVER = "rgba(61,140,168,0.09)"
ACCENT_RGBA_SELECTED = "rgba(61,140,168,0.22)"
DANGER_RGBA = "rgba(239,68,68,0.12)"
DANGER_RGBA_BORDER = "rgba(239,68,68,0.30)"
DANGER_RGBA_HOVER = "rgba(239,68,68,0.20)"
WARNING_RGBA = "rgba(245,158,11,0.12)"
WARNING_RGBA_BORDER = "rgba(245,158,11,0.30)"

# Chart canvas colours, mirroring chart_display.CHART_THEME[*]["canvas"].
# The ChartCard's surface has to equal the figure's paper/plot background
# so the chart does not sit on a mismatched rectangle. See _cards_qss().
CHART_CANVAS = {
    "dark": "#151517",
    "light": "#f8fafc",
}

# Theme palettes. Keep the same KEYS in both dicts so a mode switch is a
# pure value swap.
THEMES = {
    "dark": {
        "window_bg": "#0f0f10",
        "sidebar_bg": "#151517",
        "sidebar_border": "#27272b",
        "card_bg": "#1a1a1d",
        "input_bg": "#242428",
        "border": "#34343a",
        "border_subtle": "#26262a",
        "text": "#e4e4e7",
        "text_muted": "#cbd5e1",
        "text_faint": "#94a3b8",
        "text_bright": "#7ec2d8",
        "brand": "#a1a1aa",
        "header_bg": "#26262a",
        "header_text": "#e4e4e7",
        "accent_fill": "#1c2a30",
        "accent_hover_fill": "#202e35",
        "accent_selected_fill": "#233840",
        "index_bg": "#1c1c20",
        "index_text": "#a1a1aa",
        "chart_canvas_key": "dark",
        "success": "#10b981",
        "success_hover": "#34d399",
        "danger": "#ef4444",
        "danger_fill": "#3b1a1a",
        "danger_border": "#5b2a2a",
        "danger_hover": "#4a2020",
        "danger_text": "#f87171",
        "btn_bg": "#222226",
        "btn_border": "#34343a",
        "btn_text": "#d4d4d8",
        "btn_hover": "#2d2d33",
        "btn_disabled_bg": "#1c1c20",
        "btn_disabled_text": "#52525b",
        "tooltip_bg": "#202024",
        "popup_bg": "#202024",
        "status_text": "#d4d4d8",
        "scrollbar_bg": "#18181b",
        "scrollbar_handle": "#34343a",
        "warning_text": "#fbbf24",
        "warning_fill": "#2a1f0a",
        "warning_border": "#5c4214",
        "hero_bg": "#1a1a1d",
        "hero_bg_end": "#202024",
        "hero_border": "#323238",
        "hero_badge_bg": "#232d32",
        "resume_bg": "#1c2428",
        "resume_border": "#3d8ca8",
        "resume_text": "#e4e4e7",
        "empty_border": "#34343a",
    },
    "light": {
        "window_bg": "#e6edf3",
        "sidebar_bg": "#f4f7fa",
        "sidebar_border": "#d6dfe8",
        "card_bg": "#f8fafc",
        "input_bg": "#ffffff",
        "border": "#cfd9e3",
        "border_subtle": "#e0e7ef",
        "text": "#1e293b",
        "text_muted": "#334155",
        "text_faint": "#475569",
        "text_bright": "#2563eb",
        "brand": "#526071",
        "header_bg": "#e6eef8",
        "header_text": "#1e3a5f",
        "accent_fill": "#e8f0fe",
        "accent_hover_fill": "#dce8fd",
        "accent_selected_fill": "#cfe0fc",
        "index_bg": "#eff4f9",
        "index_text": "#486581",
        "chart_canvas_key": "light",
        "success": "#059669",
        "success_hover": "#10b981",
        "danger": "#dc2626",
        "danger_fill": "#fce8e8",
        "danger_border": "#f5b5b5",
        "danger_hover": "#f8d0d0",
        "danger_text": "#dc2626",
        "btn_bg": "#f8fafc",
        "btn_border": "#cfd9e3",
        "btn_text": "#334155",
        "btn_hover": "#eaf0f6",
        "btn_disabled_bg": "#edf2f7",
        "btn_disabled_text": "#94a3b8",
        "tooltip_bg": "#ffffff",
        "popup_bg": "#f8fafc",
        "status_text": "#334155",
        "scrollbar_bg": "#dde5ee",
        "scrollbar_handle": "#b0bfce",
        "warning_text": "#b45309",
        "warning_fill": "#fef3c7",
        "warning_border": "#fcd34d",
        "hero_bg": "#f8fafc",
        "hero_bg_end": "#edf3fa",
        "hero_border": "#d4e0ee",
        "hero_badge_bg": "#e8f0fe",
        "resume_bg": "#edf3fc",
        "resume_border": "#bfdbfe",
        "resume_text": "#1e3a5f",
        "empty_border": "#cfd9e3",
    },
}

_DEFAULT_MODE = "light"
_current_mode = _DEFAULT_MODE
_last_applied_font = None
_last_applied_qss_mode = None

# Typography
BASE_FONT_PT = 10
HEADER_FONT_PT = 12
TITLE_FONT_PT = 14


def app_font() -> QFont:
    # Bundled Inter (registered by register_qt_fonts before the theme is
    # applied). The previous empty family meant every machine resolved the
    # UI font independently -- on some Windows 10 installs that lands on a
    # legacy bitmap-style face with no curly quotes/em dash and no smoothing,
    # which is what made the app look like it was from the XP era.
    """Perform app font."""
    font = QFont()
    # A family LIST, not a single family: Inter has no emoji glyphs, so a
    # machine without a system emoji font (minimal Linux, some Windows 10
    # VMs) drew every UI icon as a tofu box. Qt resolves per glyph against
    # the list, and "Noto Emoji" is bundled with the app.
    font.setFamilies(["Inter", "Noto Emoji"])
    font.setPointSize(BASE_FONT_PT)
    try:
        font.setStyleStrategy(QFont.PreferAntialias)
    except Exception:
        pass
    return font


def current_mode() -> str:
    """Perform current mode."""
    return _current_mode


def mode_tokens(mode=None):
    """Perform mode tokens."""
    mode = mode or _current_mode
    return THEMES.get(mode, THEMES[_DEFAULT_MODE])


def resolve_color(name, mode=None):
    """Resolve color."""
    tokens = mode_tokens(mode)
    if name in tokens:
        return tokens[name]
    shared = {"accent": ACCENT, "accent_hover": ACCENT_HOVER, "accent_light": ACCENT_LIGHT}
    return shared.get(name, ACCENT)


# QPalette (covers native widgets not reached by QSS)
def build_palette(mode=None):
    """Build palette."""
    t = mode_tokens(mode)
    pal = QPalette()
    c = QColor
    pal.setColor(QPalette.Window, c(t["window_bg"]))
    pal.setColor(QPalette.Base, c(t["input_bg"]))
    pal.setColor(QPalette.AlternateBase, c(t["card_bg"]))
    pal.setColor(QPalette.WindowText, c(t["text"]))
    pal.setColor(QPalette.Text, c(t["text"]))
    pal.setColor(QPalette.PlaceholderText, c(t["text_faint"]))
    pal.setColor(QPalette.Button, c(t["btn_bg"]))
    pal.setColor(QPalette.ButtonText, c(t["btn_text"]))
    pal.setColor(QPalette.BrightText, c("#ffffff"))
    pal.setColor(QPalette.Highlight, c(ACCENT))
    pal.setColor(QPalette.HighlightedText, c("#ffffff"))
    pal.setColor(QPalette.Link, c(t["text_bright"]))
    pal.setColor(QPalette.LinkVisited, c(t["text_bright"]))
    pal.setColor(QPalette.Disabled, QPalette.Text, c(t["text_faint"]))
    pal.setColor(QPalette.Disabled, QPalette.ButtonText, c(t["btn_disabled_text"]))
    pal.setColor(QPalette.Disabled, QPalette.WindowText, c(t["text_faint"]))
    pal.setColor(QPalette.Disabled, QPalette.Base, c(t["btn_disabled_bg"]))
    pal.setColor(QPalette.ToolTipBase, c(t["tooltip_bg"]))
    pal.setColor(QPalette.ToolTipText, c(t["text"]))
    pal.setColor(QPalette.Inactive, QPalette.Highlight, c(ACCENT))
    pal.setColor(QPalette.Inactive, QPalette.Text, c(t["text"]))
    # Additional roles referenced by QSS palette() references
    pal.setColor(QPalette.Light, c(t["btn_hover"]))
    pal.setColor(QPalette.Midlight, c(t["border_subtle"]))
    pal.setColor(QPalette.Mid, c(t["border"]))
    # Dark is a TEXT role here, not a 3D-border color: the global QSS maps
    # the "faint" label class (subtitles, db-path, sidebar version) to
    # palette(dark). text_muted keeps ~8:1 contrast on card backgrounds in
    # BOTH modes, whereas the previous text_faint mapping was unreadable.
    pal.setColor(QPalette.Dark, c(t["text_muted"]))
    pal.setColor(QPalette.Shadow, c(t["text_faint"]))
    return pal


# Global QSS construction
def build_qss(mode=None):
    # The main stylesheet uses palette() role references where possible and
    # mode_tokens(mode) for mode-specific contrast tokens.
    """Build qss."""
    t = mode_tokens(mode)
    is_dark = (mode or _current_mode) == "dark"
    delta_up = "#34d399" if is_dark else "#059669"
    qss = f"""
/* ---- Window shell ---- */
QMainWindow, QStackedWidget#stack {{ background: palette(window); }}
QWidget {{ color: palette(window-text); font-weight: 400; font-family: 'Inter', 'Noto Emoji'; }}
/* ---- Sidebar ---- */
QFrame#sidebar {{ background: {t["sidebar_bg"]}; border-right: 1px solid {t["sidebar_border"]}; }}
QLabel#brand {{ font-size: 20px; font-weight: 700; color: palette(window-text); }}
QLabel#brand_sub {{ font-size: 12px; font-weight: 600; color: palette(window-text); padding: 0 0 12px; }}
QLabel#version {{ font-size: 11px; color: palette(dark); padding: 0px 8px; }}
QListWidget#nav_list {{ background: transparent; border: none; font-size: 14px; font-weight: 700; color: palette(window-text); outline: none; }}
QListWidget#nav_list::item {{ background: transparent; padding: 10px 12px; border-radius: 8px; margin: 2px 0; }}
QListWidget#nav_list::item:hover {{ background: {ACCENT_RGBA_HOVER}; }}
QListWidget#nav_list::item:selected {{ background: {ACCENT_RGBA_SELECTED}; color: palette(text); }}
/* ---- Top rail (hamburger + theme toggle) ---- */
#top_rail {{ background: palette(window); border-bottom: 1px solid palette(mid); }}
QToolButton#topbar_btn {{ background: transparent; color: palette(window-text); border: none; border-radius: 6px; padding: 4px; }}
QToolButton#topbar_btn:hover {{ background: {ACCENT_RGBA_HOVER}; }}
/* ---- Generic labels ---- */
QLabel[class="pageTitle"] {{ font-size: 20px; font-weight: 700; color: palette(window-text); }}
QLabel[class="cardTitle"] {{ font-size: 14px; font-weight: 600; color: palette(window-text); }}
QLabel[class="cardSub"] {{ font-size: 12px; font-weight: 600; color: palette(window-text); }}
QLabel[class="sectionTitle"] {{ font-size: 15px; font-weight: 700; color: palette(window-text); margin-top: 8px; }}
QLabel[class="muted"] {{ color: palette(dark); font-weight: 500; }}
QLabel[class="faint"] {{ color: palette(dark); font-weight: 500; }}
QLabel[class="kpiLabel"] {{ font-size: 11px; font-weight: 700; color: palette(window-text); }}
QLabel[class="kpiValue"] {{ font-size: 14px; font-weight: 700; color: palette(window-text); }}
QLabel[class="kpiDelta"] {{ font-size: 11px; font-weight: 600; color: {delta_up}; }}
QLabel[class="heroHeadline"] {{ font-size: 25px; font-weight: 700; color: palette(window-text); }}
QLabel[class="heroSubtitle"] {{ font-size: 15px; font-weight: 600; color: palette(dark); }}
QLabel[class="statValue"] {{ font-size: 26px; font-weight: 700; color: palette(window-text); }}
QLabel[class="statLabel"] {{ font-size: 12.5px; font-weight: 700; color: palette(window-text); }}
QLabel[class="warning"] {{ font-size: 12px; font-weight: 600; color: {t["warning_text"]}; background: {t["warning_fill"]}; border: 1px solid {t["warning_border"]}; border-radius: 6px; padding: 8px 12px; }}
QLabel[class="iconEmoji"] {{ font-size: 18px; }}
"""
    qss += _statusbar_qss()
    qss += _buttons_qss(mode)
    qss += _inputs_qss()
    qss += _tables_qss(mode)
    qss += _lists_qss()
    qss += _tabs_qss(mode)
    qss += _groupbox_qss()
    # mode is threaded explicitly: the chart-card rule below resolves a
    # per-mode colour, and reading the module-global _current_mode instead
    # would make build_qss("light") emit the DARK canvas whenever it is
    # called for a mode other than the currently-applied one (which is
    # exactly what a theme toggle preview / test does).
    qss += _cards_qss(mode)
    qss += _scroll_split_qss()
    qss += _chrome_qss(mode)
    qss += _misc_qss()
    return qss


def _statusbar_qss():
    """Perform statusbar qss."""
    return f"""QStatusBar {{ background: palette(window); color: palette(window-text); border-top: 1px solid palette(midlight); }}"""


def _buttons_qss(mode=None):
    """Perform buttons qss."""
    t = mode_tokens(mode)
    accent_label = ACCENT_LIGHT if (mode or _current_mode) == "dark" else t["text_bright"]
    return f"""
QPushButton {{ background: transparent; color: palette(window-text); border: 1.5px solid palette(mid); border-radius: 6px; padding: 7px 14px; font-weight: 600; font-size: {BASE_FONT_PT}pt; }}
QPushButton:hover {{ background: {ACCENT_RGBA_HOVER}; border-color: {ACCENT_LIGHT}; color: palette(window-text); }}
QPushButton:pressed {{ background: {ACCENT_RGBA_SELECTED}; border-color: {ACCENT}; }}
QPushButton:focus {{ border-color: {ACCENT}; }}
QPushButton:disabled {{ background: transparent; color: palette(mid); border: 1.5px solid palette(midlight); }}
QPushButton[kind="primary"] {{ background: transparent; color: palette(window-text); border: 1.5px solid {ACCENT}; font-weight: 600; }}
QPushButton[kind="primary"]:hover {{ background: rgba(61,140,168,0.14); border-color: {ACCENT_LIGHT}; color: palette(window-text); }}
QPushButton[kind="primary"]:pressed {{ background: rgba(61,140,168,0.22); border-color: {ACCENT}; color: palette(window-text); }}
QPushButton[kind="primary"]:focus {{ border-color: {ACCENT_LIGHT}; }}
QPushButton[kind="primary"]:disabled {{ background: transparent; color: palette(mid); border: 1.5px solid palette(midlight); }}
QPushButton[kind="success"] {{ background: transparent; color: palette(window-text); border: 1.5px solid #10b981; }}
QPushButton[kind="success"]:hover {{ background: rgba(16,185,129,0.12); border-color: #34d399; color: palette(window-text); }}
QPushButton[kind="success"]:pressed {{ background: rgba(16,185,129,0.20); border-color: #10b981; }}
QPushButton[kind="success"]:disabled {{ background: transparent; color: palette(mid); border: 1.5px solid palette(midlight); }}
QPushButton[kind="danger"] {{ background: transparent; color: palette(window-text); border: 1.5px solid #ef4444; }}
QPushButton[kind="danger"]:hover {{ background: rgba(239,68,68,0.12); border-color: #f87171; color: palette(window-text); }}
QPushButton[kind="danger"]:pressed {{ background: rgba(239,68,68,0.20); border-color: #ef4444; }}
QPushButton[kind="danger"]:disabled {{ background: transparent; color: palette(mid); border: 1.5px solid palette(midlight); }}
QPushButton[kind="ghost"] {{ background: transparent; color: palette(window-text); border: 1.5px solid transparent; padding: 6px 10px; border-radius: 6px; }}
QPushButton[kind="ghost"]:hover {{ background: {ACCENT_RGBA_HOVER}; border-color: rgba(61,140,168,0.45); color: palette(window-text); }}
QPushButton[kind="secondary"] {{ background: transparent; color: palette(window-text); border: 1.5px solid rgba(61,140,168,0.42); border-radius: 6px; padding: 7px 14px; font-weight: 600; }}
QPushButton[kind="secondary"]:hover {{ background: rgba(61,140,168,0.12); border-color: {ACCENT_LIGHT}; color: palette(window-text); }}
QPushButton[kind="secondary"]:pressed {{ background: {ACCENT_RGBA_SELECTED}; border-color: {ACCENT}; }}
QPushButton[kind="secondary"]:checked {{ background: rgba(61,140,168,0.24); color: palette(window-text); border-color: {ACCENT_LIGHT}; }}
QPushButton[kind="secondary"]:disabled {{ background: transparent; color: palette(mid); border: 1.5px solid palette(midlight); }}
QPushButton[kind="icon"] {{ background: transparent; color: palette(window-text); border: none; border-radius: 6px; font-size: 13px; padding: 2px; }}
QPushButton[kind="icon"]:hover {{ background: {ACCENT_RGBA_HOVER}; color: palette(window-text); }}
QPushButton[kind="icon"]:checked {{ background: {ACCENT_RGBA_SELECTED}; color: palette(text); }}
QPushButton[kind="icon"]:disabled {{ color: palette(mid); background: transparent; }}
QPushButton[accentLabel="true"] {{ color: {accent_label}; font-weight: 700; }}
QPushButton[accentLabel="true"]:hover {{ color: {accent_label}; }}
QRadioButton[accentLabel="true"] {{ color: {accent_label}; font-weight: 700; }}
"""


def _inputs_qss():
    """Perform inputs qss."""
    return f"""
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QDateEdit, QTimeEdit {{ background: palette(base); color: palette(window-text); border: 1px solid palette(mid); border-radius: 6px; padding: 6px 10px; font-size: {BASE_FONT_PT}pt; selection-background-color: {ACCENT}; selection-color: #ffffff; }}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {{ border-color: {ACCENT_LIGHT}; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QDateEdit:focus, QTimeEdit:focus {{ border: 1.5px solid {ACCENT}; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox::down-arrow {{ image: none; border-left: 5px solid transparent; border-right: 5px solid transparent; border-top: 6px solid palette(window-text); }}
QComboBox QAbstractItemView {{ background: palette(base); color: palette(window-text); border: 1px solid palette(mid); border-radius: 4px; selection-background-color: {ACCENT}; selection-color: #ffffff; outline: none; }}
"""


def _tables_qss(mode=None):
    """Perform tables qss."""
    t = mode_tokens(mode)
    return f"""
QTableView, QTableWidget {{ background: palette(window); color: palette(window-text); border: 1px solid palette(mid); border-radius: 8px; gridline-color: palette(mid); font-size: {BASE_FONT_PT}pt; alternate-background-color: palette(alternate-base); }}
QTableView::item, QTableWidget::item {{ padding: 4px 6px; }}
QTableView::item:selected, QTableWidget::item:selected {{ background: {ACCENT_RGBA_SELECTED}; color: palette(window-text); }}
QTableView::item:hover, QTableWidget::item:hover {{ background: {ACCENT_RGBA_HOVER}; }}
QHeaderView::section {{ background: {t["header_bg"]}; color: {t["header_text"]}; border: none; border-bottom: 1px solid {t["border"]}; padding: 7px 8px; font-weight: 700; font-size: {HEADER_FONT_PT}pt; }}
QTableCornerButton::section {{ background: {t["header_bg"]}; border: none; border-bottom: 1px solid {t["border"]}; }}
"""


def _lists_qss():
    """Perform lists qss."""
    return f"""
QListWidget, QListView {{ background: palette(window); color: palette(window-text); border: 1px solid palette(midlight); border-radius: 6px; font-size: {BASE_FONT_PT}pt; outline: none; }}
QListWidget:focus, QListView:focus {{ border-color: {ACCENT}; }}
QListWidget::item, QListView::item {{ padding: 6px 10px; border-radius: 4px; }}
QListWidget::item:hover, QListView::item:hover {{ background: {ACCENT_RGBA_HOVER}; }}
QListWidget::item:selected, QListView::item:selected {{ background: {ACCENT_RGBA_SELECTED}; color: palette(text); }}
"""


def _tabs_qss(mode=None):
    """Perform tabs qss."""
    t = mode_tokens(mode)
    return f"""
QTabWidget::pane {{ border: 1px solid palette(midlight); border-radius: 6px; background: palette(window); top: -1px; }}
QTabBar::tab {{ background: transparent; color: palette(dark); padding: 8px 14px; border: none; border-bottom: 2px solid transparent; font-weight: 700; font-size: {BASE_FONT_PT}pt; }}
QTabBar::tab:hover {{ color: palette(window-text); }}
QTabBar::tab:selected {{ color: {t["text_bright"]}; border-bottom: 2px solid {ACCENT}; font-weight: 700; }}
"""


def _groupbox_qss():
    """Perform groupbox qss."""
    return """
QGroupBox { background: palette(alternate-base); border: 1px solid palette(mid); border-radius: 8px; margin-top: 2px; padding-top: 26px; font-weight: 700; color: palette(window-text); }
QGroupBox::title { subcontrol-origin: padding; subcontrol-position: top left; top: 8px; left: 12px; padding: 0 2px; background: transparent; color: palette(window-text); }
"""


def _cards_qss(mode=None):
    """Perform cards qss."""
    t = mode_tokens(mode)
    # The chart card is the surface the Plotly canvas is painted onto, so
    # it has to use the SAME colour the figure's paper/plot background
    # resolves to (chart_display.CHART_THEME[*]["canvas"]). It used to use
    # palette(alternate-base) = card_bg, which in dark mode is #111c33
    # against a #0f172a canvas -- a visible lighter rectangle framing the
    # chart. Matching the canvas makes the card read as one seamless
    # duplicated from chart_display on purpose: the QSS is a static string
    # built per mode, and importing the backend module here would create a
    # desktop -> backend dependency for two hex values. Keep them in sync.
    chart_canvas = CHART_CANVAS[t["chart_canvas_key"]]
    return f"""
QFrame#kpi_card, QFrame#stat_card {{ background: palette(alternate-base); border: 1px solid palette(midlight); border-radius: 10px; }}
QFrame#stat_card:hover {{ border: 1px solid {ACCENT}; }}
QLabel#stat_icon_badge {{ font-size: 18px; padding: 6px 8px; border-radius: 8px; background: {t["hero_badge_bg"]}; }}
QFrame#home_hero {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {t["hero_bg"]}, stop:1 {t["hero_bg_end"]}); border: 1px solid {t["hero_border"]}; border-radius: 14px; }}
QFrame#home_resume_bar {{ background: {t["resume_bg"]}; border: 1px solid {t["resume_border"]}; border-radius: 10px; }}
QFrame#home_resume_bar QLabel {{ color: {t["resume_text"]}; background: transparent; border: none; }}
QFrame#home_sessions_card {{ background: palette(alternate-base); border: 1px solid palette(midlight); border-radius: 10px; }}
QFrame#home_empty_state {{ background: transparent; border: 1px dashed {t["empty_border"]}; border-radius: 10px; }}
/* The KPI dialog's live preview card, and the inline notice that replaces it
   when the chosen metric cannot be calculated. The notice is a calm warning
   surface -- a muted amber fill with an amber hairline -- not a red error
   banner: an unfilled column is a step still to take, not a failure. */
QFrame#kpi_preview {{ background: palette(alternate-base); border: 1px solid palette(midlight); border-radius: 10px; }}
QFrame#kpi_preview_error {{ background: {WARNING_RGBA}; border: 1px solid {WARNING_RGBA_BORDER}; border-radius: 8px; }}
QLabel#kpi_preview_error_icon {{ color: #f59e0b; font-size: 15pt; background: transparent; border: none; }}
QLabel#kpi_preview_error_title {{ color: palette(window-text); font-size: 10.5pt; font-weight: 700; background: transparent; border: none; }}
QLabel#kpi_preview_error_detail {{ color: palette(dark); font-size: 9.5pt; background: transparent; border: none; }}
QFrame#chart_card {{ background: {chart_canvas}; border: 1px solid palette(midlight); border-radius: 10px; }}
QLabel#welcome_banner {{ background: palette(alternate-base); border: 1px solid palette(midlight); border-radius: 8px; padding: 16px; color: palette(window-text); }}
QFrame#welcome_banner {{ background: palette(alternate-base); border: 1px solid palette(midlight); border-radius: 8px; }}
QFrame#config_panel {{ background: palette(alternate-base); border: 1px solid palette(midlight); border-radius: 8px; }}
/* Analysis-page chart-settings tile: it previously had NO background rule
   at all, so it painted fully transparent (the window colour bled through
   and the settings form read as "see-through" -- worst in light mode).
   Give it the same opaque card surface as the other panels. */
QFrame#analysis_config_panel {{ background: palette(alternate-base); border: 1px solid palette(midlight); border-radius: 8px; }}

/* Tiling affordances on a dashboard card.
   These were previously unstyled QLabels: the drag grip was a bare braille
   glyph and the resize corner a bare triangle, both painted directly onto the
   Plotly canvas in the plot's own text colour. They were technically there but
   read as chart decoration, which is why the handles were reported as missing
   and the cards as un-repositionable. Giving them an opaque plate, a border
   and a hover state makes them legible as controls at any chart colour. */
QLabel#card_grip {{
    background: {t["card_bg"]}; color: {t["text"]};
    border: 1px solid {t["border"]}; border-radius: 5px;
    font-size: 13px;
}}
QLabel#card_grip:hover {{ border-color: {ACCENT}; color: {ACCENT}; }}
QLabel#card_resize_right, QLabel#card_resize_bottom, QLabel#card_resize_corner {{
    background: {t["card_bg"]}; color: {t["text_muted"]};
    border: 1px solid {t["border"]}; border-radius: 4px;
    font-size: 11px;
}}
QLabel#card_resize_right:hover, QLabel#card_resize_bottom:hover, QLabel#card_resize_corner:hover {{
    border-color: {ACCENT}; color: {ACCENT};
}}
"""


def _scroll_split_qss():
    """Scroll split qss."""
    return """
QScrollArea { background: transparent; border: none; }
QSplitter::handle { background: palette(midlight); }
QSplitter::handle:hover { background: palette(mid); }
QSplitter::handle:horizontal { width: 6px; }
QSplitter::handle:vertical { height: 6px; }
"""


def _chrome_qss(mode=None):
    # QToolTip is styled with LITERAL colours, not palette() role references.
    # The tooltip is a short-lived top-level window created by QToolTip on
    # hover: it is NOT a child of any widget, so the app-wide
    # setStyleSheet/setPalette repolish on a mode toggle never reaches it and
    # palette() keeps resolving against the palette captured when the tooltip
    # was first polished. The visible result was a DARK plate with LIGHT text
    # in light mode (and vice versa). A literal is baked into the new QSS, so
    # the next tooltip built after a toggle is correct, and an already-open
    # one is repainted by the re-polish that the stylesheet swap does trigger.
    """Perform chrome qss."""
    t = mode_tokens(mode)
    return f"""
QScrollBar:vertical {{ background: {t["scrollbar_bg"]}; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {t["scrollbar_handle"]}; border-radius: 5px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: {ACCENT_LIGHT}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar:horizontal {{ background: {t["scrollbar_bg"]}; height: 10px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: {t["scrollbar_handle"]}; border-radius: 5px; min-width: 24px; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
QToolTip {{ background: {t["tooltip_bg"]}; color: {t["text"]}; border: 1px solid {t["border"]}; padding: 4px 8px; border-radius: 4px; }}
QMenu {{ background: palette(base); color: palette(window-text); border: 1px solid palette(mid); padding: 4px; border-radius: 6px; }}
QMenu::item {{ padding: 6px 20px; border-radius: 4px; }}
QMenu::item:selected {{ background: {ACCENT_RGBA_SELECTED}; }}
QMenu::separator {{ height: 1px; background: palette(midlight); margin: 4px 8px; }}
QMessageBox, QDialog {{ background: palette(window); color: palette(window-text); }}
QTextEdit, QPlainTextEdit {{ background: palette(base); color: palette(window-text); border: 1px solid palette(mid); border-radius: 6px; selection-background-color: {ACCENT}; }}
/* Analysis-note tile inside each chart card: explicit opaque surface +
   12px body so the notes area never inherits a transparent/oversized
   look from the card (light mode used to wash it out). */
QTextEdit#chart_notes {{ background: palette(base); color: palette(window-text); border: 1px solid palette(mid); border-radius: 6px; padding: 6px; font-size: 12px; selection-background-color: {ACCENT}; }}
"""


def _misc_qss():
    """Perform misc qss."""
    return f"""
QCheckBox, QRadioButton {{ color: palette(window-text); font-size: {BASE_FONT_PT}pt; spacing: 6px; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 16px; height: 16px; }}
QCheckBox::indicator {{ border: 1px solid palette(mid); border-radius: 4px; background: palette(base); }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QRadioButton::indicator {{ border: 1px solid palette(mid); border-radius: 8px; background: palette(base); }}
QRadioButton::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QProgressBar {{ background: palette(midlight); border: none; border-radius: 2px; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 2px; }}
"""


FULL_QSS = build_qss(_DEFAULT_MODE)


_INITIAL_ICON_THEME = None
_STYLE_INSTANCE = None


def _sync_icon_theme_for_mode(mode: str) -> None:
    """Avoid dark-OS-theme monochrome icons washing out on Light Fusion dialogs."""
    global _INITIAL_ICON_THEME
    try:
        import os
        from PySide6.QtGui import QIcon

        if _INITIAL_ICON_THEME is None:
            _INITIAL_ICON_THEME = QIcon.themeName() or ""
        base_theme = _INITIAL_ICON_THEME
        if not base_theme:
            return
        if mode == "dark":
            if QIcon.themeName() != base_theme:
                QIcon.setThemeName(base_theme)
            return

        # In light mode, if the desktop icon theme is explicitly a dark variant
        # (e.g. breeze-dark, Papirus-Dark, Adwaita-dark), switch to its matching
        # light sibling when installed so QFileDialog icons stay crisp.
        lower = base_theme.lower()
        if "dark" not in lower:
            return
        candidates = []
        for suffix in ("-dark", "_dark", "dark"):
            if lower.endswith(suffix):
                stripped = base_theme[: len(base_theme) - len(suffix)].rstrip("-_ ")
                if stripped:
                    candidates.append(stripped)
        candidates.extend(["breeze", "Papirus", "Papirus-Light", "Adwaita"])
        search_paths = list(QIcon.themeSearchPaths() or [])
        for cand in candidates:
            for sp in search_paths:
                if os.path.isdir(os.path.join(sp, cand)):
                    if QIcon.themeName() != cand:
                        QIcon.setThemeName(cand)
                    return
    except Exception:
        pass


def _make_theme_aware_fusion_style():
    """Fusion QProxyStyle that re-tints washed-out light icons in Light mode."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
    from PySide6.QtWidgets import QProxyStyle, QStyle

    _DIALOG_ICONS = frozenset({
        QStyle.SP_ArrowBack,
        QStyle.SP_ArrowForward,
        QStyle.SP_ArrowUp,
        QStyle.SP_ArrowDown,
        QStyle.SP_FileDialogBack,
        QStyle.SP_FileDialogToParent,
        QStyle.SP_FileDialogNewFolder,
        QStyle.SP_FileDialogListView,
        QStyle.SP_FileDialogDetailedView,
        QStyle.SP_FileDialogStart,
        QStyle.SP_FileDialogEnd,
        QStyle.SP_DirIcon,
        QStyle.SP_DirClosedIcon,
        QStyle.SP_DirOpenIcon,
        QStyle.SP_DirHomeIcon,
        QStyle.SP_FileIcon,
        QStyle.SP_DriveHDIcon,
        QStyle.SP_ComputerIcon,
        QStyle.SP_DialogOpenButton,
        QStyle.SP_DialogSaveButton,
        QStyle.SP_DialogCancelButton,
        QStyle.SP_DialogOkButton,
    })

    class _ThemeAwareFusionStyle(QProxyStyle):
        def __init__(self) -> None:
            super().__init__("Fusion")
            self._icon_cache: dict[tuple[int, str], QIcon] = {}

        def clear_icon_cache(self) -> None:
            self._icon_cache.clear()

        def polish(self, widget):
            super().polish(widget)
            try:
                from PySide6.QtWidgets import QAbstractItemView, QComboBox
                if isinstance(widget, QComboBox) and not widget.property("_ly_combo_tuned"):
                    widget.setProperty("_ly_combo_tuned", True)
                    if widget.maxVisibleItems() == 10:
                        widget.setMaxVisibleItems(16)
                    view = widget.view()
                    if view is not None:
                        if hasattr(view, "setUniformItemSizes"):
                            view.setUniformItemSizes(True)
                        view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
            except Exception:
                pass

        @staticmethod
        def _is_washed_out_light_mono(pm: QPixmap) -> bool:
            img = pm.toImage().convertToFormat(QImage.Format_ARGB32)
            w, h = img.width(), img.height()
            if w <= 0 or h <= 0:
                return False
            opaque = 0
            lum_sum = 0.0
            sat_sum = 0.0
            step_x = max(1, w // 16)
            step_y = max(1, h // 16)
            for y in range(0, h, step_y):
                for x in range(0, w, step_x):
                    c = img.pixelColor(x, y)
                    if c.alpha() < 40:
                        continue
                    opaque += 1
                    r, g, b = c.red(), c.green(), c.blue()
                    lum_sum += 0.299 * r + 0.587 * g + 0.114 * b
                    sat_sum += max(r, g, b) - min(r, g, b)
            if opaque == 0:
                return False
            avg_lum = lum_sum / opaque
            avg_sat = sat_sum / opaque
            # High-luminance, low-saturation pixels -> light monochrome icon
            # designed for a dark OS background, invisible on white Light UI.
            return avg_lum >= 175.0 and avg_sat <= 45.0

        @staticmethod
        def _tint_pixmap(pm: QPixmap, hex_color: str) -> QPixmap:
            out = QPixmap(pm.size())
            out.setDevicePixelRatio(pm.devicePixelRatio())
            out.fill(Qt.transparent)
            p = QPainter(out)
            p.drawPixmap(0, 0, pm)
            p.setCompositionMode(QPainter.CompositionMode_SourceIn)
            p.fillRect(out.rect(), QColor(hex_color))
            p.end()
            return out

        def standardIcon(self, standardIcon, option=None, widget=None):
            icon = super().standardIcon(standardIcon, option, widget)
            if _current_mode != "light" or standardIcon not in _DIALOG_ICONS:
                return icon
            key = (int(standardIcon), _current_mode)
            cached = self._icon_cache.get(key)
            if cached is not None:
                return cached
            try:
                probe = icon.pixmap(24, 24)
                if not probe.isNull() and self._is_washed_out_light_mono(probe):
                    t = mode_tokens("light")
                    rebuilt = QIcon()
                    for sz in (16, 20, 24, 32):
                        pm = icon.pixmap(sz, sz)
                        if not pm.isNull():
                            rebuilt.addPixmap(self._tint_pixmap(pm, t["btn_text"]), QIcon.Normal, QIcon.Off)
                            rebuilt.addPixmap(self._tint_pixmap(pm, t["btn_disabled_text"]), QIcon.Disabled, QIcon.Off)
                    self._icon_cache[key] = rebuilt
                    return rebuilt
            except Exception:
                pass
            self._icon_cache[key] = icon
            return icon

    return _ThemeAwareFusionStyle()


def apply_theme(app, mode=None):
    """Apply theme."""
    global _current_mode, _last_applied_font, _last_applied_qss_mode, _STYLE_INSTANCE
    mode = mode if mode in THEMES else _DEFAULT_MODE
    _current_mode = mode
    first = _last_applied_qss_mode is None
    if first:
        _STYLE_INSTANCE = _make_theme_aware_fusion_style()
        app.setStyle(_STYLE_INSTANCE)
        # setFont forces a relayout of every widget -- apply only once.
        new_font = app_font()
        app.setFont(new_font)
        _last_applied_font = new_font
    elif _STYLE_INSTANCE is not None:
        _STYLE_INSTANCE.clear_icon_cache()
    # Keep Qt 6.5+ color scheme hint and Linux icon theme aligned with Light/Dark
    # mode so Fusion QFileDialog toolbar & folder icons never wash out.
    try:
        from PySide6.QtCore import Qt
        scheme = Qt.ColorScheme.Dark if mode == "dark" else Qt.ColorScheme.Light
        app.styleHints().setColorScheme(scheme)
    except Exception:
        pass
    _sync_icon_theme_for_mode(mode)
    # Palette + stylesheet are applied on EVERY toggle: Qt resolves QSS
    # palette() references at polish time and CACHES them, so a palette-only
    # change leaves colors stale (verified: banner/input backgrounds frozen
    # across modes).  Re-applying the stylesheet forces a full re-polish so
    # every palette() reference re-resolves.  The reparse is ~800ms on a
    # loaded workspace -- acceptable for an explicit user toggle, and the
    # toolbar icon already swapped within one frame (see toggle_theme()).
    app.setPalette(build_palette(mode))
    app.setStyleSheet(build_qss(mode))
    _last_applied_qss_mode = mode
    # A tooltip that is ON SCREEN at the moment of the toggle is a top-level
    # window that the stylesheet swap cannot re-polish, so it keeps painting
    # the previous mode's plate until it closes. Dismissing it means the user
    # never sees a dark box over a light UI (the tooltip simply reappears, in
    # the new colours, if the cursor is still hovering).
    try:
        from PySide6.QtWidgets import QToolTip
        QToolTip.hideText()
    except Exception:
        pass




# ---- Reusable per-widget style builders (theme-aware, runtime-live) ----
def input_style(mode=None):
    """Perform input style."""
    t = mode_tokens(mode)
    return (
        "QComboBox, QSpinBox, QDoubleSpinBox, QLineEdit {"
        f"  background: {t['input_bg']}; color: {t['text']};"
        f"  border: 1px solid {t['border']}; border-radius: 6px;"
        "  padding: 5px 10px; font-size: 13px;"
        "}"
        "QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover, QLineEdit:hover { border-color: " + ACCENT_LIGHT + " }"
        "QComboBox QAbstractItemView {"
        f"  background: {t['popup_bg']}; color: {t['text']};"
        f"  border: 1px solid {t['border']};"
        f"  selection-background-color: {ACCENT}; selection-color: #fff;"
        "}"
    )


def label_style(mode=None):
    """Label style."""
    t = mode_tokens(mode)
    # 13px/600 body: UI review (Image 3) flagged every Generate/Layout/
    # Typography caption as "extreme small, unreadable" -- 12px/500 sits
    # below the app's own 13px body baseline.
    return f"font-size: 13px; font-weight: 600; color: {t['text']};"


def group_label_style(mode=None):
    """Perform group label style."""
    t = mode_tokens(mode)
    # 13px section headers to match (same Image 3 review -- the old 11px
    # accent caps were the worst offenders). Colour follows the mode:
    # ACCENT_LIGHT (#818cf8) is a dark-mode colour -- on light-mode white
    # surfaces it drops to ~2.5:1 contrast and the chart-settings section
    # headers read as washed out / transparent. text_bright is #a5b4fc in
    # dark (same look as before) and #4f46e5 in light (4.5:1+).
    accent = ACCENT_LIGHT if (mode or _current_mode) == "dark" else t["text_bright"]
    return f"font-size: 13px; font-weight: 700; color: {accent}; letter-spacing: 0.6px;"


def hr_style(mode=None):
    """Perform hr style."""
    t = mode_tokens(mode)
    return f"color: {t['border_subtle']};"

# Persistence via QSettings (per-machine, not per-session)
def load_saved_mode():
    """Load saved mode."""
    from PySide6.QtCore import QSettings
    try:
        s = QSettings()
        val = s.value("theme_mode", _DEFAULT_MODE)
        return val if val in THEMES else _DEFAULT_MODE
    except Exception:
        return _DEFAULT_MODE


def save_mode(mode):
    """Save mode."""
    from PySide6.QtCore import QSettings
    try:
        s = QSettings()
        s.setValue("theme_mode", mode)
        # Do NOT call s.sync() here -- it blocks the GUI thread on disk
        # I/O. QSettings auto-flushes on event loop idle / app exit, which
        # is sufficient for a per-machine preference like theme mode.
    except Exception:
        pass
