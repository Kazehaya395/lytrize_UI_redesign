"""desktop/widgets/icon_registry.py -- Centralized PNG icon & pixmap loader.

Resolves bundled PNG icons from ``backend/assets/Icons/`` (via
``modules.runtime_paths.assets_root()`` when available, with repo-relative
fallbacks), auto-trims excess transparent padding so high-resolution PNG
artwork fills its target box crisply, and caches ``QIcon`` / ``QPixmap``
objects for HiDPI rendering across all Lytrize Desktop pages.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Tuple

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

log = logging.getLogger(__name__)

_ICON_CACHE: dict[str, QIcon] = {}
_PIXMAP_CACHE: dict[tuple[str, int], QPixmap] = {}
_TRIMMED_SOURCE_CACHE: dict[str, QPixmap] = {}


def _icons_root() -> Path:
    """Return the root ``Icons`` directory inside the bundled assets folder."""
    candidates: list[Path] = []
    try:
        from modules.runtime_paths import assets_root as _assets_root
        candidates.append(Path(_assets_root()) / "Icons")
    except Exception:
        pass
    here = Path(__file__).resolve()
    candidates.extend([
        here.parents[2] / "backend" / "assets" / "Icons",
        here.parents[1] / "assets" / "Icons",
    ])
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0]


# Canonical logical keys -> relative path under ``backend/assets/Icons/``.
ICON_PATHS: dict[str, str] = {
    # -- Sidebar / Main Page Headers --
    "nav.home": "Lytrize main pages left bar/Lytrize Hub.png",
    "nav.upload": "Lytrize main pages left bar/Data Studio.png",
    "nav.analysis": "Lytrize main pages left bar/Visual Lab.png",
    "nav.dashboard": "Lytrize main pages left bar/Board Canvas.png",
    "nav.profile": "Lytrize main pages left bar/Sync.png",
    "data.unify": "Data Studio/Unify.png",
    "data.database": "Data Studio/Database.png",
    "studio.excel_sheets": "Data Studio/Tabs/Excel Sheets.png",
    "studio.column_classification": "Data Studio/Tabs/Column Classification.png",
    "studio.descriptive_overview": "Visual Lab/Descriptive.png",
    "studio.column_manager": "Data Studio/Tabs/Column Manager.png",
    "studio.metrics": "Data Studio/Tabs/Metrics.png",
    "studio.data_cleaner": "Data Studio/Tabs/Data Cleaner.png",
    "studio.dtype_transformer": "Data Studio/Tabs/Dtype Transformer.png",
    "studio.applied_steps": "Data Studio/Tabs/Applied Steps.png",
    "cleaner.text_clean": "Data Studio/Data Cleaner/Text Clean.png",
    "cleaner.find_replace": "Data Studio/Data Cleaner/Find & Replace.png",
    "cleaner.validate": "Data Studio/Data Cleaner/Validate.png",
    "cleaner.string_ops": "Data Studio/Data Cleaner/String Ops.png",
    "cleaner.numeric_clean": "Data Studio/Data Cleaner/Numeric Clean.png",
    "cleaner.profile": "Data Studio/Data Cleaner/Profile.png",
    "cleaner.duplicates_rows": "Data Studio/Data Cleaner/Duplicates & Rows.png",
    "unify.local_files": "Data Studio/Unify/Local Files.png",
    "unify.cloud": "Data Studio/Unify/Cloud.png",
    "unify.remove_selected": "Data Studio/Unify/Remove Selected.png",
    "unify.union": "Data Studio/Unify/Append Rows (Union).png",
    "unify.join": "Data Studio/Unify/Merge Columns (Join).png",
    "unify.model": "Data Studio/Unify/Relationship Model (Star Schema).png",
    "unify.preview": "Data Studio/Unify/Test & Preview Schema (50 rows).png",
    "unify.auto_detect_keys": "Data Studio/Unify/Auto-Detect Keys.png",
    "unify.add_link": "Data Studio/Unify/Add Link.png",
    "unify.remove_link": "Data Studio/Unify/Remove Link.png",
    "import.local": "Data Studio/Import/Local Computer.png",
    "import.gdrive": "Data Studio/Import/Google Drive & Google Sheets.png",
    "import.ms": "Data Studio/Import/Microsoft OneDrive & SharePoint.png",
    "vault.save": "Lytrize main pages left bar/Save.png",
    "vault.sync": "Lytrize main pages left bar/Sync.png",
    "vault.session_packages": "Vault & Sync/Session Packages.png",
    "vault.data_location": "Vault & Sync/Data Location.png",
    "hardware.acceleration": "Lytrize main pages left bar/Hardware Acceleration.png",

    # -- Lytrize Hub KPIs --
    "hub.kpi_sessions": "Lytrize Hub page KPIs/Session Saved.png",
    "hub.kpi_datasets": "Lytrize Hub page KPIs/Dataset Analysed.png",
    "hub.kpi_reports": "Lytrize Hub page KPIs/Report Built.png",
    "hub.kpi_analyses": "Lytrize Hub page KPIs/Analysis Available.png",

    # -- Lytrize Hub Saved Session Actions --
    "hub.session_open": "Lytrize Hub - saved session/View \u2044 Open Saved Session.png",
    "hub.session_rename": "Lytrize Hub - saved session/Rename \u2044 Edit Pencil.png",
    "hub.session_delete": "Lytrize Hub - saved session/Delete \u2044 Trash Can.png",

    # -- Visual Lab (17 Analysis Types) --
    "analysis.descriptive": "Visual Lab/Descriptive.png",
    "analysis.statistical": "Visual Lab/Statistical.png",
    "analysis.distribution": "Visual Lab/Distribution.png",
    "analysis.correlation": "Visual Lab/Correlation.png",
    "analysis.categorical": "Visual Lab/Categorical.png",
    "analysis.pie": "Visual Lab/Pie & Donut.png",
    "analysis.timeseries": "Visual Lab/Time Series.png",
    "analysis.line_area": "Visual Lab/Line & Area Chart.png",
    "analysis.scatter": "Visual Lab/Scatter Plot.png",
    "analysis.heatmap": "Visual Lab/Matrix Heatmap.png",
    "analysis.pivot": "Visual Lab/Pivot Table.png",
    "analysis.data_table": "Visual Lab/Data Table.png",
    "analysis.map": "Visual Lab/Map plot.png",
    "analysis.rose": "Visual Lab/Nightingle Rose.png",
    "analysis.sankey": "Visual Lab/Sankey Diagram.png",
    "analysis.sunburst": "Visual Lab/Sunburst Chart.png",
    "analysis.calendar": "Visual Lab/Calendar Heatmap.png",
    "analysis.waterfall": "Visual Lab/Waterfall.png",
    "analysis.funnel": "Visual Lab/Funnel.png",
    "analysis.radial_gauge": "Visual Lab/Radial Gauge.png",

    # -- Board Canvas (10 Collapsible Sections) --
    "canvas.session_info": "Board Canvas/Dashboard Info.png",
    "canvas.dashboard_info": "Board Canvas/Dashboard Info.png",
    "canvas.title_typography": "Board Canvas/Title Typography.png",
    "canvas.kpi_cards": "Board Canvas/KPI Cards.png",
    "canvas.slicers": "Board Canvas/Slicers.png",
    "canvas.notes_typography": "Board Canvas/Notes Typography.png",
    "canvas.story_visual_cards": "Board Canvas/Story Visual Cards.png",
    "canvas.quick_themes": "Board Canvas/Quick Themes.png",
    "canvas.canvas_colours": "Board Canvas/Canvas Colours.png",
    "canvas.background_image": "Board Canvas/Background Image.png",
    "canvas.card_backgrounds": "Board Canvas/Card Backgrounds.png",

    # -- Board Canvas Header Actions --
    "canvas.tidy_layout": "Board Canvas/Tidy Layout.png",
    "canvas.preview": "Board Canvas/Preview.png",
    "canvas.export_html": "Board Canvas/Export HTML.png",
    "canvas.export_png": "Board Canvas/Export PNG.png",
    "canvas.export_pdf": "Board Canvas/Export PDF.png",
}

# Alias map from ANALYSIS_OPTIONS ``id`` and normalized ``name`` to icon key.
_ANALYSIS_ALIASES: dict[str, str] = {
    "descriptive": "analysis.descriptive",
    "statistical": "analysis.statistical",
    "distribution": "analysis.distribution",
    "correlation": "analysis.correlation",
    "categorical": "analysis.categorical",
    "categorical bar": "analysis.categorical",
    "categorical_bar": "analysis.categorical",
    "bar": "analysis.categorical",
    "pie": "analysis.pie",
    "pie_chart": "analysis.pie",
    "pie & donut": "analysis.pie",
    "pie_donut": "analysis.pie",
    "donut": "analysis.pie",
    "timeseries": "analysis.timeseries",
    "time series": "analysis.timeseries",
    "time_series": "analysis.timeseries",
    "line_area": "analysis.line_area",
    "line & area chart": "analysis.line_area",
    "line_area_chart": "analysis.line_area",
    "line": "analysis.line_area",
    "area": "analysis.line_area",
    "scatter": "analysis.scatter",
    "scatter plot": "analysis.scatter",
    "scatter_plot": "analysis.scatter",
    "heatmap": "analysis.heatmap",
    "matrix heatmap": "analysis.heatmap",
    "matrix_heatmap": "analysis.heatmap",
    "pivot": "analysis.pivot",
    "matrix_table": "analysis.pivot",
    "pivot table": "analysis.pivot",
    "pivot_table": "analysis.pivot",
    "data_table": "analysis.data_table",
    "data table": "analysis.data_table",
    "table": "analysis.data_table",
    "map": "analysis.map",
    "map plot": "analysis.map",
    "map_plot": "analysis.map",
    "rose": "analysis.rose",
    "nightingale": "analysis.rose",
    "nightingale rose": "analysis.rose",
    "nightingale_rose": "analysis.rose",
    "nightingle rose": "analysis.rose",
    "sankey": "analysis.sankey",
    "sankey diagram": "analysis.sankey",
    "sankey_diagram": "analysis.sankey",
    "sunburst": "analysis.sunburst",
    "sunburst chart": "analysis.sunburst",
    "sunburst_chart": "analysis.sunburst",
    "calendar": "analysis.calendar",
    "calendar heatmap": "analysis.calendar",
    "calendar_heatmap": "analysis.calendar",
    "waterfall": "analysis.waterfall",
    "funnel": "analysis.funnel",
    "radial_gauge": "analysis.radial_gauge",
    "radial gauge": "analysis.radial_gauge",
    "gauge": "analysis.radial_gauge",
}


def resolve_icon_path(key: str) -> Path | None:
    """Resolve a logical icon key or relative path to an existing PNG file."""
    rel = ICON_PATHS.get(key, key)
    if not rel:
        return None
    path = _icons_root() / rel
    if path.is_file():
        return path
    return None


def _load_trimmed_source(path: Path) -> QPixmap:
    """Load PNG and trim excess outer transparent margins into a square canvas.

    Many high-resolution icon PNGs carry 20-35% transparent padding around the
    artwork, which makes them look artificially small at 20-64px. Trimming to
    the visible alpha>16 bounding box (with a small 2% breathing margin and
    centered square aspect ratio) preserves full sharpness and fills target
    boxes properly without altering the files on disk.
    """
    key = str(path)
    cached = _TRIMMED_SOURCE_CACHE.get(key)
    if cached is not None:
        return cached

    img = QImage(key)
    if img.isNull():
        pm = QPixmap()
        _TRIMMED_SOURCE_CACHE[key] = pm
        return pm

    rgba = img.convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = rgba.width(), rgba.height()
    # Sample step keeps trimming instantaneous even on 1024x1024 PNGs.
    step = max(1, min(w, h) // 128)
    min_x, min_y = w, h
    max_x, max_y = -1, -1
    for y in range(0, h, step):
        for x in range(0, w, step):
            if rgba.pixelColor(x, y).alpha() > 16:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y

    if max_x <= min_x or max_y <= min_y:
        pm = QPixmap.fromImage(rgba)
        _TRIMMED_SOURCE_CACHE[key] = pm
        return pm

    # Expand slightly to include step-skipped edge pixels + ~2% visual pad.
    bw = (max_x - min_x) + step
    bh = (max_y - min_y) + step
    pad = max(step, int(max(bw, bh) * 0.02))
    side = min(max(w, h), max(bw, bh) + 2 * pad)
    cx = (min_x + max_x) // 2
    cy = (min_y + max_y) // 2
    x0 = max(0, min(w - side, cx - side // 2))
    y0 = max(0, min(h - side, cy - side // 2))
    cw = min(side, w - x0)
    ch = min(side, h - y0)

    cropped = rgba.copy(x0, y0, cw, ch)
    pm = QPixmap.fromImage(cropped)
    _TRIMMED_SOURCE_CACHE[key] = pm
    return pm


def get_pixmap(key: str, size: int = 28) -> QPixmap:
    """Return a smooth-scaled ``QPixmap`` (at 2x logical size for HiDPI) or null."""
    cache_key = (str(key), int(size))
    cached = _PIXMAP_CACHE.get(cache_key)
    if cached is not None:
        return cached
    path = resolve_icon_path(key)
    if path is None:
        pm = QPixmap()
        _PIXMAP_CACHE[cache_key] = pm
        return pm
    src = _load_trimmed_source(path)
    if src.isNull():
        _PIXMAP_CACHE[cache_key] = src
        return src
    target = max(8, int(size) * 2)
    scaled = src.scaled(
        target,
        target,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    scaled.setDevicePixelRatio(2.0)
    _PIXMAP_CACHE[cache_key] = scaled
    return scaled


def get_icon(key: str) -> QIcon:
    """Return a cached ``QIcon`` with crisp multi-size pixmaps, or an empty ``QIcon``."""
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached
    path = resolve_icon_path(key)
    if path is None:
        icon = QIcon()
        _ICON_CACHE[key] = icon
        return icon
    src = _load_trimmed_source(path)
    if src.isNull():
        icon = QIcon()
        _ICON_CACHE[key] = icon
        return icon
    icon = QIcon()
    for sz in (20, 24, 28, 32, 48, 64):
        icon.addPixmap(
            src.scaled(
                sz,
                sz,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
    _ICON_CACHE[key] = icon
    return icon


def get_analysis_icon(opt_id: str, opt_name: str = "") -> QIcon:
    """Resolve the PNG ``QIcon`` for an ``ANALYSIS_OPTIONS`` entry."""
    for candidate in (opt_id, opt_name):
        norm = str(candidate or "").strip().lower()
        if not norm:
            continue
        key = _ANALYSIS_ALIASES.get(norm)
        if key:
            return get_icon(key)
        for alias, target_key in _ANALYSIS_ALIASES.items():
            if alias in norm or norm in alias:
                return get_icon(target_key)
    return QIcon()


def make_icon_title(
    icon_key: str,
    text: str,
    *,
    icon_size: int = 30,
    title_class: str = "pageTitle",
    spacing: int = 10,
    parent: QWidget | None = None,
) -> Tuple[QWidget, QLabel]:
    """Create a clean ``[icon] + [styled QLabel]`` header widget."""
    wrap = QWidget(parent)
    lay = QHBoxLayout(wrap)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(spacing)

    pm = get_pixmap(icon_key, icon_size)
    if not pm.isNull():
        ico = QLabel(wrap)
        ico.setPixmap(pm)
        ico.setFixedSize(icon_size, icon_size)
        ico.setScaledContents(True)
        ico.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(ico, 0, Qt.AlignVCenter)

    lbl = QLabel(text, wrap)
    if title_class:
        lbl.setProperty("class", title_class)
    lay.addWidget(lbl, 0, Qt.AlignVCenter)
    return wrap, lbl


def make_info_badge(tooltip: str, parent: QWidget | None = None) -> QLabel:
    """Compact hover-only info badge matching Data Studio's inline guidance style."""
    badge = QLabel("ⓘ", parent)
    badge.setProperty("class", "muted")
    badge.setToolTip(tooltip)
    badge.setCursor(Qt.CursorShape.WhatsThisCursor)
    badge.setFixedSize(18, 18)
    badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
    badge.setStyleSheet(
        "font-size: 13px; font-weight: 600; border-radius: 9px;"
    )
    return badge
